// Regression tests for M06-06: desktop "Update from Git" must never replace a
// verified bundled release install with an unverified Git HEAD clone, and
// developer Git-checkout updates must be explicitly opt-in and confirmed.
@TestOn('vm')
library;

import 'dart:convert';
import 'dart:io';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:sonder_runtime/local_manager_native.dart';
import 'package:sonder_runtime/runtime/runtime_screen.dart';
import 'package:sonder_runtime/settings.dart';
import 'package:sonder_runtime/theme.dart';

import 'runtime_fixtures.dart';

Future<void> _pumpFrames(WidgetTester tester) async {
  for (var i = 0; i < 6; i++) {
    await tester.pump(const Duration(milliseconds: 100));
  }
}

Future<void> _settleLive(WidgetTester tester) async {
  for (var i = 0; i < 40; i++) {
    await tester
        .runAsync(() => Future<void>.delayed(const Duration(milliseconds: 50)));
    await tester.pump(const Duration(milliseconds: 50));
    if (i > 4 &&
        find.byKey(const Key('runtime-refreshing')).evaluate().isEmpty) {
      break;
    }
  }
  await _pumpFrames(tester);
}

MockClient _statusClient() => MockClient((request) async {
      if (request.url.path == '/v1/sonder/status') {
        return http.Response(
          jsonEncode({
            'status': 'ready',
            'models': const [],
            'agents': {'active_agents': 0, 'total_agents': 0, 'agents': const []},
            'autopilot': {
              'active_runs': 0,
              'resumable_runs': 0,
              'total_runs': 0,
              'runs': const [],
            },
          }),
          200,
        );
      }
      return http.Response('{}', 404);
    });

void main() {
  test(
      'updateFromGit refuses to replace a bundled release install lacking .git',
      () async {
    final root = Directory.systemTemp.createTempSync('sonder_m06_06_bundle_');
    final system =
        Directory('${root.path}${Platform.pathSeparator}local-system')
          ..createSync(recursive: true);
    File('${system.path}${Platform.pathSeparator}PACKAGE-MANIFEST.json')
        .writeAsStringSync('{"schema":1,"files":[]}');
    LocalManager.debugBundledSystemDirectoryOverride = system;
    addTearDown(() {
      LocalManager.debugBundledSystemDirectoryOverride = null;
      if (root.existsSync()) root.deleteSync(recursive: true);
    });

    final result = await LocalManager.updateFromGit();

    expect(result.ok, isFalse);
    expect(
      result.message.toLowerCase(),
      allOf(contains('signed'), contains('tuf')),
    );
    expect(
      Directory('${root.path}${Platform.pathSeparator}local-system-next')
          .existsSync(),
      isFalse,
    );
  });

  test(
      'updateFromGit refuses unsigned Git checkout pull without explicit opt-in',
      () async {
    final root = Directory.systemTemp.createTempSync('sonder_m06_06_git_');
    final system =
        Directory('${root.path}${Platform.pathSeparator}local-system');
    Directory('${system.path}${Platform.pathSeparator}.git')
        .createSync(recursive: true);
    LocalManager.debugBundledSystemDirectoryOverride = system;
    addTearDown(() {
      LocalManager.debugBundledSystemDirectoryOverride = null;
      if (root.existsSync()) root.deleteSync(recursive: true);
    });

    final result = await LocalManager.updateFromGit();

    expect(result.ok, isFalse);
    expect(
      result.message.toLowerCase(),
      allOf(contains('unsigned'), contains('tuf')),
    );
  });

  testWidgets(
      'Server page hides Update from Git on bundled release installs and points '
      'to signed releases', (tester) async {
    final root = Directory.systemTemp.createTempSync('sonder_m06_06_ui_b_');
    final system =
        Directory('${root.path}${Platform.pathSeparator}local-system')
          ..createSync(recursive: true);
    File('${system.path}${Platform.pathSeparator}PACKAGE-MANIFEST.json')
        .writeAsStringSync('{"schema":1,"files":[]}');
    LocalManager.debugBundledSystemDirectoryOverride = system;
    tester.view.physicalSize = const Size(1280, 1600);
    tester.view.devicePixelRatio = 1;
    addTearDown(() {
      LocalManager.debugBundledSystemDirectoryOverride = null;
      tester.view.resetPhysicalSize();
      tester.view.resetDevicePixelRatio();
      if (root.existsSync()) root.deleteSync(recursive: true);
    });

    final client = _statusClient();
    await http.runWithClient(() async {
      await tester.pumpWidget(MaterialApp(
        theme: SonderTheme.dark,
        home: RuntimeScreen(
          settings: Settings(serverUrl: 'http://127.0.0.1:11435'),
          initialInfo: healthySystemInfo(),
          dataSource: FakeRuntimeData(),
          now: runtimeNow,
          initialCategory: 'server',
        ),
      ));
      await _settleLive(tester);

      expect(find.byKey(const Key('server-install')), findsOneWidget);
      expect(find.text('Update from Git'), findsNothing);
      expect(find.byKey(const Key('developer-git-update')), findsNothing);
      expect(find.textContaining('Signed releases only'), findsOneWidget);
      await tester.pumpWidget(const SizedBox());
    }, () => client);
  });

  testWidgets(
      'Server page labels Git update as unsigned developer-only on .git '
      'checkouts and requires confirmation dialog', (tester) async {
    final root = Directory.systemTemp.createTempSync('sonder_m06_06_ui_g_');
    final system =
        Directory('${root.path}${Platform.pathSeparator}local-system');
    Directory('${system.path}${Platform.pathSeparator}.git')
        .createSync(recursive: true);
    LocalManager.debugBundledSystemDirectoryOverride = system;
    tester.view.physicalSize = const Size(1280, 1600);
    tester.view.devicePixelRatio = 1;
    addTearDown(() {
      LocalManager.debugBundledSystemDirectoryOverride = null;
      tester.view.resetPhysicalSize();
      tester.view.resetDevicePixelRatio();
      if (root.existsSync()) root.deleteSync(recursive: true);
    });

    final client = _statusClient();
    await http.runWithClient(() async {
      await tester.pumpWidget(MaterialApp(
        theme: SonderTheme.dark,
        home: RuntimeScreen(
          settings: Settings(serverUrl: 'http://127.0.0.1:11435'),
          initialInfo: healthySystemInfo(),
          dataSource: FakeRuntimeData(),
          now: runtimeNow,
          initialCategory: 'server',
        ),
      ));
      await _settleLive(tester);

      expect(find.byKey(const Key('server-install')), findsOneWidget);
      expect(find.text('Developer Git update (unsigned)'), findsOneWidget);
      final button = find.byKey(const Key('developer-git-update'));
      expect(button, findsOneWidget);
      await tester.ensureVisible(button);
      await tester.tap(button);
      await _pumpFrames(tester);

      final dialog = find.byKey(const Key('git-update-confirm-dialog'));
      expect(dialog, findsOneWidget);
      expect(
        find.descendant(of: dialog, matching: find.textContaining('TUF')),
        findsOneWidget,
      );
      await tester.tap(find.descendant(of: dialog, matching: find.text('Cancel')));
      await _pumpFrames(tester);
      expect(dialog, findsNothing);
      await tester.pumpWidget(const SizedBox());
    }, () => client);
  });
}
