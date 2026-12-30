import 'dart:async';

import '../context_defaults.dart';
import '../account_session.dart';
import '../api.dart';
import '../local_manager.dart';
import '../models.dart';
import '../settings.dart';
import '../settings/timeouts.dart'
    show chatTimeoutDefaultSeconds, streamStallDefaultSeconds;
import 'turn_progress.dart';
import 'turn_stats.dart';

export '../api/stream.dart' show ChatStreamToolEvent, ToolRunResult;

/// Everything the chat workspace needs from a server, behind one seam.
///
/// The chat controller talks only to this interface so its behaviour
/// (streaming, cancellation, work runs, approvals, the status poll) is
/// testable with a double. [SonderApiChatBackend] adapts lane A's
/// [SonderApiPort] (`chatStream(cancel:)`, `recordFeedback`, `workRuns`,
/// `approvals`) to it.
abstract class ChatBackend {
  /// The server this backend talks to, for display.
  String get serverUrl;

  /// Start one turn. The returned [ChatTurn] streams events until a
  /// [TurnDone] (then closes) or an error; [ChatTurn.cancel] closes it.
  ChatTurn startTurn(TurnRequest request);

  /// Passive learning feedback (`/accept`, `/edited`, `/copied`). Owns its
  /// own request and is never cancelled by Stop.
  Future<void> recordFeedback(String command, TurnRequest context);

  Future<SystemInfo> systemInfo({String? sessionId, String? project});
  Future<ServerCapabilities?> fetchCapabilities();
  Future<WhoamiInfo?> fetchWhoami();
  Future<List<String>> listModels();

  /// `/v1/models` ids with each row's routing field: the picker's labels
  /// when the ecosystem document cannot be read (a non-administrator).
  Future<ModelCatalog> modelCatalog();

  /// The runtime's provider bindings (`GET /v1/sonder/ecosystem`), used only
  /// to label routes and exact models in the picker.
  Future<EcosystemReading> ecosystemStatus();
  Future<CommandCatalog> fetchCommands();
  Future<PermissionMode?> fetchPermissionMode();
  Future<ClientSchemaEnvelope?> fetchClientSchema() async => null;
  Future<ClientReconnectResponse?> reconnectClient(
          ClientReconnectRequest request) async =>
      null;
  Future<PermissionMode> setPermissionMode(String mode,
      {bool confirmBypass = false});

  /// Execute a `client` tool on the user's PC (desktop native or web companion).
  Future<ClientToolExecResult> executeClientTool({
    required String callId,
    required String tool,
    required Map<String, dynamic> args,
    String risk = '',
    String mode = 'manual',
    String workspaceRoot = '',
    bool approved = false,
    String approvalToken = '',
    String argsDigest = '',
    String companionUrl = Settings.defaultClientAgentUrl,
    String companionToken = '',
  });

  /// Post a client-executed tool result to `POST /v1/client-tools/<callId>/result`.
  Future<void> submitClientToolResult(
    String callId, {
    required bool ok,
    String output = '',
    String error = '',
    bool denied = false,
    String session = '',
  });

  Future<WorkRun> getWorkRun(String id);
  Future<WorkRun> cancelWorkRun(String id);
  Future<List<WorkRun>> listWorkRuns();

  /// List durable server sessions (`GET /v1/sessions`), or null when the
  /// server/role does not expose them.
  Future<SessionPage?> listServerSessions({int limit = 50}) async => null;

  /// Replay one server session (`GET /v1/sessions/<id>/replay`), or null when
  /// unavailable.
  Future<SessionReplay?> replayServerSession(String sessionId) async => null;

  /// Export one server session as JSON (`GET /v1/sessions/<id>/export`,
  /// admin), or null when unavailable. Throws [SonderException] on refusal.
  Future<SessionExport?> exportServerSession(String sessionId) async => null;

  /// The server's own record of the pending call [callId]
  /// (`GET /v1/approvals`): its tool, digest and redacted arguments. The
  /// approval sheet is drawn only from this, never from reply text.
  Future<PendingCallLookup> lookupPendingCall(String callId);

  /// Approve exactly one refused call once (`POST /v1/approvals/<call_id>`),
  /// bound to the [tool] and [digest] the person was shown.
  Future<ApprovalOutcome> approveCall(String callId,
      {Duration ttl, String tool, String digest});

  /// Decline one pending call (`POST /v1/approvals/deny/<call_id>`), bound
  /// to [tool] and [digest] so an in-flight waiting turn stops waiting.
  Future<ApprovalOutcome> denyCall(String callId,
      {String tool = '', String digest = ''});

  /// Release anything held (open turns, clients).
  void dispose() {}
}

/// Optional cursor-pagination capability for [ChatBackend] implementations
/// that support `GET /v1/sessions?limit&after`.
abstract interface class PaginatedServerSessionsBackend implements ChatBackend {
  Future<SessionPage?> listServerSessionsPage({
    int limit = 50,
    String after = '',
  });
}

/// What to send for one turn.
class TurnRequest {
  final List<ChatMessage> history;
  final String model;
  final String contextSize;
  final String sessionId;
  final String project;
  final bool allowApproximateLocation;

  /// The `session_temperature` to send: a number 0..2, `'auto'`, or null to
  /// leave the session's value alone (see [SessionTemperatureSync]).
  final Object? sessionTemperature;

  /// The `session_top_k` to send: an integer 1..200, `'auto'`, or null to
  /// leave the session's value alone (see [SessionTopKSync]).
  final Object? sessionTopK;

  /// The `session_reasoning_effort` to send: `off`..`xhigh`, `'auto'`, or null
  /// to leave the session's value alone (see [SessionEffortSync]).
  final Object? sessionReasoningEffort;

  /// The `persona` to send: `'auto'`, `'off'`, one of the 9 persona names, or
  /// null to leave the server default / session pin alone (see
  /// [SessionPersonaSync]).
  final String? persona;

  /// Optional non-default `execution_mode` override (`single`, `ensemble`,
  /// `fanout`), or null for Auto (omitted from `/v1/chat/completions`).
  final String? executionMode;

  /// `'client'` asks the server not to inject its durable history (server
  /// S5). Set after a session rotation, so a cancelled first turn cannot be
  /// resurrected from the server side.
  final String? historyMode;

  /// Whether `X-Sonder-Client-Exec: 1` should be advertised on this turn.
  final bool clientExec;

  const TurnRequest({
    required this.history,
    required this.model,
    this.contextSize = contextSizeDefault,
    this.sessionId = '',
    this.project = '',
    this.allowApproximateLocation = false,
    this.sessionTemperature,
    this.sessionTopK,
    this.sessionReasoningEffort,
    this.persona,
    this.executionMode,
    this.historyMode,
    this.clientExec = true,
  });
}

/// Events of one turn, in order: any number of [TurnPhase] / [TurnDelta],
/// then exactly one [TurnDone]. Failures arrive as a stream error.
sealed class TurnEvent {
  const TurnEvent();
}

/// What the turn is doing now (`routing`, `thinking`, a tool name,
/// `model call 2`, `writing`). Sent when the phase changes, and again when
/// the server records new activity under the same phase, so a listener can
/// tell progress from silence.
class TurnPhase extends TurnEvent {
  final String phase;
  final int? tokensIn;
  final bool localFallback;
  const TurnPhase(this.phase, {this.tokensIn, this.localFallback = false});
}

class TurnTelemetry extends TurnEvent {
  final TurnStats stats;
  final int sequence;
  const TurnTelemetry(this.stats, {required this.sequence});
}

/// Why the turn is waiting, in the server's words (plain text), for example
/// "waiting for memory to load <model>". An empty [text] clears it, as does
/// the first answer text.
class TurnStatus extends TurnEvent {
  final String text;
  const TurnStatus(this.text);
}

/// More answer text. Appended in order.
class TurnDelta extends TurnEvent {
  final String text;
  const TurnDelta(this.text);
}

/// More reasoning/thinking text streamed live before or alongside the answer.
class TurnReasoningDelta extends TurnEvent {
  final String text;
  const TurnReasoningDelta(this.text);
}

/// A live `sonder_tool` approval/execution update during the turn.
class TurnTool extends TurnEvent {
  final ChatStreamToolEvent tool;
  const TurnTool(this.tool);
}

/// The final reply. Its text replaces whatever the deltas built up.
class TurnDone extends TurnEvent {
  final ChatReply reply;
  const TurnDone(this.reply);
}

/// One in-flight turn. [cancel] is idempotent and closes the request that
/// belongs to *this* turn only.
abstract class ChatTurn {
  Stream<TurnEvent> get events;
  void cancel();
}

enum ApprovalStatus { approved, unsupported, forbidden, failed }

/// The result of [ChatBackend.lookupPendingCall]. [call] is set only when
/// [status] is [ApprovalStatus.approved], meaning "found and approvable".
class PendingCallLookup {
  final ApprovalStatus status;
  final PendingApproval? call;
  final String message;

  const PendingCallLookup(this.status, {this.call, this.message = ''});

  bool get found => call != null;
}

class ApprovalOutcome {
  final ApprovalStatus status;
  final String nonce;
  final int ttlSeconds;
  final String message;

  const ApprovalOutcome(
    this.status, {
    this.nonce = '',
    this.ttlSeconds = 0,
    this.message = '',
  });
}

/// The adapter over lane A's [SonderApiPort].
///
///  * One long-lived API instance per backend (per server identity): Stop,
///    feedback, work runs and approvals all talk to the same [SonderApi].
///  * Each turn owns its own [CancelToken], so Stop cancels exactly that
///    turn's request and never a passive feedback call or another turn.
///  * Turns stream through [SonderApiPort.chatStream] (deltas, then the
///    final reply); a server that answers with plain JSON still yields one
///    [TurnDone].
///  * Work runs and approvals use lane A's [WorkRunsApi] / [ApprovalsApi].
///  * Live progress: the stream's own milestones (headers, first text) and
///    the activity in each status reading the controller already polls
///    during a turn become [TurnPhase]s ([TurnProgress]).
class SonderApiChatBackend
    implements ChatBackend, PaginatedServerSessionsBackend {
  final SonderApiPort api;

  /// Turns still streaming; status readings report progress to them.
  final List<_ApiTurn> _open = <_ApiTurn>[];

  /// Activity spans running at the last status reading with no turn open:
  /// they belong to other work, never to the next turn.
  Set<String> _runningBefore = const <String>{};

  SonderApiChatBackend.withApi(this.api);

  SonderApiChatBackend({
    required String baseUrl,
    String apiKey = '',
    AccountSession? accountSession,
    Duration chatTimeout = const Duration(seconds: chatTimeoutDefaultSeconds),
    Duration streamStallTimeout =
        const Duration(seconds: streamStallDefaultSeconds),
  }) : api = SonderApi(
          baseUrl: baseUrl,
          apiKey: apiKey,
          accountSession: accountSession,
          chatTimeout: chatTimeout,
          streamStallTimeout: streamStallTimeout,
        );

  factory SonderApiChatBackend.fromSettings(Settings settings) =>
      SonderApiChatBackend(
        baseUrl: settings.serverUrl,
        apiKey: settings.apiKey,
        accountSession: settings.accountSession,
        chatTimeout: Duration(seconds: settings.chatTimeoutSeconds),
        streamStallTimeout: Duration(seconds: settings.streamStallSeconds),
      );

  @override
  String get serverUrl => api.baseUrl;

  @override
  ChatTurn startTurn(TurnRequest request) {
    late final _ApiTurn turn;
    turn = _ApiTurn(api, request,
        runningBefore: _runningBefore, onClosed: () => _open.remove(turn));
    _open.add(turn);
    return turn;
  }

  @override
  Future<void> recordFeedback(String command, TurnRequest context) =>
      api.recordFeedback(
        command,
        model: context.model,
        contextSize: context.contextSize,
        sessionId: context.sessionId,
        project: context.project,
      );

  @override
  Future<SystemInfo> systemInfo({String? sessionId, String? project}) async {
    final info = await api.systemInfo(sessionId: sessionId, project: project);
    final activity = info.activity;
    if (_open.isEmpty) {
      _runningBefore = {
        for (final span in activity?.active ?? const <ActivityResponse>[])
          span.id,
      };
    }
    for (final turn in List<_ApiTurn>.of(_open)) {
      turn.observe(activity);
    }
    return info;
  }

  @override
  Future<ServerCapabilities?> fetchCapabilities() => api.fetchCapabilities();

  @override
  Future<WhoamiInfo?> fetchWhoami() => api.fetchWhoami();

  @override
  Future<List<String>> listModels() => api.listModels();

  @override
  Future<ModelCatalog> modelCatalog() => api.modelCatalog();

  @override
  Future<EcosystemReading> ecosystemStatus() => api.ecosystemStatus();

  @override
  Future<CommandCatalog> fetchCommands() => api.fetchCommands();

  @override
  Future<PermissionMode?> fetchPermissionMode() => api.fetchPermissionMode();

  @override
  Future<ClientSchemaEnvelope?> fetchClientSchema() => api.fetchClientSchema();

  @override
  Future<ClientReconnectResponse?> reconnectClient(
          ClientReconnectRequest request) =>
      api.reconnectClient(request);

  @override
  Future<PermissionMode> setPermissionMode(String mode,
      {bool confirmBypass = false}) async {
    try {
      return await api.setPermissionMode(mode, confirmBypass: confirmBypass);
    } on SonderException catch (e) {
      throw normalizeModeError(e);
    }
  }

  @override
  Future<ClientToolExecResult> executeClientTool({
    required String callId,
    required String tool,
    required Map<String, dynamic> args,
    String risk = '',
    String mode = 'manual',
    String workspaceRoot = '',
    bool approved = false,
    String approvalToken = '',
    String argsDigest = '',
    String companionUrl = Settings.defaultClientAgentUrl,
    String companionToken = '',
  }) =>
      LocalManager.executeClientTool(
        callId: callId,
        tool: tool,
        args: args,
        risk: risk,
        mode: mode,
        workspaceRoot: workspaceRoot,
        approved: approved,
        approvalToken: approvalToken,
        argsDigest: argsDigest,
        companionUrl: companionUrl,
        companionToken: companionToken,
      );

  @override
  Future<void> submitClientToolResult(
    String callId, {
    required bool ok,
    String output = '',
    String error = '',
    bool denied = false,
    String session = '',
  }) =>
      api.submitClientToolResult(
        callId,
        ok: ok,
        output: output,
        error: error,
        denied: denied,
        session: session,
      );

  /// Work runs need a developer or admin account; say so in those words.
  Future<T> _workRuns<T>(Future<T> Function(WorkRunsApi runs) call) async {
    try {
      return await call(api.workRuns);
    } on SonderException catch (e) {
      if (e.httpStatus == 403) {
        throw e.copyWith(
            message: 'Work runs need a developer or admin account.');
      }
      rethrow;
    }
  }

  @override
  Future<WorkRun> getWorkRun(String id) => _workRuns((r) => r.get(id));

  @override
  Future<WorkRun> cancelWorkRun(String id) => _workRuns((r) => r.cancel(id));

  @override
  Future<List<WorkRun>> listWorkRuns() => _workRuns((r) => r.list());

  @override
  Future<SessionPage?> listServerSessions(
      {int limit = 50, String after = ''}) async {
    try {
      return await api.sessions.list(limit: limit, after: after);
    } catch (_) {
      return null;
    }
  }

  @override
  Future<SessionPage?> listServerSessionsPage(
          {int limit = 50, String after = ''}) =>
      listServerSessions(limit: limit, after: after);

  @override
  Future<SessionReplay?> replayServerSession(String sessionId) async {
    try {
      return await api.sessions.replay(sessionId);
    } catch (_) {
      return null;
    }
  }

  @override
  Future<SessionExport?> exportServerSession(String sessionId) =>
      api.sessions.export(sessionId);

  @override
  Future<PendingCallLookup> lookupPendingCall(String callId) async {
    try {
      final snapshot = await api.approvals.list(limit: 200);
      if (snapshot == null) {
        return const PendingCallLookup(ApprovalStatus.unsupported);
      }
      for (final call in snapshot.pending) {
        if (call.callId == callId) {
          return PendingCallLookup(ApprovalStatus.approved, call: call);
        }
      }
      return PendingCallLookup(ApprovalStatus.failed,
          message: 'No refused call $callId is waiting for approval on this '
              'server. It may already have run, been approved, or aged out.');
    } on SonderException catch (e) {
      if (e.httpStatus == 401 || e.httpStatus == 403) {
        return const PendingCallLookup(ApprovalStatus.forbidden,
            message: 'Approvals need a developer or admin account.');
      }
      return PendingCallLookup(ApprovalStatus.failed, message: e.message);
    }
  }

  @override
  Future<ApprovalOutcome> approveCall(String callId,
      {Duration ttl = const Duration(minutes: 15),
      String tool = '',
      String digest = ''}) async {
    try {
      final issued = await api.approvals
          .approve(callId, ttl: ttl, tool: tool, digest: digest);
      return ApprovalOutcome(ApprovalStatus.approved,
          nonce: issued.nonce,
          ttlSeconds:
              issued.ttlSeconds > 0 ? issued.ttlSeconds : ttl.inSeconds);
    } on SonderException catch (e) {
      if (e.code == ApprovalsApi.unavailableCode) {
        return const ApprovalOutcome(ApprovalStatus.unsupported);
      }
      if (localOpenRefusalCodes.contains(e.code)) {
        // Not a missing role: the server's message names what does work.
        return ApprovalOutcome(ApprovalStatus.failed, message: e.message);
      }
      if (e.httpStatus == 401 || e.httpStatus == 403) {
        return const ApprovalOutcome(ApprovalStatus.forbidden,
            message: ApprovalsApi.forbiddenToIssue);
      }
      return ApprovalOutcome(ApprovalStatus.failed, message: e.message);
    }
  }

  @override
  Future<ApprovalOutcome> denyCall(String callId,
      {String tool = '', String digest = ''}) async {
    try {
      await api.approvals.deny(callId, tool: tool, digest: digest);
      return const ApprovalOutcome(ApprovalStatus.approved);
    } on SonderException catch (e) {
      if (e.code == ApprovalsApi.unavailableCode) {
        return const ApprovalOutcome(ApprovalStatus.unsupported);
      }
      if (e.httpStatus == 401 || e.httpStatus == 403) {
        return const ApprovalOutcome(ApprovalStatus.forbidden,
            message: 'Denying tool calls needs an administrator account.');
      }
      return ApprovalOutcome(ApprovalStatus.failed, message: e.message);
    }
  }

  @override
  void dispose() {}
}

/// Mode errors from today's API arrive as the stringified server map
/// (`{message: ..., code: FORBIDDEN}`). Turn them into words, and keep the
/// 403 recognisable so the chip can go read-only.
SonderException normalizeModeError(SonderException e) {
  // A local-open server refusing a raise: its message is the explanation,
  // and an administrator account would not change the answer.
  if (localOpenRefusalCodes.contains(e.code)) return e;
  final raw = e.message;
  final forbidden = e.httpStatus == 403 ||
      e.code == 'FORBIDDEN' ||
      raw.contains('FORBIDDEN') ||
      raw.contains('forbidden');
  if (forbidden) {
    return SonderException('Only an administrator can change the mode.',
        httpStatus: 403, code: 'FORBIDDEN', cause: e);
  }
  if (raw.contains('{') || raw.contains('Map')) {
    final match = RegExp(r'message:\s*([^,}]+)').firstMatch(raw);
    final text = match?.group(1)?.trim() ?? '';
    return SonderException(
        text.isEmpty ? 'The server did not accept the mode change.' : text,
        httpStatus: e.httpStatus,
        code: e.code,
        cause: e);
  }
  return e;
}

class _ApiTurn implements ChatTurn {
  final CancelToken _cancel = CancelToken();
  final _controller = StreamController<TurnEvent>();
  final TurnProgress _progress;
  final void Function()? _onClosed;

  _ApiTurn(SonderApiPort api, TurnRequest request,
      {Set<String> runningBefore = const <String>{}, void Function()? onClosed})
      : _progress =
            TurnProgress(model: request.model, preexisting: runningBefore),
        _onClosed = onClosed {
    unawaited(_run(api, request));
  }

  void _phase() {
    if (_controller.isClosed || _cancel.isCancelled) return;
    _controller.add(TurnPhase(_progress.phase));
  }

  /// A status reading arrived while this turn streams.
  void observe(ActivityStatus? activity) {
    if (_progress.observe(activity)) _phase();
  }

  Future<void> _run(SonderApiPort api, TurnRequest r) async {
    final nativeToolIds = <int, String>{};
    final nativeToolNames = <int, String>{};
    final nativeToolArgs = <int, StringBuffer>{};
    try {
      await for (final event in api.chatStream(
        r.history,
        model: r.model,
        contextSize: r.contextSize,
        sessionId: r.sessionId,
        project: r.project,
        allowApproximateLocation: r.allowApproximateLocation,
        sessionTemperature: r.sessionTemperature,
        sessionTopK: r.sessionTopK,
        sessionReasoningEffort: r.sessionReasoningEffort,
        persona: r.persona,
        executionMode: r.executionMode,
        history: r.historyMode,
        clientExec: r.clientExec,
        cancel: _cancel,
      )) {
        if (_cancel.isCancelled) break;
        switch (event) {
          case ChatStreamOpened(:final localFallback):
            // Headers arrive early for a model turn the server committed
            // to; routed work and slash commands send them with the answer.
            if (_progress.opened() || localFallback) {
              _controller.add(TurnPhase(_progress.phase, localFallback: localFallback));
            }
          case ChatStreamKeepAlive():
            // Proves the link is alive, not that the turn progressed.
            break;
          case ChatStreamStatus(:final text):
            _controller.add(TurnStatus(text));
          case ChatStreamTelemetry(:final stats, :final sequence):
            _controller.add(TurnTelemetry(stats, sequence: sequence));
          case ChatStreamReasoningDelta(:final text):
            if (text.isNotEmpty) {
              if (_progress.reasoned()) _phase();
              _controller.add(TurnReasoningDelta(text));
            }
          case ChatStreamToolCallDelta(
              :final index,
              :final id,
              :final name,
              :final argumentsDelta,
            ):
            if (id.isNotEmpty) nativeToolIds[index] = id;
            if (name.isNotEmpty) nativeToolNames[index] = name;
            if (argumentsDelta.isNotEmpty) {
              final buf = nativeToolArgs.putIfAbsent(index, StringBuffer.new);
              if (buf.length < 4096) {
                buf.write(argumentsDelta);
              }
            }
            final resolvedName = nativeToolNames[index] ?? '';
            if (resolvedName.isNotEmpty) {
              final resolvedId = nativeToolIds[index] ?? 'model-tool-$index';
              final detail = nativeToolArgs[index]?.toString() ?? '';
              final synth = ChatStreamToolEvent(
                id: resolvedId,
                callId: resolvedId,
                tool: resolvedName,
                phase: 'running',
                state: 'running',
                detail: detail,
                argumentsReported: detail.isNotEmpty,
              );
              if (_progress.toolEvent(synth)) _phase();
              _controller.add(TurnTool(synth));
            }
          case ChatStreamToolEvent():
            if (_progress.toolEvent(event)) _phase();
            _controller.add(TurnTool(event));
          case ChatStreamDelta(:final text):
            if (text.isNotEmpty) {
              if (_progress.wrote()) _phase();
              _controller.add(TurnDelta(text));
            }
          case ChatStreamDone(:final reply):
            _controller.add(TurnDone(reply));
        }
      }
    } catch (e, st) {
      if (!_cancel.isCancelled) _controller.addError(e, st);
    } finally {
      _onClosed?.call();
      if (!_controller.isClosed) await _controller.close();
    }
  }

  @override
  Stream<TurnEvent> get events => _controller.stream;

  /// Cancels this turn's request only (its own token).
  @override
  void cancel() => _cancel.cancel();
}
