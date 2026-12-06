import 'dart:async';
import 'dart:convert';

import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:sonder_runtime/chat/backend.dart';
import 'package:sonder_runtime/chat/controller.dart';
import 'package:sonder_runtime/api.dart';
import 'package:sonder_runtime/chat_store.dart';

import 'chat_fakes.dart';

const _digestA =
    '1111111111111111111111111111111111111111111111111111111111111111';
const _digestB =
    '2222222222222222222222222222222222222222222222222222222222222222';
const _sourceDigest =
    '3333333333333333333333333333333333333333333333333333333333333333';

Map<String, Object?> _schemaPayload(String digest, String streamId) => {
      'type': 'client_schema',
      'version': 1,
      'schema': {
        'schema': 'sonder-client-sdk-schema-v1',
        'schema_version': '1',
        'source_catalog_digest': _sourceDigest,
        'digest': digest,
        'client': {'schema_version': '1', 'tools': [], 'events': []},
        'sdk': {
          'commands': ['help'],
          'events': [],
          'mcp': {},
          'openai': {},
          'tools': [],
        },
        'stream': {
          'kind': 'snapshot-plus-events',
          'batch_limit': 256,
        },
      },
      'streams': [
        {
          'stream_id': streamId,
          'event_types': ['control.snapshot'],
        },
      ],
    };

Map<String, Object?> _controlEvent(
  String streamId,
  int seq,
  String mode,
) =>
    {
      'event_id': 'evt-$seq',
      'event_type': 'control.snapshot',
      'kind': 'event',
      'payload': {'permission_mode': mode},
      'sequence': seq,
      'stream_id': streamId,
    };

Future<void> _drainAsync() async {
  for (var i = 0; i < 8; i++) {
    await Future<void>.delayed(Duration.zero);
  }
}

void main() {
  setUp(() {
    SharedPreferences.setMockInitialValues(<String, Object>{});
    ChatStore.backend = PrefsChatStoreBackend();
    ChatStore.resetCache();
  });

  test(
    'ChatController fetches /v1/client/schema on connect and calls /v1/client/reconnect across paged batches when a chat stream drops',
    () async {
      final seenPaths = <String>[];
      final reconnectBodies = <Map<String, dynamic>>[];
      var modeOnServer = 'manual';

      final client = MockClient.streaming((request, bodyStream) async {
        final path = request.url.path;
        seenPaths.add('${request.method} $path');
        final bodyBytes = await bodyStream.fold<List<int>>(
          <int>[],
          (acc, chunk) => acc..addAll(chunk),
        );

        Future<http.StreamedResponse> jsonReply(
          Object payload, [
          int status = 200,
        ]) async {
          final encoded = utf8.encode(jsonEncode(payload));
          return http.StreamedResponse(
            Stream<List<int>>.value(encoded),
            status,
            headers: {'content-type': 'application/json'},
          );
        }

        if (path == '/v1/client/schema') {
          expect(request.headers['authorization'], 'Bearer test-api-key');
          return jsonReply(_schemaPayload(_digestA, 'control.inst1'));
        }
        if (path == '/v1/permission-mode') {
          return jsonReply({
            'mode': modeOnServer,
            'label': modeOnServer,
            'modes': [
              {'name': 'manual', 'label': 'manual', 'blurb': 'ask first'},
              {
                'name': 'acceptEdits',
                'label': 'acceptEdits',
                'blurb': 'accept edits',
              },
              {'name': 'plan', 'label': 'plan', 'blurb': 'read only'},
            ],
          });
        }
        if (path == '/v1/sonder/status') {
          return jsonReply({'status': 'ready', 'models': ['sonder']});
        }
        if (path == '/v1/models') {
          return jsonReply({
            'data': [
              {'id': 'sonder'},
            ],
          });
        }
        if (path == '/v1/chat/completions') {
          // Simulate an SSE stream that drops mid-turn without [DONE].
          modeOnServer = 'plan';
          final partial = utf8.encode(
            'data: {"choices":[{"delta":{"content":"Partial "}}]}\n\n',
          );
          return http.StreamedResponse(
            Stream<List<int>>.fromIterable([partial]),
            200,
            headers: {'content-type': 'text/event-stream'},
          );
        }
        if (path == '/v1/client/reconnect') {
          final decoded =
              jsonDecode(utf8.decode(bodyBytes)) as Map<String, dynamic>;
          reconnectBodies.add(decoded);
          final cursors = decoded['cursors'] as List<dynamic>;
          final watermark =
              (cursors.single as Map<String, dynamic>)['watermark'] as int;
          if (watermark == 0) {
            return jsonReply({
              'type': 'reconnect_response',
              'version': 1,
              'freshness': {
                'state': 'current',
                'expected_digest': _digestA,
                'advertised_digest': _digestA,
                'reason': 'schema digest matches runtime',
              },
              'results': [
                {
                  'stream_id': 'control.inst1',
                  'disposition': 'resumed',
                  'reason': '',
                  'batch': {
                    'events': [
                      _controlEvent('control.inst1', 1, 'manual'),
                      _controlEvent('control.inst1', 2, 'acceptEdits'),
                    ],
                    'has_more': true,
                    'next_watermark': 2,
                    'snapshot': null,
                  },
                },
              ],
            });
          }
          return jsonReply({
            'type': 'reconnect_response',
            'version': 1,
            'freshness': {
              'state': 'current',
              'expected_digest': _digestA,
              'advertised_digest': _digestA,
              'reason': 'schema digest matches runtime',
            },
            'results': [
              {
                'stream_id': 'control.inst1',
                'disposition': 'resumed',
                'reason': '',
                'batch': {
                  'events': [
                    _controlEvent('control.inst1', 3, 'plan'),
                  ],
                  'has_more': false,
                  'next_watermark': 3,
                  'snapshot': null,
                },
              },
            ],
          });
        }
        return jsonReply({}, 404);
      });

      await http.runWithClient(() async {
        final backend = SonderApiChatBackend(
          baseUrl: 'https://host.test:11435',
          apiKey: 'test-api-key',
        );
        final controller = ChatController(backend, model: 'sonder');
        addTearDown(controller.dispose);

        await controller.start();
        await _drainAsync();

        expect(seenPaths, contains('GET /v1/client/schema'));
        expect(seenPaths, isNot(contains('POST /v1/client/reconnect')));
        expect(controller.clientSchema?.digest, _digestA);
        expect(controller.streamWatermarks['control.inst1'], 0);
        expect(controller.permissionMode?.mode, 'manual');

        // Trigger a streamed turn that drops mid-flight.
        await controller.send('hello world');
        await _drainAsync();

        expect(reconnectBodies, hasLength(2));
        expect(reconnectBodies[0]['type'], 'reconnect');
        expect(reconnectBodies[0]['version'], 1);
        expect(reconnectBodies[0]['schema_digest'], _digestA);
        expect(reconnectBodies[0]['cursors'], [
          {'stream_id': 'control.inst1', 'watermark': 0},
        ]);
        expect(reconnectBodies[1]['cursors'], [
          {'stream_id': 'control.inst1', 'watermark': 2},
        ]);
        expect(controller.streamWatermarks['control.inst1'], 3);
        expect(controller.permissionMode?.mode, 'plan');
      }, () => client);
    },
  );

  test(
    'reconnect refreshes stale schema digests and recovers from rejected cursors after a server restart',
    () async {
      var activeDigest = _digestA;
      var activeStream = 'control.inst1';
      var serverMode = 'manual';
      final events = <String>[];

      final client = MockClient((request) async {
        final path = request.url.path;
        events.add('${request.method} $path');
        if (path == '/v1/client/schema') {
          return http.Response(
            jsonEncode(_schemaPayload(activeDigest, activeStream)),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        if (path == '/v1/permission-mode') {
          return http.Response(
            jsonEncode({'mode': serverMode, 'label': serverMode}),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        if (path == '/v1/client/reconnect') {
          final body = jsonDecode(request.body) as Map<String, dynamic>;
          final advertised = body['schema_digest'] as String?;
          final cursors = body['cursors'] as List<dynamic>;
          final cursor = cursors.single as Map<String, dynamic>;
          final requestedStream = cursor['stream_id'] as String;

          if (advertised != activeDigest) {
            return http.Response(
              jsonEncode({
                'type': 'reconnect_response',
                'version': 1,
                'freshness': {
                  'state': 'stale',
                  'expected_digest': activeDigest,
                  'advertised_digest': advertised,
                  'reason': 'client schema digest differs from runtime',
                },
                'results': [
                  {
                    'stream_id': requestedStream,
                    'disposition': 'refresh_schema',
                    'reason': 'client schema digest differs from runtime',
                    'batch': <String, Object?>{},
                  },
                ],
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }

          if (requestedStream != activeStream) {
            return http.Response(
              jsonEncode({
                'type': 'reconnect_response',
                'version': 1,
                'freshness': {
                  'state': 'current',
                  'expected_digest': activeDigest,
                  'advertised_digest': advertised,
                  'reason': 'schema digest matches runtime',
                },
                'results': [
                  {
                    'stream_id': requestedStream,
                    'disposition': 'rejected',
                    'reason': 'unknown stream',
                    'batch': <String, Object?>{},
                  },
                ],
              }),
              200,
              headers: {'content-type': 'application/json'},
            );
          }

          return http.Response(
            jsonEncode({
              'type': 'reconnect_response',
              'version': 1,
              'freshness': {
                'state': 'current',
                'expected_digest': activeDigest,
                'advertised_digest': advertised,
                'reason': 'schema digest matches runtime',
              },
              'results': [
                {
                  'stream_id': activeStream,
                  'disposition': 'resumed',
                  'reason': '',
                  'batch': {
                    'events': [
                      _controlEvent(activeStream, 1, serverMode),
                    ],
                    'has_more': false,
                    'next_watermark': 1,
                    'snapshot': null,
                  },
                },
              ],
            }),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        return http.Response('{}', 404);
      });

      await http.runWithClient(() async {
        final backend = SonderApiChatBackend(
          baseUrl: 'https://host.test:11435',
          apiKey: 'test-api-key',
        );
        final controller = ChatController(backend, model: 'sonder');
        addTearDown(controller.dispose);

        await controller.refreshClientSchema();
        expect(controller.clientSchema?.digest, _digestA);
        expect(controller.streamWatermarks, {'control.inst1': 0});

        // 1) Server catalog changes -> stale digest triggers schema refresh + resume.
        activeDigest = _digestB;
        serverMode = 'acceptEdits';
        await controller.reconcileClientStreams();
        expect(controller.clientSchema?.digest, _digestB);
        expect(controller.streamWatermarks, {'control.inst1': 1});
        expect(controller.permissionMode?.mode, 'acceptEdits');

        // 2) Server restarts with same schema digest but a fresh control.<instance> stream.
        activeStream = 'control.inst2';
        serverMode = 'auto';
        events.clear();
        await controller.reconcileClientStreams();
        expect(
          events.where((e) => e.contains('/v1/client/')).toList(),
          [
            'POST /v1/client/reconnect',
            'GET /v1/client/schema',
            'POST /v1/client/reconnect',
          ],
        );
        expect(controller.streamWatermarks, {'control.inst2': 1});
        expect(controller.permissionMode?.mode, 'auto');
      }, () => client);
    },
  );

  test(
    'a control snapshot never fabricates a permission mode: a differing name re-reads the full mode, and an unreadable mode stays not known',
    () async {
      var modeReadable = true;
      var serverMode = 'manual';
      var serverElevated = false;
      var streamMode = 'manual';
      var sequence = 0;

      final client = MockClient((request) async {
        final path = request.url.path;
        if (path == '/v1/client/schema') {
          return http.Response(
            jsonEncode(_schemaPayload(_digestA, 'control.inst1')),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        if (path == '/v1/permission-mode') {
          if (!modeReadable) return http.Response('{}', 500);
          return http.Response(
            jsonEncode({
              'mode': serverMode,
              'label': serverMode,
              'elevated': serverElevated,
              'elevation_reason': serverElevated ? 'raised on the host' : '',
              'modes': [
                {'name': 'manual', 'label': 'manual', 'blurb': 'ask first'},
                {'name': 'auto', 'label': 'auto', 'blurb': 'run freely'},
              ],
            }),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        if (path == '/v1/client/reconnect') {
          sequence += 1;
          return http.Response(
            jsonEncode({
              'type': 'reconnect_response',
              'version': 1,
              'freshness': {
                'state': 'current',
                'expected_digest': _digestA,
                'advertised_digest': _digestA,
                'reason': 'schema digest matches runtime',
              },
              'results': [
                {
                  'stream_id': 'control.inst1',
                  'disposition': 'resumed',
                  'reason': '',
                  'batch': {
                    'events': [
                      _controlEvent('control.inst1', sequence, streamMode),
                    ],
                    'has_more': false,
                    'next_watermark': sequence,
                    'snapshot': null,
                  },
                },
              ],
            }),
            200,
            headers: {'content-type': 'application/json'},
          );
        }
        return http.Response('{}', 404);
      });

      await http.runWithClient(() async {
        final backend = SonderApiChatBackend(
          baseUrl: 'https://host.test:11435',
          apiKey: 'test-api-key',
        );
        final controller = ChatController(backend, model: 'sonder');
        addTearDown(controller.dispose);

        await controller.refreshClientSchema();
        await controller.refreshPermissionMode();
        expect(controller.permissionMode?.mode, 'manual');
        expect(controller.permissionMode?.elevated, isFalse);

        // The stream names a new mode. Elevation is not on the stream, so the
        // whole mode must come from the server, not from the cached one.
        serverMode = 'auto';
        serverElevated = true;
        streamMode = 'auto';
        await controller.reconcileClientStreams();
        expect(controller.permissionMode?.mode, 'auto');
        expect(controller.permissionMode?.elevated, isTrue);
        expect(controller.permissionMode?.elevationReason,
            'raised on the host');

        // The stream names another mode but the mode cannot be read: the
        // mode is "not known" (null), never a mode built from the bare name.
        modeReadable = false;
        streamMode = 'manual';
        await controller.reconcileClientStreams();
        expect(controller.permissionMode, isNull);

        // Still not known on the next snapshot of the same name.
        await controller.reconcileClientStreams();
        expect(controller.permissionMode, isNull);
      }, () => client);
    },
  );

  for (final (label, endTurn, reconciles) in <(
    String,
    void Function(FakeTurn),
    int
  )>[
    (
      'a chat stream that closes without a result',
      (turn) => turn.controller.close(),
      1,
    ),
    (
      'a chat stream that fails with a retryable error',
      (turn) => turn.fail(SonderException('connection reset', retryable: true)),
      1,
    ),
    (
      'a chat stream that fails with a non-retryable error',
      (turn) => turn.fail(SonderException('bad request')),
      0,
    ),
  ]) {
    test(
      '$label reconciles control streams ${reconciles == 0 ? 'zero times' : 'once'}',
      () async {
        final backend = FakeChatBackend()
          ..clientSchema = ClientSchemaEnvelope.tryFromJson(
            Map<String, dynamic>.from(
              jsonDecode(jsonEncode(_schemaPayload(_digestA, 'control.inst1')))
                  as Map,
            ),
          );
        final requests = <ClientReconnectRequest>[];
        backend.reconnectHandler = (request) async {
          requests.add(request);
          return const ClientReconnectResponse(
            freshness: ClientSchemaFreshness(
              state: 'current',
              expectedDigest: _digestA,
            ),
          );
        };
        final controller = ChatController(backend, model: 'sonder');
        addTearDown(controller.dispose);

        await controller.refreshClientSchema();
        expect(controller.clientSchema?.digest, _digestA);
        expect(requests, isEmpty);

        final sent = controller.send('hello');
        await _drainAsync();
        endTurn(backend.lastTurn);
        await sent;
        await _drainAsync();

        expect(requests, hasLength(reconciles));
        if (reconciles > 0) {
          expect(requests.single.schemaDigest, _digestA);
          expect(
            requests.single.cursors
                .map((c) => (c.streamId, c.watermark))
                .toList(),
            [('control.inst1', 0)],
          );
        }
      },
    );
  }
}
