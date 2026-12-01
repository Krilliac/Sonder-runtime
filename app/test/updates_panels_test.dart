import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:sonder_runtime/api.dart';
import 'package:sonder_runtime/runtime/runtime_data.dart';
import 'package:sonder_runtime/runtime/runtime_screen.dart';
import 'package:sonder_runtime/settings.dart';
import 'package:sonder_runtime/theme.dart';

import 'runtime_fixtures.dart';

/// One registry row as `_record` serializes it
/// (sonder_runtime/interfaces/http/facades/extensions.py). `health_state` is
/// one of healthy, incompatible, quarantined, unverified.
Map<String, dynamic> serverExtensionRecord({
  String id = 'acme.linter',
  String scope = 'project',
  String? projectId = 'proj-42',
  bool enabled = true,
  String healthState = 'healthy',
  List<String> healthReasons = const [],
}) =>
    {
      'extension_id': id,
      'scope': scope,
      'project_id': scope == 'global' ? null : projectId,
      'version': '1.0.0',
      'manifest_digest':
          'sha256:4f1c8a9d2b7e6f305a1c9e8d7b6a5f4e3d2c1b0a9f8e7d6c5b4a39281706f5e4',
      'enabled': enabled,
      'health_state': healthState,
      'health_reasons': healthReasons,
      'quarantine': healthState == 'quarantined'
          ? {
              'quarantined': true,
              'reasons': healthReasons,
              'cleanup_action': 'disable',
              'retain_state': true,
            }
          : null,
      'crash_count': healthState == 'quarantined' ? 3 : 0,
      'resources': {'memory_limit_bytes': 268435456},
      'artifact': null,
    };

/// `GET /v1/extensions` (`_health` in the same facade).
Map<String, dynamic> serverExtensionRegistry(
        List<Map<String, dynamic>> records) =>
    {
      'object': 'extension_registry_health',
      'records': records,
      'digest': 'b1946ac92492d2347c6235b4d2611184',
      'diagnostics': <dynamic>[],
      'persistence': 'durable',
      'promotion': 'not-supported',
      'provenance_digest': 'e3b0c44298fc1c149afbf4c8996fb924',
      'provenance_records': 0,
    };

/// A server with an extension registry, answering the routes the Updates
/// page reads. [onControl] returns the response for
/// `POST /v1/extensions/registry/<id>/<action>`.
MockClient extensionServer({
  required List<Map<String, dynamic>> Function() records,
  required http.Response Function(String action, Map<String, dynamic> body)
      onControl,
  bool Function()? listFails,
}) =>
    MockClient((request) async {
      final path = request.url.path;
      if (path == '/v1/sonder/status') {
        return http.Response(
          jsonEncode({'status': 'ready', 'role': 'admin', 'models': []}),
          200,
        );
      }
      if (path == '/v1/extensions') {
        if (listFails?.call() ?? false) {
          return http.Response(
            jsonEncode({
              'error': {
                'message': 'extension operation failed',
                'type': 'internal_error',
              }
            }),
            500,
          );
        }
        return http.Response(
            jsonEncode(serverExtensionRegistry(records())), 200);
      }
      const prefix = '/v1/extensions/registry/';
      if (request.method == 'POST' && path.startsWith(prefix)) {
        final action = path.substring(path.lastIndexOf('/') + 1);
        return onControl(
            action, jsonDecode(request.body) as Map<String, dynamic>);
      }
      if (path == '/v1/work-runs') {
        return http.Response('{"runs": []}', 200);
      }
      return http.Response('{}', 404);
    });

/// Opens the Updates page against [client] and waits for the registry.
Future<void> pumpUpdatesPage(WidgetTester tester) async {
  tester.view.physicalSize = const Size(1280, 1000);
  tester.view.devicePixelRatio = 1;
  addTearDown(() {
    tester.view.resetPhysicalSize();
    tester.view.resetDevicePixelRatio();
  });
  await tester.pumpWidget(MaterialApp(
    theme: SonderTheme.dark,
    home: RuntimeScreen(
      settings: Settings(serverUrl: 'http://127.0.0.1:11435'),
      initialInfo: healthySystemInfo(),
      initialCategory: 'updates',
    ),
  ));
  for (var i = 0; i < 20; i++) {
    await tester
        .runAsync(() => Future<void>.delayed(const Duration(milliseconds: 50)));
    await tester.pump(const Duration(milliseconds: 50));
    if (find.byKey(const Key('extensions-section')).evaluate().isNotEmpty) {
      break;
    }
  }
  await tester.pump(const Duration(milliseconds: 100));
}

Future<void> confirmExtensionAction(WidgetTester tester, Key button) async {
  await tester.ensureVisible(find.byKey(button));
  await tester.pump();
  await tester.tap(find.byKey(button));
  await tester.pumpAndSettle();
  expect(find.byKey(const Key('ext-confirm-dialog')), findsOneWidget);
  await tester.tap(find.byKey(const Key('ext-confirm-submit')));
  await tester.pumpAndSettle();
}

const _recheck = Key('ext-repair-acme.linter@project:proj-42');
const _toggle = Key('ext-toggle-acme.linter@project:proj-42');

void main() {
  testWidgets(
      'Re-check health says an unhealthy extension was disabled, not "Repaired"',
      (tester) async {
    // The server's "repair" re-evaluates health (registry.evaluate_health)
    // and clears `enabled` when the extension is not healthy.
    var current = serverExtensionRecord();
    final client = extensionServer(
      records: () => [current],
      onControl: (action, body) {
        expect(action, 'repair');
        current = serverExtensionRecord(
          enabled: false,
          healthState: 'quarantined',
          healthReasons: ['crash threshold exceeded'],
        );
        return http.Response(
          jsonEncode({'object': 'extension_repair', 'extension': current}),
          200,
        );
      },
    );
    await http.runWithClient(() async {
      await pumpUpdatesPage(tester);
      expect(find.text('Re-check health'), findsOneWidget);
      expect(find.text('Repair'), findsNothing);

      await tester.tap(find.byKey(_recheck));
      await tester.pumpAndSettle();
      // The confirmation says what an unhealthy result does.
      expect(find.text('Re-check extension health?'), findsOneWidget);
      expect(
          find.textContaining('found unhealthy, it is disabled'), findsOneWidget);
      await tester.tap(find.byKey(const Key('ext-confirm-submit')));
      await tester.pumpAndSettle();

      expect(find.textContaining('Repaired'), findsNothing);
      expect(find.textContaining('Still unhealthy'), findsOneWidget);
      expect(find.textContaining('it has been disabled'), findsOneWidget);
      expect(find.textContaining('crash threshold exceeded'), findsOneWidget);
      await tester.pumpWidget(const SizedBox());
    }, () => client);
  });

  testWidgets('Re-check health on a healthy extension says it stays enabled',
      (tester) async {
    final current = serverExtensionRecord();
    final client = extensionServer(
      records: () => [current],
      onControl: (action, body) => http.Response(
        jsonEncode({'object': 'extension_repair', 'extension': current}),
        200,
      ),
    );
    await http.runWithClient(() async {
      await pumpUpdatesPage(tester);
      await confirmExtensionAction(tester, _recheck);
      expect(find.textContaining('Healthy, still enabled'), findsOneWidget);
      expect(find.textContaining('Repaired'), findsNothing);
      await tester.pumpWidget(const SizedBox());
    }, () => client);
  });

  testWidgets('Enable on an unhealthy extension reports that it stayed off',
      (tester) async {
    // registry.enable returns the record unchanged (still 200) when the
    // extension is not healthy.
    final current = serverExtensionRecord(
      enabled: false,
      healthState: 'unverified',
      healthReasons: ['artifact provenance is not verified'],
    );
    final client = extensionServer(
      records: () => [current],
      onControl: (action, body) {
        expect(action, 'enable');
        return http.Response(
          jsonEncode({'object': 'extension_enable', 'extension': current}),
          200,
        );
      },
    );
    await http.runWithClient(() async {
      await pumpUpdatesPage(tester);
      await confirmExtensionAction(tester, _toggle);
      expect(find.textContaining('Enabled acme.linter'), findsNothing);
      expect(find.textContaining('Not enabled'), findsOneWidget);
      expect(find.textContaining('unverified'), findsWidgets);
      await tester.pumpWidget(const SizedBox());
    }, () => client);
  });

  testWidgets(
      'an action that succeeded is still reported when the list cannot refresh',
      (tester) async {
    var current = serverExtensionRecord();
    var listFails = false;
    final client = extensionServer(
      records: () => [current],
      listFails: () => listFails,
      onControl: (action, body) {
        expect(action, 'disable');
        current = serverExtensionRecord(enabled: false);
        listFails = true;
        return http.Response(
          jsonEncode({'object': 'extension_disable', 'extension': current}),
          200,
        );
      },
    );
    await http.runWithClient(() async {
      await pumpUpdatesPage(tester);
      await confirmExtensionAction(tester, _toggle);
      expect(find.textContaining('Disabled acme.linter'), findsOneWidget);
      expect(find.textContaining('list could not be refreshed'), findsOneWidget);
      await tester.pumpWidget(const SizedBox());
    }, () => client);
  });

  testWidgets(
      'the same extension installed globally and in a project gets distinct control keys',
      (tester) async {
    final rows = [
      serverExtensionRecord(scope: 'global'),
      serverExtensionRecord(scope: 'project', projectId: 'proj-42'),
    ];
    final posted = <Map<String, dynamic>>[];
    final client = extensionServer(
      records: () => rows,
      onControl: (action, body) {
        posted.add(body);
        return http.Response(
          jsonEncode({'object': 'extension_$action', 'extension': rows[1]}),
          200,
        );
      },
    );
    await http.runWithClient(() async {
      await pumpUpdatesPage(tester);
      expect(find.byKey(const Key('ext-toggle-acme.linter@global')),
          findsOneWidget);
      expect(find.byKey(const Key('ext-repair-acme.linter@global')),
          findsOneWidget);
      expect(find.byKey(_toggle), findsOneWidget);
      expect(find.byKey(_recheck), findsOneWidget);

      // Each key drives its own row: the project one posts the project scope.
      await confirmExtensionAction(tester, _recheck);
      expect(posted.single, {'scope': 'project', 'project_id': 'proj-42'});
      await tester.pumpWidget(const SizedBox());
    }, () => client);
  });

  test('HttpRuntimeDataSource.controlExtension posts scope and project_id',
      () async {
    final calls = <(String, String, Map<String, dynamic>)>[];
    final client = MockClient((request) async {
      final body = jsonDecode(request.body) as Map<String, dynamic>;
      calls.add((request.method, request.url.path, body));
      if (request.url.path.endsWith('/repair')) {
        return http.Response(
          jsonEncode({
            'error': {'message': 'artifact digest mismatch', 'type': 'conflict'}
          }),
          409,
        );
      }
      return http.Response(
        jsonEncode({
          'object': 'extension_disable',
          'extension': serverExtensionRecord(
              enabled: false, projectId: 'proj-7'),
        }),
        200,
      );
    });

    await http.runWithClient(() async {
      const source = HttpRuntimeDataSource(baseUrl: 'http://127.0.0.1:11435');
      final record = await source.controlExtension(
        'acme.linter',
        'disable',
        scope: 'project',
        projectId: 'proj-7',
      );
      // The returned record is the action's result.
      expect(record, isNotNull);
      expect(record!.extensionId, 'acme.linter');
      expect(record.enabled, isFalse);
      expect(record.healthState, 'healthy');
      expect(record.projectId, 'proj-7');
      expect(calls.single.$1, 'POST');
      expect(calls.single.$2, '/v1/extensions/registry/acme.linter/disable');
      expect(calls.single.$3, {'scope': 'project', 'project_id': 'proj-7'});

      await expectLater(
        source.controlExtension('acme.linter', 'repair', scope: 'global'),
        throwsA(isA<SonderException>().having(
          (e) => e.message,
          'message',
          'artifact digest mismatch',
        )),
      );
    }, () => client);
  });

  test('SonderApi.fetchExtensionRegistry retains project_id on records',
      () async {
    final client = MockClient((request) async {
      return http.Response(
        jsonEncode({
          'persistence': 'durable',
          'records': [
            {
              'extension_id': 'acme.linter',
              'scope': 'project',
              'project_id': 'proj-9',
              'version': '1.2.0',
              'enabled': true,
              'health_state': 'healthy',
            }
          ],
        }),
        200,
      );
    });

    await http.runWithClient(() async {
      final api = SonderApi(baseUrl: 'http://127.0.0.1:11435');
      final status = await api.fetchExtensionRegistry();
      expect(status, isNotNull);
      final rec = status!.records.single;
      expect(rec, isA<ScopedExtensionRecord>());
      expect((rec as ScopedExtensionRecord).projectId, 'proj-9');
    }, () => client);
  });

  testWidgets(
      'Extensions rows confirm before disable/repair, send scope/project_id, refresh, and show errors',
      (tester) async {
    var enabled = true;
    final postBodies = <(String, Map<String, dynamic>)>[];
    var extensionReads = 0;

    final client = MockClient((request) async {
      final path = request.url.path;
      if (path == '/v1/sonder/status') {
        return http.Response(
          jsonEncode({
            'status': 'ready',
            'role': 'admin',
            'models': [],
          }),
          200,
        );
      }
      if (path == '/v1/extensions') {
        extensionReads++;
        return http.Response(
          jsonEncode({
            'persistence': 'durable',
            'records': [serverExtensionRecord(enabled: enabled)],
          }),
          200,
        );
      }
      if (path == '/v1/extensions/registry/acme.linter/disable') {
        postBodies.add((path, jsonDecode(request.body) as Map<String, dynamic>));
        enabled = false;
        return http.Response(
          jsonEncode({
            'object': 'extension_disable',
            'extension': serverExtensionRecord(enabled: false),
          }),
          200,
        );
      }
      if (path == '/v1/extensions/registry/acme.linter/repair') {
        postBodies.add((path, jsonDecode(request.body) as Map<String, dynamic>));
        return http.Response(
          jsonEncode({
            'error': {'message': 'repair blocked by policy', 'type': 'forbidden'}
          }),
          403,
        );
      }
      if (path == '/v1/work-runs') {
        return http.Response('{"runs": []}', 200);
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
          settings: Settings(serverUrl: 'http://127.0.0.1:11435'),
          initialInfo: healthySystemInfo(),
          initialCategory: 'updates',
        ),
      ));
      for (var i = 0; i < 20; i++) {
        await tester.runAsync(
            () => Future<void>.delayed(const Duration(milliseconds: 50)));
        await tester.pump(const Duration(milliseconds: 50));
        if (find.byKey(const Key('extensions-section')).evaluate().isNotEmpty) {
          break;
        }
      }
      await tester.pump(const Duration(milliseconds: 100));

      expect(find.byKey(_toggle), findsOneWidget);
      expect(find.byKey(_recheck), findsOneWidget);

      final readsBefore = extensionReads;
      await tester.tap(find.byKey(_toggle));
      await tester.pumpAndSettle();

      // Confirm dialog shown; nothing posted yet.
      expect(find.byKey(const Key('ext-confirm-dialog')), findsOneWidget);
      expect(postBodies, isEmpty);

      await tester.tap(find.byKey(const Key('ext-confirm-submit')));
      await tester.pumpAndSettle();

      expect(postBodies.length, 1);
      expect(postBodies.single.$1, '/v1/extensions/registry/acme.linter/disable');
      expect(postBodies.single.$2, {'scope': 'project', 'project_id': 'proj-42'});
      expect(extensionReads, greaterThan(readsBefore));
      expect(find.text('Enable'), findsOneWidget);

      // A refused health re-check surfaces the server error text.
      await tester.tap(find.byKey(_recheck));
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(const Key('ext-confirm-submit')));
      await tester.pumpAndSettle();

      expect(find.textContaining('repair blocked by policy'), findsOneWidget);
      await tester.pumpWidget(const SizedBox());
    }, () => client);
  });
}
