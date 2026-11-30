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

void main() {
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
        jsonEncode({'object': 'extension_disable', 'extension': {}}),
        200,
      );
    });

    await http.runWithClient(() async {
      const source = HttpRuntimeDataSource(baseUrl: 'http://127.0.0.1:11435');
      await source.controlExtension(
        'acme.linter',
        'disable',
        scope: 'project',
        projectId: 'proj-7',
      );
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
            'records': [
              {
                'extension_id': 'acme.linter',
                'scope': 'project',
                'project_id': 'proj-42',
                'version': '1.0.0',
                'enabled': enabled,
                'health_state': enabled ? 'healthy' : 'disabled',
              }
            ],
          }),
          200,
        );
      }
      if (path == '/v1/extensions/registry/acme.linter/disable') {
        postBodies.add((path, jsonDecode(request.body) as Map<String, dynamic>));
        enabled = false;
        return http.Response(
          jsonEncode({'object': 'extension_disable', 'extension': {}}),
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

      expect(find.byKey(const Key('ext-toggle-acme.linter')), findsOneWidget);
      expect(find.byKey(const Key('ext-repair-acme.linter')), findsOneWidget);

      final readsBefore = extensionReads;
      await tester.tap(find.byKey(const Key('ext-toggle-acme.linter')));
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

      // Now test Repair failure surfaces the server error text.
      await tester.tap(find.byKey(const Key('ext-repair-acme.linter')));
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(const Key('ext-confirm-submit')));
      await tester.pumpAndSettle();

      expect(find.textContaining('repair blocked by policy'), findsOneWidget);
      await tester.pumpWidget(const SizedBox());
    }, () => client);
  });
}
