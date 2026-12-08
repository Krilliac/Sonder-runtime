import 'dart:math' as math;

/// The context window requested when none is chosen, in tokens as the
/// runtime reads it. The one place this literal lives; Settings, the API
/// client, the chat transport and the local launcher all use it.
const contextSizeDefault = '8192';

/// The smallest window worth requesting: the runtime floors every native
/// window at 512 tokens (`platform/context_policy.py`, `MIN_CONTEXT`).
const contextSizeMin = 512;

/// The largest window the runtime accepts
/// (`application/lifecycle.py`, `MAX_CONTEXT_TOKENS`).
const contextSizeMax = 1000000;

/// `lifecycle.normalize_context_size`'s grammar: up to seven digits, an
/// optional three-digit fraction and a `k` (1,000) or `m` (1,000,000).
final _contextGrammar = RegExp(r'^(\d{1,7})(?:\.(\d{1,3}))?([km]?)$');

/// The tokens a context size asks for, read the way the runtime reads it
/// ("8192", "32k", "1.5m"), or null when it is not a whole number of tokens.
int? parseContextTokens(String text) {
  final match = _contextGrammar.firstMatch(text.trim().toLowerCase());
  if (match == null) return null;
  final fraction = match.group(2) ?? '';
  final multiplier = switch (match.group(3)) {
    'k' => 1000,
    'm' => 1000000,
    _ => 1,
  };
  final scale = math.pow(10, fraction.length).toInt();
  final scaled = (int.parse(match.group(1)!) * scale +
          (fraction.isEmpty ? 0 : int.parse(fraction))) *
      multiplier;
  if (scaled % scale != 0) return null;
  return scaled ~/ scale;
}

/// [tokens] within what Settings lets you request.
int clampContextTokens(int tokens) =>
    tokens.clamp(contextSizeMin, contextSizeMax);

/// Normalizes a persisted or caller-supplied context size to a decimal token
/// count within [contextSizeMin]..[contextSizeMax], falling back to
/// [contextSizeDefault] for null, empty, or malformed input.
String normalizeContextSize(String? value) {
  final trimmed = value?.trim() ?? '';
  if (trimmed.isEmpty) return contextSizeDefault;
  final tokens = parseContextTokens(trimmed);
  if (tokens == null) return contextSizeDefault;
  return '${clampContextTokens(tokens)}';
}
