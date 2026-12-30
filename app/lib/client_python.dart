import 'dart:io';

/// One Python launch attempt. Arguments remain separate from the executable so
/// code passed to `-c` is never interpreted by a shell.
class PythonInvocation {
  final String executable;
  final List<String> arguments;

  PythonInvocation(this.executable, List<String> arguments)
      : arguments = List<String>.unmodifiable(arguments);
}

final RegExp _localExtendedDrivePrefix =
    RegExp(r'^[\\/]{2}\?[\\/](?=[A-Za-z]:[\\/])');
final RegExp _windowsDrivePrefix = RegExp(r'^[A-Za-z]:[\\/]');
final RegExp _python3DirPattern =
    RegExp(r'^python3(\d+)(?:-(.+))?$', caseSensitive: false);

String? _environmentValue(Map<String, String> environment, String name) {
  final upper = name.toUpperCase();
  for (final entry in environment.entries) {
    if (entry.key.toUpperCase() == upper) return entry.value;
  }
  return null;
}

String _stripMatchingQuotes(String value) {
  final trimmed = value.trim();
  if (trimmed.length >= 2 &&
      trimmed.startsWith('"') &&
      trimmed.endsWith('"')) {
    return trimmed.substring(1, trimmed.length - 1).trim();
  }
  return trimmed;
}

/// True for a Windows Store execution alias (`...\Microsoft\WindowsApps\x.exe`).
///
/// Store aliases are 0-byte reparse stubs that exit 9009 ("Python was not
/// found...") or open the Microsoft Store instead of running Python.
bool isWindowsAppsAlias(String path) =>
    path.replaceAll('/', r'\').toLowerCase().contains(r'\microsoft\windowsapps\');

/// True when a Windows process result matches the Microsoft Store `python.exe`
/// execution-alias stub (`exitCode == 9009` with Store not-found text).
bool isWindowsStoreStubOutput({
  required int exitCode,
  required String stderr,
  String stdout = '',
}) {
  if (exitCode != 9009) return false;
  final combined = '$stderr\n$stdout'.toLowerCase();
  return combined.contains('python was not found') ||
      combined.contains('microsoft store');
}

String? _normalizeWindowsDrivePath(
  String raw, {
  bool allowLocalExtended = false,
}) {
  for (var i = 0; i < raw.length; i++) {
    final code = raw.codeUnitAt(i);
    if (code < 32 || code == 127) return null;
  }
  var text = raw.trim();
  if (text.isEmpty) return null;
  if (allowLocalExtended && _localExtendedDrivePrefix.hasMatch(text)) {
    text = text.substring(4);
  }
  if (text.startsWith(r'\\') ||
      text.startsWith('//') ||
      text.startsWith(r'\/') ||
      text.startsWith(r'/\')) {
    return null;
  }
  if (!_windowsDrivePrefix.hasMatch(text)) return null;
  final drive = '${text[0].toUpperCase()}:';
  final parts = text.substring(2).split(RegExp(r'[/\\]+'));
  final stack = <String>[];
  for (final seg in parts) {
    if (seg.isEmpty || seg == '.') continue;
    if (seg == '..') {
      if (stack.isNotEmpty) stack.removeLast();
    } else {
      stack.add(seg);
    }
  }
  return stack.isEmpty ? '$drive\\' : '$drive\\${stack.join(r'\')}';
}

String _canonicalWindowsComponent(String part) {
  final colon = part.indexOf(':');
  final s = colon >= 0 ? part.substring(0, colon) : part;
  var end = s.length;
  while (end > 0) {
    final c = s.codeUnitAt(end - 1);
    if (c != 0x20 && c != 0x2E) break;
    end--;
  }
  return s.substring(0, end).toLowerCase();
}

List<String> _canonicalWindowsSegments(String normalizedDrivePath) {
  final parts =
      normalizedDrivePath.split(r'\').where((s) => s.isNotEmpty).toList();
  if (parts.isEmpty) return const <String>[];
  return [
    parts.first.toLowerCase(),
    for (var i = 1; i < parts.length; i++) _canonicalWindowsComponent(parts[i]),
  ];
}

bool _isInsideWindowsDir(String candidateNormalized, String dirNormalized) {
  final candidateSegs = _canonicalWindowsSegments(candidateNormalized);
  final dirSegs = _canonicalWindowsSegments(dirNormalized);
  if (dirSegs.isEmpty || candidateSegs.length < dirSegs.length) return false;
  for (var i = 0; i < dirSegs.length; i++) {
    if (candidateSegs[i] != dirSegs[i]) return false;
  }
  return true;
}

bool _hasExeLeaf(String normalizedDrivePath) {
  final sep = normalizedDrivePath.lastIndexOf(r'\');
  final leaf =
      sep >= 0 ? normalizedDrivePath.substring(sep + 1) : normalizedDrivePath;
  return leaf.length > 4 && leaf.toLowerCase().endsWith('.exe');
}

bool _defaultIsFile(String path) {
  try {
    if (FileSystemEntity.typeSync(path) != FileSystemEntityType.file) {
      return false;
    }
    return File(path).statSync().size > 0;
  } on FileSystemException {
    return false;
  }
}

String? _defaultResolveFileSymbolicLinks(String path) {
  try {
    return File(path).resolveSymbolicLinksSync();
  } on FileSystemException {
    return null;
  }
}

String? _defaultResolveDirSymbolicLinks(String path) {
  try {
    if (FileSystemEntity.typeSync(path) == FileSystemEntityType.notFound) {
      return path;
    }
    return Directory(path).resolveSymbolicLinksSync();
  } on FileSystemException {
    return path;
  }
}

Iterable<String> _defaultListDirectory(String directoryPath) {
  try {
    final dir = Directory(directoryPath);
    if (!dir.existsSync()) return const <String>[];
    return dir
        .listSync(followLinks: false)
        .whereType<Directory>()
        .map((entry) => entry.path)
        .toList();
  } on FileSystemException {
    return const <String>[];
  }
}

List<String> _resolveForbiddenWindowsDirs(
  Iterable<String> forbiddenDirectories, {
  required bool useRealFs,
  required String? Function(String path)? resolveSymbolicLinks,
}) {
  final out = <String>[];
  final seen = <String>{};
  void addNormalized(String? raw) {
    if (raw == null || raw.isEmpty) return;
    final norm = _normalizeWindowsDrivePath(raw, allowLocalExtended: true);
    if (norm != null && seen.add(norm.toLowerCase())) {
      out.add(norm);
    }
  }

  for (final rawDir in forbiddenDirectories) {
    final trimmed = _stripMatchingQuotes(rawDir);
    if (trimmed.isEmpty) continue;
    final lexical =
        _normalizeWindowsDrivePath(trimmed, allowLocalExtended: true);
    addNormalized(lexical);
    if (lexical != null) {
      final resolved = resolveSymbolicLinks != null
          ? resolveSymbolicLinks(lexical)
          : (useRealFs ? _defaultResolveDirSymbolicLinks(lexical) : lexical);
      addNormalized(resolved);
    }
  }
  return out;
}

String? _validateWindowsExeCandidate(
  String rawCandidate, {
  required List<String> forbiddenDirs,
  required bool Function(String path) isFile,
  required String? Function(String path) resolveFile,
}) {
  final lexical = _normalizeWindowsDrivePath(_stripMatchingQuotes(rawCandidate));
  if (lexical == null || !_hasExeLeaf(lexical)) return null;
  if (isWindowsAppsAlias(lexical)) return null;
  for (final dir in forbiddenDirs) {
    if (_isInsideWindowsDir(lexical, dir)) return null;
  }
  if (!isFile(lexical)) return null;
  final resolvedRaw = resolveFile(lexical);
  if (resolvedRaw == null) return null;
  final resolved =
      _normalizeWindowsDrivePath(resolvedRaw, allowLocalExtended: true);
  if (resolved == null || !_hasExeLeaf(resolved)) return null;
  if (isWindowsAppsAlias(resolved)) return null;
  for (final dir in forbiddenDirs) {
    if (_isInsideWindowsDir(resolved, dir)) return null;
  }
  return resolved;
}

List<String> _discoverLocalAppDataPythonExes(
  String localAppDataNormalized, {
  required Iterable<String> Function(String directoryPath)? listDirectory,
  required bool useRealFs,
}) {
  final base = '$localAppDataNormalized\\Programs\\Python';
  if (listDirectory == null && !useRealFs) {
    return [
      for (var minor = 25; minor >= 8; minor--)
        '$base\\Python3$minor\\python.exe',
    ];
  }
  final subdirs = (listDirectory ?? _defaultListDirectory)(base);
  final matched = <({int minor, String suffix, String path})>[];
  for (final rawEntry in subdirs) {
    final norm = _normalizeWindowsDrivePath(rawEntry, allowLocalExtended: true);
    if (norm == null) continue;
    final sep = norm.lastIndexOf(r'\');
    final leaf = sep >= 0 ? norm.substring(sep + 1) : norm;
    final match = _python3DirPattern.firstMatch(leaf);
    if (match == null) continue;
    final minor = int.tryParse(match.group(1) ?? '');
    if (minor == null) continue;
    final suffix = (match.group(2) ?? '').toLowerCase();
    matched.add((minor: minor, suffix: suffix, path: '$norm\\python.exe'));
  }
  matched.sort((a, b) {
    final byMinor = b.minor.compareTo(a.minor);
    if (byMinor != 0) return byMinor;
    if (a.suffix.isEmpty != b.suffix.isEmpty) {
      return a.suffix.isEmpty ? -1 : 1;
    }
    return a.suffix.compareTo(b.suffix);
  });
  return [for (final item in matched) item.path];
}

/// Ordered launch attempts for Python 3.
///
/// On Windows, every candidate is resolved to a verified absolute `.exe` path
/// outside [forbiddenDirectories] and outside `Microsoft\WindowsApps`, so
/// `CreateProcessW` never searches `Directory.current`, relative `PATH`
/// entries, workspace-planted binaries, or 0-byte Store execution aliases.
List<PythonInvocation> pythonInvocationCandidates(
  List<String> arguments, {
  required bool isWindows,
  required Map<String, String> environment,
  Iterable<String> forbiddenDirectories = const <String>[],
  bool Function(String path)? isFile,
  String? Function(String path)? resolveSymbolicLinks,
  Iterable<String> Function(String directoryPath)? listDirectory,
}) {
  if (!isWindows) return [PythonInvocation('python3', arguments)];

  final useRealFs =
      isFile == null && resolveSymbolicLinks == null && listDirectory == null;
  final effectiveIsFile = isFile ?? _defaultIsFile;
  final effectiveResolveFile = resolveSymbolicLinks ??
      (isFile == null ? _defaultResolveFileSymbolicLinks : (path) => path);
  final forbiddenDirs = _resolveForbiddenWindowsDirs(
    forbiddenDirectories,
    useRealFs: useRealFs,
    resolveSymbolicLinks: resolveSymbolicLinks,
  );

  final invitations = <PythonInvocation>[];
  final seen = <String>{};
  void tryAdd(String rawExe, {required bool launcher}) {
    final resolved = _validateWindowsExeCandidate(
      rawExe,
      forbiddenDirs: forbiddenDirs,
      isFile: effectiveIsFile,
      resolveFile: effectiveResolveFile,
    );
    if (resolved == null) return;
    final key = '${resolved.toLowerCase()}\x00$launcher';
    if (!seen.add(key)) return;
    invitations.add(
      PythonInvocation(
        resolved,
        launcher ? ['-3', ...arguments] : arguments,
      ),
    );
  }

  final configuredRaw =
      _environmentValue(environment, 'SONDER_PYTHON_EXECUTABLE');
  if (configuredRaw != null && configuredRaw.trim().isNotEmpty) {
    tryAdd(configuredRaw, launcher: false);
  }

  final rawPath = _environmentValue(environment, 'PATH') ?? '';
  final pathDirs = <String>[];
  for (final rawEntry in rawPath.split(';')) {
    final cleaned = _stripMatchingQuotes(rawEntry);
    if (cleaned.isEmpty) continue;
    final normDir = _normalizeWindowsDrivePath(cleaned);
    if (normDir != null) {
      pathDirs.add(normDir);
    }
  }

  for (final dir in pathDirs) {
    tryAdd('$dir\\python.exe', launcher: false);
  }

  final localAppDataRaw = _environmentValue(environment, 'LOCALAPPDATA');
  final localAppData = localAppDataRaw == null
      ? null
      : _normalizeWindowsDrivePath(_stripMatchingQuotes(localAppDataRaw));
  if (localAppData != null) {
    for (final candidate in _discoverLocalAppDataPythonExes(
      localAppData,
      listDirectory: listDirectory,
      useRealFs: useRealFs,
    )) {
      tryAdd(candidate, launcher: false);
    }
  }

  for (final dir in pathDirs) {
    tryAdd('$dir\\py.exe', launcher: true);
  }
  if (localAppData != null) {
    tryAdd(
      '$localAppData\\Programs\\Python\\Launcher\\py.exe',
      launcher: true,
    );
  }
  final systemRootRaw = _environmentValue(environment, 'SYSTEMROOT') ??
      _environmentValue(environment, 'WINDIR');
  final systemRoot = systemRootRaw == null
      ? null
      : _normalizeWindowsDrivePath(_stripMatchingQuotes(systemRootRaw));
  if (systemRoot != null) {
    tryAdd('$systemRoot\\py.exe', launcher: true);
  }

  return invitations;
}

/// Retry only when Windows could not start the executable (or hit a Store
/// execution-alias stub). A launched real Python process, including one that
/// exits with an error, runs exactly once.
Future<T?> runPythonWithFallback<T>(
  List<String> arguments, {
  required bool isWindows,
  required Map<String, String> environment,
  Iterable<String> forbiddenDirectories = const <String>[],
  bool Function(String path)? isFile,
  String? Function(String path)? resolveSymbolicLinks,
  Iterable<String> Function(String directoryPath)? listDirectory,
  bool Function(T result)? isMissingInterpreterResult,
  required Future<T> Function(PythonInvocation invocation) run,
}) async {
  for (final invocation in pythonInvocationCandidates(
    arguments,
    isWindows: isWindows,
    environment: environment,
    forbiddenDirectories: forbiddenDirectories,
    isFile: isFile,
    resolveSymbolicLinks: resolveSymbolicLinks,
    listDirectory: listDirectory,
  )) {
    try {
      final result = await run(invocation);
      if (isWindows &&
          isMissingInterpreterResult != null &&
          isMissingInterpreterResult(result)) {
        continue;
      }
      return result;
    } on ProcessException catch (error) {
      if (!isWindows || (error.errorCode != 2 && error.errorCode != 3)) {
        rethrow;
      }
    }
  }
  return null;
}
