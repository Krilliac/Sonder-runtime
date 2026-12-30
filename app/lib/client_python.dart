import 'dart:io';

/// One Python launch attempt. Arguments remain separate from the executable so
/// code passed to `-c` is never interpreted by a shell.
class PythonInvocation {
  final String executable;
  final List<String> arguments;

  PythonInvocation(this.executable, List<String> arguments)
      : arguments = List<String>.unmodifiable(arguments);
}

String? _environmentValue(Map<String, String> environment, String name) {
  for (final entry in environment.entries) {
    if (entry.key.toUpperCase() == name) return entry.value;
  }
  return null;
}

bool _isAbsoluteWindowsExe(String path) =>
    RegExp(r'^[A-Za-z]:[\\/].+\.exe$', caseSensitive: false).hasMatch(path);

/// Ordered launch attempts for Python 3. The configured path is a trusted host
/// setting, not a value supplied by a model or tool call.
List<PythonInvocation> pythonInvocationCandidates(
  List<String> arguments, {
  required bool isWindows,
  required Map<String, String> environment,
}) {
  if (!isWindows) return [PythonInvocation('python3', arguments)];

  final configuredPath =
      _environmentValue(environment, 'SONDER_PYTHON_EXECUTABLE')?.trim();
  final configured = configuredPath != null &&
          _isAbsoluteWindowsExe(configuredPath)
      ? configuredPath
      : null;
  final localAppData = _environmentValue(environment, 'LOCALAPPDATA')?.trim();
  return [
    if (configured != null) PythonInvocation(configured, arguments),
    PythonInvocation('python.exe', arguments),
    if (localAppData != null && localAppData.isNotEmpty)
      PythonInvocation(
          '$localAppData\\Programs\\Python\\Python312\\python.exe', arguments),
    PythonInvocation('py.exe', ['-3', ...arguments]),
  ];
}

/// Retry only when Windows could not start the executable. A launched Python
/// process, including one that exits with an error, runs exactly once.
Future<T?> runPythonWithFallback<T>(
  List<String> arguments, {
  required bool isWindows,
  required Map<String, String> environment,
  required Future<T> Function(PythonInvocation invocation) run,
}) async {
  for (final invocation in pythonInvocationCandidates(
    arguments,
    isWindows: isWindows,
    environment: environment,
  )) {
    try {
      return await run(invocation);
    } on ProcessException catch (error) {
      if (!isWindows || (error.errorCode != 2 && error.errorCode != 3)) {
        rethrow;
      }
    }
  }
  return null;
}
