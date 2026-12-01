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

/// `GET /health` as the server builds it: `StateSnapshot.as_dict()`
/// (sonder_runtime/platform/service_state.py) merged with the lifecycle
/// fields in `RuntimeLifecycle.health_payload`
/// (sonder_runtime/adapters/web/lifecycle.py). `typed_health` is
/// `HealthSnapshot.as_dict()`: a sorted `states` list, not booleans.
Map<String, dynamic> serverHealthPayload({
  required String processState,
  required bool draining,
  required int activeMutations,
  String reason = 'admin drain request',
}) {
  final live = processState != 'failed' && processState != 'stopping';
  final ready = processState == 'ready' || processState == 'degraded';
  return {
    'process_state': processState,
    'reason': reason,
    'dependencies': {
      'inference': {'state': 'ready', 'required': true, 'detail': ''},
    },
    'build': {'version': '2026.11.30', 'commit': '39fa961c9'},
    'deployment': {'mode': 'single-node'},
    'draining': draining,
    'active_mutations': activeMutations,
    'operations_store': 'ok',
    'typed_health': {
      'states': [
        if (draining) 'draining',
        if (live) 'live',
        if (ready) 'ready',
      ],
      'dependencies': {'inference': 'ready'},
      'detail': ready ? '' : 'process state is $processState',
    },
    'admission': {
      'accepting': !draining,
      'stop_reason': draining ? reason : '',
      'accepted': 12,
      'rejected': 0,
      'resources': <String, dynamic>{},
    },
    'telemetry': <String, dynamic>{},
    'schemas': <String, dynamic>{},
  };
}

void main() {
  test('ServerHealth reads process_state and typed_health.states from the real /health payload',
      () {
    final draining = ServerHealth.fromJson(serverHealthPayload(
      processState: 'draining',
      draining: true,
      activeMutations: 2,
    ));
    expect(draining.state, 'draining');
    expect(draining.draining, isTrue);
    expect(draining.activeMutations, 2);
    expect(draining.live, isTrue);
    expect(draining.ready, isFalse);
    expect(draining.isIdleForRestart, isFalse);

    final ready = ServerHealth.fromJson(serverHealthPayload(
      processState: 'ready',
      draining: false,
      activeMutations: 0,
      reason: 'startup complete',
    ));
    expect(ready.state, 'ready');
    expect(ready.live, isTrue);
    expect(ready.ready, isTrue);
    expect(ready.isIdleForRestart, isFalse);

    // The drain thread moves the process to STOPPING once its barriers are
    // done; the listener can still answer one more probe in that state.
    final stopping = ServerHealth.fromJson(serverHealthPayload(
      processState: 'stopping',
      draining: true,
      activeMutations: 1,
      reason: 'drain deadline expired',
    ));
    expect(stopping.state, 'stopping');
    expect(stopping.live, isFalse);
    expect(stopping.isIdleForRestart, isTrue);

    // Older fixtures and servers: the previous keys still parse.
    final legacy = ServerHealth.fromJson(const {
      'process': 'draining',
      'draining': true,
      'active_mutations': 0,
      'typed_health': {'live': true, 'ready': false, 'draining': true},
    });
    expect(legacy.state, 'draining');
    expect(legacy.live, isTrue);
    expect(legacy.isIdleForRestart, isTrue);
  });

  test('SonderApi.drain posts to /v1/admin/drain with Idempotency-Key', () async {
    String? sentPath;
    String? sentMethod;
    String? idempotencyKey;
    final client = MockClient((request) async {
      sentPath = request.url.path;
      sentMethod = request.method;
      idempotencyKey = request.headers['Idempotency-Key'];
      return http.Response(
        jsonEncode({'draining': true, 'correlation_id': 'corr-123'}),
        202,
      );
    });
    await http.runWithClient(() async {
      final api = SonderApi(baseUrl: 'http://127.0.0.1:11435');
      final receipt = await api.drain();
      expect(sentMethod, 'POST');
      expect(sentPath, '/v1/admin/drain');
      expect(idempotencyKey, isNotNull);
      expect(idempotencyKey, isNotEmpty);
      expect(receipt.draining, isTrue);
      expect(receipt.correlationId, 'corr-123');
    }, () => client);
  });

  test('SonderApi.drain surfaces admin requirement on 403', () async {
    final client = MockClient((request) async {
      return http.Response(
        jsonEncode({'error': {'code': 'FORBIDDEN', 'message': 'admin only'}}),
        403,
      );
    });
    await http.runWithClient(() async {
      final api = SonderApi(baseUrl: 'http://127.0.0.1:11435');
      await expectLater(
        api.drain(),
        throwsA(isA<SonderException>().having(
          (e) => e.message,
          'message',
          SonderApi.adminRequiredMessage,
        )),
      );
    }, () => client);
  });

  testWidgets('Drain, then restart is shown to admins and hidden from non-admins',
      (tester) async {
    tester.view.physicalSize = const Size(1280, 1000);
    tester.view.devicePixelRatio = 1;
    addTearDown(() {
      tester.view.resetPhysicalSize();
      tester.view.resetDevicePixelRatio();
    });

    await tester.pumpWidget(MaterialApp(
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
    ));
    await tester.pumpAndSettle();
    expect(find.byKey(const Key('drain-restart-server')), findsOneWidget);
    expect(find.text('Drain, then restart'), findsOneWidget);

    await tester.pumpWidget(MaterialApp(
      theme: SonderTheme.dark,
      home: RuntimeScreen(
        key: UniqueKey(),
        settings: Settings(
          serverUrl: 'http://127.0.0.1:11435',
          launcherUrl: 'http://127.0.0.1:11436',
          launcherToken: 'launcher-token-0123456789abcdef',
        ),
        initialInfo: SystemInfo.fromJson({
          'status': 'ready',
          'role': 'user',
          'models': [],
        }),
        liveUpdates: false,
        dataSource: FakeRuntimeData(),
        now: runtimeNow,
        initialCategory: 'server',
      ),
    ));
    await tester.pumpAndSettle();
    expect(find.byKey(const Key('drain-restart-server')), findsNothing);
  });

  testWidgets('Drain, then restart drains, polls health until idle, then restarts',
      (tester) async {
    final calls = <String>[];
    var healthChecks = 0;
    final client = MockClient((request) async {
      calls.add('${request.method} ${request.url.path}');
      if (request.url.path == '/v1/admin/drain') {
        return http.Response(
          jsonEncode({'draining': true, 'correlation_id': 'c-1'}),
          202,
        );
      }
      if (request.url.path == '/health') {
        healthChecks++;
        final active = healthChecks < 2 ? 2 : 0;
        return http.Response(
          jsonEncode(serverHealthPayload(
            processState: 'draining',
            draining: true,
            activeMutations: active,
          )),
          200,
        );
      }
      if (request.url.path == '/v1/launcher/restart') {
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
      if (request.url.path == '/v1/sonder/status') {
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
      await tester.pumpWidget(MaterialApp(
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
          drainPollInterval: const Duration(milliseconds: 10),
          drainTimeout: const Duration(seconds: 2),
        ),
      ));
      await tester.pumpAndSettle();

      await tester.tap(find.byKey(const Key('drain-restart-server')));
      await tester.pumpAndSettle();

      // Nothing is posted until the person confirms what a drain does.
      expect(find.byKey(const Key('drain-confirm-dialog')), findsOneWidget);
      expect(find.textContaining('stops accepting new work'), findsOneWidget);
      expect(find.textContaining('restarts once'), findsOneWidget);
      // Only in-flight chat and run requests are waited for, and the
      // deadline is the server's default, not a promise.
      expect(
        find.textContaining(
            'Chat and run requests already in progress get about 25 seconds'),
        findsOneWidget,
      );
      expect(
        find.textContaining('Background jobs, fanout runs and builds are not '
            'waited for and may be interrupted'),
        findsOneWidget,
      );
      expect(find.textContaining('up to 25 seconds'), findsNothing);
      expect(calls, isNot(contains('POST /v1/admin/drain')));

      await tester.tap(find.byKey(const Key('drain-confirm-submit')));
      await tester.pump();
      await tester.pump(const Duration(milliseconds: 50));
      await tester.pump(const Duration(milliseconds: 50));
      await tester.pump(const Duration(seconds: 2));
      for (var i = 0; i < 10; i++) {
        await tester.runAsync(
            () => Future<void>.delayed(const Duration(milliseconds: 50)));
        await tester.pump(const Duration(milliseconds: 50));
      }

      expect(calls, contains('POST /v1/admin/drain'));
      expect(calls.where((c) => c == 'GET /health').length, greaterThanOrEqualTo(2));
      expect(calls, contains('POST /v1/launcher/restart'));
      expect(calls.indexOf('POST /v1/admin/drain'),
          lessThan(calls.indexOf('POST /v1/launcher/restart')));
      expect(find.byKey(const Key('drain-fallback-stop')), findsNothing);
      await tester.pumpWidget(const SizedBox());
    }, () => client);
  });

  testWidgets('Cancelling the drain confirmation posts nothing', (tester) async {
    final calls = <String>[];
    final client = MockClient((request) async {
      calls.add('${request.method} ${request.url.path}');
      return http.Response('{}', 404);
    });

    tester.view.physicalSize = const Size(1280, 1000);
    tester.view.devicePixelRatio = 1;
    addTearDown(() {
      tester.view.resetPhysicalSize();
      tester.view.resetDevicePixelRatio();
    });

    await http.runWithClient(() async {
      await tester.pumpWidget(MaterialApp(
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
      ));
      await tester.pumpAndSettle();
      calls.clear();

      await tester.tap(find.byKey(const Key('drain-restart-server')));
      await tester.pumpAndSettle();
      expect(find.byKey(const Key('drain-confirm-dialog')), findsOneWidget);

      await tester.tap(find.byKey(const Key('drain-confirm-cancel')));
      await tester.pumpAndSettle();

      expect(find.byKey(const Key('drain-confirm-dialog')), findsNothing);
      expect(calls, isNot(contains('POST /v1/admin/drain')));
      expect(find.byKey(const Key('runtime-busy')), findsNothing);
      await tester.pumpWidget(const SizedBox());
    }, () => client);
  });

  testWidgets('Drain timeout points at Restart, not a force-stop',
      (tester) async {
    // The drain loop gives up on whichever comes first: the poll intervals it
    // has waited (fake time, which pump() advances) or the wall clock passing
    // the same timeout (real time, which pump() does not). With a timeout of
    // milliseconds the wall clock won before the first assertion could run.
    // These are whole seconds, stepped with pump(), so only the poll count
    // decides and the run needs no real waiting.
    const drainPoll = Duration(seconds: 10);
    const drainTimeout = Duration(seconds: 40);
    final calls = <String>[];
    final client = MockClient((request) async {
      calls.add('${request.method} ${request.url.path}');
      if (request.url.path == '/v1/admin/drain') {
        return http.Response(
          jsonEncode({'draining': true, 'correlation_id': 'c-2'}),
          202,
        );
      }
      if (request.url.path == '/health') {
        return http.Response(
          jsonEncode(serverHealthPayload(
            processState: 'draining',
            draining: true,
            activeMutations: 3,
          )),
          200,
        );
      }
      if (request.url.path == '/v1/launcher/restart') {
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
      if (request.url.path == '/v1/sonder/status') {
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
      await tester.pumpWidget(MaterialApp(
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
          drainPollInterval: drainPoll,
          drainTimeout: drainTimeout,
        ),
      ));
      await tester.pumpAndSettle();

      await tester.tap(find.byKey(const Key('drain-restart-server')));
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(const Key('drain-confirm-submit')));
      await tester.pump();
      // Inside the first poll interval: the first /health probe has answered
      // and the page is waiting to probe again.
      await tester.pump(const Duration(seconds: 1));
      // The count is the server's in-flight mutating requests, not all work.
      expect(find.textContaining('Draining (3 requests still running)'),
          findsOneWidget);
      expect(find.textContaining('active requests'), findsNothing);
      expect(find.byKey(const Key('drain-fallback-restart')), findsNothing);

      // Three more probes, one per poll interval, and still inside the
      // timeout: the page keeps waiting.
      for (var i = 0; i < 3; i++) {
        await tester.pump(drainPoll);
      }
      expect(find.textContaining('Draining (3 requests still running)'),
          findsOneWidget);
      expect(find.byKey(const Key('drain-fallback-restart')), findsNothing);

      // The poll that reaches the timeout is the one that gives up.
      await tester.pump(drainPoll);
      await tester.pumpAndSettle();
      expect(find.textContaining('Draining ('), findsNothing);

      expect(calls, contains('POST /v1/admin/drain'));
      expect(calls, isNot(contains('POST /v1/launcher/restart')));
      // The server's own drain deadline (25 s) has passed by the time this
      // page gives up, so the way forward is Start/Restart, not a force-stop.
      expect(find.textContaining('force-stop'), findsNothing);
      expect(find.byKey(const Key('drain-fallback-stop')), findsNothing);
      expect(find.textContaining('has usually exited'), findsOneWidget);
      expect(find.textContaining('drain deadline is about 25 seconds'),
          findsOneWidget);
      expect(find.byKey(const Key('drain-fallback-restart')), findsOneWidget);

      await tester.tap(find.byKey(const Key('drain-fallback-restart')));
      await tester.pump();
      await tester.pump(const Duration(seconds: 2));
      for (var i = 0; i < 10; i++) {
        await tester.runAsync(
            () => Future<void>.delayed(const Duration(milliseconds: 50)));
        await tester.pump(const Duration(milliseconds: 50));
      }

      expect(calls, contains('POST /v1/launcher/restart'));
      expect(calls, isNot(contains('POST /v1/launcher/stop')));
      await tester.pumpWidget(const SizedBox());
    }, () => client);
  });
}
