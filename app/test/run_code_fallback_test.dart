import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:sonder_runtime/client_python.dart';
import 'package:sonder_runtime/local_manager.dart';

void main() {
  test('Windows candidates preserve -c code and configured path with spaces', () {
    const code = "print('hello world')";
    final candidates = pythonInvocationCandidates(
      ['-c', code],
      isWindows: true,
      environment: {
        'SONDER_PYTHON_EXECUTABLE': r'C:\Python Tools\python.exe',
        'LOCALAPPDATA': r'C:\Users\Example\AppData\Local',
      },
    );

    expect(candidates.map((item) => item.executable).toList(), [
      r'C:\Python Tools\python.exe',
      'python.exe',
      r'C:\Users\Example\AppData\Local\Programs\Python\Python312\python.exe',
      'py.exe',
    ]);
    expect(candidates[0].arguments, ['-c', code]);
    expect(candidates.last.arguments, ['-3', '-c', code]);
  });

  test('missing executables fall through to py.exe -3', () async {
    final attempted = <String>[];
    final result = await runPythonWithFallback<String>(
      ['-c', 'print(1)'],
      isWindows: true,
      environment: const {},
      run: (invocation) async {
        attempted.add(invocation.executable);
        if (invocation.executable == 'python.exe') {
          throw ProcessException('python.exe', invocation.arguments, 'missing', 2);
        }
        return invocation.arguments.join(' ');
      },
    );

    expect(attempted, ['python.exe', 'py.exe']);
    expect(result, '-3 -c print(1)');
  });

  test('all missing executable paths return no launch result', () async {
    final attempted = <String>[];
    final result = await runPythonWithFallback<int>(
      ['-c', 'print(1)'],
      isWindows: true,
      environment: const {},
      run: (invocation) async {
        attempted.add(invocation.executable);
        throw ProcessException(
            invocation.executable, invocation.arguments, 'missing', 3);
      },
    );
    expect(result, isNull);
    expect(attempted, ['python.exe', 'py.exe']);
  });

  test('a launched interpreter is never retried after nonzero exit', () async {
    var calls = 0;
    final exitCode = await runPythonWithFallback<int>(
      ['-c', 'raise Exception()'],
      isWindows: true,
      environment: const {},
      run: (_) async {
        calls++;
        return 1;
      },
    );

    expect(exitCode, 1);
    expect(calls, 1);
  });

  test('configured batch wrapper is not an executable candidate', () {
    final candidates = pythonInvocationCandidates(
      ['-c', 'print(1)'],
      isWindows: true,
      environment: {'SONDER_PYTHON_EXECUTABLE': r'C:\Tools\python.cmd'},
    );
    expect(candidates.map((item) => item.executable).toList(),
        ['python.exe', 'py.exe']);
  });

  test('access denied is surfaced without trying another executable', () async {
    var calls = 0;
    await expectLater(
      runPythonWithFallback<int>(
        ['-c', 'print(1)'],
        isWindows: true,
        environment: const {},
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
