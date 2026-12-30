/// Server-sent-events client for `POST /v1/chat/completions` with
/// `stream: true` (plan P1-1).
///
/// Wire format (sonder_runtime/interfaces/http/serve.py `_chunk`,
/// `_begin_early_stream`, `_send_stream_terminal_error`):
///
/// ```text
/// : keep-alive                                  (comment; every ~15 s)
/// data: {"object":"chat.completion.chunk","choices":[{"delta":{"content":"…"}}]}
/// data: {… "choices":[{"delta":{},"finish_reason":"stop"}], "sonder_receipt":{…}, "sonder_activity":{…}}
/// data: {… "choices":[], "usage":{…}}
/// data: {"object":"error","error":{"message":"…","type":"…","code":"…"}}
/// data: [DONE]
/// ```
///
/// A plain model turn gets its headers early and keep-alives while the model
/// generates; routed work and slash commands send headers only when done.
/// So time-to-headers is bounded by [ChatStreamRequest.headerTimeout], and
/// after the headers any gap longer than [ChatStreamRequest.stallTimeout]
/// (keep-alives reset it) fails with [SonderException.stalledCode].
///
/// The stream is bounded against a broken or hostile peer: one line longer
/// than [ChatStreamRequest.maxLineChars], one frame longer than that, or an
/// answer longer than [ChatStreamRequest.maxAnswerChars] ends the turn with
/// [streamTooLargeCode]; and a turn that is still open after
/// [ChatStreamRequest.maxDuration] (for example a server that sends nothing
/// but keep-alives forever) ends with [SonderException.timeoutCode].
library;

import 'dart:async';
import 'dart:convert';
import 'dart:typed_data';

import 'package:http/http.dart' as http;

import '../chat/client_tool_payload.dart'
    show
        clientToolApprovalDigest,
        formatClientArgsForDisplay,
        maxClientApprovalDisplayChars;
import '../chat/turn_stats.dart';
import '../local_manager_models.dart' show clientRiskRank;
import 'chat.dart';
import 'transport.dart';

/// Default bound on one SSE line and on one event's data (1 Mi chars).
const defaultMaxStreamLineChars = 1 << 20;

/// Default bound on the streamed answer text (4 Mi chars).
const defaultMaxStreamAnswerChars = 4 << 20;

/// Error code for a stream line, frame or answer over its bound.
const streamTooLargeCode = 'STREAM_TOO_LARGE';

SonderException _tooLarge(String what) => SonderException(
      'The server sent $what larger than this app accepts, so the answer '
      'was abandoned.',
      code: streamTooLargeCode,
    );

/// Passes decoded text through unchanged, but fails once more than [max]
/// characters arrive without a line break, so the [LineSplitter] behind it
/// never buffers an unbounded line.
class _LineLengthGuard extends StreamTransformerBase<String, String> {
  final int max;
  const _LineLengthGuard(this.max);

  @override
  Stream<String> bind(Stream<String> stream) {
    var run = 0; // Characters since the last line break, across chunks.
    return stream.map((chunk) {
      for (var i = 0; i < chunk.length; i++) {
        final c = chunk.codeUnitAt(i);
        if (c == 0x0A || c == 0x0D) {
          run = 0;
        } else if (++run > max) {
          throw _tooLarge('a line');
        }
      }
      return chunk;
    });
  }
}

/// Bound on a non-streamed body read on the stream path (error envelope,
/// or a JSON completion from a server that ignored `stream`).
const _maxBodyBytes = 16 << 20;

Future<List<int>> _readAtMost(Stream<List<int>> stream, int max) async {
  final out = BytesBuilder(copy: false);
  await for (final chunk in stream) {
    if (out.length + chunk.length > max) throw _tooLarge('a response');
    out.add(chunk);
  }
  return out.takeBytes();
}

/// One event of a streamed chat turn.
sealed class ChatStreamEvent {
  const ChatStreamEvent();
}

/// The response headers arrived; the turn is committed on the server.
class ChatStreamOpened extends ChatStreamEvent {
  final Map<String, String> headers;
  final bool localFallback;
  const ChatStreamOpened(this.headers, {this.localFallback = false});
}

/// A keep-alive comment arrived. Carries no text; proves the link is alive.
class ChatStreamKeepAlive extends ChatStreamEvent {
  const ChatStreamKeepAlive();
}

/// The server says why the turn is waiting (`: sonder-status …` comment, for
/// example while GPU admission queues it). [text] is plain text, at most
/// [maxStatusChars] long; never render it as markup. An empty [text] is the
/// clearing frame: the wait is over, drop any status shown.
class ChatStreamStatus extends ChatStreamEvent {
  final String text;
  const ChatStreamStatus(this.text);
}

/// An absolute provider snapshot, scoped to this completion, never a delta.
class ChatStreamTelemetry extends ChatStreamEvent {
  final TurnStats stats;
  final int sequence;
  const ChatStreamTelemetry(this.stats, {required this.sequence});
}

/// Longest status text kept from a `: sonder-status` comment.
const maxStatusChars = 200;

/// New answer text. [text] is the fragment; [accumulated] the answer so far.
class ChatStreamDelta extends ChatStreamEvent {
  final String text;
  final String accumulated;
  const ChatStreamDelta(this.text, this.accumulated);
}

/// New reasoning/thinking text streamed live before or alongside the answer.
class ChatStreamReasoningDelta extends ChatStreamEvent {
  final String text;
  final String accumulated;
  const ChatStreamReasoningDelta(this.text, this.accumulated);
}

/// One incremental OpenAI-format `delta.tool_calls` entry streamed live.
class ChatStreamToolCallDelta extends ChatStreamEvent {
  final int index;
  final String id;
  final String name;
  final String argumentsDelta;
  const ChatStreamToolCallDelta({
    required this.index,
    this.id = '',
    this.name = '',
    this.argumentsDelta = '',
  });
}

/// The turn finished (`[DONE]`, or a non-streamed JSON answer).
class ChatStreamDone extends ChatStreamEvent {
  final ChatReply reply;
  const ChatStreamDone(this.reply);
}

String _boundedRawText(Object? value, int limit) {
  if (value == null) return '';
  final text = value is String ? value : value.toString();
  if (text.length <= limit) return text;
  return '${text.substring(0, limit)}...';
}

/// Bounded execution outcome carried on a completed `sonder_tool` SSE event.
class ToolRunResult {
  final bool ok;
  final int? returncode;
  final bool timedOut;
  final int? elapsedMs;
  final String stdoutTail;
  final String stderrTail;
  final String output;
  final bool truncated;

  const ToolRunResult({
    this.ok = false,
    this.returncode,
    this.timedOut = false,
    this.elapsedMs,
    this.stdoutTail = '',
    this.stderrTail = '',
    this.output = '',
    this.truncated = false,
  });

  factory ToolRunResult.fromJson(Map<String, dynamic> json) {
    final rawRc = json['returncode'];
    final rawElapsed = json['elapsed_ms'];
    return ToolRunResult(
      ok: json['ok'] == true,
      returncode: rawRc is num ? rawRc.toInt() : int.tryParse('$rawRc'),
      timedOut: json['timed_out'] == true,
      elapsedMs: metricMilliseconds(rawElapsed is String ? int.tryParse(rawElapsed) : rawElapsed),
      stdoutTail: _boundedRawText(json['stdout_tail'], 12000),
      stderrTail: _boundedRawText(json['stderr_tail'], 12000),
      output: _boundedRawText(json['output'], 12000),
      truncated: json['truncated'] == true,
    );
  }
}

/// Live tool execution / approval event (`sonder_tool` on a chat chunk).
class ChatStreamToolEvent extends ChatStreamEvent {
  final String id;
  final String callId;
  final String digest;
  final String tool;
  final String language;
  final String code;
  final Map<String, String> args;
  final Map<String, dynamic> rawArgs;
  final bool rawArgsTruncated;
  final String preview;

  /// The server's bounded text of what will run (`detail`): the code of a
  /// `run_code` call, the JSON arguments of a file or workspace call.
  final String detail;
  final bool detailTruncated;
  final int detailChars;

  /// The frame carried an `arguments`/`args` object, even an empty one.
  final bool argumentsReported;
  final int? timeout;
  final String backend;
  final String executionTarget;
  final String phase;
  final String risk;
  final String session;
  final bool? ok;
  final bool denied;
  final bool bidiWarning;
  final List<String> bidiChars;
  final String state;
  final String? error;
  final ToolRunResult? result;

  /// Single-use approval challenge minted by the local client companion and
  /// bound to `(callId, tool, canonical_args_sha256)`. Never parsed from
  /// server SSE frames.
  final String companionApprovalToken;
  final String companionArgsDigest;

  const ChatStreamToolEvent({
    required this.id,
    this.callId = '',
    this.digest = '',
    required this.tool,
    this.language = '',
    this.code = '',
    this.args = const {},
    this.rawArgs = const {},
    this.rawArgsTruncated = false,
    this.preview = '',
    this.detail = '',
    this.detailTruncated = false,
    this.detailChars = 0,
    this.argumentsReported = false,
    this.timeout,
    this.backend = '',
    this.executionTarget = '',
    this.phase = '',
    this.risk = '',
    this.session = '',
    this.ok,
    this.denied = false,
    this.bidiWarning = false,
    this.bidiChars = const [],
    required this.state,
    this.error,
    this.result,
    this.companionApprovalToken = '',
    this.companionArgsDigest = '',
  });

  bool get isClientTarget => executionTarget == 'client' || backend == 'client';

  /// Whether the event says what the call would do. An approval card must
  /// not offer Approve without it: the person would approve blind.
  ///
  /// For client PC tools (`isClientTarget`), execution uses [rawArgs] alone,
  /// never server-supplied `code`, `detail`, or `preview`, so those display
  /// fields do not count as a payload.
  bool get hasPayload => isClientTarget
      ? (rawArgs.isNotEmpty || argumentsReported)
      : (code.isNotEmpty ||
          detail.isNotEmpty ||
          args.isNotEmpty ||
          preview.isNotEmpty ||
          argumentsReported);

  /// Canonical serialization of [rawArgs], rendered verbatim on client PC
  /// approval cards.
  String get clientCanonicalArgsDisplay => formatClientArgsForDisplay(rawArgs);

  /// Client-computed SHA-256 hex digest binding inline approval to the exact
  /// canonical `(tool, rawArgs)` payload that executes on the user's PC.
  String get clientApprovalDigest => clientToolApprovalDigest(tool, rawArgs);

  /// Whether a client PC tool's argument payload was truncated on parse or
  /// exceeds the inline display limit, which disables inline approval.
  bool get isClientPayloadTruncated =>
      isClientTarget &&
      (rawArgsTruncated ||
          detailTruncated ||
          clientCanonicalArgsDisplay.length > maxClientApprovalDisplayChars);

  bool get isAwaitingApproval => state == 'awaiting_approval';

  bool get isAwaitingClientApproval =>
      isClientTarget && state == 'awaiting_client_approval';

  bool get isAwaitingClientResult =>
      isClientTarget && phase == 'awaiting_client_result';

  ChatStreamToolEvent copyWith({
    String? state,
    String? phase,
    bool? ok,
    bool? denied,
    String? error,
    bool clearError = false,
    ToolRunResult? result,
    String? companionApprovalToken,
    String? companionArgsDigest,
  }) =>
      ChatStreamToolEvent(
        id: id,
        callId: callId,
        digest: digest,
        tool: tool,
        language: language,
        code: code,
        args: args,
        rawArgs: rawArgs,
        rawArgsTruncated: rawArgsTruncated,
        preview: preview,
        detail: detail,
        detailTruncated: detailTruncated,
        detailChars: detailChars,
        argumentsReported: argumentsReported,
        timeout: timeout,
        backend: backend,
        executionTarget: executionTarget,
        phase: phase ?? this.phase,
        risk: risk,
        session: session,
        ok: ok ?? this.ok,
        denied: denied ?? this.denied,
        bidiWarning: bidiWarning,
        bidiChars: bidiChars,
        state: state ?? this.state,
        error: clearError ? null : (error ?? this.error),
        result: result ?? this.result,
        companionApprovalToken:
            companionApprovalToken ?? this.companionApprovalToken,
        companionArgsDigest: companionArgsDigest ?? this.companionArgsDigest,
      );

  /// This frame laid over the [previous] frame of the same call: what this
  /// frame states wins, and what it leaves out (the arguments, the code, the
  /// risk) is kept from [previous] instead of being lost. The risk is never
  /// lowered by a later frame: the stricter of the two stays. Once a client
  /// call is awaiting approval (or has a frozen client tool/digest payload),
  /// later stream frames for the same call may never overwrite `tool`,
  /// `args`, `rawArgs`, `digest`, `code`, `detail`, or `preview`. A terminal
  /// outcome (`ok`, `error`, `result`) is the one this frame states, so a
  /// later `ok: true` frame does not keep an earlier error.
  ChatStreamToolEvent mergedOnto(ChatStreamToolEvent previous) {
    String pick(String now, String before) => now.isNotEmpty ? now : before;
    final hasArgs = args.isNotEmpty || argumentsReported;
    final frozenAtClientApproval = previous.state == 'awaiting_client_approval';
    final freezeClientPayload = frozenAtClientApproval ||
        (previous.isClientTarget &&
            (previous.tool.isNotEmpty || previous.digest.isNotEmpty));
    final mergedTool = (frozenAtClientApproval ||
            (freezeClientPayload && previous.tool.isNotEmpty))
        ? previous.tool
        : pick(tool, previous.tool);
    final mergedDigest = (frozenAtClientApproval ||
            (freezeClientPayload && previous.digest.isNotEmpty))
        ? previous.digest
        : pick(digest, previous.digest);
    final keepPreviousArgs = frozenAtClientApproval ||
        (freezeClientPayload &&
            (previous.argumentsReported ||
                previous.args.isNotEmpty ||
                previous.rawArgs.isNotEmpty));
    final mergedArgs = keepPreviousArgs
        ? previous.args
        : (hasArgs ? args : previous.args);
    final mergedRawArgs = keepPreviousArgs
        ? previous.rawArgs
        : (hasArgs ? rawArgs : previous.rawArgs);
    final mergedCode = (frozenAtClientApproval ||
            (freezeClientPayload && previous.code.isNotEmpty))
        ? previous.code
        : pick(code, previous.code);
    final mergedPreview = (frozenAtClientApproval ||
            (freezeClientPayload && previous.preview.isNotEmpty))
        ? previous.preview
        : pick(preview, previous.preview);
    final keepPreviousDetail = frozenAtClientApproval ||
        (freezeClientPayload && previous.detail.isNotEmpty);
    final useNewDetail = !keepPreviousDetail && detail.isNotEmpty;
    return ChatStreamToolEvent(
      id: pick(id, previous.id),
      callId: pick(callId, previous.callId),
      digest: mergedDigest,
      tool: mergedTool,
      language: (frozenAtClientApproval ||
              (freezeClientPayload && previous.language.isNotEmpty))
          ? previous.language
          : pick(language, previous.language),
      code: mergedCode,
      args: mergedArgs,
      rawArgs: mergedRawArgs,
      rawArgsTruncated: keepPreviousArgs
          ? previous.rawArgsTruncated
          : (hasArgs ? rawArgsTruncated : previous.rawArgsTruncated),
      preview: mergedPreview,
      detail: useNewDetail ? detail : previous.detail,
      detailTruncated: previous.isClientTarget
          ? (previous.detailTruncated || detailTruncated)
          : (useNewDetail ? detailTruncated : previous.detailTruncated),
      detailChars: useNewDetail ? detailChars : previous.detailChars,
      argumentsReported:
          keepPreviousArgs ? previous.argumentsReported : (argumentsReported || previous.argumentsReported),
      timeout: timeout ?? previous.timeout,
      backend: pick(backend, previous.backend),
      executionTarget: pick(executionTarget, previous.executionTarget),
      phase: pick(phase, previous.phase),
      risk: _stricterRisk(previous.risk, risk),
      session: pick(session, previous.session),
      ok: ok ?? previous.ok,
      denied: ok != null ? denied : (denied || previous.denied),
      bidiWarning: bidiWarning || previous.bidiWarning,
      bidiChars: bidiChars.isNotEmpty ? bidiChars : previous.bidiChars,
      state: pick(state, previous.state),
      error: ok != null ? error : (error ?? previous.error),
      result: result ?? previous.result,
      companionApprovalToken:
          pick(companionApprovalToken, previous.companionApprovalToken),
      companionArgsDigest:
          pick(companionArgsDigest, previous.companionArgsDigest),
    );
  }

  static String _stricterRisk(String before, String now) =>
      clientRiskRank(now) > clientRiskRank(before) ? now : before;

  factory ChatStreamToolEvent.fromJson(Map<String, dynamic> json) {
    final rawCallId = json['call_id']?.toString().trim().toLowerCase() ?? '';
    final callId =
        RegExp(r'^[0-9a-f]{8,64}$').hasMatch(rawCallId) ? rawCallId : '';
    final rawDigest = json['digest']?.toString().trim().toLowerCase() ?? '';
    final digest =
        RegExp(r'^[0-9a-f]{64}$').hasMatch(rawDigest) ? rawDigest : '';
    // The server's tool loop sends `arguments`; the client-tool broker sends
    // `args`.
    final rawArgsIn = json['arguments'] ?? json['args'];
    final args = <String, String>{};
    final rawArgs = <String, dynamic>{};
    var rawArgsTruncated = false;
    var locallyClippedArgs = false;
    if (rawArgsIn is Map) {
      if (rawArgsIn.length > 24) {
        rawArgsTruncated = true;
      }
      for (final entry in rawArgsIn.entries.take(24)) {
        final rawKey = entry.key?.toString() ?? '';
        final k = boundedResponseMetadata(entry.key, 64);
        if (k.isEmpty || k != rawKey || rawArgs.containsKey(k)) {
          rawArgsTruncated = true;
        }
        if (k.isNotEmpty && !rawArgs.containsKey(k)) {
          rawArgs[k] = entry.value;
          final rawValStr = entry.value?.toString().trim() ?? '';
          if (rawValStr.length > 4096) {
            locallyClippedArgs = true;
          }
          args[k] = boundedResponseMetadata(entry.value, 4096);
        }
      }
    }
    final rawBidi = json['bidi_chars'];
    final bidiChars = rawBidi is List
        ? rawBidi
            .map((e) => boundedResponseMetadata(e, 16))
            .where((e) => e.isNotEmpty)
            .take(16)
            .toList(growable: false)
        : const <String>[];
    final rawTimeout = json['timeout'] ?? json['timeout_seconds'];
    final timeout =
        rawTimeout is num ? rawTimeout.toInt() : int.tryParse('$rawTimeout');
    final rawError = json['error'];
    final errorText =
        rawError == null ? null : boundedResponseMetadata(rawError, 2000);
    final rawDetail = json['detail'];
    final locallyClippedDetail = rawDetail is String && rawDetail.length > 16384;
    final detail = rawDetail is String
        ? (rawDetail.length <= 16384
            ? rawDetail
            : rawDetail.substring(0, 16384))
        : '';
    final tool = boundedResponseMetadata(json['tool'], 128);
    // For run_code the server's `detail` is the code itself. Its `arguments`
    // copy is clipped to 512 characters, so it is only the last resort.
    final rawCode = json['code'] ??
        (tool == 'run_code' && detail.isNotEmpty ? detail : null) ??
        rawArgs['code'];
    final locallyClippedCode = rawCode is String && rawCode.length > 16384;
    final code = rawCode is String
        ? (rawCode.length <= 16384 ? rawCode : rawCode.substring(0, 16384))
        : '';
    final rawLang = json['language'] ?? rawArgs['language'];
    final executionTarget =
        boundedResponseMetadata(json['execution_target'], 32);
    final backend = boundedResponseMetadata(json['backend'], 32);
    final isClient = executionTarget == 'client' || backend == 'client';
    final phase = boundedResponseMetadata(json['phase'], 48);
    final rawState = boundedResponseMetadata(json['state'], 32);
    final okVal = json['ok'] is bool ? json['ok'] as bool : null;
    final effectiveState = rawState.isNotEmpty
        ? rawState
        : switch (phase) {
            'finished' => okVal == false ? 'error' : 'done',
            'started' || 'awaiting_client_result' => 'running',
            _ => phase,
          };
    final deniedVal = json['denied'] == true || phase == 'denied';
    final rawId = boundedResponseMetadata(json['id'], 64);
    final effectiveId = rawId.isNotEmpty ? rawId : callId;
    ToolRunResult? parsedResult = json['result'] is Map
        ? ToolRunResult.fromJson(
            Map<String, dynamic>.from(json['result'] as Map),
          )
        : null;
    if (parsedResult == null && okVal != null && phase == 'finished') {
      final rawRc = json['exit_code'];
      final rawMs = json['duration_ms'];
      parsedResult = ToolRunResult(
        ok: okVal,
        returncode: rawRc is num ? rawRc.toInt() : null,
        timedOut: json['status'] == 'timeout',
        elapsedMs: metricMilliseconds(rawMs),
      );
    }
    final rawDetailChars = json['detail_chars'];
    return ChatStreamToolEvent(
      id: effectiveId,
      callId: callId,
      digest: digest,
      tool: tool,
      language: boundedResponseMetadata(rawLang, 32),
      code: code,
      args: Map.unmodifiable(args),
      rawArgs: Map.unmodifiable(rawArgs),
      rawArgsTruncated: rawArgsTruncated,
      preview: boundedResponseMetadata(json['preview'], 4096),
      detail: detail,
      detailTruncated: json['detail_truncated'] == true ||
          (isClient
              ? rawArgsTruncated
              : (locallyClippedDetail ||
                  locallyClippedCode ||
                  locallyClippedArgs)),
      detailChars: rawDetailChars is num ? rawDetailChars.toInt() : 0,
      argumentsReported: rawArgsIn is Map,
      timeout: timeout != null && timeout > 0 ? timeout : null,
      backend: backend.isNotEmpty ? backend : executionTarget,
      executionTarget: executionTarget,
      phase: phase,
      risk: boundedResponseMetadata(json['risk'], 32),
      session: boundedResponseMetadata(json['session'], 128),
      ok: okVal,
      denied: deniedVal,
      bidiWarning: json['bidi_warning'] == true || bidiChars.isNotEmpty,
      bidiChars: bidiChars,
      state: effectiveState,
      error: errorText == null || errorText.isEmpty ? null : errorText,
      result: parsedResult,
    );
  }
}

/// One parsed SSE frame: either a comment (keep-alive) or a data payload.
class SseFrame {
  final bool comment;
  final String data;

  /// Text of a `: sonder-status` comment ('' for the clearing frame); null for
  /// any other frame.
  final String? status;
  const SseFrame.comment()
      : comment = true,
        data = '',
        status = null;
  const SseFrame.statusComment(String this.status)
      : comment = true,
        data = '';
  const SseFrame.data(this.data)
      : comment = false,
        status = null;

  bool get isDone => !comment && data.trim() == '[DONE]';
}

/// Incremental SSE line parser. Feed it lines (without terminators); it
/// returns the frames each line completes. Pure, so it is unit-tested alone.
///
/// A frame whose data grows past [maxFrameChars] throws a [SonderException]
/// with [streamTooLargeCode] instead of buffering without limit.
class SseFrameParser {
  final int maxFrameChars;
  final List<String> _data = [];
  var _size = 0;

  SseFrameParser({this.maxFrameChars = defaultMaxStreamLineChars});

  List<SseFrame> addLine(String line) {
    if (line.isEmpty) {
      if (_data.isEmpty) return const [];
      final frame = SseFrame.data(_data.join('\n'));
      _data.clear();
      _size = 0;
      return [frame];
    }
    if (line.startsWith(':')) {
      var body = line.substring(1);
      if (body.startsWith(' ')) body = body.substring(1);
      const name = 'sonder-status';
      if (body.trimRight() == name || body.startsWith('$name ')) {
        var text = body.substring(name.length).trim();
        if (text.length > maxStatusChars) {
          text = text.substring(0, maxStatusChars).trimRight();
        }
        // An empty text is the server's clearing frame (the wait is over).
        return [SseFrame.statusComment(text)];
      }
      return const [SseFrame.comment()];
    }
    if (line.startsWith('data:')) {
      var value = line.substring(5);
      if (value.startsWith(' ')) value = value.substring(1);
      _size += value.length + 1;
      if (_size > maxFrameChars) {
        _data.clear();
        _size = 0;
        throw _tooLarge('an event');
      }
      _data.add(value);
    }
    // `event:`, `id:`, `retry:` and unknown fields are ignored.
    return const [];
  }

  /// Flush a trailing frame the server did not terminate with a blank line.
  List<SseFrame> close() => addLine('');
}

/// Folds chunk payloads into the answer text and the completion metadata.
class ChatStreamAccumulator {
  /// Longest answer accepted; more throws [streamTooLargeCode].
  final int maxAnswerChars;
  final StringBuffer _text = StringBuffer();
  final StringBuffer _reasoning = StringBuffer();

  ChatStreamAccumulator({this.maxAnswerChars = defaultMaxStreamAnswerChars});
  final Map<String, dynamic> completion = {};
  String finishReason = '';
  ChatStreamTelemetry? lastTelemetry;
  int _sequence = 0;

  // Usage can follow the finish chunk with choices: []. Partial updates
  // cannot erase a previously reported counter or double-count a replay.
  void _usage(Map raw) {
    final current = completion['usage'] as Map<String, dynamic>? ?? <String, dynamic>{};
    for (final key in const ['prompt_tokens', 'completion_tokens', 'total_tokens']) {
      final count = metricCount(raw[key]);
      if (count != null && count >= (current[key] ?? 0)) {
        current[key] = count;
        if (key == 'completion_tokens') completion.remove('output_usage_incomplete');
      }
    }
    final details = raw['prompt_tokens_details'];
    if (details is Map) {
      final cached = metricCount(details['cached_tokens']);
      if (cached != null) current['prompt_tokens_details'] = {'cached_tokens': cached};
    }
    if (current.isNotEmpty) completion['usage'] = current;
  }

  /// Tool event parsed from the most recent [apply] call, if any.
  ChatStreamToolEvent? lastToolEvent;

  /// Reasoning fragment parsed from the most recent [apply] call, if any.
  String lastReasoningFragment = '';

  /// Structured `delta.tool_calls` items parsed from the most recent [apply] call.
  List<ChatStreamToolCallDelta> lastToolCallDeltas = const [];

  String get text => _text.toString();
  String get reasoning => _reasoning.toString();

  /// Apply one decoded chunk. Returns the new content fragment (may be
  /// empty). Throws [SonderException] for an `object: error` frame.
  String apply(Map<String, dynamic> chunk) {
    lastToolEvent = null;
    lastTelemetry = null;
    lastReasoningFragment = '';
    lastToolCallDeltas = const [];
    if (chunk['object'] == 'error') {
      final error = chunk['error'] is Map
          ? Map<String, dynamic>.from(chunk['error'] as Map)
          : const <String, dynamic>{};
      final message = error['message'] is String &&
              (error['message'] as String).trim().isNotEmpty
          ? boundedResponseMetadata(error['message'], 1024)
          : 'The stream stopped before the answer finished.';
      throw SonderException(
        message,
        type: boundedResponseMetadata(error['type'], 64),
        code: boundedResponseMetadata(error['code'], 128),
        retryable: error['retryable'] == true,
      );
    }
    // Correlate measurements only. A routed model or tool can use a
    // different identifier; its answer, receipt and errors still matter.
    var matches = true;
    for (final key in const ['id', 'model']) {
      final value = chunk[key];
      if (value is! String || value.isEmpty) continue;
      if (completion[key] != null && completion[key] != value) matches = false;
    }
    if (matches) {
      for (final key in const ['id', 'model']) {
        final value = chunk[key];
        if (value is String && value.isNotEmpty) completion[key] ??= value;
      }
      if (syntheticUsage(chunk)) {
        completion['sonder'] = {'token_counts_from_backend': false};
        completion.remove('usage');
        completion.remove('output_usage_incomplete');
      }
    }
    final measured = matches && !syntheticUsage(completion);
    final sample = chunk['sonder_telemetry'];
    if (measured && sample is Map && finishReason.isEmpty) {
      final seq = metricCount(sample['seq']);
      if (seq != null && seq > _sequence) {
        final stats = TurnStats.fromTelemetry(sample);
        if (stats.hasMeasurements) {
          lastTelemetry = ChatStreamTelemetry(stats, sequence: seq);
          _sequence = seq;
        }
      }
    }
    final usage = chunk['usage'];
    if (measured && usage is Map) _usage(usage);
    final receipt = chunk['sonder_receipt'];
    if (receipt is Map) {
      final sample = receipt['telemetry'];
      final seq = sample is Map ? metricCount(sample['seq']) : null;
      final usable = measured && seq != null && seq > 0 && seq >= _sequence;
      if (usable) _sequence = seq;
      completion['sonder_receipt'] = usable ? receipt :
          (Map<String, dynamic>.from(receipt)
              ..remove('telemetry')
              ..removeWhere((key, _) =>
                  !matches && (key == 'live_stream' ||
                      key == 'usage_estimated' || key == 'output_usage_incomplete')));
    }
    for (final key in const [
      'sonder_activity',
      'sonder_elapsed_ms',
      'sonder_reasoning',
    ]) {
      if (chunk[key] != null) completion[key] = chunk[key];
    }
    if (chunk['sonder_tool'] is Map) {
      final parsed = ChatStreamToolEvent.fromJson(
        Map<String, dynamic>.from(chunk['sonder_tool'] as Map),
      );
      if (parsed.tool.isNotEmpty || parsed.id.isNotEmpty) {
        lastToolEvent = parsed;
      }
    }
    var fragment = '';
    final choices = chunk['choices'];
    if (choices is List && choices.isNotEmpty && choices.first is Map) {
      final choice = Map<String, dynamic>.from(choices.first as Map);
      final delta = choice['delta'];
      if (delta is Map) {
        final rawReasoning = delta['reasoning_content'] is String &&
                (delta['reasoning_content'] as String).isNotEmpty
            ? delta['reasoning_content'] as String
            : (delta['reasoning'] is String &&
                    (delta['reasoning'] as String).isNotEmpty
                ? delta['reasoning'] as String
                : (delta['thinking'] is String &&
                        (delta['thinking'] as String).isNotEmpty
                    ? delta['thinking'] as String
                    : ''));
        if (rawReasoning.isNotEmpty) {
          if (_reasoning.length + rawReasoning.length > maxAnswerChars) {
            throw _tooLarge('reasoning text');
          }
          _reasoning.write(rawReasoning);
          lastReasoningFragment = rawReasoning;
        }
        final rawTools = delta['tool_calls'];
        if (rawTools is List && rawTools.isNotEmpty) {
          final parsedDeltas = <ChatStreamToolCallDelta>[];
          for (final item in rawTools) {
            if (item is! Map) continue;
            final idxRaw = item['index'];
            final idx = idxRaw is int
                ? idxRaw
                : (idxRaw is num ? idxRaw.toInt() : 0);
            if (idx < 0 || idx >= 64) continue;
            final fn = item['function'] is Map
                ? Map<String, dynamic>.from(item['function'] as Map)
                : const <String, dynamic>{};
            final rawArgs = fn['arguments'];
            final argsDelta = rawArgs is String
                ? rawArgs
                : (rawArgs is Map ? jsonEncode(rawArgs) : '');
            parsedDeltas.add(ChatStreamToolCallDelta(
              index: idx,
              id: item['id'] is String ? item['id'] as String : '',
              name: fn['name'] is String ? fn['name'] as String : '',
              argumentsDelta: argsDelta,
            ));
          }
          if (parsedDeltas.isNotEmpty) {
            lastToolCallDeltas = List.unmodifiable(parsedDeltas);
          }
        }
        if (delta['content'] is String) {
          fragment = delta['content'] as String;
          if (_text.length + fragment.length > maxAnswerChars) {
            throw _tooLarge('an answer');
          }
          _text.write(fragment);
          // A direct provider can stop reporting cumulative usage during
          // generation. Do not promote a mid-answer count to a final one.
          final current = completion['usage'];
          if (fragment.isNotEmpty && current is Map &&
              current['completion_tokens'] != null &&
              (!measured || usage is! Map ||
                  metricCount(usage['completion_tokens']) != current['completion_tokens'])) {
            completion['output_usage_incomplete'] = true;
          }
        }
      }
      final finish = choice['finish_reason'];
      if (finish is String && finish.isNotEmpty) finishReason = finish;
    }
    return fragment;
  }

  ChatReply reply({Map<String, String> headers = const {}}) {
    final effectiveCompletion = Map<String, dynamic>.of(completion);
    if (effectiveCompletion['output_usage_incomplete'] == true) {
      effectiveCompletion['usage'] = Map.of(completion['usage'] as Map)
        ..remove('completion_tokens')
        ..remove('total_tokens');
    }
    final existingReasoning =
        effectiveCompletion['sonder_reasoning']?.toString().trim() ?? '';
    if (existingReasoning.isEmpty && _reasoning.isNotEmpty) {
      effectiveCompletion['sonder_reasoning'] = _reasoning.toString();
    }
    return chatReplyFrom(
      content: text,
      completion: effectiveCompletion,
      streamed: true,
      headers: headers,
      finishReason: finishReason,
    );
  }
}

/// Everything needed to open one streamed turn.
class ChatStreamRequest {
  final Uri uri;
  final Map<String, String> headers;
  final String body;
  final CancelToken? cancel;
  final Duration headerTimeout;
  final Duration stallTimeout;

  /// Hard cap on the whole turn, headers included. Keep-alives do not reset
  /// it, so a peer that only ever sends keep-alives cannot hold the turn
  /// open forever.
  final Duration maxDuration;

  /// Longest single line, and longest single event, accepted.
  final int maxLineChars;

  /// Longest answer text accepted.
  final int maxAnswerChars;

  const ChatStreamRequest({
    required this.uri,
    required this.headers,
    required this.body,
    this.cancel,
    this.headerTimeout = const Duration(minutes: 5),
    this.stallTimeout = const Duration(seconds: 45),
    this.maxDuration = const Duration(minutes: 30),
    this.maxLineChars = defaultMaxStreamLineChars,
    this.maxAnswerChars = defaultMaxStreamAnswerChars,
  });
}

/// Open a streamed chat turn and emit its events.
///
/// Errors are [SonderException]s: a non-2xx before the stream (the JSON
/// envelope path), an `object: error` frame, a stall, a connection that
/// closed before `[DONE]` (`STREAM_INTERRUPTED`), or a cancel (`CANCELLED`).
/// The client is closed when the stream ends for any reason.
///
/// [onConnectError] is called with a failure that happened before the
/// response headers; it may return a replacement request (the local
/// fallback) or null to report the error.
Stream<ChatStreamEvent> openChatStream(
  ChatStreamRequest request, {
  ChatStreamRequest? Function(Object error)? onConnectError,
}) {
  late StreamController<ChatStreamEvent> controller;
  NoRedirectClient? client;
  StreamSubscription<String>? lines;
  Timer? timer;
  Timer? deadline;
  void Function()? unregister;
  var finished = false;

  void finish([Object? error]) {
    if (finished) return;
    finished = true;
    timer?.cancel();
    deadline?.cancel();
    unregister?.call();
    lines?.cancel();
    client?.close();
    if (error != null) controller.addError(error);
    controller.close();
  }

  void arm(Duration duration, SonderException Function() onFire) {
    timer?.cancel();
    timer = Timer(duration, () => finish(onFire()));
  }

  Future<void> start(ChatStreamRequest current,
      {bool allowFallback = true}) async {
    client?.close();
    client = NoRedirectClient(http.Client());
    unregister?.call();
    unregister =
        current.cancel?.onCancel(() => finish(SonderException.cancelled()));
    if (finished) return;
    arm(
      current.headerTimeout,
      () => SonderException.transport(
        TimeoutException('no response headers', current.headerTimeout),
        current.uri.origin,
      ),
    );
    final http.StreamedResponse response;
    try {
      final req = http.Request('POST', current.uri)
        ..headers.addAll(current.headers)
        ..headers['Accept'] = 'text/event-stream'
        ..body = current.body;
      response = await client!.send(req);
    } catch (error) {
      if (finished) return;
      final replacement = allowFallback ? onConnectError?.call(error) : null;
      if (replacement != null) {
        await start(replacement, allowFallback: false);
        return;
      }
      finish(SonderException.transport(error, current.uri.origin));
      return;
    }
    if (finished) return;
    final headers = response.headers;
    if (response.statusCode < 200 || response.statusCode >= 300) {
      try {
        final bytes = await _readAtMost(response.stream, _maxBodyBytes);
        finish(responseException(
          response,
          httpStatusFallback(response.statusCode),
          bodyBytes: bytes,
        ));
      } catch (error) {
        finish(SonderException.transport(error, current.uri.origin));
      }
      return;
    }
    controller.add(ChatStreamOpened(headers));
    final contentType = (headers['content-type'] ?? '').toLowerCase();
    if (!contentType.contains('text/event-stream')) {
      // The server answered without streaming (older build, or a route that
      // ignores `stream`): the body is one completion object.
      try {
        final bytes = await _readAtMost(response.stream, _maxBodyBytes);
        if (finished) return;
        final obj = jsonDecode(utf8.decode(bytes));
        if (obj is! Map) throw const FormatException('not an object');
        final completion = Map<String, dynamic>.from(obj);
        final choices = completion['choices'];
        if (choices is! List || choices.isEmpty || choices.first is! Map) {
          throw SonderException('Empty response from server.');
        }
        final choice = Map<String, dynamic>.from(choices.first as Map);
        final message = choice['message'];
        final content =
            message is Map ? message['content']?.toString() ?? '' : '';
        if (message is Map &&
            (completion['sonder_reasoning']?.toString().trim() ?? '').isEmpty) {
          final fallbackReasoning = message['reasoning_content'] is String &&
                  (message['reasoning_content'] as String).trim().isNotEmpty
              ? message['reasoning_content'] as String
              : (message['reasoning'] is String &&
                      (message['reasoning'] as String).trim().isNotEmpty
                  ? message['reasoning'] as String
                  : '');
          if (fallbackReasoning.isNotEmpty) {
            completion['sonder_reasoning'] = fallbackReasoning;
          }
        }
        if (content.isNotEmpty) {
          controller.add(ChatStreamDelta(content, content));
        }
        controller.add(ChatStreamDone(chatReplyFrom(
          content: content,
          completion: completion,
          headers: headers,
          finishReason: choice['finish_reason']?.toString() ?? '',
        )));
        finish();
      } on SonderException catch (error) {
        finish(error);
      } on FormatException {
        finish(SonderException('Could not parse server response.'));
      } catch (error) {
        finish(SonderException.transport(error, current.uri.origin));
      }
      return;
    }

    final parser = SseFrameParser(maxFrameChars: current.maxLineChars);
    final acc = ChatStreamAccumulator(maxAnswerChars: current.maxAnswerChars);
    SonderException stalled() => SonderException(
          'The server stopped sending for ${current.stallTimeout.inSeconds} s, '
          'so the answer was abandoned.',
          code: SonderException.stalledCode,
          retryable: true,
        );
    arm(current.stallTimeout, stalled);

    void handle(SseFrame frame) {
      if (finished) return;
      if (frame.comment) {
        final status = frame.status;
        controller.add(status == null
            ? const ChatStreamKeepAlive()
            : ChatStreamStatus(status));
        return;
      }
      if (frame.isDone) {
        controller.add(ChatStreamDone(acc.reply(headers: headers)));
        finish();
        return;
      }
      final Object? decoded;
      try {
        decoded = jsonDecode(frame.data);
      } catch (_) {
        return; // A malformed frame is skipped, not fatal.
      }
      if (decoded is! Map) return;
      try {
        final fragment = acc.apply(Map<String, dynamic>.from(decoded));
        final telemetry = acc.lastTelemetry;
        if (telemetry != null) controller.add(telemetry);
        final reasoningFragment = acc.lastReasoningFragment;
        if (reasoningFragment.isNotEmpty) {
          controller
              .add(ChatStreamReasoningDelta(reasoningFragment, acc.reasoning));
        }
        for (final tcDelta in acc.lastToolCallDeltas) {
          controller.add(tcDelta);
        }
        final toolEvent = acc.lastToolEvent;
        if (toolEvent != null) {
          controller.add(toolEvent);
        }
        if (fragment.isNotEmpty) {
          controller.add(ChatStreamDelta(fragment, acc.text));
        }
      } on SonderException catch (error) {
        finish(error);
      }
    }

    lines = response.stream
        .transform(utf8.decoder)
        .transform(_LineLengthGuard(current.maxLineChars))
        .transform(const LineSplitter())
        .listen(
      (line) {
        if (finished) return;
        arm(current.stallTimeout, stalled);
        final List<SseFrame> frames;
        try {
          frames = parser.addLine(line);
        } on SonderException catch (error) {
          finish(error);
          return;
        }
        for (final frame in frames) {
          handle(frame);
        }
      },
      onError: (Object error) {
        if (error is SonderException) {
          finish(error); // A bound was exceeded.
          return;
        }
        finish(SonderException(
          'The connection dropped before the answer finished.',
          cause: error,
          code: 'STREAM_INTERRUPTED',
          retryable: true,
        ));
      },
      onDone: () {
        for (final frame in parser.close()) {
          handle(frame);
        }
        finish(SonderException(
          'The connection closed before the answer finished.',
          code: 'STREAM_INTERRUPTED',
          retryable: true,
        ));
      },
      cancelOnError: true,
    );
  }

  controller = StreamController<ChatStreamEvent>(
    onListen: () {
      if (request.cancel?.isCancelled == true) {
        finish(SonderException.cancelled());
        return;
      }
      deadline = Timer(
        request.maxDuration,
        () => finish(SonderException(
          'The answer took longer than ${request.maxDuration.inMinutes} min, '
          'so it was abandoned. Long jobs belong in a work run.',
          code: SonderException.timeoutCode,
          retryable: true,
        )),
      );
      unawaited(start(request));
    },
    onCancel: () => finish(),
  );
  return controller.stream;
}
