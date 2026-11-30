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

void main() {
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
          jsonEncode({
            'process': 'draining',
            'draining': true,
            'active_mutations': active,
            'typed_health': {'live': true, 'ready': false, 'draining': true},
          }),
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

  testWidgets('Drain timeout reveals plain Stop fallback', (tester) async {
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
          jsonEncode({
            'process': 'draining',
            'draining': true,
            'active_mutations': 3,
            'typed_health': {'live': true, 'ready': false, 'draining': true},
          }),
          200,
        );
      }
      if (request.url.path == '/v1/launcher/stop') {
        return http.Response(
          jsonEncode({
            'ok': true,
            'launcher': 'sonder-launcher 1.2',
            'server_running': false,
            'server_state': 'stopped',
            'message': 'Stopped.',
          }),
          200,
        );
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
          drainTimeout: const Duration(milliseconds: 40),
        ),
      ));
      await tester.pumpAndSettle();

      await tester.tap(find.byKey(const Key('drain-restart-server')));
      await tester.pump();
      for (var i = 0; i < 10; i++) {
        await tester.pump(const Duration(milliseconds: 20));
      }
      await tester.pumpAndSettle();

      expect(calls, contains('POST /v1/admin/drain'));
      expect(calls, isNot(contains('POST /v1/launcher/restart')));
      expect(find.byKey(const Key('drain-fallback-stop')), findsOneWidget);

      await tester.tap(find.byKey(const Key('drain-fallback-stop')));
      await tester.pump();
      await tester.pump(const Duration(seconds: 2));
      for (var i = 0; i < 10; i++) {
        await tester.runAsync(
            () => Future<void>.delayed(const Duration(milliseconds: 50)));
        await tester.pump(const Duration(milliseconds: 50));
      }

      expect(calls, contains('POST /v1/launcher/stop'));
      await tester.pumpWidget(const SizedBox());
    }, () => client);
  });
}
