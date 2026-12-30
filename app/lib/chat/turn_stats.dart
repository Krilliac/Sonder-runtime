/// Only numeric evidence crosses the telemetry boundary. A zero from a
/// provider is different from a missing count. Never deserialize local
/// estimate flags, model selectors or arbitrary fields from a provider.
int? metricCount(Object? value) =>
    value is int && value >= 0 && value <= 0x7fffffff ? value : null;

int? metricMilliseconds(Object? value) =>
    value is num && value >= 0 && value <= 0x7fffffff ? value.round() : null;

double? _metric(Object? value) =>
    value is num && value > 0 && value <= 0x7fffffff ? value.toDouble() : null;

String _selector(Object? value) =>
    value is String && RegExp(r'^[a-zA-Z0-9_./:+-]{1,128}$').hasMatch(value)
        ? value
        : '';

class TurnStats {
  final int? promptTokens;
  final int? outputTokens;
  final int? cachedTokens;
  final int? promptProcessed;
  final bool readingPrompt;
  final double? promptMs;
  final double? decodeMs;
  final double? promptRate;
  final double? decodeRate;
  final int? ttftMs;
  final int? loadMs;

  /// Client elapsed time. Server elapsed time stays on the original receipt.
  final int elapsedMs;

  /// Sum of reported call durations, which may overlap in wall time.
  final int? toolMs;
  final int? toolCount;
  final bool promptEstimated;
  final bool outputEstimated;
  final bool rateEstimated;
  final bool ttftEstimated;
  final String requestedModel;

  const TurnStats({
    this.promptTokens,
    this.outputTokens,
    this.cachedTokens,
    this.promptProcessed,
    this.readingPrompt = false,
    this.promptMs,
    this.decodeMs,
    this.promptRate,
    this.decodeRate,
    this.ttftMs,
    this.loadMs,
    this.elapsedMs = 0,
    this.toolMs,
    this.toolCount,
    this.promptEstimated = false,
    this.outputEstimated = false,
    this.rateEstimated = false,
    this.ttftEstimated = false,
    this.requestedModel = '',
  });

  bool get hasMeasurements =>
      promptTokens != null ||
      outputTokens != null ||
      cachedTokens != null ||
      promptProcessed != null ||
      promptMs != null ||
      decodeMs != null ||
      promptRate != null ||
      decodeRate != null ||
      ttftMs != null ||
      loadMs != null;

  /// A single provider snapshot. Never divide by request elapsed time:
  /// admission, model loading, tools and prompt evaluation are not decode.
  factory TurnStats.fromTelemetry(Map sample, {int? firstTokenMs}) {
    final prompt = metricCount(sample['prompt_tokens']);
    final output = metricCount(sample['output_tokens']);
    final cache = metricCount(sample['prompt_cached_tokens']);
    final cached =
        prompt != null && cache != null && cache > prompt ? null : cache;
    final processed = metricCount(sample['prompt_processed_tokens']);
    final uncached = metricCount(sample['prompt_uncached_tokens']);
    final done = processed == null ? null : processed + (cached ?? 0);
    final promptMs = _metric(sample['prompt_eval_ms']);
    final decodeMs = _metric(sample['eval_ms']);
    double? rate(int? count, double? ms) =>
        count != null && count > 0 && ms != null
            ? _metric(1000 * count / ms)
            : null;
    return TurnStats(
      promptTokens: prompt,
      outputTokens: output,
      cachedTokens: cached,
      promptProcessed:
          done != null && prompt != null && done > prompt ? null : done,
      readingPrompt: processed != null &&
          (output == null || output == 0) &&
          (uncached == null || processed < uncached) &&
          (prompt == null || done! < prompt),
      promptMs: promptMs,
      decodeMs: decodeMs,
      promptRate: _metric(sample['prompt_tokens_per_second']) ??
          rate(processed ?? uncached, promptMs),
      decodeRate:
          _metric(sample['output_tokens_per_second']) ?? rate(output, decodeMs),
      ttftMs: metricMilliseconds(sample['ttft_ms']) ?? firstTokenMs,
      loadMs: metricMilliseconds(sample['load_ms']),
    );
  }

  Map<String, Object> toJson() => {
        'elapsed_ms': elapsedMs,
        if (requestedModel.isNotEmpty)
          'requested_model': _selector(requestedModel),
        if (promptTokens != null) 'prompt_tokens': promptTokens!,
        if (outputTokens != null) 'output_tokens': outputTokens!,
        if (cachedTokens != null) 'cached_tokens': cachedTokens!,
        if (promptProcessed != null) 'prompt_processed': promptProcessed!,
        if (promptMs != null) 'prompt_ms': promptMs!,
        if (decodeMs != null) 'decode_ms': decodeMs!,
        if (promptRate != null) 'prompt_rate': promptRate!,
        if (decodeRate != null) 'decode_rate': decodeRate!,
        if (ttftMs != null) 'ttft_ms': ttftMs!,
        if (loadMs != null) 'load_ms': loadMs!,
        if (toolMs != null) 'tool_ms': toolMs!,
        if (toolCount != null) 'tool_count': toolCount!,
        if (promptEstimated) 'prompt_estimated': true,
        if (outputEstimated) 'output_estimated': true,
        if (rateEstimated) 'rate_estimated': true,
        if (ttftEstimated) 'ttft_estimated': true,
      };

  static TurnStats? fromJson(Object? data) {
    if (data is! Map) return null;
    final elapsed = metricCount(data['elapsed_ms']);
    if (elapsed == null) return null;
    return TurnStats(
      elapsedMs: elapsed,
      requestedModel: _selector(data['requested_model']),
      promptTokens: metricCount(data['prompt_tokens']),
      outputTokens: metricCount(data['output_tokens']),
      cachedTokens: metricCount(data['cached_tokens']),
      promptProcessed: metricCount(data['prompt_processed']),
      promptMs: _metric(data['prompt_ms']),
      decodeMs: _metric(data['decode_ms']),
      promptRate: _metric(data['prompt_rate']),
      decodeRate: _metric(data['decode_rate']),
      ttftMs: metricCount(data['ttft_ms']),
      loadMs: metricCount(data['load_ms']),
      toolMs: metricCount(data['tool_ms']),
      toolCount: metricCount(data['tool_count']),
      promptEstimated: data['prompt_estimated'] == true,
      outputEstimated: data['output_estimated'] == true,
      rateEstimated: data['rate_estimated'] == true,
      ttftEstimated: data['ttft_estimated'] == true,
    );
  }
}

/// Created inside send(), discarded with its stream subscription. No answer,
/// prompt, tool arguments or reasoning are retained here.
class TurnMeter {
  final int estimatedPrompt;
  final String requestedModel;
  TurnMeter(this.estimatedPrompt, String model)
      : requestedModel = _selector(model);

  TurnStats? _provider;
  int _sequence = 0;
  int? _firstMs;
  int? _lastMs;
  int _firstChars = 0;
  int _chars = 0;
  final _tools = <String, int?>{};
  int? _toolMs;

  // A call can emit many state changes. Its first measured duration
  // contributes once, even if completion arrives before a running frame.
  void tool(String id, int? duration) {
    if (id.isEmpty || _tools[id] != null) return;
    final ms = metricCount(duration);
    _tools[id] = ms;
    if (ms != null) _toolMs = (_toolMs ?? 0) + ms;
  }

  bool observe(TurnStats sample, int sequence) {
    if (sequence <= _sequence) return false;
    _sequence = sequence;
    _provider = sample;
    return true;
  }

  void answer(int visibleChars, int nowMs) {
    if (visibleChars <= _chars) return;
    if (_firstMs == null) {
      _firstMs = nowMs;
      _firstChars = visibleChars;
    }
    _lastMs = nowMs;
    _chars = visibleChars;
  }

  TurnStats snapshot(
    int elapsedMs, {
    bool finished = false,
    TurnStats? confirmed,
    int? answerChars,
    bool allowStreamTiming = true,
    int? toolCount,
  }) {
    final sample = finished ? confirmed : _provider;
    final chars = answerChars ?? _chars;
    final estimatedOutput = chars > 0 ? (chars + 3) ~/ 4 : null;
    // A prefill frame can explicitly report zero output and be the only
    // sample until completion. Real text supersedes that initial zero.
    final measuredOutput =
        !finished && chars > 0 && sample?.outputTokens == 0
            ? null
            : sample?.outputTokens;
    final output = measuredOutput ?? estimatedOutput;
    // Delivery rate over observed text only, excluding the initial burst.
    // A buffered, one-shot or revised answer has no such interval.
    final span = (_lastMs ?? 0) - (_firstMs ?? 0);
    final localRate = allowStreamTiming && span >= 250 && _chars > _firstChars
        ? (_chars - _firstChars) * 250.0 / span
        : null;
    final first = allowStreamTiming ? _firstMs : null;
    return TurnStats(
      requestedModel: requestedModel,
      elapsedMs: elapsedMs,
      promptTokens: sample?.promptTokens ?? estimatedPrompt,
      promptEstimated: sample?.promptTokens == null,
      outputTokens: output,
      outputEstimated: measuredOutput == null && output != null,
      cachedTokens: sample?.cachedTokens,
      promptProcessed: sample?.promptProcessed,
      readingPrompt: !finished && _chars == 0 && sample?.readingPrompt == true,
      promptMs: sample?.promptMs,
      decodeMs: sample?.decodeMs,
      promptRate: sample?.promptRate,
      decodeRate: sample?.decodeRate ?? localRate,
      rateEstimated: sample?.decodeRate == null && localRate != null,
      ttftMs: sample?.ttftMs ?? first,
      ttftEstimated: sample?.ttftMs == null && first != null,
      loadMs: sample?.loadMs,
      toolCount: _tools.isEmpty ? toolCount : _tools.length,
      toolMs: _toolMs,
    );
  }
}
