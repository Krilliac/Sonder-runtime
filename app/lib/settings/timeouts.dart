/// The two chat timeouts Settings > Connection > Advanced edits, in whole
/// seconds: how long to wait for a reply to start (the response headers of a
/// streamed turn, the whole reply of a non-streamed one), and how long a
/// streamed turn may go silent. A streamed turn as a whole is bounded by
/// `ChatStreamRequest.maxDuration` (30 minutes), which is why the first limit
/// tops out at the same 30 minutes. Today's values are the defaults.
library;

/// The longest wait for a reply to start (30 minutes: past that the stream's
/// own overall limit would end the turn anyway).
const chatTimeoutDefaultSeconds = 300;
const chatTimeoutMinSeconds = 30;
const chatTimeoutMaxSeconds = 1800;

/// How long a streamed turn may send nothing (keep-alives reset it; the
/// server sends one about every 15 s, so the minimum leaves room for one).
const streamStallDefaultSeconds = 45;
const streamStallMinSeconds = 20;
const streamStallMaxSeconds = 600;

/// [seconds] within the chat-timeout bounds; null is the default.
int normalizeChatTimeoutSeconds(int? seconds) =>
    (seconds ?? chatTimeoutDefaultSeconds)
        .clamp(chatTimeoutMinSeconds, chatTimeoutMaxSeconds);

/// [seconds] within the stall bounds; null is the default.
int normalizeStreamStallSeconds(int? seconds) =>
    (seconds ?? streamStallDefaultSeconds)
        .clamp(streamStallMinSeconds, streamStallMaxSeconds);

/// Whole seconds from typed or stored text; null when it is not a whole,
/// non-negative number. Blank text is the caller's "use the default".
int? parseSeconds(String? text) {
  final t = text?.trim() ?? '';
  if (!RegExp(r'^\d{1,7}$').hasMatch(t)) return null;
  return int.parse(t);
}

/// Why [text] cannot be saved as a chat timeout, or null. Blank means the
/// default.
String? chatTimeoutError(String text) {
  if (text.trim().isEmpty) return null;
  final seconds = parseSeconds(text);
  if (seconds == null ||
      seconds < chatTimeoutMinSeconds ||
      seconds > chatTimeoutMaxSeconds) {
    return 'Use a whole number of seconds from $chatTimeoutMinSeconds to '
        '$chatTimeoutMaxSeconds.';
  }
  return null;
}

/// Why [text] cannot be saved as a stall timeout, or null. Blank means the
/// default.
String? streamStallError(String text) {
  if (text.trim().isEmpty) return null;
  final seconds = parseSeconds(text);
  if (seconds == null ||
      seconds < streamStallMinSeconds ||
      seconds > streamStallMaxSeconds) {
    return 'Use a whole number of seconds from $streamStallMinSeconds to '
        '$streamStallMaxSeconds.';
  }
  return null;
}
