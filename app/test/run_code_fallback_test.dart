import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:sonder_runtime/client_python.dart';
import 'package:sonder_runtime/local_manager.dart';

void main() {
  test('Windows candidates resolve only absolute .exe paths and preserve -c code', () {
    const code = "print('hello world')";
    final existing = <String>{
      r'C:\Python Tools\python.exe',
      r'C:\Program Files\Python313\python.exe',
      r'C:\Users\Example\AppData\Local\Programs\Python\Python312\python.exe',
      r'C:\Users\Example\AppData\Local\Programs\Python\Launcher\py.exe',
      r'C:\Windows\py.exe',
    }.map((p) => p.toLowerCase()).toSet();

    final candidates = pythonInvocationCandidates(
      ['-c', code],
      isWindows: true,
      environment: {
        'SONDER_PYTHON_EXECUTABLE': r'C:\Python Tools\python.exe',
        'PATH': r'.;bin;C:\Program Files\Python313',
        'LOCALAPPDATA': r'C:\Users\Example\AppData\Local',
        'SystemRoot': r'C:\Windows',
      },
      isFile: (path) => existing.contains(path.toLowerCase()),
      listDirectory: (_) => const [
        r'C:\Users\Example\AppData\Local\Programs\Python\Python312',
      ],
    );

    expect(candidates.map((item) => item.executable).toList(), [
      r'C:\Python Tools\python.exe',
      r'C:\Program Files\Python313\python.exe',
      r'C:\Users\Example\AppData\Local\Programs\Python\Python312\python.exe',
      r'C:\Users\Example\AppData\Local\Programs\Python\Launcher\py.exe',
      r'C:\Windows\py.exe',
    ]);
    expect(candidates[0].arguments, ['-c', code]);
    expect(candidates[3].arguments, ['-3', '-c', code]);
    expect(candidates.last.arguments, ['-3', '-c', code]);
  });

  test('skips WindowsApps Store alias on PATH and symlink targets in favor of Python314 and Launcher py.exe', () {
    final existing = <String>{
      r'C:\Users\Example\AppData\Local\Microsoft\WindowsApps\python.exe',
      r'C:\Users\Example\AppData\Local\Microsoft\WindowsApps\py.exe',
      r'C:\Shims\python.exe',
      r'C:\Users\Example\AppData\Local\Programs\Python\Python314\python.exe',
      r'C:\Users\Example\AppData\Local\Programs\Python\Launcher\py.exe',
    }.map((p) => p.toLowerCase()).toSet();

    final candidates = pythonInvocationCandidates(
      ['-c', 'print(1)'],
      isWindows: true,
      environment: {
        'PATH':
            r'C:\Users\Example\AppData\Local\Microsoft\WindowsApps;C:\Shims',
        'LOCALAPPDATA': r'C:\Users\Example\AppData\Local',
      },
      isFile: (path) => existing.contains(path.toLowerCase()),
      resolveSymbolicLinks: (path) {
        if (path.toLowerCase() == r'c:\shims\python.exe') {
          return r'C:\Users\Example\AppData\Local\Microsoft\WindowsApps\PythonSoftwareFoundation.Python.3.12\python.exe';
        }
        return path;
      },
      listDirectory: (_) => const [
        r'C:\Users\Example\AppData\Local\Programs\Python\Python314',
      ],
    );

    expect(candidates.map((item) => item.executable).toList(), [
      r'C:\Users\Example\AppData\Local\Programs\Python\Python314\python.exe',
      r'C:\Users\Example\AppData\Local\Programs\Python\Launcher\py.exe',
    ]);
    expect(candidates.last.arguments, ['-3', '-c', 'print(1)']);
  });

  test('discovers Python3* under LocalAppData sorted descending by numeric minor version', () {
    final existing = <String>{
      r'C:\Users\Example\AppData\Local\Programs\Python\Python39\python.exe',
      r'C:\Users\Example\AppData\Local\Programs\Python\Python310\python.exe',
      r'C:\Users\Example\AppData\Local\Programs\Python\Python312\python.exe',
      r'C:\Users\Example\AppData\Local\Programs\Python\Python312-32\python.exe',
      r'C:\Users\Example\AppData\Local\Programs\Python\Python314\python.exe',
    }.map((p) => p.toLowerCase()).toSet();

    final candidates = pythonInvocationCandidates(
      ['-c', 'print(1)'],
      isWindows: true,
      environment: {
        'LOCALAPPDATA': r'C:\Users\Example\AppData\Local',
      },
      isFile: (path) => existing.contains(path.toLowerCase()),
      listDirectory: (_) => const [
        r'C:\Users\Example\AppData\Local\Programs\Python\Python39',
        r'C:\Users\Example\AppData\Local\Programs\Python\Python312-32',
        r'C:\Users\Example\AppData\Local\Programs\Python\Python310',
        r'C:\Users\Example\AppData\Local\Programs\Python\Python314',
        r'C:\Users\Example\AppData\Local\Programs\Python\Python312',
        r'C:\Users\Example\AppData\Local\Programs\Python\Launcher',
      ],
    );

    expect(candidates.map((item) => item.executable).toList(), [
      r'C:\Users\Example\AppData\Local\Programs\Python\Python314\python.exe',
      r'C:\Users\Example\AppData\Local\Programs\Python\Python312\python.exe',
      r'C:\Users\Example\AppData\Local\Programs\Python\Python312-32\python.exe',
      r'C:\Users\Example\AppData\Local\Programs\Python\Python310\python.exe',
      r'C:\Users\Example\AppData\Local\Programs\Python\Python39\python.exe',
    ]);
  });

  test('refuses SONDER_PYTHON_EXECUTABLE, PATH hits, symlinks, and relative PATH entries inside workspaceRoot or workingDirectory', () {
    final existing = <String>{
      r'C:\work\proj\python.exe',
      r'C:\work\proj\tools\python.exe',
      r'C:\work\proj\tools\py.exe',
      r'D:\cwd_target\sub\python.exe',
      r'C:\Links\python.exe',
      r'C:\Trusted\Python314\python.exe',
    }.map((p) => p.toLowerCase()).toSet();

    final candidates = pythonInvocationCandidates(
      ['-c', 'print(1)'],
      isWindows: true,
      environment: {
        'SONDER_PYTHON_EXECUTABLE': r'C:\work\proj\python.exe',
        'PATH': [
          '',
          '.',
          r'.\bin',
          r'..\evil',
          r'C:relative\bin',
          r'\root_relative\bin',
          r'\\evil-server\share\bin',
          r'C:\work\proj\tools',
          r'D:\cwd_target\sub',
          r'C:\Links',
          r'C:\Trusted\Python314',
        ].join(';'),
      },
      forbiddenDirectories: const [
        r'C:\work\proj',
        r'D:\cwd_target',
      ],
      isFile: (path) => existing.contains(path.toLowerCase()),
      resolveSymbolicLinks: (path) {
        if (path.toLowerCase() == r'c:\links\python.exe') {
          return r'\\?\C:\work\proj\planted\python.exe';
        }
        return path;
      },
    );

    expect(
      candidates.map((item) => item.executable).toList(),
      [r'C:\Trusted\Python314\python.exe'],
    );
  });

  test('real filesystem refuses planted python.exe inside workspace directory', () async {
    final tmp = await Directory.systemTemp.createTemp('sonder_planted_py_');
    try {
      final planted = File('${tmp.path}${Platform.pathSeparator}python.exe');
      await planted.writeAsBytes(const [0x4D, 0x5A, 0x90, 0x00]);
      final candidates = pythonInvocationCandidates(
        ['-c', 'print(1)'],
        isWindows: true,
        environment: {
          'SONDER_PYTHON_EXECUTABLE': planted.path,
          'PATH': tmp.path,
        },
        forbiddenDirectories: [tmp.path],
      );
      expect(candidates, isEmpty);
    } finally {
      if (await tmp.exists()) {
        await tmp.delete(recursive: true);
      }
    }
  });

  test('missing executables and Store 9009 stub fall through to absolute py.exe -3', () async {
    const firstExe = r'C:\Python314\python.exe';
    const stubExe = r'C:\Shims\python.exe';
    const launcherExe = r'C:\Windows\py.exe';
    final existing =
        <String>{firstExe, stubExe, launcherExe}.map((p) => p.toLowerCase()).toSet();
    final attempted = <String>[];

    final result = await runPythonWithFallback<(int, String, String)>(
      ['-c', 'print(1)'],
      isWindows: true,
      environment: {
        'PATH': r'C:\Python314;C:\Shims',
        'SystemRoot': r'C:\Windows',
      },
      isFile: (path) => existing.contains(path.toLowerCase()),
      isMissingInterpreterResult: (res) => isWindowsStoreStubOutput(
        exitCode: res.$1,
        stderr: res.$3,
        stdout: res.$2,
      ),
      run: (invocation) async {
        attempted.add(invocation.executable);
        if (invocation.executable == firstExe) {
          throw ProcessException(firstExe, invocation.arguments, 'missing', 2);
        }
        if (invocation.executable == stubExe) {
          return (
            9009,
            '',
            'Python was not found; run without arguments to install from the Microsoft Store.',
          );
        }
        return (0, invocation.arguments.join(' '), '');
      },
    );

    expect(attempted, [firstExe, stubExe, launcherExe]);
    expect(result, (0, '-3 -c print(1)', ''));
  });

  test('all missing executable paths return no launch result', () async {
    const pyExe = r'C:\Python314\python.exe';
    const launcherExe = r'C:\Windows\py.exe';
    final existing =
        <String>{pyExe, launcherExe}.map((p) => p.toLowerCase()).toSet();
    final attempted = <String>[];
    final result = await runPythonWithFallback<int>(
      ['-c', 'print(1)'],
      isWindows: true,
      environment: {
        'PATH': r'C:\Python314',
        'SystemRoot': r'C:\Windows',
      },
      isFile: (path) => existing.contains(path.toLowerCase()),
      run: (invocation) async {
        attempted.add(invocation.executable);
        throw ProcessException(
            invocation.executable, invocation.arguments, 'missing', 3);
      },
    );
    expect(result, isNull);
    expect(attempted, [pyExe, launcherExe]);
  });

  test('a launched interpreter is never retried after nonzero exit (including non-Store 9009)', () async {
    final existing = <String>{
      r'C:\Python314\python.exe',
      r'C:\Windows\py.exe',
    }.map((p) => p.toLowerCase()).toSet();
    var calls = 0;
    final res = await runPythonWithFallback<(int, String)>(
      ['-c', 'import sys; sys.exit(9009)'],
      isWindows: true,
      environment: {
        'PATH': r'C:\Python314',
        'SystemRoot': r'C:\Windows',
      },
      isFile: (path) => existing.contains(path.toLowerCase()),
      isMissingInterpreterResult: (out) =>
          isWindowsStoreStubOutput(exitCode: out.$1, stderr: out.$2),
      run: (_) async {
        calls++;
        return (9009, '');
      },
    );

    expect(res, (9009, ''));
    expect(calls, 1);
  });

  test('configured batch wrapper is not an executable candidate', () {
    final candidates = pythonInvocationCandidates(
      ['-c', 'print(1)'],
      isWindows: true,
      environment: {'SONDER_PYTHON_EXECUTABLE': r'C:\Tools\python.cmd'},
      isFile: (_) => true,
    );
    expect(candidates, isEmpty);
  });

  test('access denied is surfaced without trying another executable', () async {
    final existing = <String>{
      r'C:\Python314\python.exe',
      r'C:\Windows\py.exe',
    }.map((p) => p.toLowerCase()).toSet();
    var calls = 0;
    await expectLater(
      runPythonWithFallback<int>(
        ['-c', 'print(1)'],
        isWindows: true,
        environment: {
          'PATH': r'C:\Python314',
          'SystemRoot': r'C:\Windows',
        },
        isFile: (path) => existing.contains(path.toLowerCase()),
        run: (invocation) async {
          calls++;
          throw ProcessException(
              invocation.executable, invocation.arguments, 'denied', 5);
        },
      ),
      throwsA(isA<ProcessException>()),
    );
    expect(calls, 1);
  });

  test('non-Windows uses only python3', () {
    final candidates = pythonInvocationCandidates(
      ['-m', 'pytest'],
      isWindows: false,
      environment: const {},
    );
    expect(candidates, hasLength(1));
    expect(candidates.single.executable, 'python3');
    expect(candidates.single.arguments, ['-m', 'pytest']);
  });

  test('LocalManager.executeClientTool executes Python snippet via fallback helper', () async {
    final tmp = await Directory.systemTemp.createTemp('sonder_py_exec_test_');
    try {
      final res = await LocalManager.executeClientTool(
        callId: 'py-fallback-1',
        tool: 'run_code',
        args: const {'code': 'print(40 + 2)', 'language': 'python3'},
        risk: 'execute',
        mode: 'bypass',
        workspaceRoot: tmp.path,
        approved: true,
      );
      expect(res.ok, isTrue, reason: res.error);
      expect(res.output.trim(), '42');
    } finally {
      if (await tmp.exists()) {
        await tmp.delete(recursive: true);
      }
    }
  });
}
