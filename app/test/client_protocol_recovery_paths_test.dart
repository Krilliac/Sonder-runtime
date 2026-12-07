import 'dart:async';
import 'dart:convert';

import 'package:flutter/widgets.dart' show AppLifecycleState;
import 'package:flutter_test/flutter_test.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:sonder_runtime/api.dart';
import 'package:sonder_runtime/chat/controller.dart';
import 'package:sonder_runtime/chat_store.dart';

import 'chat_fakes.dart';

const _digestA =
    '1111111111111111111111111111111111111111111111111111111111111111';
const _digestB =
    '2222222222222222222222222222222222222222222222222222222222222222';

ClientSchemaEnvelope _schema(String digest, String streamId) =>
    ClientSchemaEnvelope.tryFromJson(
      Map<String, dynamic>.from(
        jsonDecode(
          jsonEncode({
            'type': 'client_schema',
            'version': 1,
            'schema': {
              'schema': 'sonder-client-sdk-schema-v1',
              'schema_version': '1',
              'source_catalog_digest':
                  '3333333333333333333333333333333333333333333333333333333333333333',
              'digest': digest,
              'client': {'schema_version': '1', 'tools': [], 'events': []},
              'sdk': {
                'commands': ['help'],
                'events': [],
                'mcp': {},
                'openai': {},
                'tools': [],
              },
              'stream': {'kind': 'snapshot-plus-events', 'batch_limit': 256},
            },
            'streams': [
              {
                'stream_id': streamId,
                'event_types': ['control.snapshot'],
              },
            ],
          }),
        ) as Map,
      ),
    )!;

ClientReconnectResponse _response(
  String disposition, {
  String digest = _digestA,
  bool current = true,
  String streamId = 'control.inst1',
}) =>
    ClientReconnectResponse(
      freshness: ClientSchemaFreshness(
        state: current ? 'current' : 'stale',
        expectedDigest: digest,
      ),
      results: [
        ClientStreamResumeResult(
          streamId: streamId,
          disposition: disposition,
        ),
      ],
    );

Future<void> _drain() async {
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

  group('schema refresh errors are recorded, not swallowed', () {
    test('a thrown error is recorded and a later success clears it', () async {
      final backend = FakeChatBackend()
        ..clientSchemaError =
            SonderException('Unauthorized - check the API key.');
      final controller = ChatController(backend, model: 'sonder');
      addTearDown(controller.dispose);

      expect(await controller.refreshClientSchema(), isNull);
      expect(controller.clientSchema, isNull);
      expect(controller.lastSchemaError, 'Unauthorized - check the API key.');

      backend
        ..clientSchemaError = null
        ..clientSchema = _schema(_digestA, 'control.inst1');
      expect(await controller.refreshClientSchema(), isNotNull);
      expect(controller.lastSchemaError, isNull);
    });

    test('a null result (unsupported server) is not an error', () async {
      final backend = FakeChatBackend();
      final controller = ChatController(backend, model: 'sonder');
      addTearDown(controller.dispose);

      expect(await controller.refreshClientSchema(), isNull);
      expect(controller.lastSchemaError, isNull);
    });
  });

  group('reconcileClientStreams give-up and snapshot branches', () {
    late FakeChatBackend backend;
    late ChatController controller;
    late List<ClientReconnectRequest> requests;

    Future<void> setUpController(
      List<ClientReconnectResponse> script, {
      ClientReconnectResponse? afterScript,
    }) async {
      backend = FakeChatBackend()
        ..clientSchema = _schema(_digestA, 'control.inst1');
      requests = [];
      backend.reconnectHandler = (request) async {
        requests.add(request);
        final index = requests.length - 1;
        if (index < script.length) return script[index];
        return afterScript ?? _response('resumed');
      };
      controller = ChatController(backend, model: 'sonder');
      addTearDown(controller.dispose);
      await controller.refreshClientSchema();
    }

    test('request_snapshot resets a non-zero watermark and retries once',
        () async {
      await setUpController([
        const ClientReconnectResponse(
          freshness: ClientSchemaFreshness(
            state: 'current',
            expectedDigest: _digestA,
          ),
          results: [
            ClientStreamResumeResult(
              streamId: 'control.inst1',
              disposition: 'resumed',
              batch: ClientResumeBatch(nextWatermark: 7, hasMore: true),
            ),
          ],
        ),
        _response('request_snapshot'),
        const ClientReconnectResponse(
          freshness: ClientSchemaFreshness(
            state: 'current',
            expectedDigest: _digestA,
          ),
        ),
      ]);
      await controller.reconcileClientStreams();
      expect(requests, hasLength(3));
      // The resumed batch advanced the cursor; the snapshot request must
      // reset it, not merely inherit the schema refresh's zero.
      expect(requests[0].cursors.single.watermark, 0);
      expect(requests[1].cursors.single.watermark, 7);
      expect(requests[2].cursors.single.watermark, 0);
    });

    test('two request_snapshot responses give up and refresh the mode',
        () async {
      await setUpController(
        const [],
        afterScript: _response('request_snapshot'),
      );
      await controller.reconcileClientStreams();
      await _drain();
      expect(requests, hasLength(2));
      expect(backend.modeReads, 1);
    });

    test('a single request_snapshot does not refresh the mode', () async {
      await setUpController([
        _response('request_snapshot'),
        _response('resumed'),
      ]);
      await controller.reconcileClientStreams();
      await _drain();
      expect(requests, hasLength(2));
      expect(backend.modeReads, 0);
    });

    test('two rejected responses give up after two requests', () async {
      await setUpController(const [], afterScript: _response('rejected'));
      await controller.reconcileClientStreams();
      expect(requests, hasLength(2));
    });

    test('a persistent refresh_schema refreshes once then stops', () async {
      await setUpController(
        const [],
        afterScript: _response('refresh_schema', current: false),
      );
      await controller.reconcileClientStreams();
      expect(requests, hasLength(2));
    });
  });

  group('reconnect triggers', () {
    Future<(FakeChatBackend, ChatController, List<ClientReconnectRequest>)>
        make() async {
      final backend = FakeChatBackend()
        ..clientSchema = _schema(_digestA, 'control.inst1');
      final requests = <ClientReconnectRequest>[];
      backend.reconnectHandler = (request) async {
        requests.add(request);
        return _response('resumed');
      };
      final controller = ChatController(backend, model: 'sonder');
      addTearDown(controller.dispose);
      await controller.refreshClientSchema();
      return (backend, controller, requests);
    }

    test('resuming from the background reconciles once', () async {
      final (_, controller, requests) = await make();
      controller.handleLifecycle(AppLifecycleState.paused);
      expect(requests, isEmpty);
      controller.handleLifecycle(AppLifecycleState.resumed);
      await _drain();
      expect(requests, hasLength(1));
    });

    test('a resume that was never paused does not reconcile', () async {
      final (_, controller, requests) = await make();
      controller.handleLifecycle(AppLifecycleState.resumed);
      await _drain();
      expect(requests, isEmpty);
    });

    test('a backend generation change clears the in-flight guard and cursors',
        () async {
      final (backend, controller, requests) = await make();
      final gate = Completer<ClientReconnectResponse?>();
      backend.reconnectHandler = (request) {
        requests.add(request);
        return gate.future;
      };
      final first = controller.reconcileClientStreams();
      await _drain();
      expect(requests, hasLength(1));
      expect(controller.streamWatermarks, {'control.inst1': 0});

      // A second call while the first is in flight is ignored.
      expect(await controller.reconcileClientStreams(), isNull);
      expect(requests, hasLength(1));

      final next = FakeChatBackend()
        ..clientSchema = _schema(_digestB, 'control.inst2');
      final nextRequests = <ClientReconnectRequest>[];
      next.reconnectHandler = (request) async {
        nextRequests.add(request);
        return _response('resumed',
            digest: _digestB, streamId: 'control.inst2');
      };
      controller.updateBackend(next, identityChanged: true);
      expect(controller.clientSchema, isNull);
      expect(controller.streamWatermarks, isEmpty);

      await controller.refreshClientSchema();
      await controller.reconcileClientStreams();
      expect(nextRequests, hasLength(1));
      expect(nextRequests.single.schemaDigest, _digestB);

      gate.complete(_response('resumed'));
      await first;
      expect(controller.clientSchema?.digest, _digestB);
    });

    test('offline then online reconciles exactly once', () async {
      final (backend, controller, requests) = await make();
      backend.statusError = Exception('socket closed');
      await controller.pollStatus();
      expect(controller.connection.value.isOffline, isTrue);
      await _drain();
      expect(requests, isEmpty);

      backend.statusError = null;
      await controller.pollStatus();
      expect(controller.connection.value.isConnected, isTrue);
      await _drain();
      expect(requests, hasLength(1));
    });

    test('connected to connected polls send no reconnect', () async {
      final (_, controller, requests) = await make();
      await controller.pollStatus();
      expect(controller.connection.value.isConnected, isTrue);
      await _drain();
      expect(requests, isEmpty);
      await controller.pollStatus();
      await controller.pollStatus();
      await _drain();
      expect(requests, isEmpty);
    });
  });
}
