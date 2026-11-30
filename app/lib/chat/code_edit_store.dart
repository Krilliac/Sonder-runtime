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

  /// Most stored JSON kept across all edits, in characters (about 1 MiB), so
  /// a browser's localStorage quota is never used up by edits.
  static const maxTotalChars = 1024 * 1024;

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
  /// [maxEditBytes] or storage failed (including a full browser quota); the
  /// earlier saved edit of the block (if any) is then kept as it was, and the
  /// new one lives only in memory.
  Future<bool> save(String language, String originalCode, String edited) async {
    if (utf8.encode(edited).length > maxEditBytes) return false;
    final key = keyOf(language, originalCode);
    SharedPreferences? prefs;
    String? prior;
    try {
      prefs = await SharedPreferences.getInstance();
      final earlier = prefs.get(key);
      prior = earlier is String ? earlier : null;
      final stored = await prefs.setString(
          key,
          jsonEncode(<String, Object>{
            't': edited,
            'at': DateTime.now().millisecondsSinceEpoch,
          }));
      if (!stored) {
        await _restore(prefs, key, prior);
        return false;
      }
      await _trim(prefs, key);
      return true;
    } catch (_) {
      if (prefs != null) await _restore(prefs, key, prior);
      return false;
    }
  }

  /// Puts the cache back as it was before a failed write: the edit saved
  /// earlier (if any) stays, and nothing half-written is left behind.
  Future<void> _restore(
      SharedPreferences prefs, String key, String? prior) async {
    try {
      if (prior == null) {
        await prefs.remove(key);
      } else {
        await prefs.setString(key, prior);
      }
    } catch (_) {
      // Nothing more can be done when storage is failing.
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

  /// Keeps at most [maxEntries] edits and [maxTotalChars] characters of
  /// stored JSON, dropping the oldest saves first and never [keep] (the edit
  /// just saved).
  Future<void> _trim(SharedPreferences prefs, String keep) async {
    final keys = prefs.getKeys().where((k) => k.startsWith(prefix)).toList();
    final sizes = <String, int>{};
    final ages = <String, int>{};
    var total = 0;
    for (final key in keys) {
      final raw = prefs.getString(key) ?? '';
      sizes[key] = raw.length;
      total += raw.length;
      try {
        final decoded = jsonDecode(raw);
        final at = decoded is Map ? decoded['at'] : null;
        ages[key] = at is int ? at : 0;
      } catch (_) {
        ages[key] = 0;
      }
    }
    if (keys.length <= maxEntries && total <= maxTotalChars) return;
    final oldestFirst = keys.where((k) => k != keep).toList()
      ..sort((x, y) => ages[x]!.compareTo(ages[y]!));
    var count = keys.length;
    for (final key in oldestFirst) {
      if (count <= maxEntries && total <= maxTotalChars) break;
      await prefs.remove(key);
      count--;
      total -= sizes[key]!;
    }
  }
}
