/// Chat reply DTO and the completion-to-reply mapping shared by the JSON and
/// streaming paths.
library;

import '../chat/turn_stats.dart';
import '../models.dart';

/// One assistant turn: the answer, plus the model's reasoning when the
/// deployment exposes it. [reasoning] is empty in the normal case.
class ChatReply {
  final String text;
  final String reasoning;
  final ChatResponseMetadata? metadata;
  final TurnStats? stats;
  final bool allowStreamTiming;

  /// Length of a locally added route warning, never part of model output.
  final int localNoticeChars;

  const ChatReply({
    required this.text,
    this.reasoning = '',
    this.metadata,
    this.stats,
    this.allowStreamTiming = true,
    this.localNoticeChars = 0,
  });

  bool get hasReasoning => reasoning.trim().isNotEmpty;

  /// The work run still producing this answer, or empty when [text] is the
  /// answer. While non-empty, [text] is a neutral placeholder, never the
  /// server's raw `GET /v1/work-runs/…` instructions.
  String get pendingWorkRunId =>
      metadata?.workRunning == true ? metadata!.workRunId : '';

  /// The refusal carried by this turn, or null.
  ChatRefusal? get refusal => metadata?.refusal;
}

Map<String, dynamic> _map(Object? value) =>
    value is Map ? Map<String, dynamic>.from(value) : const <String, dynamic>{};

/// Sonder Inference can explicitly mark synthetic, estimated counts.
/// The marker may arrive before the usage-only frame.
bool syntheticUsage(Map frame) {
  bool flagged(Object? value) =>
      value is Map &&
      (value['token_counts_from_backend'] == false ||
          value['synthetic'] == true);
  final usage = frame['usage'];
  final receipt = frame['sonder_receipt'];
  return (receipt is Map && receipt['usage_estimated'] == true) ||
      flagged(frame) ||
      flagged(frame['sonder']) ||
      flagged(usage) ||
      (usage is Map && flagged(usage['sonder']));
}

/// Neutral text shown in place of the server's pending-run instructions.
String workRunPlaceholder(String runId) =>
    'Work is still running on the server (work run $runId). '
    'The answer will appear here when it finishes.';

/// Build the metadata for one completion.
///
/// [completion] is the final JSON object (non-stream) or a merge of the
/// finish/usage chunks (stream). [headers] supplies `x-sonder-*` fallbacks.
ChatResponseMetadata chatMetadataFrom(
  Map<String, dynamic> completion, {
  Map<String, String> headers = const {},
  String finishReason = '',
  String content = '',
}) {
  final receipt = _map(completion['sonder_receipt']);
  // The old receipt line requires complete totals. A partial response
  // still has its prompt evidence in the individual statistics fields.
  final usage = syntheticUsage(completion) ||
          receipt['output_usage_incomplete'] == true ||
          completion['output_usage_incomplete'] == true
      ? const <String, dynamic>{}
      : _map(completion['usage']);
  final activity = _map(completion['sonder_activity']);
  final work = _map(receipt['chat_work']);
  final headerElapsed = int.tryParse(headers['x-sonder-elapsed-ms'] ?? '');
  final refusalJson = receipt['refusal'] is Map
      ? _map(receipt['refusal'])
      : ChatRefusal.fromText(content)?.toJson();
  return ChatResponseMetadata.fromJson({
    'completion_id': completion['id'],
    'request_id': receipt['request_id'] ?? headers['x-sonder-correlation-id'],
    'model': receipt['model'] ?? completion['model'],
    'tier': receipt['tier'],
    'finish_reason': finishReason,
    'status': activity['status'],
    'cache': receipt['cache'],
    'elapsed_ms': receipt['elapsed_ms'] ??
        completion['sonder_elapsed_ms'] ??
        headerElapsed,
    'prompt_tokens': usage['prompt_tokens'],
    'completion_tokens': usage['completion_tokens'],
    'total_tokens': usage['total_tokens'],
    'model_calls': activity['model_calls'],
    'tool_calls': activity['tool_calls'],
    'work_run_id': work['work_run_id'],
    'work_status': work['status'],
    'acknowledgement': work['acknowledgement'],
    'overflow': receipt['overflow'],
    'execution_route': receipt['execution_route'],
    'agent_lane': receipt['agent_lane'],
    'orchestration': receipt['orchestration'],
    if (receipt['client_tool_handoff'] != null)
      'client_tool_handoff': receipt['client_tool_handoff'],
    if (refusalJson != null) 'refusal': refusalJson,
  });
}

/// Assemble a [ChatReply] from answer text and its completion metadata.
ChatReply chatReplyFrom({
  required String content,
  required Map<String, dynamic> completion,
  Map<String, String> headers = const {},
  String finishReason = '',
  String warning = '',
  bool streamed = false,
}) {
  final reply = content.trimRight();
  final reasoning = completion['sonder_reasoning']?.toString().trim() ?? '';
  final metadata = chatMetadataFrom(
    completion,
    headers: headers,
    finishReason: finishReason,
    content: reply,
  );
  final text = metadata.workRunning
      ? (metadata.acknowledgement.isNotEmpty
          ? metadata.acknowledgement
          : workRunPlaceholder(metadata.workRunId))
      : reply;
  final receipt = _map(completion['sonder_receipt']);
  final live = _map(receipt['live_stream']);
  final runtime = completion.containsKey('sonder_receipt') ||
      completion.containsKey('sonder_activity') ||
      completion.containsKey('sonder_elapsed_ms');
  // Legacy Runtime usage can include estimates or multiple model calls.
  // Only the selected generation's receipt confirms its live samples.
  // A direct OpenAI-compatible completion reports usage for this request.
  final usage = _map(completion['usage']);
  final cached = _map(usage['prompt_tokens_details'])['cached_tokens'];
  final reported = runtime
      ? _map(receipt['telemetry'])
      : {
          ..._map(completion['sonder_telemetry']),
          if (usage['prompt_tokens'] != null)
            'prompt_tokens': usage['prompt_tokens'],
          if (usage['completion_tokens'] != null)
            'output_tokens': usage['completion_tokens'],
          if (cached != null) 'prompt_cached_tokens': cached,
        };
  final revised = live['revised'] == true;
  return ChatReply(
    text: warning.isEmpty ? text : '$warning\n\n$text',
    localNoticeChars: warning.isEmpty ? 0 : warning.length + 2,
    reasoning: reasoning,
    metadata: metadata.isEmpty ? null : metadata,
    stats: revised || syntheticUsage(completion)
        ? null
        : TurnStats.fromTelemetry(reported,
            firstTokenMs: metricMilliseconds(live['ttft_ms'])),
    allowStreamTiming: streamed && !revised && (!runtime || live.isNotEmpty),
  );
}
