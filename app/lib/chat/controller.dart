import 'dart:async';

import 'package:flutter/foundation.dart';
import 'package:flutter/widgets.dart' show AppLifecycleState;

import '../api.dart';
import '../chat_store.dart';
import '../local_manager.dart';
import '../models.dart';
import '../runtime/model_routing.dart';
import '../settings.dart';
import '../settings/execution_mode_choice.dart' show normalizeExecutionMode;
import '../settings/persona_choice.dart' show normalizePersona;
import '../settings/reasoning_effort.dart' show normalizeEffort;
import 'backend.dart';
import 'commands.dart';
import 'connection.dart';
import 'permission_rules.dart';
import 'session_effort.dart';
import 'session_persona.dart';
import 'session_temperature.dart';

/// One transcript row: a stored [message] plus client-only facts that are
/// never persisted or sent (a stable id for keys, whether Retry applies,
/// how long a failure took).
class ChatEntry {
  final int id;
  final ChatMessage message;
  final bool retryable;
  final int? elapsedMs;
  final List<ChatStreamToolEvent> toolCalls;

  const ChatEntry(this.id, this.message,
      {this.retryable = false,
      this.elapsedMs,
      this.toolCalls = const []});

  ChatEntry withMessage(ChatMessage next,
          {bool? retryable,
          int? elapsedMs,
          List<ChatStreamToolEvent>? toolCalls}) =>
      ChatEntry(id, next,
          retryable: retryable ?? this.retryable,
          elapsedMs: elapsedMs ?? this.elapsedMs,
          toolCalls: toolCalls ?? this.toolCalls);
}

/// What the in-flight turn is doing, for the live line.
class LiveTurn {
  final DateTime startedAt;
  final String phase;
  final String model;
  final int? tokensIn;

  /// Why the server is holding the turn (plain text), or null. Set by a
  /// status comment, cleared by the first answer text.
  final String? waitStatus;

  /// Active/recent `sonder_tool` calls during this turn.
  final List<ChatStreamToolEvent> toolCalls;

  /// Whole seconds since the turn started. Advanced by the controller's
  /// 1 Hz tick and never behind the wall clock, so it is right after the app
  /// was suspended and testable under fake time.
  final int elapsedSeconds;

  const LiveTurn({
    required this.startedAt,
    this.phase = 'routing',
    this.model = '',
    this.tokensIn,
    this.waitStatus,
    this.toolCalls = const [],
    this.elapsedSeconds = 0,
  });

  LiveTurn copyWith({
    String? phase,
    int? tokensIn,
    int? elapsedSeconds,
    String? waitStatus,
    bool clearWaitStatus = false,
    List<ChatStreamToolEvent>? toolCalls,
  }) =>
      LiveTurn(
        startedAt: startedAt,
        phase: phase ?? this.phase,
        model: model,
        tokensIn: tokensIn ?? this.tokensIn,
        waitStatus: clearWaitStatus ? null : waitStatus ?? this.waitStatus,
        toolCalls: toolCalls ?? this.toolCalls,
        elapsedSeconds: elapsedSeconds ?? this.elapsedSeconds,
      );
}

const workCapacityCode = 'WORK_CAPACITY_EXHAUSTED';

/// The words for a 429 WORK_CAPACITY_EXHAUSTED, instead of the server's
/// route instructions.
const workCapacityText =
    'Every work slot on the PC is busy. Stop a running work run, or retry '
    'in a moment.';

bool isWorkCapacityError(SonderException e) =>
    e.code == workCapacityCode ||
    e.message.contains('routed work capacity is busy');

/// True for a stored error message produced from a capacity refusal.
bool isWorkCapacityMessage(ChatMessage m) =>
    m.error && m.diagnostic.contains(workCapacityCode);

/// True when two transcripts differ in length or at any position's role,
/// content, or error state.
bool transcriptsDiffer(List<ChatMessage> a, List<ChatMessage> b) {
  if (a.length != b.length) return true;
  for (var i = 0; i < a.length; i++) {
    if (a[i].role != b[i].role ||
        a[i].content != b[i].content ||
        a[i].error != b[i].error) {
      return true;
    }
  }
  return false;
}

/// [server] (a replayed transcript, role and content only) merged onto
/// [local] position by position, so a replay never wipes what only the app
/// keeps (tool cards, reasoning, response metadata, diagnostics):
///
/// * same role and content: the local message, untouched;
/// * same role, different content: the server's content (and no error
///   flag, since the server holds a finished message), with the local
///   reasoning, metadata, diagnostic and tool runs carried over;
/// * different role: a different message, so the server's replaces it;
/// * server extras are appended; local extras beyond the server's
///   transcript are kept.
///
/// Pending rows in [local] are skipped (they are never persisted).
List<ChatMessage> mergeReplayedTranscript(
    List<ChatMessage> local, List<ChatMessage> server) {
  final kept = local.where((m) => !m.pending).toList(growable: false);
  final merged = <ChatMessage>[];
  for (var i = 0; i < server.length; i++) {
    final s = server[i];
    if (i >= kept.length) {
      merged.add(s);
      continue;
    }
    final l = kept[i];
    if (l.role != s.role) {
      merged.add(s);
    } else if (l.content == s.content) {
      merged.add(l);
    } else {
      merged.add(l.copyWith(content: s.content, error: false));
    }
  }
  for (var i = server.length; i < kept.length; i++) {
    merged.add(kept[i]);
  }
  return merged;
}

final RegExp _sensitiveArgKey = RegExp(
  r'token|secret|password|passwd|api[_-]?key|auth|bearer|cookie|credential|private[_-]?key',
  caseSensitive: false,
);

/// A key name that labels a credential: `password`, `DB_PASSWORD`,
/// `api_key`, `OPENAI_API_KEY`, `client_secret`, `GITHUB_TOKEN`,
/// `Authorization`, `auth`, ... (`tokens`/`tokenizer` and `author` are not).
const String _secretKeyName = r'[\w.-]*?(?:passw(?:or)?d|passphrase|secret|'
    r'token(?![a-z])|api[_-]?key|apikey|access[_-]?key|private[_-]?key|'
    r'credentials?|authorization|auth(?![a-z])|cookie)[\w.-]*';

/// A value: an already redacted marker, a quoted string, an auth scheme
/// plus its credential, or a run of characters up to a separator.
const String _secretValue =
    r'''(?:\[redacted\]|"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|'''
    r'''(?:bearer|basic|token)\s+[^\s,;}\]"']+|[^\s,;}\]]+)''';

/// `"key": "value"`, `'key': 'value'` (JSON, Python dict literals).
final RegExp _quotedSecretPair = RegExp(
  '(["\'])($_secretKeyName)\\1(\\s*[:=]\\s*)($_secretValue)',
  caseSensitive: false,
);

/// `key=value`, `key: value`, `KEY=value` (env dumps, headers, CLI flags,
/// Dart map literals).
final RegExp _bareSecretPair = RegExp(
  '(?<![\\w"\'])($_secretKeyName)(\\s*[:=]\\s*)($_secretValue)',
  caseSensitive: false,
);

/// Credential shapes recognisable without a key name.
final List<(RegExp, String)> _secretShapes = [
  (
    RegExp(r'-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?'
        r'(?:-----END [A-Z ]*PRIVATE KEY-----|$)'),
    '[redacted private key]'
  ),
  (RegExp(r'\bbearer\s+[A-Za-z0-9._~+/=-]+', caseSensitive: false),
    'Bearer [redacted]'),
  (RegExp(r'\beyJ[\w-]{6,}\.[\w-]{6,}\.[\w-]{6,}'), '[redacted]'),
  (RegExp(r'\bsk-[\w-]{16,}'), '[redacted]'),
  (RegExp(r'\bgh[pousr]_[A-Za-z0-9]{20,}'), '[redacted]'),
  (RegExp(r'\bgithub_pat_\w{20,}'), '[redacted]'),
  (RegExp(r'\bxox[abposr]-[A-Za-z0-9-]{10,}'), '[redacted]'),
  (RegExp(r'\bAKIA[0-9A-Z]{16}\b'), '[redacted]'),
];

/// `scheme://user:password@host`: keeps the user, drops the password.
final RegExp _urlCredentials =
    RegExp(r'(\b[a-z][a-z0-9+.-]*://[^\s/:@]+:)[^\s/@]+@', caseSensitive: false);

String _redactedLike(String value) {
  if (value.length >= 2 &&
      (value.startsWith('"') || value.startsWith("'")) &&
      value.endsWith(value[0])) {
    return '${value[0]}[redacted]${value[0]}';
  }
  return '[redacted]';
}

/// [text] with credentials replaced by `[redacted]`: key/value pairs whose
/// key names a credential (quoted JSON/dict keys and bare `KEY=value` /
/// `Key: value` forms), auth headers, credentials in URLs, private key
/// blocks and well-known token shapes. Best-effort pattern matching for
/// text persisted to disk; it is not a guarantee.
String redactCredentials(String text) {
  if (text.isEmpty) return text;
  var out = text.replaceAllMapped(
    _quotedSecretPair,
    (m) => '${m[1]}${m[2]}${m[1]}${m[3]}${_redactedLike(m[4]!)}',
  );
  out = out.replaceAllMapped(
    _bareSecretPair,
    (m) => '${m[1]}${m[2]}${_redactedLike(m[3]!)}',
  );
  out = out.replaceAllMapped(_urlCredentials, (m) => '${m[1]}[redacted]@');
  for (final (pattern, replacement) in _secretShapes) {
    out = out.replaceAll(pattern, replacement);
  }
  return out;
}

String _boundedRedacted(String text, int max) {
  // Bound first so the redaction work is bounded too; a value cut at the
  // limit still sits behind its key and is redacted.
  final bounded = text.length > max ? '${text.substring(0, max)}...' : text;
  return redactCredentials(bounded);
}

String _redactToolSummary(ChatStreamToolEvent e) {
  String raw;
  if (e.preview.trim().isNotEmpty) {
    raw = e.preview.trim();
  } else if (e.args.isNotEmpty) {
    raw = e.args.entries
        .map((kv) => _sensitiveArgKey.hasMatch(kv.key)
            ? '${kv.key}=[redacted]'
            : '${kv.key}=${kv.value}')
        .join(' ');
  } else if (e.detail.trim().isNotEmpty) {
    raw = e.detail.trim();
  } else if (e.code.trim().isNotEmpty) {
    raw = e.code.trim();
  } else {
    return '';
  }
  return _boundedRedacted(raw, 1024);
}

/// Convert a live [ChatStreamToolEvent] into a persisted [ChatToolRun].
///
/// Approval tokens, companion argument digests and the raw argument map are
/// never stored. The summary (the preview, or the arguments rendered as
/// `key=value` with credential-named keys blanked), the error and the first
/// 4096 characters of the output all pass through [redactCredentials].
ChatToolRun toolRunFromEvent(ChatStreamToolEvent e) {
  final resultText = (e.result?.output ?? '').isNotEmpty
      ? e.result!.output
      : (e.result?.stdoutTail ?? '');
  return ChatToolRun(
    id: e.id.isNotEmpty ? e.id : e.callId,
    callId: e.callId,
    name: e.tool,
    state: e.state,
    digest: e.digest,
    summary: _redactToolSummary(e),
    language: e.language,
    backend: e.backend,
    executionTarget: e.executionTarget,
    risk: e.risk,
    ok: e.ok,
    denied: e.denied,
    error: _boundedRedacted(e.error ?? '', 1024),
    output: _boundedRedacted(resultText, 4096),
  );
}

/// Rebuild a [ChatStreamToolEvent] for display from a persisted [ChatToolRun].
/// Pending approvals are restored as `expired` because the server-side pending
/// call may no longer exist and approval tokens are never persisted.
ChatStreamToolEvent toolEventFromRun(ChatToolRun run) {
  final expired = ChatToolRun.isPendingApprovalState(run.state);
  final state = expired ? 'expired' : run.state;
  final error = expired && run.error.isEmpty
      ? ChatToolRun.expiredApprovalMessage
      : (run.error.isEmpty ? null : run.error);
  return ChatStreamToolEvent(
    id: run.id.isNotEmpty ? run.id : run.callId,
    callId: run.callId,
    digest: run.digest,
    tool: run.name,
    language: run.language,
    preview: run.summary,
    backend: run.backend,
    executionTarget: run.executionTarget,
    phase: state,
    risk: run.risk,
    ok: run.ok,
    denied: run.denied,
    state: state,
    error: error,
    result: run.output.isNotEmpty
        ? ToolRunResult(ok: run.ok ?? (state == 'done'), output: run.output)
        : null,
  );
}

/// Outcome of a mode change request, for the shell to report.
enum ModeChangeOutcome { changed, declined, readOnly, failed, unchanged }

/// Chat state and behaviour, separate from widgets.
///
/// Owns messages, threads, send/cancel, the guarded status poll (P1-6),
/// session rotation (P1-9), connection state (P0-3) and the permission mode
/// (P0-4). The status poll updates [status] and [connection] only — two
/// [ValueNotifier]s that the status strip, the rail and the empty state
/// listen to — so a poll never rebuilds the transcript.
class ChatController extends ChangeNotifier {
  ChatBackend _backend;

  /// Called with a sentence for screen readers (P2-12).
  void Function(String message)? onAnnounce;

  ChatController(ChatBackend backend, {required String model})
      : _backend = backend,
        _model = model,
        connection =
            ValueNotifier(ConnectionStatus.connecting(backend.serverUrl));

  ChatBackend get backend => _backend;

  // -- Poll cadence -------------------------------------------------------
  static const idlePollInterval = Duration(seconds: 5);
  static const turnPollInterval = Duration(seconds: 1);
  static const modePollInterval = Duration(seconds: 15);

  final ValueNotifier<SystemInfo?> status = ValueNotifier<SystemInfo?>(null);
  final ValueNotifier<ConnectionStatus> connection;
  final ValueNotifier<LiveTurn?> live = ValueNotifier<LiveTurn?>(null);

  Timer? _pollTimer;
  Timer? _modeTimer;
  Timer? _liveTimer;
  bool _pollInFlight = false;
  bool _modeInFlight = false;

  /// Bumped when the server/key/account changes. A status, mode or model
  /// read that started under an older generation is discarded on return,
  /// and its in-flight flag no longer blocks the new identity's reads.
  int _backendGeneration = 0;
  bool _paused = false;
  bool _started = false;
  bool _disposed = false;

  /// Number of status requests actually issued (tests and diagnostics).
  int statusRequests = 0;

  // -- Transcript -----------------------------------------------------------
  final List<ChatEntry> _entries = <ChatEntry>[];
  List<ChatEntry> get entries => List.unmodifiable(_entries);
  List<ChatMessage> get messages => _entries.map((e) => e.message).toList();
  int _nextId = 1;

  List<ChatThread> _threads = const [];
  List<ChatThread> get threads => _threads;
  String _currentThreadId = '';
  String get currentThreadId => _currentThreadId;
  String _project = 'default';
  String get project => _project;
  bool _loadingThreads = true;
  bool get loadingThreads => _loadingThreads;

  /// True while chat history could not be written (quota, disk): the UI
  /// warns that chats are not being saved.
  ValueListenable<bool> get persistFailed => ChatStore.persistFailed;

  /// True when saved chats could not be read at all this session (so the
  /// warning is about unread history, not a refused write).
  bool get historyUnread => ChatStore.keepUnknownFiles;

  final Map<String, int> _sessions = <String, int>{};
  bool _sessionsDirty = false;
  bool _sessionRotationPersistFailed = false;

  /// True while session-rotation counters failed to persist or were unreadable.
  bool get sessionRotationPersistFailed => _sessionRotationPersistFailed;

  String? _sessionRotationNotice;

  /// Human-readable notice when session-rotation persistence failed, or null.
  String? get sessionRotationNotice => _sessionRotationNotice;

  // -- Turn ---------------------------------------------------------------
  ChatTurn? _turn;
  StreamSubscription<TurnEvent>? _turnSub;
  Completer<void>? _turnDone;
  String _turnThreadId = '';
  int _pendingId = 0;
  int _userId = 0;
  bool get sending => _turn != null;

  /// The thread whose turn is streaming, or null when none is. It need not
  /// be the current thread: the person may have switched away mid-turn.
  String? get turnThreadId => _turn == null ? null : _turnThreadId;

  bool verboseErrors = false;

  /// The tier of the last reply (`code`, `fast`…), for the status line.
  String lastTier = '';

  // -- Model and commands -------------------------------------------------
  String _model;
  String get model => _model;
  List<String> _models = const ['sonder'];
  List<String> get models => _models;

  /// Provider bindings for picker labels; empty when the runtime cannot say.
  ModelRouting _routing = const ModelRouting();
  ModelRouting get routing => _routing;

  /// `/v1/models` row origins, the routing fallback for non-administrators.
  Map<String, ModelOrigin> _origins = const {};
  CommandCatalog catalog = fallbackCatalog;
  bool catalogFromServer = false;

  // -- Permission mode ----------------------------------------------------
  /// Null means "not known right now"; never a stale value shown as current.
  PermissionMode? _mode;
  PermissionMode? get permissionMode => _mode;

  /// The last mode that was known, kept only to show a disabled chip while
  /// offline (P2-13). Never presented as current.
  PermissionMode? _lastKnownMode;
  PermissionMode? get lastKnownMode => _lastKnownMode;
  bool _switchingMode = false;
  bool get switchingMode => _switchingMode;

  /// Set after a 403 FORBIDDEN from the mode route. The chip goes read-only
  /// until the account or server changes.
  bool _modeReadOnly = false;
  bool get modeReadOnly => _modeReadOnly;

  // -- Capabilities, role & client-side execution -------------------------
  ServerCapabilities? _capabilities;
  ServerCapabilities? get capabilities => _capabilities;

  WhoamiInfo? _whoami;
  WhoamiInfo? get whoami => _whoami;

  /// Test-only override for browser detection in [isClientExecActive].
  @visibleForTesting
  static bool? debugIsWeb;

  static bool get _isWebClient => debugIsWeb ?? kIsWeb;

  bool clientExecEnabled = Settings.defaultClientExecEnabled;
  String clientPermissionMode = 'manual';
  String clientWorkspaceRoot = '';
  String clientAgentUrl = Settings.defaultClientAgentUrl;
  String clientAgentToken = '';
  void Function(String mode)? onClientModeChanged;
  final Set<String> _handledClientCalls = <String>{};

  bool get isRestrictedUser {
    final who = _whoami;
    if (who != null) return who.isRestrictedUser;
    final caps = _capabilities;
    if (caps != null && caps.role.isNotEmpty) {
      return caps.role == 'user' ||
          (caps.publicHosting && !caps.allowedFeatures.hostAdmin);
    }
    final infoFeatures = status.value?.allowedFeatures;
    if (infoFeatures != null) return !infoFeatures.hostAdmin;
    return false;
  }

  bool get hostAdminAllowed {
    final who = _whoami;
    if (who != null) return who.allowedFeatures.hostAdmin;
    final caps = _capabilities;
    if (caps != null && caps.role.isNotEmpty) {
      return caps.allowedFeatures.hostAdmin;
    }
    final infoFeatures = status.value?.allowedFeatures;
    if (infoFeatures != null) return infoFeatures.hostAdmin;
    return true;
  }

  bool get hostBypassAllowed {
    final who = _whoami;
    if (who != null) return who.hostBypassAllowed;
    final caps = _capabilities;
    if (caps != null && caps.role.isNotEmpty) return caps.hostBypassAllowed;
    final infoBypass = status.value?.hostBypassAllowed;
    if (infoBypass != null) return infoBypass;
    return _mode?.canBypass ?? false;
  }

  bool get clientExecSupported =>
      _capabilities?.clientExecSupported ??
      _whoami?.clientExecSupported ??
      status.value?.clientExecSupported ??
      true;

  bool get isClientExecActive {
    if (!clientExecEnabled || !clientExecSupported) return false;
    // On Web, non-restricted users (e.g. an admin on a phone) without a
    // configured local companion token must not advertise X-Sonder-Client-Exec: 1
    // or server tools get hijacked to a nonexistent 127.0.0.1:11439 companion.
    if (_isWebClient && clientAgentToken.trim().isEmpty && !isRestrictedUser) {
      return false;
    }
    return true;
  }

  PermissionMode get clientModeState => PermissionMode(
        mode: clientPermissionMode,
        label: clientPermissionMode,
        blurb: modeBlurbs[clientPermissionMode] ?? '',
        elevated: false,
        canBypass: true,
        modes: [
          for (final name in permissionModes)
            PermissionModeOption(
              name: name,
              label: name,
              blurb: modeBlurbs[name] ?? '',
            ),
        ],
      );

  // ------------------------------------------------------------------------

  void _notify() {
    if (!_disposed) notifyListeners();
  }

  /// Load threads and start the polls.
  Future<void> start() async {
    if (_started) return;
    _started = true;
    unawaited(refreshCapabilities());
    unawaited(refreshWhoami());
    unawaited(refreshModels());
    unawaited(refreshCommands());
    unawaited(refreshPermissionMode());
    await loadThreads();
    unawaited(pollStatus());
  }

  /// Cancel and discard any in-flight streamed turn so switching servers or
  /// signing in/out never lets replies bleed or persist across identities (RC8).
  void _discardActiveTurn() {
    _handledClientCalls.clear();
    final turn = _turn;
    if (turn == null) return;
    if (_turnThreadId == _currentThreadId) {
      _entries.removeWhere((e) => e.id == _pendingId && e.message.pending);
    }
    turn.cancel();
    _endTurn();
  }

  /// Point the controller at a different server/key/account. Resets
  /// everything that belonged to the old one.
  void updateBackend(ChatBackend next, {required bool identityChanged}) {
    _backend = next;
    if (identityChanged) {
      _temperatureSync.reset();
      _effortSync.reset();
      _personaSync.reset();
      // A turn still running against the old server must not confirm its
      // value into the new server's record.
      _tempInFlight = null;
      _effortInFlight = null;
      _personaInFlight = null;
      _lastSessionSync = null;
      _discardActiveTurn();
      _backendGeneration++;
      _pollInFlight = false;
      _modeInFlight = false;
      _syncingSessions = false;
      _syncSessionsFuture = null;
      _modeReadOnly = false;
      _mode = null;
      _lastKnownMode = null;
      _capabilities = null;
      _whoami = null;
      _routing = const ModelRouting();
      _origins = const {};
      connection.value = ConnectionStatus.connecting(next.serverUrl);
      status.value = null;
      _notify();
      unawaited(pollStatus());
      unawaited(refreshCapabilities());
      unawaited(refreshWhoami());
      unawaited(refreshPermissionMode());
      unawaited(refreshModels());
      unawaited(refreshCommands());
      if (!_loadingThreads) {
        unawaited(syncServerSessions(force: true));
      }
    }
  }

  // -- Status poll (P1-6) -------------------------------------------------

  /// Pause on `paused`/`hidden`/`detached`, resume (and refresh) on
  /// `resumed`. A backgrounded phone issues no status requests.
  void handleLifecycle(AppLifecycleState state) {
    final shouldPause = state == AppLifecycleState.paused ||
        state == AppLifecycleState.hidden ||
        state == AppLifecycleState.detached;
    if (shouldPause && !_paused) {
      _paused = true;
      _pollTimer?.cancel();
      _modeTimer?.cancel();
    } else if (state == AppLifecycleState.resumed && _paused) {
      _paused = false;
      unawaited(pollStatus());
      unawaited(refreshPermissionMode());
      if (!_loadingThreads) {
        unawaited(syncServerSessions(force: true));
      }
    }
  }

  bool get paused => _paused;

  void _schedulePoll() {
    _pollTimer?.cancel();
    if (_paused ||
        _disposed ||
        !_started ||
        connection.value.state == ConnState.unauthorized) {
      return;
    }
    _pollTimer = Timer(
        sending ? turnPollInterval : idlePollInterval, () => pollStatus());
  }

  void _scheduleModePoll() {
    _modeTimer?.cancel();
    if (_paused ||
        _disposed ||
        !_started ||
        connection.value.state == ConnState.unauthorized) {
      return;
    }
    _modeTimer = Timer(modePollInterval, () => refreshPermissionMode());
  }

  /// Estimate tokens for the active thread locally (approx 1 token per 4 chars)
  /// so the context ring updates immediately on new threads, switches, and turns.
  int _localThreadTokens(List<ChatMessage> messages) {
    if (messages.isEmpty) return 0;
    var chars = 0;
    for (final m in messages) {
      chars += ChatMessage.stripInlineDataImages(m.content).length + 16;
    }
    return (chars + 3) ~/ 4;
  }

  SystemInfo _withThreadContext(SystemInfo info) {
    final serverCtx = info.context;
    if (serverCtx == null) return info;
    final currentSession = sessionFor(_currentThreadId);
    final localMsgs = currentThread.messages;
    final localTokens = _localThreadTokens(localMsgs);
    final sameSession =
        serverCtx.session.isEmpty || serverCtx.session == currentSession;
    // Never show another session's stale usage (e.g. "default" at 27%) on a
    // brand-new or switched thread. When on the same session, take the higher
    // of the server's tracked count and the live local message estimate.
    final effectiveTokens = sameSession
        ? (serverCtx.estimatedTokens > localTokens
            ? serverCtx.estimatedTokens
            : localTokens)
        : localTokens;
    final turns = (localMsgs.length + 1) ~/ 2;
    return info.withContext(serverCtx.copyWithUsage(
      session: currentSession,
      project: _project,
      estimatedTokens: effectiveTokens,
      liveTurns: sameSession
          ? (serverCtx.liveTurns > turns ? serverCtx.liveTurns : turns)
          : turns,
      totalTurns: sameSession
          ? (serverCtx.totalTurns > turns ? serverCtx.totalTurns : turns)
          : turns,
    ));
  }

  void _refreshLocalContextMeter() {
    final current = status.value;
    if (current == null) return;
    status.value = _withThreadContext(current);
  }

  /// One status read. Never overlaps another; only notifies when something
  /// visible changed.
  Future<void> pollStatus() async {
    if (_pollInFlight || _disposed || _paused) return;
    _pollInFlight = true;
    _pollTimer?.cancel();
    statusRequests++;
    final generation = _backendGeneration;
    final backend = _backend;
    final requestedSession = sessionFor(_currentThreadId);
    final requestedProject = _project;
    try {
      final info = await backend.systemInfo(
        sessionId: requestedSession,
        project: requestedProject,
      );
      if (_disposed || generation != _backendGeneration) return;
      status.value = _withThreadContext(info);
      _setConnection(ConnectionStatus(
          ConnState.connected, ConnectionStatus.hostOf(backend.serverUrl)));
      if (!_loadingThreads &&
          (_lastSessionSync == null ||
              DateTime.now().difference(_lastSessionSync!) >=
                  const Duration(seconds: 15))) {
        unawaited(syncServerSessions());
      }
    } catch (e) {
      if (_disposed || generation != _backendGeneration) return;
      status.value = null;
      _setConnection(ConnectionStatus.fromError(e, backend.serverUrl));
    } finally {
      // A stale poll neither clears the new identity's flag nor reschedules.
      if (generation == _backendGeneration) {
        _pollInFlight = false;
        _schedulePoll();
      }
    }
  }

  void _setConnection(ConnectionStatus next) {
    if (connection.value == next) return;
    final wasOffline = connection.value.isOffline;
    connection.value = next;
    // Back from offline: the server may have restarted and lost sessions.
    if (wasOffline && !next.isOffline) {
      _temperatureSync.reset();
      _effortSync.reset();
      _personaSync.reset();
    }
    // The chip's enabled state depends on reachability.
    if (wasOffline != next.isOffline) _notify();
  }

  /// Retry after a failure: status, mode and models at once.
  Future<void> retryConnection() async {
    connection.value = ConnectionStatus.connecting(_backend.serverUrl);
    _notify();
    await Future.wait([
      pollStatus(),
      refreshCapabilities(),
      refreshWhoami(),
      refreshPermissionMode(),
      refreshModels(),
    ]);
  }

  Future<void> refreshCapabilities() async {
    final generation = _backendGeneration;
    try {
      final caps = await _backend.fetchCapabilities();
      if (_disposed || generation != _backendGeneration || caps == null) return;
      _capabilities = caps;
      _notify();
    } catch (_) {
      // Older server or offline: leave null.
    }
  }

  Future<void> refreshWhoami() async {
    final generation = _backendGeneration;
    try {
      final who = await _backend.fetchWhoami();
      if (_disposed || generation != _backendGeneration || who == null) return;
      _whoami = who;
      _notify();
    } catch (_) {
      // Unauthenticated or older server: leave null.
    }
  }

  /// Switch the user's own client-local permission mode (including `bypass`
  /// after explicit confirmation via [confirm]). Never mutates the server.
  Future<(ModeChangeOutcome, String)> requestClientModeChange(
    String target, {
    required Future<bool> Function(String from, String to) confirm,
  }) async {
    final resolved = resolvePermissionMode(target);
    if (resolved == null) {
      return (ModeChangeOutcome.failed, "Unknown mode '$target'.");
    }
    if (resolved == clientPermissionMode) {
      return (ModeChangeOutcome.unchanged, '');
    }
    final generation = _backendGeneration;
    if (isModeRaise(clientPermissionMode, resolved)) {
      final ok = await confirm(clientPermissionMode, resolved);
      if (!ok || _disposed || generation != _backendGeneration) {
        return (ModeChangeOutcome.declined, '');
      }
    }
    clientPermissionMode = resolved;
    onClientModeChanged?.call(resolved);
    _notify();
    unawaited(LocalManager.setClientAgentMode(
      mode: resolved,
      confirmBypass: resolved == PermissionMode.bypass,
      companionUrl: clientAgentUrl,
      token: clientAgentToken,
    ));
    return (ModeChangeOutcome.changed, '');
  }

  /// Cycle client-local modes without ever entering `bypass`.
  String? nextClientModeInCycle() {
    final cycle = permissionModes
        .where((m) => m != PermissionMode.bypass)
        .toList(growable: false);
    if (cycle.isEmpty) return null;
    final idx = cycle.indexOf(clientPermissionMode);
    return cycle[(idx + 1) % cycle.length];
  }

  // -- Models and commands ---------------------------------------------------

  Future<void> refreshModels() async {
    final generation = _backendGeneration;
    try {
      final backend = _backend;
      final catalog = await backend.modelCatalog();
      if (_disposed || generation != _backendGeneration) return;
      if (identical(backend, _backend)) _origins = catalog.origins;
      final models = catalog.ids;
      if (models.isEmpty) return;
      _models = models;
      _model = resolveCatalogModel(_models, _model);
      _notify();
    } catch (_) {
      // Offline / no auth: keep the fallback list.
    }
    await refreshRouting();
  }

  /// Re-read the provider bindings. The ecosystem document is preferred;
  /// when it cannot be read (older runtime, 403 for a non-administrator)
  /// the `/v1/models` row origins label the picker, and with neither the
  /// labels stay plain.
  Future<void> refreshRouting() async {
    final backend = _backend;
    EcosystemStatus? status;
    try {
      status = (await backend.ecosystemStatus()).status;
    } catch (_) {
      status = null;
    }
    final next = ModelRouting.of(status, origins: _origins);
    if (_disposed || !identical(backend, _backend)) return;
    _routing = next;
    _notify();
  }

  void selectModel(String m) {
    _model = m;
    _notify();
  }

  /// Settings changed the model underneath us.
  void syncModel(String m) {
    if (m == _model) return;
    _model = m;
    _notify();
  }

  Future<void> refreshCommands() async {
    final generation = _backendGeneration;
    try {
      final next = await _backend.fetchCommands();
      if (_disposed || generation != _backendGeneration || next.isEmpty) {
        return;
      }
      catalog = next;
      catalogFromServer = true;
      _notify();
    } catch (_) {
      // Keep the fallback catalog; every command still works when typed.
    }
  }

  // -- Permission mode (P0-4) ------------------------------------------------

  Future<void> refreshPermissionMode() async {
    if (_modeInFlight || _disposed) return;
    _modeInFlight = true;
    _modeTimer?.cancel();
    final generation = _backendGeneration;
    PermissionMode? next;
    try {
      final mode = await _backend.fetchPermissionMode();
      next = (mode != null && mode.isUsable) ? mode : null;
    } catch (_) {
      next = null;
    } finally {
      if (generation == _backendGeneration) {
        _modeInFlight = false;
        _scheduleModePoll();
      }
    }
    // A mode read from the previous server/account is never applied: a
    // stale high mode would make a real raise look like a lowering.
    if (_disposed || generation != _backendGeneration) return;
    if (next != null) _lastKnownMode = next;
    if (next?.mode == _mode?.mode &&
        next?.elevated == _mode?.elevated &&
        next?.elevationReason == _mode?.elevationReason &&
        next?.canBypass == _mode?.canBypass &&
        (next == null) == (_mode == null)) {
      return;
    }
    _mode = next;
    _notify();
  }

  /// Ask to switch to [target]. Raising asks [confirm] first (the app is the
  /// attended surface, so the sheet *is* the person confirming); lowering
  /// does not. Returns what happened and, on failure, the words to show.
  Future<(ModeChangeOutcome, String)> requestModeChange(
    String target, {
    required Future<bool> Function(String from, String to) confirm,
  }) async {
    final current = _mode;
    if (current == null || _switchingMode) {
      return (ModeChangeOutcome.unchanged, '');
    }
    if (_modeReadOnly) {
      return (ModeChangeOutcome.readOnly, modeReadOnlyText);
    }
    if (target == current.mode) return (ModeChangeOutcome.unchanged, '');
    final resolvedTarget = resolvePermissionMode(target);
    if (resolvedTarget == PermissionMode.bypass && !current.canBypass) {
      return (
        ModeChangeOutcome.readOnly,
        'Only an administrator can enable bypass mode.'
      );
    }
    final generation = _backendGeneration;
    if (isModeRaise(current.mode, target)) {
      final ok = await confirm(current.mode, target);
      // A confirmation given for the previous server/account is not one for
      // the new identity.
      if (!ok || _disposed || generation != _backendGeneration) {
        return (ModeChangeOutcome.declined, '');
      }
    }
    _switchingMode = true;
    _notify();
    try {
      final next = await _backend.setPermissionMode(
        target,
        confirmBypass: resolvedTarget == PermissionMode.bypass,
      );
      if (_disposed || generation != _backendGeneration) {
        return (ModeChangeOutcome.changed, '');
      }
      _mode = next.isUsable ? next : null;
      if (_mode != null) _lastKnownMode = _mode;
      return (ModeChangeOutcome.changed, '');
    } on SonderException catch (e) {
      if (_disposed || generation != _backendGeneration) {
        return (ModeChangeOutcome.changed, '');
      }
      final err = normalizeModeError(e);
      if (localOpenRefusalCodes.contains(err.code)) {
        // Nothing changed on the server and lowering is still allowed, so
        // the chip stays writable and shows the mode it already had.
        return (ModeChangeOutcome.failed, err.message);
      }
      if (err.httpStatus == 403 || err.code == 'FORBIDDEN') {
        _modeReadOnly = true;
        return (ModeChangeOutcome.readOnly, modeReadOnlyText);
      }
      // What the server holds is now unknown: drop the chip, re-read.
      _mode = null;
      unawaited(refreshPermissionMode());
      return (
        ModeChangeOutcome.failed,
        'Could not change mode: ${err.message}'
      );
    } catch (e) {
      if (_disposed || generation != _backendGeneration) {
        return (ModeChangeOutcome.changed, '');
      }
      _mode = null;
      unawaited(refreshPermissionMode());
      return (ModeChangeOutcome.failed, 'Could not change mode.');
    } finally {
      _switchingMode = false;
      _notify();
    }
  }

  /// The mode Shift+Tab would move to, or null. Never cycles into `bypass`
  /// — entering bypass requires explicit selection and confirmation.
  String? nextModeInCycle() {
    final current = _mode;
    if (current == null || current.options.isEmpty) return null;
    final cycle = current.options
        .where((o) => o.name != PermissionMode.bypass)
        .toList(growable: false);
    if (cycle.isEmpty) return null;
    final index = cycle.indexWhere((o) => o.name == current.mode);
    return cycle[(index + 1) % cycle.length].name;
  }

  // -- Threads -------------------------------------------------------------

  ChatThread get currentThread => _threads.firstWhere(
        (t) => t.id == _currentThreadId,
        orElse: () => _threads.isNotEmpty ? _threads.first : ChatThread.fresh(),
      );

  Future<void> loadThreads() async {
    List<ChatThread> loaded;
    try {
      loaded = await ChatStore.load();
      final loadedSessions = await ChatStore.loadSessions();
      for (final entry in loadedSessions.entries) {
        final currentCount = _sessions[entry.key] ?? 0;
        if (entry.value > currentCount) {
          _sessions[entry.key] = entry.value;
        }
      }
      if (ChatStore.sessionsCorrupt) {
        _sessionRotationPersistFailed = true;
        _sessionRotationNotice =
            'Session rotation state could not be read and was set aside.';
      }
    } catch (e) {
      // History could not be read at all: start fresh rather than leave the
      // chat stuck loading, and say so.
      debugPrint('Chat history could not be loaded: $e');
      loaded = [ChatThread.fresh()];
      ChatStore.persistFailed.value = true;
      ChatStore.keepUnknownFiles = true;
    }
    if (_disposed) return;
    final current = loaded.first;
    _threads = loaded;
    _currentThreadId = current.id;
    _project = current.project;
    _setEntries(current.messages);
    _loadingThreads = false;
    _notify();
    unawaited(syncServerSessions(force: true));
  }

  bool _syncingSessions = false;
  Future<void>? _syncSessionsFuture;
  DateTime? _lastSessionSync;

  /// Pull durable sessions from `GET /v1/sessions` (API, TUI/REPL, other GUIs)
  /// and merge them into the sidebar thread list without discarding local chats.
  Future<void> syncServerSessions({bool force = false}) {
    if (_disposed) return Future<void>.value();
    if (_syncingSessions) return _syncSessionsFuture ?? Future<void>.value();
    if (!force &&
        _lastSessionSync != null &&
        DateTime.now().difference(_lastSessionSync!) <
            const Duration(seconds: 10)) {
      return Future<void>.value();
    }
    final future = _runSyncServerSessions();
    _syncSessionsFuture = future;
    return future;
  }

  static const int maxServerSessionPages = 20;

  Future<SessionPage?> _fetchServerSessionsPage(
    ChatBackend backend, {
    required int limit,
    required String after,
  }) {
    if (backend is PaginatedServerSessionsBackend) {
      return backend.listServerSessionsPage(limit: limit, after: after);
    }
    if (after.isNotEmpty) return Future<SessionPage?>.value(null);
    return backend.listServerSessions(limit: limit);
  }

  Future<void> _runSyncServerSessions() async {
    _syncingSessions = true;
    final generation = _backendGeneration;
    final backend = _backend;
    try {
      final sessions = <SessionSummary>[];
      final seenCursors = <String>{};
      var cursor = '';
      for (var pageCount = 0; pageCount < maxServerSessionPages; pageCount++) {
        final page = await _fetchServerSessionsPage(
          backend,
          limit: 50,
          after: cursor,
        );
        if (_disposed || generation != _backendGeneration) return;
        if (page == null) break;
        sessions.addAll(page.sessions);
        final nextCursor = page.next.trim();
        if (nextCursor.isEmpty || !seenCursors.add(nextCursor)) break;
        cursor = nextCursor;
      }
      _lastSessionSync = DateTime.now();
      if (sessions.isEmpty) return;

      final updatedThreads = List<ChatThread>.of(_threads);
      var changed = false;
      var shouldReplayCurrent = false;

      for (final summary in sessions) {
        if (summary.id.isEmpty) continue;
        final existingIdx = updatedThreads.indexWhere(
          (t) => t.id == summary.id || sessionFor(t.id) == summary.id,
        );
        final serverTitle = summary.title.trim();
        final serverUpdated = summary.updatedAt ?? DateTime.now();
        if (existingIdx >= 0) {
          final existing = updatedThreads[existingIdx];
          final localUserTurns =
              existing.messages.where((m) => m.role == Role.user).length;
          final needsTitle = serverTitle.isNotEmpty &&
              (existing.title.trim().isEmpty ||
                  existing.title == 'New chat' ||
                  existing.title == existing.id);
          final newerOnServer = serverUpdated.isAfter(existing.updatedAt);
          if (needsTitle || newerOnServer) {
            updatedThreads[existingIdx] = existing.copyWith(
              title: needsTitle ? serverTitle : existing.title,
              updatedAt: newerOnServer ? serverUpdated : existing.updatedAt,
            );
            changed = true;
          }
          final endedInError =
              existing.messages.isNotEmpty && existing.messages.last.error;
          final serverAhead = summary.turns > localUserTurns ||
              (endedInError && summary.turns >= localUserTurns);
          if (existing.id == _currentThreadId &&
              !(sending && _turnThreadId == existing.id) &&
              serverAhead) {
            shouldReplayCurrent = true;
          }
        } else {
          updatedThreads.add(ChatThread(
            id: summary.id,
            title: serverTitle.isNotEmpty ? serverTitle : summary.id,
            project: '',
            messages: const [],
            createdAt: serverUpdated,
            updatedAt: serverUpdated,
          ));
          changed = true;
        }
      }

      if (changed) {
        updatedThreads.sort((a, b) => b.updatedAt.compareTo(a.updatedAt));
        _threads = updatedThreads;
        _notify();
        unawaited(ChatStore.save(_threads));
      }
      if (shouldReplayCurrent) {
        await syncThreadFromServer(_currentThreadId);
      }
    } catch (_) {
      // Offline, 403 for non-admin, or older server: leave local threads intact.
    } finally {
      if (generation == _backendGeneration) {
        _syncingSessions = false;
        _syncSessionsFuture = null;
      }
    }
  }

  /// Fetch durable transcript messages for [threadId] via
  /// `GET /v1/sessions/<id>/replay` and merge when newer/fuller than local state.
  Future<void> syncThreadFromServer(String threadId) async {
    if (_disposed || threadId.isEmpty) return;
    if (sending && _turnThreadId == threadId) return;
    final generation = _backendGeneration;
    try {
      final replay = await _backend.replayServerSession(sessionFor(threadId));
      if (_disposed || generation != _backendGeneration || replay == null) {
        return;
      }
      final replayed = replay.chatMessages;
      if (replayed.isEmpty) return;
      final idx = _threads.indexWhere((t) => t.id == threadId);
      if (idx < 0) return;
      final existing = _threads[idx];
      if (sending && _turnThreadId == threadId) return;

      final localKept = existing.messages.where((m) => !m.pending).toList();
      final differs = replayed.length > localKept.length ||
          (replayed.length == localKept.length &&
              transcriptsDiffer(localKept, replayed));
      if (!differs) return;
      final merged = mergeReplayedTranscript(localKept, replayed);
      // Nothing new from the server (e.g. only the local error flag
      // differed on an otherwise identical message): keep everything.
      if (merged.length == localKept.length) {
        var same = true;
        for (var i = 0; i < merged.length && same; i++) {
          same = identical(merged[i], localKept[i]);
        }
        if (same) return;
      }

      var title = existing.title;
      if (title.trim().isEmpty || title == 'New chat' || title == existing.id) {
        final firstUser = replayed.where((m) => m.role == Role.user).firstOrNull;
        if (firstUser != null) {
          final text =
              firstUser.content.replaceAll(RegExp(r'\s+'), ' ').trim();
          if (text.isNotEmpty) {
            title = text.length <= 42 ? text : '${text.substring(0, 42)}...';
          }
        }
      }
      final nextThreads = List<ChatThread>.of(_threads);
      nextThreads[idx] = existing.copyWith(
        title: title,
        messages: merged,
      );
      _threads = nextThreads;
      if (threadId == _currentThreadId) {
        _setEntries(merged);
        _refreshLocalContextMeter();
      }
      _notify();
      unawaited(ChatStore.save(_threads));
    } catch (_) {
      // Offline or session not on server yet: keep local messages.
    }
  }

  void _setEntries(List<ChatMessage> messages) {
    _entries
      ..clear()
      ..addAll(messages.map((m) => ChatEntry(
            _nextId++,
            m,
            toolCalls: m.toolRuns.isEmpty
                ? const []
                : List<ChatStreamToolEvent>.unmodifiable(
                    m.toolRuns.map(toolEventFromRun),
                  ),
          )));
    // The status line's tier is the last reply's route.
    for (final m in messages.reversed) {
      final tier = m.responseMetadata?.tier ?? '';
      if (tier.isNotEmpty) {
        lastTier = tier;
        break;
      }
    }
  }

  String titleFor(List<ChatMessage> messages) {
    final userMessages = messages.where((m) => m.role == Role.user);
    if (userMessages.isEmpty) return currentThread.title;
    final text =
        userMessages.first.content.replaceAll(RegExp(r'\s+'), ' ').trim();
    if (text.isEmpty) return 'New chat';
    if (text.length <= 42) return text;
    return '${text.substring(0, 42)}...';
  }

  /// Persist the visible thread (pending rows excluded).
  Future<void> saveCurrentThread({String? project}) =>
      _saveThread(_currentThreadId, messages, project: project);

  Future<void> _saveThread(String threadId, List<ChatMessage> messages,
      {String? project}) async {
    if (threadId.isEmpty) return;
    final kept = messages.where((m) => !m.pending).toList();
    final isCurrent = threadId == _currentThreadId;
    final nextProject = (project ?? (isCurrent ? _project : null))?.trim();
    _threads = _threads.map((thread) {
      if (thread.id != threadId) return thread;
      final userMessages = kept.where((m) => m.role == Role.user);
      var title = thread.title;
      if (userMessages.isNotEmpty) {
        final text =
            userMessages.first.content.replaceAll(RegExp(r'\s+'), ' ').trim();
        title = text.isEmpty
            ? 'New chat'
            : (text.length <= 42 ? text : '${text.substring(0, 42)}...');
      }
      return thread.copyWith(
        title: title,
        project: (nextProject == null || nextProject.isEmpty)
            ? thread.project
            : nextProject,
        messages: kept,
        updatedAt: DateTime.now(),
      );
    }).toList()
      ..sort((a, b) => b.updatedAt.compareTo(a.updatedAt));
    if (isCurrent && nextProject != null && nextProject.isNotEmpty) {
      _project = nextProject;
    }
    if (isCurrent) _refreshLocalContextMeter();
    _notify();
    await ChatStore.save(_threads);
    if (_sessionsDirty && !_disposed) {
      await _persistSessions(retries: 0);
    }
  }

  void newChat() {
    final fresh = ChatThread.fresh(project: _project);
    _threads = [fresh, ..._threads];
    _currentThreadId = fresh.id;
    _project = fresh.project;
    _entries.clear();
    _refreshLocalContextMeter();
    _notify();
    unawaited(ChatStore.save(_threads));
    unawaited(pollStatus());
  }

  void switchThread(ChatThread thread) {
    if (thread.id == _currentThreadId) return;
    _currentThreadId = thread.id;
    _project = thread.project;
    final latest =
        _threads.firstWhere((t) => t.id == thread.id, orElse: () => thread);
    _setEntries(latest.messages);
    if (sending && _turnThreadId == thread.id) _restorePendingRow();
    _refreshLocalContextMeter();
    _notify();
    unawaited(syncThreadFromServer(thread.id));
    unawaited(pollStatus());
  }

  /// Delete [thread]. The result is what [restoreThread] needs to undo it.
  Future<DeletedThread> deleteThread(ChatThread thread) async {
    final index = _threads.indexWhere((t) => t.id == thread.id);
    final stored = index < 0 ? thread : _threads[index];
    if (sending && _turnThreadId == thread.id) cancel();
    final remaining = _threads.where((t) => t.id != thread.id).toList();
    final placeholder =
        remaining.isEmpty ? ChatThread.fresh(project: _project) : null;
    final next = placeholder == null ? remaining : [placeholder];
    final wasCurrent = thread.id == _currentThreadId;
    final current = wasCurrent ? next.first : currentThread;
    final currentChanged = current.id != _currentThreadId;
    _threads = next;
    _currentThreadId = current.id;
    _project = current.project;
    // Rebuilding gives every row a fresh id and drops the pending row, so
    // only do it when the visible thread actually changes.
    if (currentChanged) {
      _setEntries(current.messages);
      if (sending && _turnThreadId == _currentThreadId) _restorePendingRow();
    }
    final session = _sessions.remove(thread.id);
    _notify();
    await ChatStore.save(next);
    if (session != null) {
      _sessionsDirty = true;
      await _persistSessions(retries: 1);
    }
    return DeletedThread._(stored, index < 0 ? 0 : index, wasCurrent,
        session, placeholder?.id);
  }

  /// Put back a thread [deleteThread] removed, at its old position, and
  /// select it again if it was selected. An untouched placeholder created
  /// by the delete is dropped.
  Future<void> restoreThread(DeletedThread deleted) async {
    final thread = deleted.thread;
    if (_threads.any((t) => t.id == thread.id)) return;
    final next = [
      for (final t in _threads)
        if (t.id != deleted._placeholderId || t.messages.isNotEmpty) t,
    ];
    next.insert(deleted.index.clamp(0, next.length), thread);
    _threads = next;
    if (deleted._session case final n?) _sessions[thread.id] = n;
    if (deleted.wasCurrent || !next.any((t) => t.id == _currentThreadId)) {
      _currentThreadId = thread.id;
      _project = thread.project;
      _setEntries(thread.messages);
    }
    _notify();
    await ChatStore.save(next);
    if (deleted._session != null) {
      _sessionsDirty = true;
      await _persistSessions(retries: 1);
    }
  }

  // -- Session rotation (P1-9) -------------------------------------------

  /// The server session for [threadId]: the thread id, or `<id>-<n>` after a
  /// cancelled first turn rotated it.
  String sessionFor(String threadId) {
    final n = _sessions[threadId] ?? 0;
    return n == 0 ? threadId : '$threadId-$n';
  }

  bool _rotated(String threadId) => (_sessions[threadId] ?? 0) > 0;

  /// The loaded conversation whose thread id or server session id is
  /// [sessionId] (a shared link or code names the session), else null.
  ChatThread? threadForSession(String sessionId) {
    for (final thread in _threads) {
      if (thread.id == sessionId || sessionFor(thread.id) == sessionId) {
        return thread;
      }
    }
    return null;
  }

  Future<void> _persistSessions({int retries = 1}) async {
    Object? lastError;
    for (var attempt = 0; attempt <= retries; attempt++) {
      if (_disposed) return;
      try {
        await ChatStore.saveSessions(_sessions);
        _sessionsDirty = false;
        final hadError =
            _sessionRotationPersistFailed || _sessionRotationNotice != null;
        _sessionRotationPersistFailed = false;
        _sessionRotationNotice = null;
        if (hadError) _notify();
        return;
      } catch (e) {
        lastError = e;
      }
    }
    if (_disposed) return;
    _sessionsDirty = true;
    _sessionRotationPersistFailed = true;
    const notice =
        'Could not save session rotation state. Cancelled turns stay isolated '
        'for this session; saving will retry automatically.';
    _sessionRotationNotice = notice;
    debugPrint('Failed to persist session rotation counters: $lastError');
    onAnnounce?.call(notice);
    _notify();
  }

  Future<void> _rotateSession(String threadId) async {
    _sessions[threadId] = (_sessions[threadId] ?? 0) + 1;
    _sessionsDirty = true;
    await _persistSessions(retries: 1);
  }

  // -- Local toggles -------------------------------------------------------

  /// Client-side settings that must work while the server is unreachable.
  String? localToggle(String text) {
    final t = text.trim().toLowerCase();
    bool wantsOn(String s) =>
        s.contains(' on') ||
        s.contains('enable') ||
        s.contains('show') ||
        s.contains('turn on');
    bool wantsOff(String s) =>
        s.contains(' off') ||
        s.contains('disable') ||
        s.contains('hide') ||
        s.contains('turn off');
    // Only the explicit slash commands are local: ordinary prose that merely
    // mentions errors or tracebacks must reach the server.
    final isVerboseTopic = RegExp(r'^/(?:verbose|errors)(?:\s|$)').hasMatch(t);
    if (!isVerboseTopic) return null;
    if (wantsOff(t)) {
      verboseErrors = false;
      return 'Verbose errors are **off**. Error messages will show the plain '
          'explanation only.';
    }
    if (wantsOn(t) || t == '/verbose' || t == '/errors') {
      verboseErrors = true;
      return 'Verbose errors are **on**. Failures will show the original '
          'exception under the explanation.\n\nTurn it off with `/verbose off`.';
    }
    return 'Verbose errors are currently **${verboseErrors ? "on" : "off"}**. '
        'Say `/verbose on` or `/verbose off`.';
  }

  // -- Send / cancel -------------------------------------------------------

  ChatEntry _add(ChatMessage m) {
    final e = ChatEntry(_nextId++, m);
    _entries.add(e);
    return e;
  }

  int _indexOf(int id) => _entries.indexWhere((e) => e.id == id);

  // Slash commands must use the runtime control route ('sonder') even when
  // the person selected a non-default tier (code, fast) or concrete model.
  // File paths (/etc/passwd), comments (// foo), and prose keep that choice.
  static bool _isSlashCommand(String text) => RegExp(
        r'^/[A-Za-z][A-Za-z0-9_-]*(?:\s|$)',
      ).hasMatch(text.trim());

  void _replace(int id, ChatEntry Function(ChatEntry) update) {
    final i = _indexOf(id);
    if (i >= 0) _entries[i] = update(_entries[i]);
  }

  /// Send [text] as a user turn. Completes when the turn finishes, fails or
  /// is cancelled. Slash intercepts are the composer's job and never reach
  /// here.
  Future<void> send(String text) {
    final trimmed = text.trim();
    if (trimmed.isEmpty || sending) return Future.value();
    // Defence in depth for P0-5: whatever path reaches here (a preset, a
    // retry, a future caller), an account line with a password is never
    // added to the transcript, stored or sent.
    if (isAccountSecretLine(trimmed)) return Future.value();

    final localReply = localToggle(trimmed);
    if (localReply != null) {
      _add(ChatMessage(role: Role.user, content: trimmed));
      _add(ChatMessage(role: Role.assistant, content: localReply));
      _notify();
      return saveCurrentThread();
    }

    _add(ChatMessage(role: Role.user, content: trimmed));
    _userId = _entries.last.id;
    final history = messages;
    _add(const ChatMessage(role: Role.assistant, content: '', pending: true));
    _pendingId = _entries.last.id;
    _turnThreadId = _currentThreadId;
    final requestModel = _isSlashCommand(trimmed) ? 'sonder' : _model;
    live.value = LiveTurn(startedAt: DateTime.now(), model: requestModel);
    _liveTimer?.cancel();
    _liveTimer = Timer.periodic(const Duration(seconds: 1), (_) {
      final current = live.value;
      if (current == null) return;
      final wall = DateTime.now().difference(current.startedAt).inSeconds;
      final next = current.elapsedSeconds + 1;
      live.value = current.copyWith(elapsedSeconds: wall > next ? wall : next);
    });

    final tempSession = sessionFor(_currentThreadId);
    final tempSent = _temperatureSync.pending(tempSession, temperature);
    _tempInFlight = tempSent == null ? null : (tempSession, tempSent);
    final effortSent = _effortSync.pending(tempSession, reasoningEffort);
    _effortInFlight = effortSent == null ? null : (tempSession, effortSent);
    final personaSent = _personaSync.pending(tempSession, persona);
    _personaInFlight = personaSent == null ? null : (tempSession, personaSent);
    final request = TurnRequest(
      history: history,
      model: requestModel,
      contextSize: contextSize,
      sessionId: sessionFor(_currentThreadId),
      project: _project,
      allowApproximateLocation: allowApproximateLocation,
      sessionTemperature: tempSent,
      sessionReasoningEffort: effortSent,
      persona: personaSent,
      executionMode: normalizeExecutionMode(executionMode),
      historyMode: _rotated(_currentThreadId) ? 'client' : null,
      clientExec: isClientExecActive,
    );
    _handledClientCalls.clear();
    final turnGeneration = _backendGeneration;
    final done = Completer<void>();
    _turnDone = done;
    final turn = _backend.startTurn(request);
    _turn = turn;
    _notify();
    // The user's words are durable before the reply exists.
    unawaited(_saveThread(_turnThreadId, history));
    _refreshLocalContextMeter();
    // The status poll runs at 1 Hz while a turn is live.
    _schedulePoll();

    final buffer = StringBuffer();
    final reasoningBuffer = StringBuffer();
    _turnSub = turn.events.listen(
      (event) {
        if (_disposed ||
            !identical(_turn, turn) ||
            turnGeneration != _backendGeneration) {
          return;
        }
        switch (event) {
          case TurnPhase(:final phase, :final tokensIn):
            live.value = live.value?.copyWith(phase: phase, tokensIn: tokensIn);
          case TurnStatus(:final text):
            final current = live.value;
            if (current == null) break;
            if (text.isEmpty) {
              // The server's clearing frame: the wait is over.
              if (current.waitStatus != null) {
                live.value = current.copyWith(clearWaitStatus: true);
              }
            } else if (current.waitStatus != text) {
              // The same text again is not news and must not touch the live
              // value (a status is never progress).
              live.value = current.copyWith(waitStatus: text);
            }
          case TurnTool(:final tool):
            _handleTurnTool(turn, tool, turnGeneration);
          case TurnReasoningDelta(:final text):
            if (live.value?.waitStatus != null) {
              live.value = live.value?.copyWith(clearWaitStatus: true);
            }
            reasoningBuffer.write(text);
            _updatePendingReasoning(reasoningBuffer.toString());
          case TurnDelta(:final text):
            if (live.value?.waitStatus != null) {
              live.value = live.value?.copyWith(clearWaitStatus: true);
            }
            buffer.write(text);
            _updatePending(buffer.toString());
          case TurnDone(:final reply):
            final effectiveReply =
                reply.reasoning.isEmpty && reasoningBuffer.isNotEmpty
                    ? ChatReply(
                        text: reply.text,
                        reasoning: reasoningBuffer.toString().trim(),
                        metadata: reply.metadata,
                      )
                    : reply;
            _finishOk(turn, effectiveReply, expectedGeneration: turnGeneration);
        }
      },
      onError: (Object e, StackTrace _) {
        if (!_disposed &&
            identical(_turn, turn) &&
            turnGeneration == _backendGeneration) {
          _finishError(turn, e, expectedGeneration: turnGeneration);
        }
      },
      onDone: () {
        // A stream that closed without a result (a dropped connection).
        if (!_disposed &&
            identical(_turn, turn) &&
            turnGeneration == _backendGeneration) {
          _finishError(
              turn,
              SonderException(
                  'The connection closed before the reply finished.',
                  retryable: true),
              expectedGeneration: turnGeneration);
        }
      },
      cancelOnError: true,
    );
    return done.future;
  }

  void _upsertLiveTool(ChatStreamToolEvent tool, {bool? awaiting}) {
    final current = live.value;
    if (current == null) return;
    final updated = List<ChatStreamToolEvent>.of(current.toolCalls);
    final key = tool.id.isNotEmpty ? tool.id : tool.callId;
    final idx = key.isEmpty
        ? -1
        : updated.indexWhere(
            (t) => (t.id.isNotEmpty ? t.id : t.callId) == key,
          );
    if (idx >= 0) {
      updated[idx] = tool.mergedOnto(updated[idx]);
    } else {
      updated.add(tool);
    }
    final isWaiting = awaiting ??
        (tool.isAwaitingApproval || tool.isAwaitingClientApproval);
    final stillWaiting = updated
        .any((t) => t.isAwaitingApproval || t.isAwaitingClientApproval);
    final nextPhase = isWaiting
        ? 'awaiting approval'
        : (current.phase == 'awaiting approval' && !stillWaiting
            ? 'running'
            : null);
    live.value = current.copyWith(
      phase: nextPhase,
      toolCalls: List.unmodifiable(updated),
      clearWaitStatus: isWaiting,
    );
  }

  static const _clientExecDisabledMessage =
      'Client PC tool execution is disabled in Settings.';

  void _handleTurnTool(
    ChatTurn turn,
    ChatStreamToolEvent tool,
    int turnGeneration,
  ) {
    if (tool.isAwaitingClientResult && tool.callId.isNotEmpty) {
      final firstSeen = _handledClientCalls.add(tool.callId);
      if (!firstSeen) return;
      if (!clientExecEnabled) {
        _upsertLiveTool(
          tool.copyWith(
            state: 'denied',
            phase: 'denied',
            error: _clientExecDisabledMessage,
          ),
          awaiting: false,
        );
        final session = tool.session.isNotEmpty
            ? tool.session
            : sessionFor(
                _turnThreadId.isNotEmpty ? _turnThreadId : _currentThreadId);
        unawaited(_backend
            .submitClientToolResult(
              tool.callId,
              ok: false,
              error: _clientExecDisabledMessage,
              denied: true,
              session: session,
            )
            .catchError((Object _) {}));
        return;
      }
      final risk = effectiveClientToolRisk(tool.risk, tool.tool);
      if (clientModeAllowsWithoutPrompt(clientPermissionMode, risk)) {
        _upsertLiveTool(tool, awaiting: false);
        unawaited(_executeAndSubmitClientTool(
          tool,
          expectedGeneration: turnGeneration,
          approved: true,
        ));
      } else {
        _upsertLiveTool(
          tool.copyWith(state: 'awaiting_client_approval'),
          awaiting: true,
        );
      }
      return;
    }
    _upsertLiveTool(tool);
  }

  Future<ClientToolExecResult> _executeAndSubmitClientTool(
    ChatStreamToolEvent tool, {
    required int expectedGeneration,
    required bool approved,
  }) async {
    if (!clientExecEnabled) {
      return const ClientToolExecResult(
        ok: false,
        denied: true,
        error: _clientExecDisabledMessage,
      );
    }
    final backend = _backend;
    final execRes = await backend.executeClientTool(
      callId: tool.callId,
      tool: tool.tool,
      args: tool.rawArgs,
      risk: tool.risk,
      mode: clientPermissionMode,
      workspaceRoot: clientWorkspaceRoot,
      approved: approved,
      companionUrl: clientAgentUrl,
      companionToken: clientAgentToken,
    );
    if (_disposed || expectedGeneration != _backendGeneration) {
      return execRes;
    }
    if (execRes.companionUnavailable) {
      _upsertLiveTool(
        tool.copyWith(
          state: 'awaiting_client_approval',
          error: execRes.error,
        ),
        awaiting: true,
      );
      return execRes;
    }
    if (execRes.needsApproval) {
      _upsertLiveTool(
        tool.copyWith(
          state: 'awaiting_client_approval',
          error: execRes.error.isEmpty ? null : execRes.error,
          companionApprovalToken: execRes.approvalToken.isNotEmpty
              ? execRes.approvalToken
              : null,
          companionArgsDigest:
              execRes.argsDigest.isNotEmpty ? execRes.argsDigest : null,
        ),
        awaiting: true,
      );
      return execRes;
    }
    final session = tool.session.isNotEmpty
        ? tool.session
        : sessionFor(_turnThreadId.isNotEmpty ? _turnThreadId : _currentThreadId);
    try {
      await backend.submitClientToolResult(
        tool.callId,
        ok: execRes.ok,
        output: execRes.output,
        error: execRes.error,
        denied: execRes.denied,
        session: session,
      );
      if (_disposed || expectedGeneration != _backendGeneration) {
        return execRes;
      }
      final settled = tool.copyWith(
        state: execRes.ok ? 'done' : 'error',
        phase: execRes.ok ? 'finished' : 'error',
        ok: execRes.ok,
        error: execRes.error.isEmpty ? null : execRes.error,
        clearError: execRes.error.isEmpty,
        result: ToolRunResult(ok: execRes.ok, output: execRes.output),
      );
      _upsertLiveTool(settled, awaiting: false);
      _updateEntryTool(tool.callId, (_) => settled);
      return execRes;
    } catch (e) {
      if (!_disposed && expectedGeneration == _backendGeneration) {
        final failed = tool.copyWith(
          state: 'error',
          phase: 'error',
          ok: false,
          error: '$e',
        );
        _upsertLiveTool(failed, awaiting: false);
        _updateEntryTool(tool.callId, (_) => failed);
      }
      return ClientToolExecResult(ok: false, error: '$e');
    }
  }

  ChatStreamToolEvent? _findClientToolEvent(String callId) {
    final liveTools = live.value?.toolCalls;
    if (liveTools != null) {
      for (final t in liveTools) {
        if (t.callId == callId) return t;
      }
    }
    for (final e in _entries) {
      for (final t in e.toolCalls) {
        if (t.callId == callId) return t;
      }
    }
    return null;
  }

  void _updateEntryTool(
      String callId, ChatStreamToolEvent Function(ChatStreamToolEvent) update) {
    var changed = false;
    for (var i = 0; i < _entries.length; i++) {
      final tools = _entries[i].toolCalls;
      final idx = tools.indexWhere((t) => t.callId == callId);
      if (idx >= 0) {
        final nextTools = List<ChatStreamToolEvent>.of(tools);
        nextTools[idx] = update(nextTools[idx]);
        final unmodifiableTools =
            List<ChatStreamToolEvent>.unmodifiable(nextTools);
        final nextMessage = _entries[i].message.copyWith(
              toolRuns: List<ChatToolRun>.unmodifiable(
                unmodifiableTools.map(toolRunFromEvent),
              ),
            );
        _entries[i] =
            _entries[i].withMessage(nextMessage, toolCalls: unmodifiableTools);
        changed = true;
      }
    }
    if (changed) {
      _notify();
      unawaited(saveCurrentThread());
    }
  }

  /// Execute a paused `execution_target="client"` tool on the user's PC and
  /// POST the result to `POST /v1/client-tools/<call_id>/result`.
  Future<ApprovalOutcome> approveClientTool(
    String callId,
    String toolName,
    String digest,
  ) async {
    if (!clientExecEnabled) {
      return const ApprovalOutcome(
        ApprovalStatus.failed,
        message: _clientExecDisabledMessage,
      );
    }
    final ev = _findClientToolEvent(callId);
    if (ev == null) {
      return const ApprovalOutcome(ApprovalStatus.failed,
          message: 'Client tool call is no longer active.');
    }
    // Defence in depth: only a call paused for this person's decision runs.
    // A settled (done, denied, error, expired) or already running call is
    // never executed again by a stale or repeated approve.
    if (!ev.isAwaitingClientApproval) {
      return const ApprovalOutcome(ApprovalStatus.failed,
          message: 'Client tool call is not awaiting approval.');
    }
    final expectedTool = ev.tool.trim();
    final suppliedTool = toolName.trim();
    if (suppliedTool.isNotEmpty && expectedTool != suppliedTool) {
      return ApprovalOutcome(
        ApprovalStatus.failed,
        message: 'Client tool approval mismatch: expected tool '
            "'$expectedTool', got '$suppliedTool'.",
      );
    }
    if (expectedTool.isEmpty && suppliedTool.isEmpty) {
      return const ApprovalOutcome(
        ApprovalStatus.failed,
        message: 'Client tool approval mismatch: missing tool name.',
      );
    }
    final expectedDigest = ev.digest.trim().toLowerCase();
    final suppliedDigest = digest.trim().toLowerCase();
    if (expectedDigest != suppliedDigest) {
      return const ApprovalOutcome(
        ApprovalStatus.failed,
        message: 'Client tool approval mismatch: digest does not match '
            'the approved payload.',
      );
    }
    final verifiedTool = expectedTool.isNotEmpty ? expectedTool : suppliedTool;
    final generation = _backendGeneration;
    final backend = _backend;
    var execRes = await backend.executeClientTool(
      callId: callId,
      tool: verifiedTool,
      args: ev.rawArgs,
      risk: ev.risk,
      mode: clientPermissionMode,
      workspaceRoot: clientWorkspaceRoot,
      approved: true,
      approvalToken: ev.companionApprovalToken,
      argsDigest: ev.companionArgsDigest,
      companionUrl: clientAgentUrl,
      companionToken: clientAgentToken,
    );
    if (_disposed || generation != _backendGeneration) {
      return const ApprovalOutcome(ApprovalStatus.failed,
          message: 'Server or account changed.');
    }
    if (execRes.needsApproval &&
        ev.companionApprovalToken.isEmpty &&
        execRes.approvalToken.isNotEmpty) {
      execRes = await backend.executeClientTool(
        callId: callId,
        tool: verifiedTool,
        args: ev.rawArgs,
        risk: ev.risk,
        mode: clientPermissionMode,
        workspaceRoot: clientWorkspaceRoot,
        approved: true,
        approvalToken: execRes.approvalToken,
        argsDigest: execRes.argsDigest,
        companionUrl: clientAgentUrl,
        companionToken: clientAgentToken,
      );
      if (_disposed || generation != _backendGeneration) {
        return const ApprovalOutcome(ApprovalStatus.failed,
            message: 'Server or account changed.');
      }
    }
    if (execRes.companionUnavailable || execRes.needsApproval) {
      final refreshed = ev.copyWith(
        state: 'awaiting_client_approval',
        error: execRes.error.isEmpty ? null : execRes.error,
        companionApprovalToken: execRes.approvalToken.isNotEmpty
            ? execRes.approvalToken
            : null,
        companionArgsDigest:
            execRes.argsDigest.isNotEmpty ? execRes.argsDigest : null,
      );
      _upsertLiveTool(refreshed, awaiting: true);
      _updateEntryTool(callId, (_) => refreshed);
      return ApprovalOutcome(
        ApprovalStatus.failed,
        message: execRes.error.isNotEmpty
            ? execRes.error
            : 'Approval required on client companion.',
      );
    }
    final session = ev.session.isNotEmpty
        ? ev.session
        : sessionFor(_turnThreadId.isNotEmpty ? _turnThreadId : _currentThreadId);
    try {
      await backend.submitClientToolResult(
        callId,
        ok: execRes.ok,
        output: execRes.output,
        error: execRes.error,
        denied: execRes.denied,
        session: session,
      );
    } on SonderException catch (e) {
      return ApprovalOutcome(ApprovalStatus.failed, message: e.message);
    } catch (e) {
      return ApprovalOutcome(ApprovalStatus.failed, message: '$e');
    }
    if (_disposed || generation != _backendGeneration) {
      return const ApprovalOutcome(ApprovalStatus.failed,
          message: 'Server or account changed.');
    }
    final settled = ev.copyWith(
      state: execRes.ok ? 'done' : 'error',
      phase: execRes.ok ? 'finished' : 'error',
      ok: execRes.ok,
      error: execRes.error.isEmpty ? null : execRes.error,
      clearError: execRes.error.isEmpty,
      result: ToolRunResult(ok: execRes.ok, output: execRes.output),
    );
    _upsertLiveTool(settled, awaiting: false);
    _updateEntryTool(callId, (_) => settled);
    return const ApprovalOutcome(ApprovalStatus.approved);
  }

  /// Deny a paused `execution_target="client"` tool on the user's PC and
  /// report denial to `POST /v1/client-tools/<call_id>/result`.
  Future<ApprovalOutcome> denyClientTool(
    String callId,
    String toolName,
    String digest,
  ) async {
    final ev = _findClientToolEvent(callId);
    final generation = _backendGeneration;
    final backend = _backend;
    final session = (ev?.session.isNotEmpty == true)
        ? ev!.session
        : sessionFor(_turnThreadId.isNotEmpty ? _turnThreadId : _currentThreadId);
    try {
      await backend.submitClientToolResult(
        callId,
        ok: false,
        denied: true,
        error: 'Denied by user on client PC.',
        session: session,
      );
    } on SonderException catch (e) {
      return ApprovalOutcome(ApprovalStatus.failed, message: e.message);
    } catch (e) {
      return ApprovalOutcome(ApprovalStatus.failed, message: '$e');
    }
    if (_disposed || generation != _backendGeneration) {
      return const ApprovalOutcome(ApprovalStatus.failed,
          message: 'Server or account changed.');
    }
    final deniedEv = (ev ??
            ChatStreamToolEvent(
              id: callId,
              callId: callId,
              tool: toolName,
              phase: 'denied',
              state: 'denied',
            ))
        .copyWith(
      state: 'denied',
      phase: 'denied',
      ok: false,
      denied: true,
      error: 'Denied by user on client PC.',
    );
    _upsertLiveTool(deniedEv, awaiting: false);
    _updateEntryTool(callId, (_) => deniedEv);
    return const ApprovalOutcome(ApprovalStatus.approved);
  }

  /// Chat request settings the shell keeps in sync from [Settings].
  String contextSize = '8192';
  bool allowApproximateLocation = false;

  /// Sampling temperature (null is Auto). Sent as `session_temperature` on
  /// a session's first request and whenever it differs from the value the
  /// server last accepted for it, so a `/temp` typed in chat survives. A
  /// failed turn resends it next time, which can overwrite a typed `/temp`
  /// on that session: the server may or may not have stored it, and
  /// resending the visible setting is the safe side.
  double? temperature;
  final SessionTemperatureSync _temperatureSync = SessionTemperatureSync();

  /// The session and `session_temperature` value the live turn carries,
  /// confirmed when the turn succeeds and forgotten when it does not.
  (String, Object)? _tempInFlight;

  /// Reasoning effort (`off`, `minimal`, `low`, `medium`, `high`, `xhigh`),
  /// or null for Auto (server/model default).
  String? reasoningEffort;
  void Function(String? effort)? onEffortChanged;
  final SessionEffortSync _effortSync = SessionEffortSync();
  (String, Object)? _effortInFlight;

  void selectReasoningEffort(String? effort) {
    final normalized = normalizeEffort(effort);
    if (normalized == reasoningEffort) return;
    reasoningEffort = normalized;
    onEffortChanged?.call(normalized);
    _notify();
  }

  /// Persona (`off`, or one of the 9 canonical personas), or null for Auto
  /// (auto-route by tier and prompt).
  String? persona;
  void Function(String? persona)? onPersonaChanged;
  final SessionPersonaSync _personaSync = SessionPersonaSync();
  (String, String)? _personaInFlight;

  void selectPersona(String? value) {
    final normalized = normalizePersona(value);
    final changed = normalized != persona;
    if (normalized == null) {
      _personaSync.requestAuto(sessionFor(_currentThreadId));
    }
    if (!changed) return;
    persona = normalized;
    onPersonaChanged?.call(normalized);
    _notify();
  }

  /// Settings changed the persona underneath us.
  void syncPersona(String? value) {
    final normalized = normalizePersona(value);
    if (normalized == persona) return;
    if (normalized == null) {
      _personaSync.requestAuto(sessionFor(_currentThreadId));
    }
    persona = normalized;
    _notify();
  }

  /// Execution mode override (`single`, `ensemble`, `fanout`), or null for
  /// Auto (omitted from `/v1/chat/completions` so the difficulty router runs).
  String? executionMode;
  void Function(String? mode)? onExecutionModeChanged;

  void selectExecutionMode(String? value) {
    final normalized = normalizeExecutionMode(value);
    if (normalized == executionMode) return;
    executionMode = normalized;
    onExecutionModeChanged?.call(normalized);
    _notify();
  }

  /// Settings changed the execution mode underneath us.
  void syncExecutionMode(String? value) {
    final normalized = normalizeExecutionMode(value);
    if (normalized == executionMode) return;
    executionMode = normalized;
    _notify();
  }

  void _updatePending(String partial) {
    if (_turnThreadId != _currentThreadId) return;
    _replace(
        _pendingId, (e) => e.withMessage(e.message.copyWith(content: partial)));
    _notify();
  }

  void _updatePendingReasoning(String partial) {
    if (_turnThreadId != _currentThreadId) return;
    _replace(_pendingId,
        (e) => e.withMessage(e.message.copyWith(reasoning: partial)));
    _notify();
  }

  /// Re-add the pending row when returning to the thread whose turn is live.
  ///
  /// [_setEntries] gives every row a fresh id, so the turn's user row is
  /// found again: it is the thread's last user message, since nothing else
  /// can be sent to this thread while its turn is live. Stop then restores
  /// the prompt and rotates a cancelled first turn's session.
  void _restorePendingRow() {
    for (final e in _entries.reversed) {
      if (e.message.role == Role.user) {
        _userId = e.id;
        break;
      }
    }
    if (_entries.isNotEmpty && _entries.last.message.pending) {
      _pendingId = _entries.last.id;
      return;
    }
    _add(const ChatMessage(role: Role.assistant, content: '', pending: true));
    _pendingId = _entries.last.id;
  }

  /// Milliseconds the live turn has run, by the same clock as the live line.
  int? _liveElapsedMs() {
    final current = live.value;
    if (current == null) return null;
    final wall = DateTime.now().difference(current.startedAt).inMilliseconds;
    final ticks = current.elapsedSeconds * 1000;
    return wall > ticks ? wall : ticks;
  }

  void _endTurn() {
    final unconfirmed = _tempInFlight;
    _tempInFlight = null;
    if (unconfirmed != null) _temperatureSync.forget(unconfirmed.$1);
    final unconfirmedEffort = _effortInFlight;
    _effortInFlight = null;
    if (unconfirmedEffort != null) _effortSync.forget(unconfirmedEffort.$1);
    final unconfirmedPersona = _personaInFlight;
    _personaInFlight = null;
    if (unconfirmedPersona != null) {
      _personaSync.forget(unconfirmedPersona.$1, sent: unconfirmedPersona.$2);
    }
    _liveTimer?.cancel();
    _liveTimer = null;
    _turn = null;
    _turnSub?.cancel();
    _turnSub = null;
    live.value = null;
    final done = _turnDone;
    _turnDone = null;
    if (done != null && !done.isCompleted) done.complete();
    _schedulePoll();
  }

  Future<void> _deliver(ChatMessage message,
      {bool retryable = false,
      int? elapsedMs,
      List<ChatStreamToolEvent> toolCalls = const [],
      int? expectedGeneration}) async {
    if (_disposed ||
        (expectedGeneration != null &&
            expectedGeneration != _backendGeneration)) {
      return;
    }
    final persistedMessage = toolCalls.isNotEmpty && message.toolRuns.isEmpty
        ? message.copyWith(
            toolRuns: List<ChatToolRun>.unmodifiable(
              toolCalls.map(toolRunFromEvent),
            ),
          )
        : message;
    final threadId = _turnThreadId;
    if (threadId == _currentThreadId) {
      _replace(
          _pendingId,
          (e) => ChatEntry(e.id, persistedMessage,
              retryable: retryable,
              elapsedMs: elapsedMs,
              toolCalls: toolCalls));
      await _saveThread(threadId, messages);
    } else {
      // The user moved to another thread: the reply still belongs to the
      // thread that asked.
      final thread = _threads.where((t) => t.id == threadId).firstOrNull;
      if (thread != null) {
        await _saveThread(threadId, [...thread.messages, persistedMessage]);
      }
    }
  }

  void _finishOk(ChatTurn turn, ChatReply reply, {int? expectedGeneration}) {
    final generation = expectedGeneration ?? _backendGeneration;
    if (_disposed || generation != _backendGeneration) return;
    final sent = _tempInFlight;
    if (sent != null) _temperatureSync.confirm(sent.$1, sent.$2);
    _tempInFlight = null;
    final sentEffort = _effortInFlight;
    if (sentEffort != null) _effortSync.confirm(sentEffort.$1, sentEffort.$2);
    _effortInFlight = null;
    final sentPersona = _personaInFlight;
    if (sentPersona != null) {
      _personaSync.confirm(sentPersona.$1, sentPersona.$2);
    }
    _personaInFlight = null;
    final elapsed = _liveElapsedMs();
    final liveTools = live.value?.toolCalls ?? const <ChatStreamToolEvent>[];
    final handoffTools = <ChatStreamToolEvent>[...liveTools];
    final seenIds = {for (final t in liveTools) if (t.callId.isNotEmpty) t.callId};
    final autoHandoffs = <ChatStreamToolEvent>[];
    for (final h in reply.metadata?.clientToolHandoffs ?? const <ClientToolHandoff>[]) {
      if (h.callId.isNotEmpty && !seenIds.contains(h.callId)) {
        seenIds.add(h.callId);
        final effectiveRisk = effectiveClientToolRisk(h.risk, h.tool);
        if (!clientExecEnabled) {
          final ev = ChatStreamToolEvent.fromJson({
            'id': h.callId,
            'call_id': h.callId,
            'execution_target': h.executionTarget,
            'backend': h.executionTarget,
            'phase': 'denied',
            'state': 'denied',
            'error': _clientExecDisabledMessage,
            'tool': h.tool,
            'args': h.args,
            'risk': effectiveRisk,
            'session': h.session,
          });
          handoffTools.add(ev);
          continue;
        }
        final allowed =
            clientModeAllowsWithoutPrompt(clientPermissionMode, effectiveRisk);
        final ev = ChatStreamToolEvent.fromJson({
          'id': h.callId,
          'call_id': h.callId,
          'execution_target': h.executionTarget,
          'backend': h.executionTarget,
          'phase': h.phase,
          'state': allowed ? 'running' : 'awaiting_client_approval',
          'tool': h.tool,
          'args': h.args,
          'risk': effectiveRisk,
          'session': h.session,
        });
        handoffTools.add(ev);
        if (allowed) autoHandoffs.add(ev);
      }
    }
    if (reply.metadata?.tier.isNotEmpty == true) {
      lastTier = reply.metadata!.tier;
    }
    final message = ChatMessage(
      role: Role.assistant,
      content: reply.text.isEmpty ? '(empty response)' : reply.text,
      reasoning: reply.reasoning,
      responseMetadata: reply.metadata,
    );
    _endTurn();
    unawaited(_deliver(message,
        elapsedMs: elapsed,
        toolCalls: List.unmodifiable(handoffTools),
        expectedGeneration: generation));
    for (final ev in autoHandoffs) {
      unawaited(_executeNonStreamHandoff(ev, generation));
    }
    _notify();
    onAnnounce?.call('Sonder replied');
    _afterTurn();
  }

  Future<void> _executeNonStreamHandoff(
      ChatStreamToolEvent ev, int generation) async {
    if (!clientExecEnabled) return;
    final execRes = await _backend.executeClientTool(
      callId: ev.callId,
      tool: ev.tool,
      args: ev.rawArgs,
      risk: ev.risk,
      mode: clientPermissionMode,
      workspaceRoot: clientWorkspaceRoot,
      approved: true,
      companionUrl: clientAgentUrl,
      companionToken: clientAgentToken,
    );
    if (_disposed || generation != _backendGeneration) return;
    if (execRes.companionUnavailable || execRes.needsApproval) {
      _updateEntryTool(
        ev.callId,
        (t) => t.copyWith(
          state: 'awaiting_client_approval',
          error: execRes.error.isEmpty ? null : execRes.error,
          companionApprovalToken: execRes.approvalToken.isNotEmpty
              ? execRes.approvalToken
              : null,
          companionArgsDigest:
              execRes.argsDigest.isNotEmpty ? execRes.argsDigest : null,
        ),
      );
      return;
    }
    final session = ev.session.isNotEmpty
        ? ev.session
        : sessionFor(_currentThreadId);
    try {
      await _backend.submitClientToolResult(
        ev.callId,
        ok: execRes.ok,
        output: execRes.output,
        error: execRes.error,
        denied: execRes.denied,
        session: session,
      );
      if (_disposed || generation != _backendGeneration) return;
      _updateEntryTool(
        ev.callId,
        (t) => t.copyWith(
          state: execRes.ok ? 'done' : 'error',
          phase: execRes.ok ? 'finished' : 'error',
          ok: execRes.ok,
          error: execRes.error.isEmpty ? null : execRes.error,
          clearError: execRes.error.isEmpty,
          result: ToolRunResult(ok: execRes.ok, output: execRes.output),
        ),
      );
    } catch (e) {
      if (_disposed || generation != _backendGeneration) return;
      _updateEntryTool(
        ev.callId,
        (t) => t.copyWith(state: 'error', error: '$e'),
      );
    }
  }

  void _finishError(ChatTurn turn, Object e, {int? expectedGeneration}) {
    final generation = expectedGeneration ?? _backendGeneration;
    if (_disposed || generation != _backendGeneration) return;
    // A transport failure says nothing about what the server kept.
    if (e is! SonderException || e.httpStatus == null) {
      _temperatureSync.reset();
      _effortSync.reset();
      _personaSync.reset();
    }
    final elapsed = _liveElapsedMs();
    final toolCalls = live.value?.toolCalls ?? const <ChatStreamToolEvent>[];
    ChatMessage message;
    var retryable = false;
    if (e is SonderException && isWorkCapacityError(e)) {
      message = ChatMessage(
        role: Role.assistant,
        content: workCapacityText,
        error: true,
        diagnostic: [
          if (e.diagnosticText.isNotEmpty) e.diagnosticText,
          if (!e.diagnosticText.contains(workCapacityCode))
            'code: $workCapacityCode',
        ].join('\n'),
      );
      retryable = true;
    } else if (e is SonderException) {
      final diagnostics = <String>[
        if (e.diagnosticText.isNotEmpty) e.diagnosticText,
        if (verboseErrors && e.cause != null) 'cause: ${e.cause}',
      ];
      message = ChatMessage(
        role: Role.assistant,
        content: e.message,
        error: true,
        diagnostic: diagnostics.join('\n'),
      );
      // Transport failures and server-marked retryable errors can be
      // retried by a person; a policy refusal cannot.
      retryable = e.retryable || e.httpStatus == null;
    } else {
      message = ChatMessage(
        role: Role.assistant,
        content: 'Request failed: $e',
        error: true,
      );
      retryable = true;
    }
    _endTurn();
    unawaited(_deliver(message,
        retryable: retryable,
        elapsedMs: elapsed,
        toolCalls: toolCalls,
        expectedGeneration: generation));
    _notify();
    onAnnounce?.call('Request failed: ${message.content.split('\n').first}');
    _afterTurn();
  }

  void _afterTurn() {
    unawaited(pollStatus());
    // A turn can be what changed the mode.
    unawaited(refreshPermissionMode());
  }

  /// Stop the in-flight turn. Returns the user's text so the composer can
  /// offer it again. When it was the thread's first turn, the server session
  /// rotates so the cancelled turn cannot come back as history (P1-9).
  String? cancel() {
    final turn = _turn;
    if (turn == null) return null;
    turn.cancel();
    final threadId = _turnThreadId;
    final isCurrent = threadId == _currentThreadId;
    String? text;
    var firstTurn = false;
    if (isCurrent) {
      final userIndex = _indexOf(_userId);
      if (userIndex >= 0) {
        text = _entries[userIndex].message.content;
        firstTurn = !_entries
            .take(userIndex)
            .any((e) => !e.message.pending && !e.message.error);
      }
      _entries.removeWhere((e) => e.id == _pendingId || e.id == _userId);
    }
    // The turn's thread is not on screen: its user row is the stored
    // thread's last message, and must go the same way.
    List<ChatMessage>? storedKept;
    if (!isCurrent) {
      final stored = _threads.where((t) => t.id == threadId).firstOrNull;
      final rows = stored?.messages ?? const <ChatMessage>[];
      if (rows.isNotEmpty && rows.last.role == Role.user) {
        final userIndex = rows.length - 1;
        firstTurn = !rows.take(userIndex).any((m) => !m.pending && !m.error);
        storedKept = rows.sublist(0, userIndex);
      }
    }
    _endTurn();
    if (firstTurn) unawaited(_rotateSession(threadId));
    if (isCurrent) unawaited(_saveThread(threadId, messages));
    if (storedKept != null) unawaited(_saveThread(threadId, storedKept));
    _notify();
    return text;
  }

  /// Send the turn that produced error [entryId] again.
  Future<void> retry(int entryId) {
    if (sending) return Future.value();
    final i = _indexOf(entryId);
    if (i <= 0) return Future.value();
    final user = _entries[i - 1].message;
    if (user.role != Role.user) return Future.value();
    _entries.removeRange(i - 1, i + 1);
    _notify();
    return send(user.content);
  }

  // -- Work runs (P0-8) ----------------------------------------------------

  /// A work run finished: its persisted answer replaces the hand-off text in
  /// the same message, which is then saved.
  Future<void> resolveWorkRun(int entryId, WorkRun run) async {
    final i = _indexOf(entryId);
    if (i < 0) return;
    final old = _entries[i].message;
    final ChatMessage next;
    switch (run.status) {
      case 'returned':
      case 'refused':
        final acknowledgement = old.responseMetadata?.acknowledgement ?? '';
        final pendingRefusal = run.pendingRefusal;
        final parts = <String>[
          if (acknowledgement.isNotEmpty) acknowledgement,
          if (run.finalSummary.isNotEmpty) run.finalSummary,
          if (run.output.isNotEmpty) run.output,
          if (run.status == 'refused' &&
              run.finalSummary.isEmpty &&
              run.output.isEmpty &&
              pendingRefusal != null &&
              pendingRefusal.reason.isNotEmpty)
            pendingRefusal.reason,
        ];
        final isRefused = run.status == 'refused' || pendingRefusal != null;
        final nextMeta = old.responseMetadata != null
            ? old.responseMetadata!.withWork(
                workStatus: run.status,
                status: isRefused ? 'refused' : null,
                refusal: pendingRefusal,
              )
            : (isRefused
                ? ChatResponseMetadata(
                    workRunId: run.id,
                    workStatus: run.status,
                    status: 'refused',
                    refusal: pendingRefusal,
                  )
                : null);
        next = ChatMessage(
          role: Role.assistant,
          content: parts.isEmpty
              ? (isRefused
                  ? 'refused: work run ${run.id} was refused'
                  : '(empty response)')
              : parts.join('\n\n'),
          // The run is settled: keep the receipt, but it no longer marks a
          // running work run (workRunOf reads it first).
          responseMetadata: nextMeta,
        );
      default:
        final label = switch (run.status) {
          'cancelled' => 'was stopped',
          'budget_exceeded' => 'ran out of time',
          'interrupted' => 'was interrupted',
          'failed' => 'failed',
          _ => 'ended with an unknown outcome',
        };
        final acknowledgement = old.responseMetadata?.acknowledgement ?? '';
        final details = <String>[
          if (acknowledgement.isNotEmpty) acknowledgement,
          if (run.finalSummary.isNotEmpty) run.finalSummary,
          if (run.output.isNotEmpty) run.output,
        ];
        next = ChatMessage(
          role: Role.assistant,
          content: 'Work run ${run.id} $label.'
              '${details.isEmpty ? '' : '\n\n${details.join('\n\n')}'}',
          error: true,
          diagnostic: 'work run: ${run.id}\nstatus: ${run.status}',
        );
    }
    _entries[i] = _entries[i].withMessage(next);
    _notify();
    onAnnounce?.call(next.error ? 'Work run ended' : 'Sonder replied');
    await saveCurrentThread();
  }

  // -- Feedback --------------------------------------------------------

  Future<void> recordFeedback(String command) async {
    try {
      await _backend.recordFeedback(
        command,
        TurnRequest(
          history: const [],
          model: _model,
          contextSize: contextSize,
          sessionId: sessionFor(_currentThreadId),
          project: _project,
          allowApproximateLocation: allowApproximateLocation,
        ),
      );
    } catch (_) {
      // Passive learning never interrupts the chat.
    }
  }

  @override
  void dispose() {
    _discardActiveTurn();
    _disposed = true;
    _pollTimer?.cancel();
    _modeTimer?.cancel();
    _liveTimer?.cancel();
    status.dispose();
    connection.dispose();
    live.dispose();
    super.dispose();
  }
}

extension<T> on Iterable<T> {
  T? get firstOrNull {
    final it = iterator;
    return it.moveNext() ? it.current : null;
  }
}

/// A thread removed by [ChatController.deleteThread], kept in memory so the
/// delete can be undone.
class DeletedThread {
  final ChatThread thread;
  final int index;
  final bool wasCurrent;
  final int? _session;
  final String? _placeholderId;

  const DeletedThread._(this.thread, this.index, this.wasCurrent,
      this._session, this._placeholderId);
}
