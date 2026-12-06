import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:sonder_runtime/api.dart';
import 'package:sonder_runtime/runtime/runtime_screen.dart';
import 'package:sonder_runtime/settings.dart';
import 'package:sonder_runtime/theme.dart';

import 'runtime_fixtures.dart';

final _identifierPattern = RegExp(r'^[A-Za-z0-9][A-Za-z0-9._:-]*$');

void main() {
  testWidgets(
    'RuntimeScreen sends X-Sonder-Client-Id and X-Sonder-Command-Id then acknowledges /v1/launcher/commands/ack',
    (tester) async {
      final launcherPosts = <http.Request>[];
      final client = MockClient((request) async {
        final path = request.url.path;
        if (request.method == 'POST' && path.startsWith('/v1/launcher/')) {
          launcherPosts.add(request);
        }
        if (path == '/v1/launcher/status') {
          return http.Response(
            jsonEncode({
              'ok': true,
              'launcher': 'sonder-launcher 1.2',
              'server_running': true,
              'server_state': 'running',
            }),
            200,
          );
        }
        if (path == '/v1/launcher/restart') {
          return http.Response(
            jsonEncode({
              'ok': true,
              'launcher': 'sonder-launcher 1.2',
              'server_running': true,
              'server_state': 'running',
              'message': 'Restarted cleanly.',
            }),
            200,
          );
        }
        if (path == '/v1/launcher/start') {
          return http.Response(
            jsonEncode({
              'ok': true,
              'launcher': 'sonder-launcher 1.2',
              'server_running': true,
              'server_state': 'running',
              'message': 'Started cleanly.',
            }),
            200,
          );
        }
        if (path == '/v1/launcher/commands/ack') {
          return http.Response(
            jsonEncode({'ok': true, 'state': 'acknowledged'}),
            200,
          );
        }
        if (path == '/v1/sonder/status') {
          return http.Response('{"status": "ready", "models": []}', 200);
        }
        return http.Response('{}', 404);
      });

      tester.view.physicalSize = const Size(1280, 1000);
      tester.view.devicePixelRatio = 1;
      addTearDown(() {
        tester.view.resetPhysicalSize();
        tester.view.resetDevicePixelRatio();
      });

      await http.runWithClient(() async {
        await tester.pumpWidget(
          MaterialApp(
            theme: SonderTheme.dark,
            home: RuntimeScreen(
              settings: Settings(
                serverUrl: 'http://127.0.0.1:11435',
                launcherUrl: 'http://127.0.0.1:11436',
                launcherToken: 'launcher-token-0123456789abcdef',
              ),
              initialInfo: healthySystemInfo(),
              liveUpdates: false,
              dataSource: FakeRuntimeData(),
              now: runtimeNow,
              initialCategory: 'server',
            ),
          ),
        );
        await tester.pumpAndSettle();

        Future<void> settleAction() async {
          await tester.pump();
          await tester.pump(const Duration(seconds: 2));
          for (var i = 0; i < 10; i++) {
            await tester.runAsync(
              () => Future<void>.delayed(const Duration(milliseconds: 50)),
            );
            await tester.pump(const Duration(milliseconds: 50));
          }
        }

        await tester.tap(find.byKey(const Key('restart-server')));
        await settleAction();

        expect(
          launcherPosts.map((r) => '${r.method} ${r.url.path}').toList(),
          [
            'POST /v1/launcher/restart',
            'POST /v1/launcher/commands/ack',
          ],
        );

        final dispatch = launcherPosts[0];
        final ack = launcherPosts[1];
        final clientId = dispatch.headers['x-sonder-client-id'] ?? '';
        final commandId = dispatch.headers['x-sonder-command-id'] ?? '';

        expect(clientId, matches(_identifierPattern));
        expect(clientId.length, lessThanOrEqualTo(64));
        expect(commandId, matches(_identifierPattern));
        expect(commandId.length, lessThanOrEqualTo(128));
        expect(dispatch.headers.containsKey('idempotency-key'), isFalse);

        expect(ack.headers['x-sonder-client-id'], clientId);
        expect(ack.headers['x-sonder-command-id'], commandId);
        expect(
          ack.headers['authorization'],
          'Bearer launcher-token-0123456789abcdef',
        );
        expect(jsonDecode(ack.body), isEmpty);

        await tester.tap(find.byKey(const Key('start-server')));
        await settleAction();

        expect(launcherPosts, hasLength(4));
        expect(launcherPosts[2].url.path, '/v1/launcher/start');
        expect(launcherPosts[3].url.path, '/v1/launcher/commands/ack');
        expect(launcherPosts[2].headers['x-sonder-client-id'], clientId);
        expect(
          launcherPosts[2].headers['x-sonder-command-id'],
          isNot(commandId),
        );
        expect(
          launcherPosts[3].headers['x-sonder-command-id'],
          launcherPosts[2].headers['x-sonder-command-id'],
        );

        await tester.pumpWidget(const SizedBox());
      }, () => client);
    },
  );

  test(
    'tracked launcher command does not ack on lost response, replays same command ID, then acknowledges once received',
    () async {
      final seen = <(String, String?, String?, String?)>[];
      var lostFirstResponse = true;
      var operationPolls = 0;

      final client = MockClient((request) async {
        seen.add((
          '${request.method} ${request.url.path}',
          request.headers['x-sonder-client-id'],
          request.headers['x-sonder-command-id'],
          request.headers['idempotency-key'],
        ));
        if (request.url.path == '/v1/launcher/restart') {
          if (lostFirstResponse) {
            lostFirstResponse = false;
            throw http.ClientException('socket closed before response');
          }
          return http.Response(
            jsonEncode({
              'ok': true,
              'launcher': 'ready',
              'operation': {
                'id': 'op-replay-1',
                'action': 'restart',
                'phase': 'queued',
              },
            }),
            202,
          );
        }
        if (request.url.path == '/v1/launcher/commands/ack') {
          expect(jsonDecode(request.body), isEmpty);
          return http.Response(
            jsonEncode({'ok': true, 'state': 'acknowledged'}),
            200,
          );
        }
        if (request.url.path == '/v1/launcher/operations/op-replay-1') {
          operationPolls += 1;
          return http.Response(
            jsonEncode({
              'ok': true,
              'launcher': 'ready',
              'server_running': true,
              'operation': {
                'id': 'op-replay-1',
                'action': 'restart',
                'phase': operationPolls == 1 ? 'running' : 'succeeded',
                'message': 'Server restarted.',
              },
            }),
            200,
          );
        }
        return http.Response('{}', 404);
      });

      const api = SonderLauncherApi(
        baseUrl: 'https://host.test:11436',
        token: 'secret-token',
        clientId: 'phone-1',
      );

      await http.runWithClient(() async {
        await expectLater(
          api.action(
            'restart',
            commandId: 'restart-1',
            pollInterval: Duration.zero,
          ),
          throwsA(isA<SonderException>()),
        );
        // No ack may be sent when the response never arrived.
        expect(seen.map((e) => e.$1).toList(), ['POST /v1/launcher/restart']);

        final replayed = await api.action(
          'restart',
          commandId: 'restart-1',
          pollInterval: Duration.zero,
        );
        expect(replayed.serverRunning, isTrue);
      }, () => client);

      expect(
        seen,
        [
          ('POST /v1/launcher/restart', 'phone-1', 'restart-1', null),
          ('POST /v1/launcher/restart', 'phone-1', 'restart-1', null),
          ('POST /v1/launcher/commands/ack', 'phone-1', 'restart-1', null),
          ('GET /v1/launcher/operations/op-replay-1', null, null, null),
          ('GET /v1/launcher/operations/op-replay-1', null, null, null),
        ],
      );
    },
  );

  test(
    'uncertain command outcome reports plain guidance without sending commands/ack, and acknowledgeCommand validates headers',
    () async {
      final paths = <String>[];
      final client = MockClient((request) async {
        paths.add('${request.method} ${request.url.path}');
        if (request.url.path == '/v1/launcher/start') {
          return http.Response(
            jsonEncode({
              'ok': false,
              'command_state': 'uncertain',
              'dispatch_allowed': false,
              'error':
                  'command outcome is uncertain after recovery; inspect the launcher operation ledger before issuing a new command',
            }),
            409,
          );
        }
        if (request.url.path == '/v1/launcher/commands/ack') {
          return http.Response(
            jsonEncode({
              'ok': true,
              'state': 'acknowledged',
              'client_id': request.headers['x-sonder-client-id'],
              'command_id': request.headers['x-sonder-command-id'],
            }),
            200,
          );
        }
        return http.Response('{}', 404);
      });

      const api = SonderLauncherApi(
        baseUrl: 'https://host.test:11436',
        token: 'secret-token',
        clientId: 'phone-1',
      );

      await http.runWithClient(() async {
        await expectLater(
          api.action('start', commandId: 'start-uncertain-1'),
          throwsA(
            isA<SonderException>().having(
              (e) => e.message,
              'message',
              allOf(
                contains('could not confirm'),
                contains('Refresh Host Launcher status'),
              ),
            ),
          ),
        );
        expect(paths, ['POST /v1/launcher/start']);

        await expectLater(
          api.action(
            'start',
            commandId: 'start-conflict',
            idempotencyKey: 'legacy-key-1234',
          ),
          throwsA(isA<SonderException>()),
        );

        final ack = await api.acknowledgeCommand(commandId: 'done-1');
        expect(ack['ok'], isTrue);
        expect(ack['state'], 'acknowledged');
        expect(ack['client_id'], 'phone-1');
        expect(ack['command_id'], 'done-1');
      }, () => client);
    },
  );
}
