import 'chat/turn_stats.dart';

/// Core data model for a single chat turn.
enum Role { user, assistant, system }

String _boundedMetadataText(Object? value, [int limit = 256]) {
  final text = value?.toString().trim() ?? '';
  if (text.length <= limit) return text;
  return '${text.substring(0, limit)}...';
}

int _metadataCount(Object? value) {
  if (value is int) return value < 0 ? 0 : value;
  final parsed = int.tryParse(value?.toString() ?? '') ?? 0;
  return parsed < 0 ? 0 : parsed;
}

/// Privacy-safe response evidence returned alongside an OpenAI-compatible turn.
///
/// Sonder's HTTP API keeps request receipts, token counts and aggregate activity
/// outside assistant content so replaying a chat does not feed diagnostics back
/// to the model. The app follows the same contract: this record is persisted for
/// local history and display, but [ChatMessage.toWire] never serializes it.
class ChatResponseMetadata {
  final String completionId;
  final String requestId;
  final String model;
  final String tier;
  final String finishReason;
  final String status;
  final String cache;
  final int elapsedMs;
  final int promptTokens;
  final int completionTokens;
  final int totalTokens;
  final int modelCalls;
  final int toolCalls;

  /// `sonder_receipt.chat_work.work_run_id`: the routed work run behind this
  /// turn, or empty. With [workStatus] `running` the answer is not in the
  /// reply yet; fetch it with `WorkRunsApi.get`.
  final String workRunId;

  /// `sonder_receipt.chat_work.status` (`running`, `returned`, `refused`,
  /// `cancelled`, `budget_exceeded`, `interrupted`, `failed`, `unknown`).
  final String workStatus;

  /// Deterministic acknowledgement shown before a routed work run continues.
  final String acknowledgement;

  /// A permission-gate refusal carried by this turn, or null.
  final ChatRefusal? refusal;

  /// `sonder_receipt.overflow`: the long-context overflow decision for this
  /// turn (switched to the overflow model, or stayed), or null.
  final RouteOverflow? overflow;

  /// `sonder_receipt.execution_route`: the difficulty-to-execution-mode routing
  /// decision for this turn (single, ensemble, fanout, or agent), or null.
  final ExecutionRoute? executionRoute;

  final AgentLaneReceipt? agentLane;
  final OrchestrationReceipt? orchestration;
  final List<ClientToolHandoff> clientToolHandoffs;

  const ChatResponseMetadata({
    this.completionId = '',
    this.requestId = '',
    this.model = '',
    this.tier = '',
    this.finishReason = '',
    this.status = '',
    this.cache = '',
    this.elapsedMs = 0,
    this.promptTokens = 0,
    this.completionTokens = 0,
    this.totalTokens = 0,
    this.modelCalls = 0,
    this.toolCalls = 0,
    this.workRunId = '',
    this.workStatus = '',
    this.acknowledgement = '',
    this.refusal,
    this.overflow,
    this.executionRoute,
    this.agentLane,
    this.orchestration,
    this.clientToolHandoffs = const [],
  });

  /// True while the answer is still being produced by a work run.
  bool get workRunning => workRunId.isNotEmpty && workStatus == 'running';

  factory ChatResponseMetadata.fromJson(Map<String, dynamic> json) =>
      ChatResponseMetadata(
        completionId: _boundedMetadataText(json['completion_id']),
        requestId: _boundedMetadataText(json['request_id']),
        model: _boundedMetadataText(json['model']),
        tier: _boundedMetadataText(json['tier']),
        finishReason: _boundedMetadataText(json['finish_reason'], 64),
        status: _boundedMetadataText(json['status'], 64),
        cache: _boundedMetadataText(json['cache'], 16),
        elapsedMs: _metadataCount(json['elapsed_ms']),
        promptTokens: _metadataCount(json['prompt_tokens']),
        completionTokens: _metadataCount(json['completion_tokens']),
        totalTokens: _metadataCount(json['total_tokens']),
        modelCalls: _metadataCount(json['model_calls']),
        toolCalls: _metadataCount(json['tool_calls']),
        workRunId: _workRunIdOrEmpty(json['work_run_id']),
        workStatus: _boundedMetadataText(json['work_status'], 32),
        acknowledgement: _boundedMetadataText(json['acknowledgement'], 2000),
        refusal: json['refusal'] is Map
            ? ChatRefusal.fromJson(
                Map<String, dynamic>.from(json['refusal'] as Map),
              )
            : null,
        overflow: RouteOverflow.fromJson(json['overflow']),
        executionRoute: ExecutionRoute.fromJson(json['execution_route']),
        agentLane: json['agent_lane'] is Map
            ? AgentLaneReceipt.fromJson(
                Map<String, dynamic>.from(json['agent_lane'] as Map),
              )
            : null,
        orchestration: json['orchestration'] is Map
            ? OrchestrationReceipt.fromJson(
                Map<String, dynamic>.from(json['orchestration'] as Map),
              )
            : null,
        clientToolHandoffs: ClientToolHandoff.listFromJson(
          json['client_tool_handoff'] ??
              json['client_tool_handoffs'] ??
              (json['receipt'] is Map
                  ? (json['receipt'] as Map)['client_tool_handoff']
                  : null),
        ),
      );

  /// A copy with the work-run fields replaced (after a refresh or cancel).
  ChatResponseMetadata withWork({
    String? workRunId,
    String? workStatus,
    String? status,
    ChatRefusal? refusal,
  }) =>
      ChatResponseMetadata(
        completionId: completionId,
        requestId: requestId,
        model: model,
        tier: tier,
        finishReason: finishReason,
        status: status ?? this.status,
        cache: cache,
        elapsedMs: elapsedMs,
        promptTokens: promptTokens,
        completionTokens: completionTokens,
        totalTokens: totalTokens,
        modelCalls: modelCalls,
        toolCalls: toolCalls,
        workRunId: workRunId ?? this.workRunId,
        workStatus: workStatus ?? this.workStatus,
        acknowledgement: acknowledgement,
        refusal: refusal ?? this.refusal,
        overflow: overflow,
        executionRoute: executionRoute,
        agentLane: agentLane,
        orchestration: orchestration,
        clientToolHandoffs: clientToolHandoffs,
      );

  bool get isEmpty =>
      completionId.isEmpty &&
      requestId.isEmpty &&
      model.isEmpty &&
      tier.isEmpty &&
      finishReason.isEmpty &&
      status.isEmpty &&
      cache.isEmpty &&
      elapsedMs == 0 &&
      promptTokens == 0 &&
      completionTokens == 0 &&
      totalTokens == 0 &&
      modelCalls == 0 &&
      toolCalls == 0 &&
      workRunId.isEmpty &&
      workStatus.isEmpty &&
      acknowledgement.isEmpty &&
      refusal == null &&
      overflow == null &&
      executionRoute == null &&
      agentLane == null &&
      orchestration == null &&
      clientToolHandoffs.isEmpty;

  Map<String, Object> toJson() => {
        'completion_id': completionId,
        'request_id': requestId,
        'model': model,
        'tier': tier,
        'finish_reason': finishReason,
        'status': status,
        'cache': cache,
        'elapsed_ms': elapsedMs,
        'prompt_tokens': promptTokens,
        'completion_tokens': completionTokens,
        'total_tokens': totalTokens,
        'model_calls': modelCalls,
        'tool_calls': toolCalls,
        if (workRunId.isNotEmpty) 'work_run_id': workRunId,
        if (workStatus.isNotEmpty) 'work_status': workStatus,
        if (acknowledgement.isNotEmpty) 'acknowledgement': acknowledgement,
        if (refusal != null) 'refusal': refusal!.toJson(),
        if (overflow != null) 'overflow': overflow!.toJson(),
        if (executionRoute != null) 'execution_route': executionRoute!.toJson(),
        if (agentLane != null) 'agent_lane': agentLane!.toJson(),
        if (orchestration != null) 'orchestration': orchestration!.toJson(),
        if (clientToolHandoffs.isNotEmpty)
          'client_tool_handoffs':
              clientToolHandoffs.map((h) => h.toJson()).toList(),
      };

  /// Compact, content-free evidence suitable for a collapsed diagnostics row.
  String get diagnosticText {
    final lines = <String>[];
    if (status.isNotEmpty) lines.add('status: $status');
    if (requestId.isNotEmpty) lines.add('request: $requestId');
    if (completionId.isNotEmpty) lines.add('completion: $completionId');
    if (model.isNotEmpty) lines.add('model: $model');
    if (tier.isNotEmpty) lines.add('tier: $tier');
    if (finishReason.isNotEmpty) lines.add('finish: $finishReason');
    if (elapsedMs > 0) lines.add('elapsed: ${elapsedMs}ms');
    if (totalTokens > 0 || promptTokens > 0 || completionTokens > 0) {
      lines.add(
        'tokens: $totalTokens total ($promptTokens prompt, '
        '$completionTokens completion)',
      );
    }
    if (modelCalls > 0 || toolCalls > 0) {
      lines.add('calls: $modelCalls model, $toolCalls tool');
    }
    if (cache.isNotEmpty) {
      lines.add(cache == 'hit' ? 'cache: hit (replayed)' : 'cache: $cache');
    }
    if (workRunId.isNotEmpty) {
      lines.add(
          'work run: $workRunId${workStatus.isEmpty ? '' : ' ($workStatus)'}');
    }
    if (refusal?.callId.isNotEmpty == true) {
      lines.add('refused call: ${refusal!.callId}');
    }
    if (overflow != null) lines.add(overflow!.notice);
    if (executionRoute != null) lines.add(executionRoute!.diagnosticLine);
    return lines.join('\n');
  }
}

class AgentLaneReceipt {
  final String laneId;
  final String folder;
  final String status;
  const AgentLaneReceipt({
    required this.laneId,
    required this.folder,
    this.status = '',
  });
  factory AgentLaneReceipt.fromJson(Map<String, dynamic> json) =>
      AgentLaneReceipt(
        laneId: _boundedMetadataText(json['lane_id'], 128),
        folder: _boundedMetadataText(json['folder'], 1024),
        status: _boundedMetadataText(json['status'], 32),
      );
  Map<String, Object> toJson() => {
        'lane_id': laneId,
        'folder': folder,
        if (status.isNotEmpty) 'status': status,
      };
}

class OrchestrationChoice {
  final String label;
  final String command;
  const OrchestrationChoice({required this.label, required this.command});
  factory OrchestrationChoice.fromJson(Map<String, dynamic> json) =>
      OrchestrationChoice(
        label: _boundedMetadataText(json['label'], 128),
        // A command is actionable data. Never turn a truncated task into a
        // different request; omit oversized actions instead.
        command: json['command'] is String && (json['command'] as String).length <= 32768
            ? json['command'] as String : '',
      );
  Map<String, Object> toJson() => {'label': label, 'command': command};
}

class OrchestrationReceipt {
  final String task;
  final int workerSlots;
  final int fleetAgents;
  final int delegateAgents;
  final List<OrchestrationChoice> choices;
  const OrchestrationReceipt({
    this.task = '',
    this.workerSlots = 0,
    this.fleetAgents = 0,
    this.delegateAgents = 0,
    this.choices = const [],
  });
  factory OrchestrationReceipt.fromJson(Map<String, dynamic> json) =>
      OrchestrationReceipt(
        task: _boundedMetadataText(json['task'], 1024),
        workerSlots: _metadataCount(json['worker_slots']),
        fleetAgents: _metadataCount(json['fleet_agents']),
        delegateAgents: _metadataCount(json['delegate_agents']),
        choices: (json['choices'] as List? ?? const [])
            .whereType<Map>()
            .map(
              (e) => OrchestrationChoice.fromJson(Map<String, dynamic>.from(e)),
            )
            .where((e) => e.command.isNotEmpty)
            .take(8)
            .toList(growable: false),
      );
  Map<String, Object> toJson() => {
        'task': task,
        'worker_slots': workerSlots,
        'fleet_agents': fleetAgents,
        'delegate_agents': delegateAgents,
        'choices': choices.map((e) => e.toJson()).toList(),
      };
}

/// The long-context overflow decision the server made for one turn.
///
/// Read from `sonder_receipt.overflow`: [status] is `switched` (the turn ran
/// on the overflow model) or `unavailable` (it stayed on its route), and
/// [notice] is the server's one-line statement, rendered as sent.
class RouteOverflow {
  final String status;
  final String notice;

  const RouteOverflow({required this.status, required this.notice});

  bool get switched => status == 'switched';

  /// Null unless [value] is a receipt entry with a status and a notice.
  static RouteOverflow? fromJson(Object? value) {
    if (value is! Map) return null;
    final status = _boundedMetadataText(value['status'], 32);
    final notice = _boundedMetadataText(value['notice'], 300);
    if (status.isEmpty || notice.isEmpty) return null;
    return RouteOverflow(status: status, notice: notice);
  }

  Map<String, Object> toJson() => {'status': status, 'notice': notice};
}

/// The difficulty-to-execution-mode routing decision for one assistant turn.
///
/// Read from `sonder_receipt.execution_route` (PR #881): names the chosen
/// execution [mode] (`single`, `ensemble`, `fanout`, `agent`), prompt
/// difficulty [band] (`quick`, `standard`, `hard`, `multi_scope`), normalized
/// [difficultyScore] (`0.0..1.0`), [recommendedTiers], whether it was
/// [autoSelected], and the deterministic [reason].
class ExecutionRoute {
  final String mode;
  final String band;
  final double? difficultyScore;
  final List<String> recommendedTiers;
  final String ensembleMode;
  final String fanoutScope;
  final bool autoSelected;
  final String reason;
  final List<String> signals;

  const ExecutionRoute({
    required this.mode,
    this.band = '',
    this.difficultyScore,
    this.recommendedTiers = const [],
    this.ensembleMode = '',
    this.fanoutScope = '',
    this.autoSelected = false,
    this.reason = '',
    this.signals = const [],
  });

  static double? _parseScore(Object? value) {
    final double? parsed;
    if (value is num) {
      parsed = value.toDouble();
    } else if (value is String) {
      parsed = double.tryParse(value.trim());
    } else {
      parsed = null;
    }
    if (parsed == null || !parsed.isFinite) return null;
    if (parsed < 0.0) return 0.0;
    if (parsed > 1.0) return 1.0;
    return parsed;
  }

  static List<String> _stringList(Object? value, int maxItems, int maxChars) {
    if (value is! List) return const [];
    return List.unmodifiable(
      value
          .map((e) => _boundedMetadataText(e, maxChars))
          .where((e) => e.isNotEmpty)
          .take(maxItems),
    );
  }

  /// Null unless [value] is a map containing at least a mode or band.
  static ExecutionRoute? fromJson(Object? value) {
    if (value is! Map) return null;
    final mode = _boundedMetadataText(value['mode'], 32).toLowerCase();
    final band = _boundedMetadataText(value['band'], 32).toLowerCase();
    if (mode.isEmpty && band.isEmpty) return null;
    return ExecutionRoute(
      mode: mode,
      band: band,
      difficultyScore: _parseScore(value['difficulty_score']),
      recommendedTiers: _stringList(value['recommended_tiers'], 8, 32)
          .map((t) => t.toLowerCase())
          .toList(growable: false),
      ensembleMode:
          _boundedMetadataText(value['ensemble_mode'], 32).toLowerCase(),
      fanoutScope:
          _boundedMetadataText(value['fanout_scope'], 32).toLowerCase(),
      autoSelected: value['auto_selected'] == true,
      reason: _boundedMetadataText(value['reason'], 512),
      signals: _stringList(value['signals'], 16, 64),
    );
  }

  Map<String, Object> toJson() => {
        'mode': mode,
        if (band.isNotEmpty) 'band': band,
        if (difficultyScore != null) 'difficulty_score': difficultyScore!,
        if (recommendedTiers.isNotEmpty) 'recommended_tiers': recommendedTiers,
        if (ensembleMode.isNotEmpty) 'ensemble_mode': ensembleMode,
        if (fanoutScope.isNotEmpty) 'fanout_scope': fanoutScope,
        'auto_selected': autoSelected,
        if (reason.isNotEmpty) 'reason': reason,
        if (signals.isNotEmpty) 'signals': signals,
      };

  static String _titleCase(String raw) {
    if (raw.isEmpty) return '';
    return raw
        .split(RegExp(r'[_-]+'))
        .where((part) => part.isNotEmpty)
        .map((part) => '${part[0].toUpperCase()}${part.substring(1)}')
        .join(' ');
  }

  String get sourceLabel => autoSelected ? 'Auto' : 'Manual';

  String get bandLabel => switch (band) {
        'quick' => 'Quick',
        'standard' => 'Standard',
        'hard' => 'Hard',
        'multi_scope' => 'Multi-scope',
        _ => _titleCase(band),
      };

  String get modeLabel => switch (mode) {
        'single' => 'Single',
        'ensemble' => 'Ensemble',
        'fanout' => 'Fanout',
        'agent' => 'Agent',
        _ => _titleCase(mode),
      };

  /// Formatted difficulty score (`0.72` or `0.725`), or empty when absent.
  String get scoreText {
    final score = difficultyScore;
    if (score == null) return '';
    final fixed = score.toStringAsFixed(3);
    return fixed.endsWith('0') ? fixed.substring(0, fixed.length - 1) : fixed;
  }

  /// Compact pill text:
  /// - `Auto · Hard · Ensemble (code+reasoning)`
  /// - `Auto · Quick · fast`
  /// - `Manual · Standard · Single (code)`
  String get compactLabel {
    final tiers = recommendedTiers.join('+');
    final String routeSegment;
    if (mode == 'single') {
      if (tiers.isNotEmpty) {
        routeSegment = autoSelected ? tiers : 'Single ($tiers)';
      } else {
        routeSegment = modeLabel;
      }
    } else if (modeLabel.isNotEmpty) {
      routeSegment = tiers.isNotEmpty ? '$modeLabel ($tiers)' : modeLabel;
    } else {
      routeSegment = tiers;
    }
    final parts = <String>[
      sourceLabel,
      if (bandLabel.isNotEmpty) bandLabel,
      if (routeSegment.isNotEmpty) routeSegment,
    ];
    return parts.join(' · ');
  }

  /// Multi-line tooltip content showing difficulty score, reason, and signals.
  String get tooltipText {
    final lines = <String>[
      if (compactLabel.isNotEmpty) compactLabel,
      if (scoreText.isNotEmpty) 'Difficulty score: $scoreText',
      if (reason.isNotEmpty) 'Reason: $reason',
      if (signals.isNotEmpty) 'Signals: ${signals.join(', ')}',
    ];
    return lines.join('\n');
  }

  String get semanticLabel {
    final parts = <String>[
      'Execution route: $compactLabel',
      if (scoreText.isNotEmpty) 'difficulty $scoreText',
      if (reason.isNotEmpty) reason,
    ];
    return parts.join(', ');
  }

  String get diagnosticLine {
    final scorePart = scoreText.isEmpty ? '' : ' (score $scoreText)';
    final reasonPart = reason.isEmpty ? '' : ' — $reason';
    return 'execution route: $compactLabel$scorePart$reasonPart';
  }
}

String _workRunIdOrEmpty(Object? value) {
  final text = value?.toString().trim() ?? '';
  return RegExp(r'^wr-[0-9a-f]{32}$').hasMatch(text) ? text : '';
}

/// A permission gate refused a call in this turn.
///
/// Read from `sonder_receipt.refusal` once the server publishes it (server
/// S1); until then [ChatRefusal.fromText] recognises the refusal wording.
/// [callId] is non-empty only when the call can be approved once.
class ChatRefusal {
  final String callId;
  final String tool;
  final String reason;
  final String risk;

  /// The permission mode that refused the call, as the server reported it.
  final String mode;
  final String modeLabel;
  final List<String> remedies;

  /// False when the receipt's `approve_once` remedy says
  /// `http_available: false` (a local-open server refuses every HTTP
  /// approval). [callId] is kept for the `/approve <id>` console command;
  /// the app must not offer to approve the call itself.
  final bool approveOverHttp;

  const ChatRefusal({
    this.callId = '',
    this.tool = '',
    this.reason = '',
    this.risk = '',
    this.mode = '',
    this.modeLabel = '',
    this.remedies = const [],
    this.approveOverHttp = true,
  });

  // Case-sensitive: the server's gates always write lowercase `refused`,
  // while a model answer that merely opens with "Refused connections …"
  // must not lose its rating chips.
  static final RegExp _refusedPrefix = RegExp(r'^\s*refused(?:[:\s]|$)');

  factory ChatRefusal.fromJson(Map<String, dynamic> json) {
    final id = json['call_id']?.toString().trim() ?? '';
    // `approve_over_http` is this class's own persisted form (toJson keeps
    // remedies only as text); the server's form is the remedy itself.
    var approveOverHttp = json['approve_over_http'] != false;
    if (json['remedies'] is List) {
      for (final r in json['remedies'] as List) {
        if (r is Map &&
            r['kind'] == 'approve_once' &&
            r['http_available'] == false) {
          approveOverHttp = false;
        }
      }
    }
    final remedies = json['remedies'] is List
        ? (json['remedies'] as List)
            .map((r) => _boundedMetadataText(r, 512))
            .where((r) => r.isNotEmpty)
            .take(8)
            .toList(growable: false)
        : const <String>[];
    return ChatRefusal(
      callId: RegExp(r'^[0-9a-f]{8,64}$').hasMatch(id) ? id : '',
      tool: _boundedMetadataText(json['tool'], 128),
      reason: _boundedMetadataText(json['reason'], 1024),
      risk: _boundedMetadataText(json['risk'], 32),
      mode: _boundedMetadataText(json['mode'], 32),
      modeLabel: _boundedMetadataText(json['mode_label'], 32),
      remedies: remedies,
      approveOverHttp: approveOverHttp,
    );
  }

  /// Text fallback for servers without S1: the reply starts with `refused`.
  /// Returns null for any other reply.
  ///
  /// Reply text is model-authored, so it never carries approval authority:
  /// a `/approve <id>` inside it is ignored and [callId] stays empty. Only
  /// the server's structured `sonder_receipt.refusal` can offer "Approve
  /// this call once".
  static ChatRefusal? fromText(String text) {
    if (!_refusedPrefix.hasMatch(text)) return null;
    final firstLine = text.trim().split('\n').first;
    return ChatRefusal(reason: _boundedMetadataText(firstLine, 1024));
  }

  Map<String, Object> toJson() => {
        if (callId.isNotEmpty) 'call_id': callId,
        if (tool.isNotEmpty) 'tool': tool,
        if (reason.isNotEmpty) 'reason': reason,
        if (risk.isNotEmpty) 'risk': risk,
        if (mode.isNotEmpty) 'mode': mode,
        if (modeLabel.isNotEmpty) 'mode_label': modeLabel,
        if (remedies.isNotEmpty) 'remedies': remedies,
        if (!approveOverHttp) 'approve_over_http': false,
      };
}

/// Persisted summary of one tool call on a saved assistant turn.
///
/// What is stored: ids, tool name, state, digest, language/backend/target/
/// risk, ok/denied, a [summary] (the call's preview, or its arguments
/// rendered as `key=value`; up to 1024 chars), the [error] (up to 1024
/// chars) and the start of the [output] (up to 4096 chars of the result or
/// stdout tail). The controller passes summary, error and output through
/// credential redaction (`redactCredentials`, best-effort pattern matching)
/// before they reach this type. Approval tokens, companion argument digests
/// and the raw argument map are never stored.
///
/// A pending approval (`awaiting_client_approval` / `awaiting_approval`)
/// reloads as `expired` because the server-side call may no longer be
/// active.
class ChatToolRun {
  static const String expiredApprovalMessage =
      'Approval expired after reload; rerun the turn to try again.';

  static bool isPendingApprovalState(String state) =>
      state == 'awaiting_client_approval' || state == 'awaiting_approval';

  final String id;
  final String callId;
  final String name;
  final String state;
  final String digest;
  final String summary;
  final String language;
  final String backend;
  final String executionTarget;
  final String risk;
  final bool? ok;
  final bool denied;
  final String error;
  final String output;
  final int? elapsedMs;

  const ChatToolRun({
    required this.id,
    this.callId = '',
    required this.name,
    required this.state,
    this.digest = '',
    this.summary = '',
    this.language = '',
    this.backend = '',
    this.executionTarget = '',
    this.risk = '',
    this.ok,
    this.denied = false,
    this.error = '',
    this.output = '',
    this.elapsedMs,
  });

  Map<String, Object> toJson() => {
        'id': _boundedMetadataText(id, 128),
        if (callId.isNotEmpty) 'call_id': _boundedMetadataText(callId, 64),
        'name': _boundedMetadataText(name, 128),
        'state': _boundedMetadataText(state, 32),
        if (digest.isNotEmpty) 'digest': _boundedMetadataText(digest, 128),
        if (summary.isNotEmpty) 'summary': _boundedMetadataText(summary, 1024),
        if (language.isNotEmpty) 'language': _boundedMetadataText(language, 32),
        if (backend.isNotEmpty) 'backend': _boundedMetadataText(backend, 32),
        if (executionTarget.isNotEmpty)
          'execution_target': _boundedMetadataText(executionTarget, 32),
        if (risk.isNotEmpty) 'risk': _boundedMetadataText(risk, 32),
        if (ok != null) 'ok': ok!,
        if (denied) 'denied': true,
        if (error.isNotEmpty) 'error': _boundedMetadataText(error, 1024),
        if (output.isNotEmpty) 'output': _boundedMetadataText(output, 4096),
        if (elapsedMs != null) 'elapsed_ms': elapsedMs!,
      };

  factory ChatToolRun.fromJson(Map<String, dynamic> json) {
    final rawState = _boundedMetadataText(json['state'], 32);
    final wasPendingApproval = isPendingApprovalState(rawState);
    final restoredState = wasPendingApproval ? 'expired' : rawState;
    final rawError = _boundedMetadataText(json['error'], 1024);
    final restoredError = wasPendingApproval && rawError.isEmpty
        ? expiredApprovalMessage
        : rawError;
    final rawOk = json['ok'];
    return ChatToolRun(
      id: _boundedMetadataText(json['id'], 128),
      callId: _boundedMetadataText(json['call_id'], 64),
      name: _boundedMetadataText(json['name'] ?? json['tool'], 128),
      state: restoredState,
      digest: _boundedMetadataText(json['digest'], 128),
      summary: _boundedMetadataText(json['summary'] ?? json['preview'], 1024),
      language: _boundedMetadataText(json['language'], 32),
      backend: _boundedMetadataText(json['backend'], 32),
      executionTarget: _boundedMetadataText(json['execution_target'], 32),
      risk: _boundedMetadataText(json['risk'], 32),
      ok: rawOk is bool ? rawOk : null,
      denied: json['denied'] == true,
      error: restoredError,
      output: _boundedMetadataText(json['output'], 4096),
      elapsedMs: metricCount(json['elapsed_ms']),
    );
  }

  @override
  bool operator ==(Object other) =>
      identical(this, other) ||
      other is ChatToolRun &&
          id == other.id &&
          callId == other.callId &&
          name == other.name &&
          state == other.state &&
          digest == other.digest &&
          summary == other.summary &&
          language == other.language &&
          backend == other.backend &&
          executionTarget == other.executionTarget &&
          risk == other.risk &&
          ok == other.ok &&
          denied == other.denied &&
          error == other.error &&
          output == other.output &&
          elapsedMs == other.elapsedMs;

  @override
  int get hashCode => Object.hash(
        id,
        callId,
        name,
        state,
        digest,
        summary,
        language,
        backend,
        executionTarget,
        risk,
        ok,
        denied,
        error,
        output,
        elapsedMs,
      );
}

class ChatMessage {
  final Role role;
  final String content;
  final bool pending; // true while the assistant reply is in-flight
  final bool error;

  /// The model's reasoning for this turn, when the server exposes it.
  ///
  /// Deliberately a field rather than a marker inside [content]: the activity
  /// block rides in the content and so is replayed to the model as history,
  /// which is fine for a short evidence summary but wasteful for reasoning.
  /// Keeping it out of [content] keeps it out of [toWire] for free.
  final String reasoning;

  /// Structured, content-free receipt/usage evidence for this assistant turn.
  final ChatResponseMetadata? responseMetadata;

  /// Client-side turn measurements; never included in [toWire].
  final TurnStats? stats;

  /// Client/server diagnostics kept out of assistant content and model history.
  final String diagnostic;

  /// Persisted redacted tool-call summaries for this assistant turn.
  final List<ChatToolRun> toolRuns;

  const ChatMessage({
    required this.role,
    required this.content,
    this.pending = false,
    this.error = false,
    this.reasoning = '',
    this.responseMetadata,
    this.stats,
    this.diagnostic = '',
    this.toolRuns = const [],
  });

  ChatMessage copyWith({
    String? content,
    bool? pending,
    bool? error,
    String? reasoning,
    ChatResponseMetadata? responseMetadata,
    TurnStats? stats,
    bool clearStats = false,
    String? diagnostic,
    List<ChatToolRun>? toolRuns,
  }) {
    return ChatMessage(
      role: role,
      content: content ?? this.content,
      pending: pending ?? this.pending,
      error: error ?? this.error,
      reasoning: reasoning ?? this.reasoning,
      responseMetadata: responseMetadata ?? this.responseMetadata,
      stats: clearStats ? null : stats ?? this.stats,
      diagnostic: diagnostic ?? this.diagnostic,
      toolRuns: toolRuns ?? this.toolRuns,
    );
  }

  static final RegExp _mdDataImageRe = RegExp(
    r'!\[([^\]]*)\]\(\s*data:image/[a-zA-Z0-9.+-]+;base64,[A-Za-z0-9+/=\s]+\)',
    caseSensitive: false,
  );
  static final RegExp _bareDataImageRe = RegExp(
    r'data:image/[a-zA-Z0-9.+-]+;base64,[A-Za-z0-9+/=]+',
    caseSensitive: false,
  );

  /// Replaces inline base64 image URIs with a short placeholder for wire history
  /// so prior generated images never blow past the HTTP body limit or pollute
  /// text-LLM context windows while keeping the full image in local UI state.
  static String stripInlineDataImages(String text) {
    if (!text.contains('data:image/')) return text;
    var cleaned = text.replaceAllMapped(_mdDataImageRe, (m) {
      final alt = (m.group(1) ?? '').trim();
      return alt.isEmpty ? '[Generated image]' : '[Generated image: $alt]';
    });
    if (cleaned.contains('data:image/')) {
      cleaned = cleaned.replaceAll(_bareDataImageRe, '[inline image]');
    }
    return cleaned;
  }

  /// Wire format for the OpenAI-compatible /v1/chat/completions endpoint.
  ///
  /// Intentionally omits [reasoning] and strips inline base64 `data:image/`
  /// payloads so replaying chat history never exceeds HTTP body caps or bloats
  /// the text-LLM context window.
  Map<String, String> toWire() => {
        'role': role.name,
        'content': stripInlineDataImages(content),
      };

  Map<String, Object> toJson() => {
        'role': role.name,
        'content': content,
        'pending': pending,
        'error': error,
        'reasoning': reasoning,
        if (responseMetadata != null)
          'response_metadata': responseMetadata!.toJson(),
        if (stats != null) 'turn_stats': stats!.toJson(),
        'diagnostic': diagnostic,
        if (toolRuns.isNotEmpty)
          'tool_runs': toolRuns.map((t) => t.toJson()).toList(),
      };

  factory ChatMessage.fromJson(Map<String, dynamic> json) {
    final roleName = json['role']?.toString() ?? 'assistant';
    final rawRuns = json['tool_runs'];
    final toolRuns = rawRuns is List
        ? rawRuns
            .whereType<Map>()
            .map((r) => ChatToolRun.fromJson(Map<String, dynamic>.from(r)))
            .where((r) => r.id.isNotEmpty || r.name.isNotEmpty)
            .toList(growable: false)
        : const <ChatToolRun>[];
    return ChatMessage(
      role: Role.values.firstWhere(
        (r) => r.name == roleName,
        orElse: () => Role.assistant,
      ),
      content: json['content']?.toString() ?? '',
      pending: json['pending'] == true,
      error: json['error'] == true,
      reasoning: json['reasoning']?.toString() ?? '',
      responseMetadata: json['response_metadata'] is Map
          ? ChatResponseMetadata.fromJson(
              Map<String, dynamic>.from(json['response_metadata'] as Map),
            )
          : null,
      diagnostic: json['diagnostic']?.toString() ?? '',
      stats: roleName == 'assistant' ? TurnStats.fromJson(json['turn_stats']) : null,
      toolRuns: toolRuns,
    );
  }
}

class ChatThread {
  final String id;
  final String title;
  final String project;
  final DateTime createdAt;
  final DateTime updatedAt;
  final List<ChatMessage> messages;

  /// Ids of work runs whose answer arrived in this thread while another
  /// thread was open, so the person has not seen it yet. Cleared when the
  /// thread is opened; persisted with the thread.
  final List<String> unseenWorkRuns;

  const ChatThread({
    required this.id,
    required this.title,
    required this.project,
    required this.createdAt,
    required this.updatedAt,
    required this.messages,
    this.unseenWorkRuns = const <String>[],
  });

  /// The last timestamp [ChatThread.fresh] issued as an id.
  static int _lastIssuedMicros = 0;

  /// A `chat-<microseconds>` id that is unique within this process.
  ///
  /// The wall clock's resolution is far coarser than a microsecond on some
  /// platforms (Windows advances it in ticks of a millisecond or more), so
  /// two threads created in the same tick -- the startup thread and an
  /// immediate New chat -- would otherwise share one id and one transcript.
  static String _uniqueId(DateTime now) {
    var micros = now.microsecondsSinceEpoch;
    if (micros <= _lastIssuedMicros) micros = _lastIssuedMicros + 1;
    _lastIssuedMicros = micros;
    return 'chat-$micros';
  }

  factory ChatThread.fresh({String project = 'default'}) {
    final now = DateTime.now();
    return ChatThread(
      id: _uniqueId(now),
      title: 'New chat',
      project: project.trim().isEmpty ? 'default' : project.trim(),
      createdAt: now,
      updatedAt: now,
      messages: const [],
    );
  }

  ChatThread copyWith({
    String? title,
    String? project,
    DateTime? updatedAt,
    List<ChatMessage>? messages,
    List<String>? unseenWorkRuns,
  }) {
    return ChatThread(
      id: id,
      title: title ?? this.title,
      project: project ?? this.project,
      createdAt: createdAt,
      updatedAt: updatedAt ?? this.updatedAt,
      messages: messages ?? this.messages,
      unseenWorkRuns: unseenWorkRuns ?? this.unseenWorkRuns,
    );
  }

  Map<String, Object> toJson() => {
        'id': id,
        'title': title,
        'project': project,
        'created_at': createdAt.toIso8601String(),
        'updated_at': updatedAt.toIso8601String(),
        'messages': messages.map((m) => m.toJson()).toList(),
        if (unseenWorkRuns.isNotEmpty) 'unseen_work_runs': unseenWorkRuns,
      };

  factory ChatThread.fromJson(Map<String, dynamic> json) {
    final messages = (json['messages'] as List? ?? const [])
        .whereType<Map<String, dynamic>>()
        .map(ChatMessage.fromJson)
        .where((m) => !m.pending)
        .toList();
    return ChatThread(
      id: json['id']?.toString() ?? ChatThread.fresh().id,
      title: json['title']?.toString() ?? 'New chat',
      project: json['project']?.toString() ?? 'default',
      createdAt: DateTime.tryParse(json['created_at']?.toString() ?? '') ??
          DateTime.now(),
      updatedAt: DateTime.tryParse(json['updated_at']?.toString() ?? '') ??
          DateTime.now(),
      messages: messages,
      unseenWorkRuns: [
        for (final id in (json['unseen_work_runs'] as List? ?? const []))
          if (id is String && id.isNotEmpty) id,
      ],
    );
  }

  String get displayTitle {
    final trimmed = title.trim();
    if (trimmed.isNotEmpty && trimmed != 'New chat') return trimmed;
    final firstUser = messages.where((m) => m.role == Role.user).firstOrNull;
    if (firstUser == null) return 'New chat';
    final oneLine = firstUser.content.replaceAll(RegExp(r'\s+'), ' ').trim();
    if (oneLine.length <= 42) return oneLine;
    return '${oneLine.substring(0, 42)}...';
  }
}

extension _FirstOrNull<T> on Iterable<T> {
  T? get firstOrNull {
    final iterator = this.iterator;
    if (!iterator.moveNext()) return null;
    return iterator.current;
  }
}

/// Durable update state (SPEC-4 section 14) as returned by
/// GET /v1/admin/updates/status. All fields are best-effort: the System
/// page renders whatever the runtime reports.
class UpdateRelease {
  final String version;
  final String releaseId;
  final String platform;
  final String architecture;

  const UpdateRelease({
    required this.version,
    required this.releaseId,
    required this.platform,
    required this.architecture,
  });

  static UpdateRelease? fromJson(Map<String, dynamic>? json) {
    if (json == null) return null;
    return UpdateRelease(
      version: (json['version'] ?? '').toString(),
      releaseId: (json['release_id'] ?? '').toString(),
      platform: (json['platform'] ?? '').toString(),
      architecture: (json['architecture'] ?? '').toString(),
    );
  }
}

class UpdatePlan {
  final String updateId;
  final String status;
  final String channel;
  final String targetVersion;
  final String createdAt;
  final String? errorCode;
  final String? confirmNonce;

  const UpdatePlan({
    required this.updateId,
    required this.status,
    required this.channel,
    required this.targetVersion,
    required this.createdAt,
    this.errorCode,
    this.confirmNonce,
  });

  factory UpdatePlan.fromJson(Map<String, dynamic> json) => UpdatePlan(
        updateId: (json['update_id'] ?? '').toString(),
        status: (json['status'] ?? '').toString(),
        channel: (json['channel'] ?? '').toString(),
        targetVersion: (json['target_version'] ?? '').toString(),
        createdAt: (json['created_at_utc'] ?? '').toString(),
        errorCode: json['error_code']?.toString(),
        confirmNonce: json['confirm_nonce']?.toString(),
      );

  bool get isAvailable => status == 'available';
  bool get isTerminal => const {
        'committed',
        'rolled_back',
        'blocked',
        'failed',
        'cancelled',
      }.contains(status);
}

class UpdateStatus {
  final String runningVersion;
  final String runningCommit;
  final String platform;
  final String architecture;
  final String? currentTarget;
  final UpdateRelease? activeRelease;
  final UpdateRelease? previousRelease;
  final List<UpdatePlan> plans;

  const UpdateStatus({
    required this.runningVersion,
    required this.runningCommit,
    required this.platform,
    required this.architecture,
    required this.currentTarget,
    required this.activeRelease,
    required this.previousRelease,
    required this.plans,
  });

  factory UpdateStatus.fromJson(Map<String, dynamic> json) => UpdateStatus(
        runningVersion: (json['running_version'] ?? '').toString(),
        runningCommit: (json['running_commit'] ?? '').toString(),
        platform: (json['platform'] ?? '').toString(),
        architecture: (json['architecture'] ?? '').toString(),
        currentTarget: json['current_target']?.toString(),
        activeRelease: UpdateRelease.fromJson(
          json['active_release'] as Map<String, dynamic>?,
        ),
        previousRelease: UpdateRelease.fromJson(
          json['previous_release'] as Map<String, dynamic>?,
        ),
        plans: ((json['plans'] as List<dynamic>?) ?? [])
            .whereType<Map<String, dynamic>>()
            .map(UpdatePlan.fromJson)
            .toList(),
      );

  bool get canRollback => previousRelease != null;
}

/// Bounded administrator projection of the extension registry.
class ExtensionRecord {
  final String extensionId;
  final String scope;
  final String version;
  final bool enabled;
  final String healthState;
  final int? memoryLimitBytes;
  final String? artifactDigest;

  const ExtensionRecord({
    required this.extensionId,
    required this.scope,
    required this.version,
    required this.enabled,
    required this.healthState,
    this.memoryLimitBytes,
    this.artifactDigest,
  });

  factory ExtensionRecord.fromJson(Map<String, dynamic> json) {
    final resources = json['resources'];
    final artifact = json['artifact'];
    final memory = resources is Map ? resources['memory_limit_bytes'] : null;
    return ExtensionRecord(
      extensionId: json['extension_id']?.toString() ?? '',
      scope: json['scope']?.toString() ?? '',
      version: json['version']?.toString() ?? '',
      enabled: json['enabled'] == true,
      healthState: json['health_state']?.toString() ?? 'unknown',
      memoryLimitBytes: memory is int ? memory : null,
      artifactDigest:
          artifact is Map ? artifact['artifact_digest']?.toString() : null,
    );
  }
}

class ExtensionRegistryStatus {
  final String persistence;
  final List<ExtensionRecord> records;

  const ExtensionRegistryStatus({
    required this.persistence,
    required this.records,
  });

  factory ExtensionRegistryStatus.fromJson(Map<String, dynamic> json) =>
      ExtensionRegistryStatus(
        persistence: json['persistence']?.toString() ?? 'unknown',
        records: ((json['records'] as List<dynamic>?) ?? [])
            .whereType<Map<String, dynamic>>()
            .map(ExtensionRecord.fromJson)
            .toList(growable: false),
      );
}

/// Role-based feature flags advertised by `/v1/sonder/capabilities`,
/// `/v1/sonder/whoami`, `/v1/sonder/status`, `/v1/sonder/login`, and
/// `/v1/sonder/register`.
class AllowedFeatures {
  final bool chat;
  final bool registration;
  final bool clientExec;
  final bool hostTools;
  final bool hostBypass;
  final bool hostAdmin;

  const AllowedFeatures({
    this.chat = true,
    this.registration = false,
    this.clientExec = true,
    this.hostTools = true,
    this.hostBypass = false,
    this.hostAdmin = true,
  });

  factory AllowedFeatures.fromJson(Object? raw) {
    if (raw is! Map) return const AllowedFeatures();
    final map = Map<String, dynamic>.from(raw);
    return AllowedFeatures(
      chat: map['chat'] != false,
      registration: map['registration'] == true,
      clientExec: map['client_exec'] == true,
      hostTools: map['host_tools'] == true,
      hostBypass: map['host_bypass'] == true,
      hostAdmin: map['host_admin'] == true,
    );
  }
}

/// Server discovery & policy capabilities (`GET /v1/sonder/capabilities`).
class ServerCapabilities {
  final String authMode;
  final bool publicHosting;
  final bool registrationEnabled;
  final bool requireAccount;
  final bool clientExecSupported;
  final String clientExecHeader;
  final String clientResultEndpoint;
  final List<String> clientDelegatableTools;
  final bool clientOwnsToolPolicy;
  final bool hostBypassAllowed;
  final AllowedFeatures allowedFeatures;
  final String role;
  final String username;

  const ServerCapabilities({
    this.authMode = 'local-open',
    this.publicHosting = false,
    this.registrationEnabled = false,
    this.requireAccount = false,
    this.clientExecSupported = false,
    this.clientExecHeader = 'X-Sonder-Client-Exec',
    this.clientResultEndpoint = '/v1/client-tools/{call_id}/result',
    this.clientDelegatableTools = const [],
    this.clientOwnsToolPolicy = true,
    this.hostBypassAllowed = false,
    this.allowedFeatures = const AllowedFeatures(),
    this.role = '',
    this.username = '',
  });

  factory ServerCapabilities.fromJson(Map<String, dynamic> json) {
    final tools = (json['client_delegatable_tools'] as List? ?? const [])
        .map((e) => _boundedMetadataText(e, 64))
        .where((e) => e.isNotEmpty)
        .toList(growable: false);
    return ServerCapabilities(
      authMode: _boundedMetadataText(json['auth_mode'], 32).isEmpty
          ? 'local-open'
          : _boundedMetadataText(json['auth_mode'], 32),
      publicHosting: json['public_hosting'] == true,
      registrationEnabled: json['registration_enabled'] == true,
      requireAccount: json['require_account'] == true,
      clientExecSupported: json['client_exec_supported'] == true,
      clientExecHeader:
          _boundedMetadataText(json['client_exec_header'], 64).isEmpty
              ? 'X-Sonder-Client-Exec'
              : _boundedMetadataText(json['client_exec_header'], 64),
      clientResultEndpoint:
          _boundedMetadataText(json['client_result_endpoint'], 128).isEmpty
              ? '/v1/client-tools/{call_id}/result'
              : _boundedMetadataText(json['client_result_endpoint'], 128),
      clientDelegatableTools: List.unmodifiable(tools),
      clientOwnsToolPolicy: json['client_owns_tool_policy'] != false,
      hostBypassAllowed: json['host_bypass_allowed'] == true,
      allowedFeatures: AllowedFeatures.fromJson(json['allowed_features']),
      role: _boundedMetadataText(json['role'], 32).toLowerCase(),
      username: _boundedMetadataText(json['username'], 128),
    );
  }
}

/// Authenticated principal identity & permissions (`GET /v1/sonder/whoami`).
class WhoamiInfo {
  final bool ok;
  final String username;
  final String role;
  final String authMode;
  final bool publicHosting;
  final bool clientExecSupported;
  final bool hostBypassAllowed;
  final AllowedFeatures allowedFeatures;

  const WhoamiInfo({
    this.ok = true,
    this.username = '',
    this.role = '',
    this.authMode = '',
    this.publicHosting = false,
    this.clientExecSupported = false,
    this.hostBypassAllowed = false,
    this.allowedFeatures = const AllowedFeatures(),
  });

  bool get isRestrictedUser =>
      role == 'user' || (publicHosting && !allowedFeatures.hostAdmin);

  factory WhoamiInfo.fromJson(Map<String, dynamic> json) {
    final account = json['account'] is Map
        ? Map<String, dynamic>.from(json['account'] as Map)
        : const <String, dynamic>{};
    final rawName = json['username'] ?? account['username'];
    final rawRole = json['role'] ?? account['role'];
    return WhoamiInfo(
      ok: json['ok'] != false,
      username: _boundedMetadataText(rawName, 128),
      role: _boundedMetadataText(rawRole, 32).toLowerCase(),
      authMode: _boundedMetadataText(json['auth_mode'], 32),
      publicHosting: json['public_hosting'] == true,
      clientExecSupported: json['client_exec_supported'] == true,
      hostBypassAllowed: json['host_bypass_allowed'] == true,
      allowedFeatures: AllowedFeatures.fromJson(json['allowed_features']),
    );
  }
}

/// Non-stream handoff metadata emitted in `sonder_receipt.client_tool_handoff`.
class ClientToolHandoff {
  final String executionTarget;
  final String phase;
  final String callId;
  final String tool;
  final Map<String, dynamic> args;
  final String risk;
  final String resultEndpoint;
  final int expiresAt;
  final String session;

  const ClientToolHandoff({
    this.executionTarget = 'client',
    this.phase = 'awaiting_client_result',
    required this.callId,
    required this.tool,
    this.args = const {},
    this.risk = 'execute',
    this.resultEndpoint = '',
    this.expiresAt = 0,
    this.session = '',
  });

  static List<ClientToolHandoff> listFromJson(Object? raw) {
    if (raw is Map) {
      final parsed = ClientToolHandoff.fromJson(Map<String, dynamic>.from(raw));
      return parsed.callId.isNotEmpty && parsed.tool.isNotEmpty
          ? [parsed]
          : const [];
    }
    if (raw is List) {
      final items = <ClientToolHandoff>[];
      for (final item in raw) {
        if (item is Map) {
          final parsed =
              ClientToolHandoff.fromJson(Map<String, dynamic>.from(item));
          if (parsed.callId.isNotEmpty && parsed.tool.isNotEmpty) {
            items.add(parsed);
          }
        }
      }
      return List.unmodifiable(items);
    }
    return const [];
  }

  factory ClientToolHandoff.fromJson(Map<String, dynamic> json) {
    final rawCallId = json['call_id']?.toString().trim().toLowerCase() ?? '';
    final callId =
        RegExp(r'^[0-9a-f]{8,64}$').hasMatch(rawCallId) ? rawCallId : '';
    final rawArgs = json['args'];
    final args = rawArgs is Map
        ? Map<String, dynamic>.from(rawArgs)
        : const <String, dynamic>{};
    return ClientToolHandoff(
      executionTarget: _boundedMetadataText(json['execution_target'], 32),
      phase: _boundedMetadataText(json['phase'], 48),
      callId: callId,
      tool: _boundedMetadataText(json['tool'], 128),
      args: Map.unmodifiable(args),
      risk: _boundedMetadataText(json['risk'], 32).isEmpty
          ? 'execute'
          : _boundedMetadataText(json['risk'], 32),
      resultEndpoint: _boundedMetadataText(json['result_endpoint'], 160),
      expiresAt: _metadataCount(json['expires_at']),
      session: _boundedMetadataText(json['session'], 128),
    );
  }

  Map<String, Object> toJson() => {
        'execution_target': executionTarget,
        'phase': phase,
        'call_id': callId,
        'tool': tool,
        'args': args,
        'risk': risk,
        if (resultEndpoint.isNotEmpty) 'result_endpoint': resultEndpoint,
        if (expiresAt > 0) 'expires_at': expiresAt,
        if (session.isNotEmpty) 'session': session,
      };
}
