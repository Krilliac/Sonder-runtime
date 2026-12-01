/// Read models and a small HTTP source for the Runtime detail views: work
/// runs (P1-4), jobs, fanout and compute (P1-10), pending approvals, the
/// host tool inventory ([ToolInventoryApi]) and the Sonder Inference /
/// Observatory ecosystem status.
///
/// Work runs and approvals use lane A's DTOs and clients ([WorkRun],
/// [WorkRunsApi], [PendingApproval], [IssuedApproval], [ApprovalsApi]); this
/// file adds only the admin read models lane A has no client for (jobs,
/// fanout, compute). The screen reads everything through
/// [RuntimeDataSource], so tests use a fake. Errors are [SonderException]s
/// carrying `httpStatus` and `code`.
library;

import 'dart:async';
import 'dart:convert';

import '../account_session.dart';
import '../api.dart';
import '../api/transport.dart' show ResponseTooLargeException, sendRequest;

export '../api.dart' show ScopedExtensionRecord;

/// Largest runtime panel response read into memory, in bytes.
const runtimeResponseMaxBytes = 4 * 1024 * 1024;

/// How long `POST /v1/fanout/<id>/synthesize` may take before this client
/// stops waiting. The server answers it synchronously and gives the local
/// synthesis model `FANOUT_SYNTHESIS_TIMEOUT_SECONDS` (120 s, in
/// runtime/server.py), so the client waits a little longer than that.
const fanoutSynthesisTimeout = Duration(seconds: 130);

/// How long `POST /v1/fanout/<id>/resume` may take when the receipt does
/// not say how long the run's models are allowed: the server answers only
/// after every resumed model has finished or hit its own request timeout.
const fanoutResumeFallbackTimeout = Duration(minutes: 10);

/// Slack added to the server's own upper bound for a resume: model load and
/// unload and the lease wait are outside that bound.
const _fanoutResumeSlack = Duration(seconds: 60);

/// Longest a resume request is held open, whatever the receipt says.
const _fanoutResumeCeiling = Duration(minutes: 30);

int? _int(Object? value) => value is num ? value.toInt() : null;

DateTime? _epoch(Object? value) {
  if (value is num && value.isFinite && value > 0) {
    return DateTime.fromMillisecondsSinceEpoch((value * 1000).round());
  }
  if (value is String) return DateTime.tryParse(value)?.toLocal();
  return null;
}

String _text(Object? value, [int limit = 160]) {
  final text = value?.toString().trim() ?? '';
  return text.length <= limit ? text : '${text.substring(0, limit)}…';
}

final _controlChars = RegExp(r'[\x00-\x1f\x7f]+');

String _safeText(Object? value, [int limit = 240]) {
  final cleaned =
      (value?.toString() ?? '').replaceAll(_controlChars, ' ').trim();
  return cleaned.length <= limit ? cleaned : '${cleaned.substring(0, limit)}…';
}

/// One durable job from `GET /v1/jobs` (admin).
class JobSummary {
  final String id;
  final String kind;
  final String status;
  final DateTime? updatedAt;

  const JobSummary({
    required this.id,
    required this.kind,
    required this.status,
    this.updatedAt,
  });

  /// True once the job can no longer change. The server's terminal set is
  /// `succeeded`, `failed` and `cancelled` (`TERMINAL_JOB_STATUSES` in
  /// sonder_runtime/application/ports/jobs.py); `completed`, `done` and
  /// `error` are older spellings kept for older servers. `interrupted` is
  /// deliberately absent: the server can still resume or cancel such a job,
  /// so Cancel must stay available.
  bool get isTerminal => const {
        'completed',
        'succeeded',
        'done',
        'failed',
        'error',
        'cancelled',
      }.contains(status);

  factory JobSummary.fromJson(Map<String, dynamic> json) => JobSummary(
        id: _text(json['job_id'], 80),
        kind: _text(json['kind'], 48),
        status: _text(json['status'], 32).toLowerCase(),
        updatedAt: _epoch(json['updated_at']),
      );
}

/// One bounded output event from `GET /v1/jobs/<id>/stream`.
class JobOutputEvent {
  final int sequence;
  final String stream;
  final String data;
  final String? spillPreview;
  final int? spillSize;

  const JobOutputEvent({
    required this.sequence,
    required this.stream,
    required this.data,
    this.spillPreview,
    this.spillSize,
  });

  factory JobOutputEvent.fromJson(Map<String, dynamic> json) {
    final spill = json['spill'] is Map
        ? Map<String, dynamic>.from(json['spill'] as Map)
        : null;
    final rawData = json['data']?.toString() ?? '';
    return JobOutputEvent(
      sequence: _int(json['sequence']) ?? 0,
      stream: _text(json['stream'], 24),
      data: rawData.length <= 4096 ? rawData : '${rawData.substring(0, 4096)}…',
      spillPreview: spill == null ? null : _text(spill['preview'], 512),
      spillSize: spill == null ? null : _int(spill['size']),
    );
  }
}

/// One bounded page of job output from `GET /v1/jobs/<id>/stream`.
class JobStreamPage {
  final String jobId;
  final List<JobOutputEvent> events;
  final int nextWatermark;
  final bool hasMore;
  final bool truncated;

  const JobStreamPage({
    required this.jobId,
    this.events = const [],
    this.nextWatermark = 0,
    this.hasMore = false,
    this.truncated = false,
  });

  factory JobStreamPage.fromJson(Map<String, dynamic> json) {
    final rawEvents = json['events'];
    final events = rawEvents is List
        ? rawEvents
            .whereType<Map>()
            .map((e) => JobOutputEvent.fromJson(Map<String, dynamic>.from(e)))
            .toList(growable: false)
        : const <JobOutputEvent>[];
    return JobStreamPage(
      jobId: _text(json['job_id'], 80),
      events: events,
      nextWatermark: _int(json['next_watermark']) ?? 0,
      hasMore: json['has_more'] == true,
      truncated: json['truncated'] == true,
    );
  }
}

/// Terminal result payload from `GET /v1/jobs/<id>/result`.
class JobResultSnapshot {
  final String jobId;
  final String status;
  final Object? result;
  final String? error;
  final JobSummary? job;

  const JobResultSnapshot({
    required this.jobId,
    required this.status,
    this.result,
    this.error,
    this.job,
  });

  factory JobResultSnapshot.fromJson(Map<String, dynamic> json) {
    final rawJob = json['job'];
    final rawError = json['error'];
    return JobResultSnapshot(
      jobId: _text(json['job_id'], 80),
      status: _text(json['status'], 32).toLowerCase(),
      result: json['result'],
      error: rawError == null ? null : _text(rawError, 1024),
      job: rawJob is Map
          ? JobSummary.fromJson(Map<String, dynamic>.from(rawJob))
          : null,
    );
  }
}

/// Optional job detail capability implemented by [HttpRuntimeDataSource].
abstract interface class JobDetailDataSource {
  Future<JobStreamPage> jobStream(
    String jobId, {
    int after = 0,
    int maxEvents = 100,
    int maxBytes = 65536,
  });

  Future<JobResultSnapshot> jobResult(String jobId);

  Future<JobSummary?> cancelJob(String jobId, {required String reason});
}

/// One durable audit / operations event from `GET /v1/observability/operations-events`.
class OperationEventRecord {
  final String eventId;
  final DateTime? occurredAt;
  final String component;
  final String eventCode;
  final String severity;
  final String summary;
  final String detailSummary;
  final String? correlationId;
  final String? principalId;
  final String? operationId;

  const OperationEventRecord({
    required this.eventId,
    this.occurredAt,
    required this.component,
    required this.eventCode,
    required this.severity,
    required this.summary,
    this.detailSummary = '',
    this.correlationId,
    this.principalId,
    this.operationId,
  });

  factory OperationEventRecord.fromJson(Map<String, dynamic> json) {
    final rawDetail = json['detail'];
    var detailText = '';
    if (rawDetail is Map && rawDetail.isNotEmpty) {
      final parts = <String>[];
      for (final entry in rawDetail.entries.take(8)) {
        final k = _safeText(entry.key, 40);
        final v = _safeText(entry.value, 80);
        if (k.isNotEmpty) parts.add('$k=$v');
      }
      detailText = _safeText(parts.join(', '), 320);
    } else if (rawDetail != null) {
      detailText = _safeText(rawDetail, 320);
    }
    final corr = _safeText(json['correlation_id'], 80);
    final principal = _safeText(json['principal_id'], 80);
    final opId = _safeText(json['operation_id'], 80);
    return OperationEventRecord(
      eventId: _safeText(json['event_id'], 80),
      occurredAt: _epoch(json['occurred_at_utc']),
      component: _safeText(json['component'], 64),
      eventCode: _safeText(json['event_code'], 80),
      severity: _safeText(json['severity'], 16).toUpperCase(),
      summary: _safeText(json['summary'], 240),
      detailSummary: detailText,
      correlationId: corr.isEmpty ? null : corr,
      principalId: principal.isEmpty ? null : principal,
      operationId: opId.isEmpty ? null : opId,
    );
  }
}

/// One cursor-paged slice of durable operations events.
class OperationsEventsPage {
  final List<OperationEventRecord> events;
  final String? nextCursor;
  final int limit;

  const OperationsEventsPage({
    this.events = const [],
    this.nextCursor,
    this.limit = 50,
  });

  factory OperationsEventsPage.fromJson(Map<String, dynamic> json) {
    final rawEvents = json['events'];
    final events = rawEvents is List
        ? rawEvents
            .whereType<Map>()
            .map((e) => OperationEventRecord.fromJson(
                Map<String, dynamic>.from(e)))
            .toList(growable: false)
        : const <OperationEventRecord>[];
    final rawCursor = json['next_cursor']?.toString().trim() ?? '';
    return OperationsEventsPage(
      events: events,
      nextCursor: rawCursor.isEmpty ? null : rawCursor,
      limit: _int(json['limit']) ?? 50,
    );
  }
}

/// Optional durable audit log capability implemented by [HttpRuntimeDataSource].
abstract interface class OperationsEventsDataSource {
  Future<OperationsEventsPage> operationsEvents({int limit = 50, String? cursor});
}

/// Optional admin extension registry control capability implemented by
/// [HttpRuntimeDataSource].
abstract interface class ExtensionControlDataSource {
  /// `POST /v1/extensions/registry/<id>/<action>` for `enable`, `disable`
  /// or `repair`. Returns the record the server sends back, which is the
  /// action's real result: `repair` is a health re-evaluation that clears
  /// `enabled` when the extension is not healthy, and `enable` leaves an
  /// unhealthy extension off, both with a 200. Null when the response
  /// carries no readable record.
  Future<ScopedExtensionRecord?> controlExtension(
    String extensionId,
    String action, {
    required String scope,
    String? projectId,
  });
}

/// One model's answer in a fanout receipt (`GET /v1/fanout/<id>`).
class FanoutAnswer {
  final String model;
  final String answer;
  final int elapsedMs;
  final String? servedModel;
  final int? tokensIn;
  final int? tokensOut;
  final bool truncated;
  final String? doneReason;

  const FanoutAnswer({
    required this.model,
    required this.answer,
    this.elapsedMs = 0,
    this.servedModel,
    this.tokensIn,
    this.tokensOut,
    this.truncated = false,
    this.doneReason,
  });

  factory FanoutAnswer.fromJson(Map<String, dynamic> json) {
    final rawAnswer = json['answer']?.toString() ?? '';
    final served = _text(json['served_model'], 120);
    final reason = _text(json['done_reason'], 48);
    return FanoutAnswer(
      model: _text(json['model'], 120),
      answer: rawAnswer.length <= 16384
          ? rawAnswer
          : '${rawAnswer.substring(0, 16384)}…',
      elapsedMs: _int(json['elapsed_ms']) ?? 0,
      servedModel: served.isEmpty ? null : served,
      tokensIn: _int(json['tokens_in']),
      tokensOut: _int(json['tokens_out']),
      truncated: json['answer_truncated'] == true,
      doneReason: reason.isEmpty ? null : reason,
    );
  }
}

/// One failed or unknown model row in a fanout receipt.
class FanoutFailure {
  final String model;
  final String error;
  final String status;
  final String? failureClass;
  final int elapsedMs;
  final int? retryAfterMs;

  const FanoutFailure({
    required this.model,
    required this.error,
    this.status = 'failed',
    this.failureClass,
    this.elapsedMs = 0,
    this.retryAfterMs,
  });

  factory FanoutFailure.fromJson(Map<String, dynamic> json) {
    final cls = _text(json['failure_class'], 48);
    return FanoutFailure(
      model: _text(json['model'], 120),
      error: _safeText(json['error'], 400),
      status: _text(json['status'], 32).toLowerCase(),
      failureClass: cls.isEmpty ? null : cls,
      elapsedMs: _int(json['elapsed_ms']) ?? 0,
      retryAfterMs: _int(json['retry_after_ms']),
    );
  }
}

/// One skipped model row in a fanout receipt.
class FanoutSkip {
  final String model;
  final String reason;

  const FanoutSkip({required this.model, required this.reason});

  factory FanoutSkip.fromJson(Map<String, dynamic> json) => FanoutSkip(
        model: _text(json['model'], 120),
        reason: _safeText(json['reason'], 240),
      );
}

/// Full receipt for one fanout run (`GET /v1/fanout/<id>`).
class FanoutReceipt {
  final String runId;
  final String status;
  final String scope;
  final int selected;
  final int answered;
  final int failed;
  final int unknown;
  final int pending;
  final int running;
  final int skippedCount;
  final int totalElapsedMs;
  final List<FanoutAnswer> answers;
  final List<FanoutFailure> failures;
  final List<FanoutSkip> skipped;

  /// Per-model request timeout in seconds
  /// (`admission.execution.request_timeout_s`), or null when absent.
  final int? requestTimeoutSeconds;

  /// The server's upper bound for running every selected model once, in
  /// milliseconds (`admission.upper_bounds.scheduled_request_phase_wall_ms`).
  final int? scheduledWallMs;

  /// Whether the run was created with cloud calls allowed
  /// (`admission.privacy.cloud_opt_in`).
  final bool cloudOptIn;

  /// Selected cloud models (`admission.privacy.cloud_targets`).
  final List<String> cloudTargets;

  const FanoutReceipt({
    required this.runId,
    required this.status,
    this.scope = '',
    this.selected = 0,
    this.answered = 0,
    this.failed = 0,
    this.unknown = 0,
    this.pending = 0,
    this.running = 0,
    this.skippedCount = 0,
    this.totalElapsedMs = 0,
    this.answers = const [],
    this.failures = const [],
    this.skipped = const [],
    this.requestTimeoutSeconds,
    this.scheduledWallMs,
    this.cloudOptIn = false,
    this.cloudTargets = const [],
  });

  /// True while the server still owns the run. Its active set is `queued`,
  /// `running` and `cancelling` (`ACTIVE_RUNS` in
  /// sonder_runtime/adapters/persistence/fanout_store.py); a run being
  /// cancelled must not be offered Resume.
  bool get isActive =>
      running > 0 ||
      pending > 0 ||
      const {
        'running',
        'pending',
        'queued',
        'started',
        'active',
        'cancelling',
      }.contains(status);

  /// True when a resume can send the prompt to a cloud model: the run has
  /// cloud targets and was created with cloud calls allowed. The server
  /// still applies its current cloud policy at dispatch time.
  bool get mayDispatchToCloud => cloudOptIn && cloudTargets.isNotEmpty;

  /// How long a client should hold `POST /v1/fanout/<id>/resume` open. The
  /// server answers only when every resumed model has finished or timed
  /// out, so this is the receipt's own upper bound plus slack, or
  /// [fanoutResumeFallbackTimeout] when the receipt carries no bound.
  Duration get resumeDeadline {
    Duration bound;
    final wallMs = scheduledWallMs;
    final perModel = requestTimeoutSeconds;
    if (wallMs != null && wallMs > 0) {
      bound = Duration(milliseconds: wallMs) + _fanoutResumeSlack;
    } else if (perModel != null && perModel > 0) {
      bound = Duration(seconds: perModel * (selected < 1 ? 1 : selected)) +
          _fanoutResumeSlack;
    } else {
      bound = fanoutResumeFallbackTimeout;
    }
    if (bound < fanoutSynthesisTimeout) return fanoutSynthesisTimeout;
    return bound > _fanoutResumeCeiling ? _fanoutResumeCeiling : bound;
  }

  factory FanoutReceipt.fromJson(Map<String, dynamic> json) {
    final rawAnswers = json['answers'];
    final rawFailures = json['failures'];
    final rawSkipped = json['skipped'];
    Map<String, dynamic> section(Object? parent, String key) {
      final value = parent is Map ? parent[key] : null;
      return value is Map
          ? Map<String, dynamic>.from(value)
          : const <String, dynamic>{};
    }

    final admission = section(json, 'admission');
    final privacy = section(admission, 'privacy');
    final rawCloudTargets = privacy['cloud_targets'];
    return FanoutReceipt(
      requestTimeoutSeconds:
          _int(section(admission, 'execution')['request_timeout_s']),
      scheduledWallMs: _int(section(admission, 'upper_bounds')[
          'scheduled_request_phase_wall_ms']),
      cloudOptIn: privacy['cloud_opt_in'] == true,
      cloudTargets: rawCloudTargets is List
          ? rawCloudTargets
              .take(32)
              .map((m) => _text(m, 120))
              .where((m) => m.isNotEmpty)
              .toList(growable: false)
          : const [],
      runId: _text(json['run_id'], 80),
      status: _text(json['status'], 32).toLowerCase(),
      scope: _text(json['scope'], 32),
      selected: _int(json['models_selected']) ?? 0,
      answered: _int(json['models_answered']) ?? 0,
      failed: _int(json['models_failed']) ?? 0,
      unknown: _int(json['models_unknown']) ?? 0,
      pending: _int(json['models_pending']) ?? 0,
      running: _int(json['models_running']) ?? 0,
      skippedCount: _int(json['models_skipped']) ?? 0,
      totalElapsedMs: _int(json['total_elapsed_ms']) ?? 0,
      answers: rawAnswers is List
          ? rawAnswers
              .whereType<Map>()
              .map((e) => FanoutAnswer.fromJson(Map<String, dynamic>.from(e)))
              .toList(growable: false)
          : const [],
      failures: rawFailures is List
          ? rawFailures
              .whereType<Map>()
              .map((e) => FanoutFailure.fromJson(Map<String, dynamic>.from(e)))
              .toList(growable: false)
          : const [],
      skipped: rawSkipped is List
          ? rawSkipped
              .whereType<Map>()
              .map((e) => FanoutSkip.fromJson(Map<String, dynamic>.from(e)))
              .toList(growable: false)
          : const [],
    );
  }
}

/// Output from `POST /v1/fanout/<id>/synthesize`.
class FanoutSynthesis {
  final String runId;
  final String synthModel;
  final String answer;
  final int sourceCount;

  const FanoutSynthesis({
    required this.runId,
    required this.synthModel,
    required this.answer,
    this.sourceCount = 0,
  });

  factory FanoutSynthesis.fromJson(Map<String, dynamic> json) {
    final prov = json['provenance'] is Map
        ? Map<String, dynamic>.from(json['provenance'] as Map)
        : const <String, dynamic>{};
    final rawAnswer = json['answer']?.toString() ?? '';
    return FanoutSynthesis(
      runId: _text(json['run_id'], 80),
      synthModel: _text(json['synth_model'], 120),
      answer: rawAnswer.length <= 32768
          ? rawAnswer
          : '${rawAnswer.substring(0, 32768)}…',
      sourceCount: _int(prov['source_count']) ?? 0,
    );
  }
}

/// Optional fanout receipt and follow-up actions implemented by
/// [HttpRuntimeDataSource].
abstract interface class FanoutDetailDataSource {
  Future<FanoutReceipt> fanoutReceipt(String runId);

  Future<FanoutReceipt> cancelFanout(String runId, {String? idempotencyKey});

  /// Resumes the run and waits for the server to finish it: the route
  /// answers only once every resumed model has finished or timed out.
  /// [timeout] is how long to wait (normally [FanoutReceipt.resumeDeadline]);
  /// null uses [fanoutResumeFallbackTimeout]. Pass the same
  /// [idempotencyKey] when retrying the same resume so the server joins the
  /// first request instead of starting another.
  Future<FanoutReceipt> resumeFanout(
    String runId, {
    bool includeFailed = false,
    bool retryUnknown = false,
    String? idempotencyKey,
    Duration? timeout,
  });

  /// Runs a local synthesis over the run's answers and waits for it, up to
  /// [fanoutSynthesisTimeout]. Pass the same [idempotencyKey] when retrying
  /// the same synthesis.
  Future<FanoutSynthesis> synthesizeFanout(
    String runId, {
    String synthModel = '',
    String? idempotencyKey,
  });
}

/// One non-sensitive fanout history row from `GET /v1/fanout`.
class FanoutSummary {
  final String id;
  final String status;
  final int selected;
  final int answered;
  final int failed;
  final int running;
  final DateTime? updatedAt;

  const FanoutSummary({
    required this.id,
    required this.status,
    this.selected = 0,
    this.answered = 0,
    this.failed = 0,
    this.running = 0,
    this.updatedAt,
  });

  factory FanoutSummary.fromJson(Map<String, dynamic> json) => FanoutSummary(
        id: _text(json['run_id'], 80),
        status: _text(json['status'], 32).toLowerCase(),
        selected: _int(json['models_selected']) ?? 0,
        answered: _int(json['models_answered']) ?? 0,
        failed: _int(json['models_failed']) ?? 0,
        running: (_int(json['models_running']) ?? 0) +
            (_int(json['models_pending']) ?? 0),
        updatedAt: _epoch(json['updated_ts']),
      );
}

/// One compute node row from `GET /v1/compute/nodes` (admin).
class ComputeNode {
  final String id;
  final bool local;
  final String health;
  final bool stale;
  final int? activeJobs;
  final String probeError;

  const ComputeNode({
    required this.id,
    this.local = false,
    this.health = 'unknown',
    this.stale = true,
    this.activeJobs,
    this.probeError = '',
  });

  factory ComputeNode.fromJson(Map<String, dynamic> json) => ComputeNode(
        id: _text(json['node_id'], 80),
        local: json['local'] == true,
        health: _text(json['health'], 32).toLowerCase(),
        stale: json['stale'] != false,
        activeJobs: _int(json['active_jobs']),
        probeError: _text(json['probe_error']),
      );
}

/// The Review list's view of `GET /v1/approvals`: lane A's
/// [PendingApproval] and [IssuedApproval] rows, plus whether the server has
/// the route at all.
class ApprovalsPage {
  /// False when the server predates HTTP approvals (a 404 on the route).
  final bool supported;
  final List<PendingApproval> pending;
  final List<IssuedApproval> open;

  const ApprovalsPage({
    required this.supported,
    this.pending = const [],
    this.open = const [],
  });

  /// Pending calls still awaiting a decision (not already denied and not
  /// already holding an open approval in [open]).
  List<PendingApproval> get actionablePending {
    if (pending.isEmpty) return const [];
    final openIds = {
      for (final a in open)
        if (a.callId.isNotEmpty) a.callId,
    };
    return pending
        .where((p) => !p.denied && !openIds.contains(p.callId))
        .toList(growable: false);
  }

  /// [snapshot] is null when the server has no approvals route.
  factory ApprovalsPage.fromSnapshot(ApprovalsSnapshot? snapshot) =>
      snapshot == null
          ? const ApprovalsPage(supported: false)
          : ApprovalsPage(
              supported: true,
              pending: snapshot.pending,
              open: snapshot.open,
            );
}

/// Everything the Runtime detail views read beyond `/v1/sonder/status`.
abstract interface class RuntimeDataSource {
  Future<List<WorkRun>> workRuns();
  Future<WorkRun?> cancelWorkRun(String id);
  Future<List<JobSummary>> jobs();
  Future<List<FanoutSummary>> fanoutRuns();

  /// `POST /v1/fanout/<runId>/cancel` (owner or admin, idempotent).
  /// [HttpRuntimeDataSource] answers this and
  /// [FanoutDetailDataSource.cancelFanout] with one method.
  Future<void> cancelFanout(String runId);
  Future<List<ComputeNode>> computeNodes();

  /// `GET /v1/approvals`. The approve flow reads it again ([limit] 200)
  /// right before the sheet opens, so the sheet shows the server's own
  /// pending entry rather than a list row that may have gone stale.
  Future<ApprovalsPage> approvals({int limit = 20});

  /// `POST /v1/approvals/<callId>`: approve exactly that call once, bound to
  /// the [tool] and [digest] the person was shown. One request, never
  /// retried. Throws [SonderException]; a server without the route throws
  /// code [ApprovalsApi.unavailableCode].
  Future<IssuedApproval> approveCall(String callId,
      {required Duration ttl, String tool = '', String digest = ''});

  /// `POST /v1/approvals/deny/<callId>`: decline one pending call without
  /// approving or running anything.
  Future<void> denyCall(String callId, {String tool = '', String digest = ''});

  /// `POST /v1/approvals/revoke/<nonce>`.
  Future<void> revokeApproval(String nonce);

  /// `GET /v1/permission-mode`; null when the server has no mode route.
  Future<PermissionMode?> permissionMode();

  /// `GET /v1/tools/inventory`, optionally one [category] (admin).
  Future<ToolInventory> toolInventory({String? category});

  /// `POST /v1/tools/inventory/refresh`: rediscover host tools (admin).
  Future<ToolInventory> refreshToolInventory();

  /// `GET /v1/sonder/ecosystem` (admin). A 404 is an unsupported-runtime
  /// reading; 401/403 throw [SonderApi.adminRequiredMessage].
  Future<EcosystemReading> ecosystem();

  /// `GET /v1/models` (any key): ids and each row's routing field, the
  /// Models panel's fallback when [ecosystem] is refused.
  Future<ModelCatalog> modelCatalog();
}

/// Direct HTTP reads bound to the configured server only (no fallback).
class HttpRuntimeDataSource
    implements
        RuntimeDataSource,
        JobDetailDataSource,
        OperationsEventsDataSource,
        ExtensionControlDataSource,
        FanoutDetailDataSource {
  final String baseUrl;
  final String apiKey;
  final AccountSession? accountSession;
  final Duration timeout;

  /// Host tool inventory reads and Rediscover: either may run a full server
  /// discovery, so they get the longer [defaultToolInventoryTimeout].
  final Duration toolInventoryTimeout;

  const HttpRuntimeDataSource({
    required this.baseUrl,
    this.apiKey = '',
    this.accountSession,
    this.timeout = const Duration(seconds: 20),
    this.toolInventoryTimeout = defaultToolInventoryTimeout,
  });

  Uri _uri(String path, [Map<String, String>? query]) {
    final root = baseUrl.trim().replaceAll(RegExp(r'/+$'), '');
    return Uri.parse('$root$path').replace(queryParameters: query);
  }

  Map<String, String> get _headers {
    final headers = <String, String>{'Accept': 'application/json'};
    // Same rule as SonderEndpoint: no key in cleartext off this device
    // unless the person allowed this host in Settings.
    if (apiKey.trim().isNotEmpty && CleartextKeyPolicy.allows(baseUrl)) {
      headers['Authorization'] = 'Bearer ${apiKey.trim()}';
    }
    final account = accountSession;
    if (account != null && account.matches(baseUrl)) {
      headers['X-Sonder-Account-Token'] = account.token;
    }
    return headers;
  }

  Future<Object?> _send(
    String method,
    Uri uri,
    String fallback, {
    Map<String, dynamic>? body,
    Map<String, String>? extraHeaders,
    Duration? timeout,
  }) async {
    try {
      // One deadline covers headers and body, redirects are not followed,
      // and the body is capped: an endless or oversized response ends the
      // read instead of exhausting memory or holding the panel open.
      final response = await sendRequest(
        method,
        uri,
        headers: {
          ..._headers,
          if (method == 'POST') 'Content-Type': 'application/json',
          ...?extraHeaders,
        },
        body: method == 'POST' ? jsonEncode(body ?? const {}) : null,
        // [timeout] is for the few routes the server answers only after
        // long-running work; everything else keeps the panel deadline.
        timeout: timeout ?? this.timeout,
        maxBodyBytes: runtimeResponseMaxBytes,
      );
      Object? decoded;
      try {
        decoded = jsonDecode(utf8.decode(response.bodyBytes));
      } catch (_) {
        decoded = null;
      }
      if (response.statusCode < 200 || response.statusCode >= 300) {
        final error = decoded is Map ? decoded['error'] : null;
        final message = error is Map ? _text(error['message'], 400) : '';
        final code = error is Map ? _text(error['code'], 64) : '';
        throw SonderException(
          message.isEmpty
              ? '$fallback (HTTP ${response.statusCode}).'
              : message,
          httpStatus: response.statusCode,
          code: code,
          retryAfterSeconds:
              int.tryParse(response.headers['retry-after'] ?? ''),
        );
      }
      if (decoded == null) {
        throw SonderException('$fallback: unreadable response.');
      }
      return decoded;
    } on SonderException {
      rethrow;
    } on ResponseTooLargeException catch (error) {
      throw SonderException('$fallback: the response was too large.',
          cause: error);
    } on TimeoutException catch (error) {
      throw SonderException('$fallback: the server did not answer in time.',
          cause: error);
    } catch (error) {
      throw SonderException('$fallback: cannot reach the server.',
          cause: error);
    }
  }

  List<Map<String, dynamic>> _rows(Object? decoded, String key) {
    final rows = decoded is Map ? decoded[key] : null;
    return rows is List ? rows.whereType<Map<String, dynamic>>().toList() : [];
  }

  SonderEndpoint get _endpoint => SonderEndpoint(
        baseUrl: baseUrl,
        apiKey: apiKey,
        accountSession: accountSession,
      );

  @override
  Future<List<WorkRun>> workRuns() =>
      WorkRunsApi(_endpoint, timeout: timeout).list();

  @override
  Future<WorkRun?> cancelWorkRun(String id) {
    if (!isWorkRunId(id)) {
      throw ArgumentError.value(id, 'id', 'not a work run id');
    }
    return WorkRunsApi(_endpoint, timeout: timeout).cancel(id);
  }

  @override
  Future<List<JobSummary>> jobs() async => _rows(
          await _send(
              'GET', _uri('/v1/jobs', {'limit': '20'}), 'Could not load jobs'),
          'data')
      .map(JobSummary.fromJson)
      .toList();

  static String _encodedJobId(String jobId) {
    final trimmed = jobId.trim();
    if (trimmed.isEmpty || trimmed.contains('/')) {
      throw ArgumentError.value(jobId, 'jobId', 'invalid job id');
    }
    return Uri.encodeComponent(trimmed);
  }

  @override
  Future<JobStreamPage> jobStream(
    String jobId, {
    int after = 0,
    int maxEvents = 100,
    int maxBytes = 65536,
  }) async {
    final encoded = _encodedJobId(jobId);
    final decoded = await _send(
      'GET',
      _uri('/v1/jobs/$encoded/stream', {
        'after': '$after',
        'max_events': '$maxEvents',
        'max_bytes': '$maxBytes',
      }),
      'Could not load job output',
    );
    if (decoded is! Map) {
      throw SonderException('Could not load job output: unreadable response.');
    }
    return JobStreamPage.fromJson(Map<String, dynamic>.from(decoded));
  }

  @override
  Future<JobResultSnapshot> jobResult(String jobId) async {
    final encoded = _encodedJobId(jobId);
    final decoded = await _send(
      'GET',
      _uri('/v1/jobs/$encoded/result'),
      'Could not load job result',
    );
    if (decoded is! Map) {
      throw SonderException('Could not load job result: unreadable response.');
    }
    return JobResultSnapshot.fromJson(Map<String, dynamic>.from(decoded));
  }

  @override
  Future<JobSummary?> cancelJob(String jobId, {required String reason}) async {
    final encoded = _encodedJobId(jobId);
    final cleanReason = reason.trim();
    final boundedReason = cleanReason.isEmpty
        ? 'Cancelled from Runtime UI'
        : (cleanReason.length <= 256
            ? cleanReason
            : cleanReason.substring(0, 256));
    final decoded = await _send(
      'POST',
      _uri('/v1/jobs/$encoded/cancel'),
      'Could not cancel job',
      body: {'reason': boundedReason},
    );
    if (decoded is Map && decoded['job'] is Map) {
      return JobSummary.fromJson(
          Map<String, dynamic>.from(decoded['job'] as Map));
    }
    return null;
  }

  @override
  Future<List<FanoutSummary>> fanoutRuns() async => _rows(
          await _send('GET', _uri('/v1/fanout', {'limit': '20'}),
              'Could not load fanout runs'),
          'runs')
      .map(FanoutSummary.fromJson)
      .toList();

  @override
  Future<List<ComputeNode>> computeNodes() async => _rows(
          await _send('GET', _uri('/v1/compute/nodes', {'limit': '32'}),
              'Could not load compute nodes'),
          'nodes')
      .map(ComputeNode.fromJson)
      .toList();

  @override
  Future<ApprovalsPage> approvals({int limit = 20}) async =>
      ApprovalsPage.fromSnapshot(
          await ApprovalsApi(_endpoint, timeout: timeout).list(limit: limit));

  @override
  Future<IssuedApproval> approveCall(String callId,
          {required Duration ttl, String tool = '', String digest = ''}) =>
      ApprovalsApi(_endpoint, timeout: timeout)
          .approve(callId, ttl: ttl, tool: tool, digest: digest);

  @override
  Future<void> denyCall(String callId,
          {String tool = '', String digest = ''}) =>
      ApprovalsApi(_endpoint, timeout: timeout)
          .deny(callId, tool: tool, digest: digest);

  @override
  Future<void> revokeApproval(String nonce) =>
      ApprovalsApi(_endpoint, timeout: timeout).revoke(nonce);

  @override
  Future<PermissionMode?> permissionMode() => SonderApi(
        baseUrl: baseUrl,
        apiKey: apiKey,
        accountSession: accountSession,
      ).fetchPermissionMode();

  @override
  Future<ToolInventory> toolInventory({String? category}) =>
      ToolInventoryApi(_endpoint, timeout: toolInventoryTimeout)
          .get(category: category);

  @override
  Future<ToolInventory> refreshToolInventory() =>
      ToolInventoryApi(_endpoint, timeout: toolInventoryTimeout).refresh();

  @override
  Future<EcosystemReading> ecosystem() => SonderApi(
        baseUrl: baseUrl,
        apiKey: apiKey,
        accountSession: accountSession,
      ).ecosystemStatus();

  @override
  Future<ModelCatalog> modelCatalog() => SonderApi(
        baseUrl: baseUrl,
        apiKey: apiKey,
        accountSession: accountSession,
      ).modelCatalog();

  @override
  Future<OperationsEventsPage> operationsEvents({
    int limit = 50,
    String? cursor,
  }) async {
    final clamped = limit.clamp(1, 200);
    final query = <String, String>{'limit': '$clamped'};
    final cleanCursor = cursor?.trim() ?? '';
    if (cleanCursor.isNotEmpty) {
      if (cleanCursor.length > 128) {
        throw ArgumentError.value(cursor, 'cursor', 'cursor exceeds 128 chars');
      }
      query['cursor'] = cleanCursor;
    }
    final decoded = await _send(
      'GET',
      _uri('/v1/observability/operations-events', query),
      'Could not load audit log',
    );
    if (decoded is! Map) {
      throw SonderException('Could not load audit log: unreadable response.');
    }
    return OperationsEventsPage.fromJson(Map<String, dynamic>.from(decoded));
  }

  @override
  Future<ScopedExtensionRecord?> controlExtension(
    String extensionId,
    String action, {
    required String scope,
    String? projectId,
  }) async {
    final cleanAction = action.trim().toLowerCase();
    if (!const {'enable', 'disable', 'repair'}.contains(cleanAction)) {
      throw ArgumentError.value(action, 'action', 'unsupported extension action');
    }
    final cleanId = extensionId.trim();
    if (cleanId.isEmpty || cleanId.contains('/')) {
      throw ArgumentError.value(extensionId, 'extensionId', 'invalid extension id');
    }
    final cleanScope = scope.trim().isEmpty ? 'global' : scope.trim();
    final cleanProject = projectId?.trim() ?? '';
    final decoded = await _send(
      'POST',
      _uri('/v1/extensions/registry/${Uri.encodeComponent(cleanId)}/$cleanAction'),
      'Could not $cleanAction extension $cleanId',
      body: {
        'scope': cleanScope,
        if (cleanProject.isNotEmpty) 'project_id': cleanProject,
      },
    );
    final raw = decoded is Map ? decoded['extension'] : null;
    if (raw is! Map || raw['extension_id'] == null) return null;
    return ScopedExtensionRecord.fromJson(Map<String, dynamic>.from(raw));
  }

  static String _encodedFanoutId(String runId) {
    final trimmed = runId.trim();
    if (trimmed.isEmpty || trimmed.length > 80 || trimmed.contains('/')) {
      throw ArgumentError.value(runId, 'runId', 'invalid fanout run id');
    }
    return Uri.encodeComponent(trimmed);
  }

  @override
  Future<FanoutReceipt> fanoutReceipt(String runId) async {
    final encoded = _encodedFanoutId(runId);
    final decoded = await _send(
      'GET',
      _uri('/v1/fanout/$encoded'),
      'Could not load fanout receipt',
    );
    if (decoded is! Map) {
      throw SonderException('Could not load fanout receipt: unreadable response.');
    }
    return FanoutReceipt.fromJson(Map<String, dynamic>.from(decoded));
  }

  @override
  Future<FanoutReceipt> cancelFanout(
    String runId, {
    String? idempotencyKey,
  }) async {
    final encoded = _encodedFanoutId(runId);
    final decoded = await _send(
      'POST',
      _uri('/v1/fanout/$encoded/cancel'),
      'Could not cancel fanout run',
      body: const {},
      extraHeaders: {
        'Idempotency-Key': idempotencyKey ?? newIdempotencyKey('fanout-cancel'),
      },
    );
    if (decoded is! Map) {
      throw SonderException('Could not cancel fanout run: unreadable response.');
    }
    return FanoutReceipt.fromJson(Map<String, dynamic>.from(decoded));
  }

  @override
  Future<FanoutReceipt> resumeFanout(
    String runId, {
    bool includeFailed = false,
    bool retryUnknown = false,
    String? idempotencyKey,
    Duration? timeout,
  }) async {
    final encoded = _encodedFanoutId(runId);
    final decoded = await _send(
      'POST',
      _uri('/v1/fanout/$encoded/resume'),
      'Could not resume fanout run',
      body: {
        'include_failed': includeFailed,
        'retry_unknown': retryUnknown,
      },
      extraHeaders: {
        'Idempotency-Key': idempotencyKey ?? newIdempotencyKey('fanout-resume'),
      },
      // The server runs the resumed models before it answers.
      timeout: timeout ?? fanoutResumeFallbackTimeout,
    );
    if (decoded is! Map) {
      throw SonderException('Could not resume fanout run: unreadable response.');
    }
    return FanoutReceipt.fromJson(Map<String, dynamic>.from(decoded));
  }

  @override
  Future<FanoutSynthesis> synthesizeFanout(
    String runId, {
    String synthModel = '',
    String? idempotencyKey,
  }) async {
    final encoded = _encodedFanoutId(runId);
    final decoded = await _send(
      'POST',
      _uri('/v1/fanout/$encoded/synthesize'),
      'Could not synthesize fanout run',
      body: {'synth_model': synthModel.trim()},
      extraHeaders: {
        'Idempotency-Key': idempotencyKey ?? newIdempotencyKey('fanout-synth'),
      },
      // The server generates the synthesis before it answers.
      timeout: fanoutSynthesisTimeout,
    );
    if (decoded is! Map) {
      throw SonderException(
          'Could not synthesize fanout run: unreadable response.');
    }
    return FanoutSynthesis.fromJson(Map<String, dynamic>.from(decoded));
  }
}
