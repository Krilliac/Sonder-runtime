import 'dart:convert';

import '../launcher_health.dart' show sha256Hex;

/// Maximum canonical character length rendered inline on a client PC approval
/// card. Larger payloads are marked truncated and inline Approve is refused so
/// the person never approves unshown bytes.
const int maxClientApprovalDisplayChars = 32768;

/// Maximum nesting depth traversed when canonicalizing or scanning client tool
/// argument trees.
const int _maxClientArgDepth = 32;

/// Recursively canonicalizes [value] for deterministic JSON encoding with
/// sorted object keys (matching Python `json.dumps(..., sort_keys=True)`).
Object? canonicalizeClientJson(Object? value, {int depth = 0}) {
  if (depth >= _maxClientArgDepth) {
    return value?.toString();
  }
  if (value is Map) {
    final keys = value.keys.map((k) => k.toString()).toList()..sort();
    final out = <String, Object?>{};
    for (final k in keys) {
      final dynamic rawVal = value.containsKey(k)
          ? value[k]
          : value.entries
              .firstWhere((e) => e.key.toString() == k)
              .value;
      out[k] = canonicalizeClientJson(rawVal, depth: depth + 1);
    }
    return out;
  }
  if (value is List) {
    return <Object?>[
      for (final item in value) canonicalizeClientJson(item, depth: depth + 1),
    ];
  }
  if (value == null || value is bool || value is String) return value;
  if (value is num) {
    return value.isFinite ? value : value.toString();
  }
  return value.toString();
}

/// Compact canonical JSON of [rawArgs], matching Python companion
/// `canonical_args_digest` (`sort_keys=True, separators=(",", ":"), ensure_ascii=False`).
String canonicalClientArgsJson(Map<String, dynamic> rawArgs) =>
    jsonEncode(canonicalizeClientJson(rawArgs));

/// Deterministic human-readable canonical serialization of [rawArgs] rendered
/// verbatim on client PC tool approval cards.
String formatClientArgsForDisplay(Map<String, dynamic> rawArgs) =>
    const JsonEncoder.withIndent('  ').convert(canonicalizeClientJson(rawArgs));

/// SHA-256 hex digest of compact canonical [rawArgs], matching the Python
/// companion's `canonical_args_digest`.
String clientArgsSha256(Map<String, dynamic> rawArgs) =>
    sha256Hex(utf8.encode(canonicalClientArgsJson(rawArgs)));

/// Client-computed SHA-256 hex digest binding inline approval to the exact
/// canonical `(tool, rawArgs)` payload rendered on the approval card.
String clientToolApprovalDigest(String tool, Map<String, dynamic> rawArgs) {
  final envelope = jsonEncode(<String, Object?>{
    'args': canonicalizeClientJson(rawArgs),
    'tool': tool.trim(),
  });
  return sha256Hex(utf8.encode(envelope));
}

/// Detects bidirectional overrides/isolates, zero-width/invisible formatting
/// characters, C0/C1 control characters (other than tab and newline), line
/// separators, and Unicode Tag characters.
List<String> detectHiddenChars(String text) {
  if (text.isEmpty) return const [];
  final found = <String>{};
  for (final rune in text.runes) {
    final isHiddenOrControl =
        (rune >= 0x202A && rune <= 0x202E) ||
        (rune >= 0x2066 && rune <= 0x2069) ||
        rune == 0x061C ||
        rune == 0x200E ||
        rune == 0x200F ||
        (rune >= 0x200B && rune <= 0x200D) ||
        (rune >= 0x2060 && rune <= 0x2064) ||
        rune == 0x2028 ||
        rune == 0x2029 ||
        rune == 0xFEFF ||
        (rune >= 0x0000 && rune <= 0x001F && rune != 0x0009 && rune != 0x000A) ||
        (rune >= 0x007F && rune <= 0x009F) ||
        (rune >= 0xE0000 && rune <= 0xE007F);
    if (isHiddenOrControl) {
      found.add('U+${rune.toRadixString(16).toUpperCase().padLeft(4, '0')}');
    }
  }
  return found.toList(growable: false);
}

/// Scans every key and string value recursively inside [value] (untruncated)
/// for hidden bidi, zero-width, control, and Unicode Tag characters.
List<String> detectHiddenCharsInValue(Object? value) {
  if (value == null) return const [];
  final found = <String>{};
  final stack = <(Object?, int)>[(value, 0)];
  while (stack.isNotEmpty) {
    final (cur, depth) = stack.removeLast();
    if (cur == null) continue;
    if (cur is String) {
      found.addAll(detectHiddenChars(cur));
    } else if (depth < _maxClientArgDepth) {
      if (cur is Map) {
        for (final entry in cur.entries) {
          found.addAll(detectHiddenChars(entry.key.toString()));
          stack.add((entry.value, depth + 1));
        }
      } else if (cur is Iterable) {
        for (final item in cur) {
          stack.add((item, depth + 1));
        }
      } else {
        found.addAll(detectHiddenChars(cur.toString()));
      }
    } else {
      found.addAll(detectHiddenChars(cur.toString()));
    }
  }
  return found.toList(growable: false);
}
