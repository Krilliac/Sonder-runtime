// Regression tests for M06-08: Windows local launchers must not use
// runInShell: true with cmd.exe (double-shell parsing), and contextSize must
// be normalized in Settings construction, Settings.load, and LocalManager.
@TestOn('vm')
library;

import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:sonder_runtime/context_defaults.dart';
import 'package:sonder_runtime/local_manager_native.dart';
import 'package:sonder_runtime/settings.dart';

void main() {
  test('Settings constructor normalizes malformed or shell-injected contextSize',
      () {
    expect(Settings(contextSize: '8192 & calc.exe').contextSize,
        contextSizeDefault);
    expect(Settings(contextSize: '16k').contextSize, '16000');
    expect(Settings(contextSize: '100').contextSize, '512');
    expect(Settings(contextSize: '2m').contextSize, '1000000');
    expect(Settings(contextSize: '   ').contextSize, contextSizeDefault);
  });

  test('Settings.load normalizes persisted malformed contextSize', () async {
    SharedPreferences.setMockInitialValues({
      'sonder_context_size': '8192 & echo pwned',
    });
    final loaded = await Settings.load();
    expect(loaded.contextSize, contextSizeDefault);
  });

  test('LocalManager.processEnvironment normalizes malformed contextSize', () {
    final env = LocalManager.processEnvironment(
      contextSize: '8192 | whoami',
    );
    expect(env['SONDER_CONTEXT_SIZE'], contextSizeDefault);
    expect(
      LocalManager.processEnvironment(contextSize: '32k')['SONDER_CONTEXT_SIZE'],
      '32000',
    );
  });

  test('local_manager_native.dart does not pass runInShell: true to cmd.exe',
      () {
    final source =
        File('lib/local_manager_native.dart').readAsStringSync();
    expect(source.contains('runInShell: true'), isFalse);
  });

  test(
      'Windows headless launcher succeeds in a path with &, ^, % and '
      'normalizes contextSize', () async {
    final root = await Directory.systemTemp.createTemp('sonder_m06_08_');
    final tricky = Directory('${root.path}\\R&D^%OS%\\local-system');
    await tricky.create(recursive: true);
    final marker = File('${tricky.path}\\launched.txt');
    final injected = File('${tricky.path}\\pwned.txt');
    await File('${tricky.path}\\sonder-serve.cmd')
        .writeAsString('@echo off\r\nexit /b 0\r\n');
    await File('${tricky.path}\\sonder-headless.cmd').writeAsString(
      '@echo off\r\n'
      'set "REPO=%~dp0"\r\n'
      'echo %* > "%REPO%launched.txt"\r\n'
      'exit /b 0\r\n',
    );
    LocalManager.debugBundledSystemDirectoryOverride = tricky;
    addTearDown(() async {
      LocalManager.debugBundledSystemDirectoryOverride = null;
      if (await root.exists()) {
        await root.delete(recursive: true);
      }
    });

    final result = await LocalManager.startServer(
      persistOnAppClose: true,
      contextSize: '8192 & echo pwned > pwned.txt',
      readyTimeout: const Duration(seconds: 5),
      managedReachabilityProbe: () async => marker.existsSync(),
      portOccupiedProbe: () async => false,
    );

    expect(result.ok, isTrue, reason: result.message);
    expect(await marker.exists(), isTrue);
    expect((await marker.readAsString()).trim(), 'start --context-size 8192');
    expect(await injected.exists(), isFalse);
  }, skip: !Platform.isWindows);
}
