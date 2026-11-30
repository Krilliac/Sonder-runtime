/// Local, per-device edits to code blocks in chat answers.
///
/// An edit is not written into the message: server sync would overwrite it,
/// and the history sent to the model would carry code the model never wrote.
/// It is kept here, keyed by a hash of the block's original language and
/// code, so the same block shows the edited version after a reload.
library;

import 'dart:convert';

import 'package:shared_preferences/shared_preferences.dart';

class CodeEditStore {
  static const prefix = 'sonder_code_edits_v1/';

  /// Most edits kept; the least recently saved are dropped first.
  static const maxEntries = 200;

  /// Largest edited text kept, in UTF-8 bytes.
  static const maxEditBytes = 256 * 1024;

  const CodeEditStore();

  /// The storage key of a block: a stable 64-bit hash (two 32-bit FNV-1a
  /// lanes over UTF-8, exact on web as well) of `language\ncode`. Not a
  /// security boundary; it only has to tell blocks apart.
  static String keyOf(String language, String originalCode) {
    final bytes = utf8.encode('$language\n$originalCode');
    var a = 0x811c9dc5;
    var b = 0x9747b28c;
    for (final byte in bytes) {
      a = _fnvStep(a ^ byte);
      b = _fnvStep(b ^ byte);
    }
    String hex(int v) => v.toRadixString(16).padLeft(8, '0');
    return '$prefix${hex(a)}${hex(b)}';
  }

  /// `h * 16777619 mod 2^32` without exceeding 2^53 (JS integers).
  static int _fnvStep(int h) =>
      (((h & 0xFF) * 0x1000000) + (h * 0x193)) & 0xFFFFFFFF;

  /// The saved edit for a block, or null (none, unreadable, or storage
  /// unavailable).
  Future<String?> load(String language, String originalCode) async {
    try {
      final prefs = await SharedPreferences.getInstance();
      final raw = prefs.get(keyOf(language, originalCode));
      if (raw is! String) return null;
      final decoded = jsonDecode(raw);
      if (decoded is! Map) return null;
      final text = decoded['t'];
      return text is String ? text : null;
    } catch (_) {
      return null;
    }
  }

  /// Saves [edited] for a block. Returns false when it is over
  /// [maxEditBytes] or storage failed; the edit then lives only in memory.
  Future<bool> save(String language, String originalCode, String edited) async {
    if (utf8.encode(edited).length > maxEditBytes) return false;
    try {
      final prefs = await SharedPreferences.getInstance();
      await prefs.setString(
          keyOf(language, originalCode),
          jsonEncode(<String, Object>{
            't': edited,
            'at': DateTime.now().millisecondsSinceEpoch,
          }));
      await _trim(prefs);
      return true;
    } catch (_) {
      return false;
    }
  }

  /// Forgets the edit for a block (Revert).
  Future<void> remove(String language, String originalCode) async {
    try {
      final prefs = await SharedPreferences.getInstance();
      await prefs.remove(keyOf(language, originalCode));
    } catch (_) {
      // Nothing to forget when storage is unavailable.
    }
  }

  Future<void> _trim(SharedPreferences prefs) async {
    final keys = prefs.getKeys().where((k) => k.startsWith(prefix)).toList();
    if (keys.length <= maxEntries) return;
    int savedAt(String key) {
      try {
        final decoded = jsonDecode(prefs.getString(key) ?? '');
        final at = decoded is Map ? decoded['at'] : null;
        return at is int ? at : 0;
      } catch (_) {
        return 0;
      }
    }

    final byAge = <String, int>{for (final k in keys) k: savedAt(k)};
    keys.sort((x, y) => byAge[x]!.compareTo(byAge[y]!));
    for (final key in keys.take(keys.length - maxEntries)) {
      await prefs.remove(key);
    }
  }
}
