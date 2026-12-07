import 'dart:async';

import 'package:flutter/material.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:sonder_runtime/api.dart';
import 'package:sonder_runtime/chat/backend.dart';
import 'package:sonder_runtime/chat_screen.dart';
import 'package:sonder_runtime/chat_store.dart';
import 'package:sonder_runtime/local_manager.dart';
import 'package:sonder_runtime/models.dart';
import 'package:sonder_runtime/settings.dart';
import 'package:sonder_runtime/shell/app_shell.dart';
import 'package:sonder_runtime/shell/signals.dart';
import 'package:sonder_runtime/theme.dart';

/// A turn the test drives by hand.
class FakeTurn implements ChatTurn {
  final TurnRequest request;
  final StreamController<TurnEvent> controller = StreamController<TurnEvent>();
  int cancels = 0;

  FakeTurn(this.request);

  @override
  Stream<TurnEvent> get events => controller.stream;

  @override
  void cancel() {
    cancels++;
    if (!controller.isClosed) controller.close();
  }

  void phase(String p) => controller.add(TurnPhase(p));
  void delta(String text) => controller.add(TurnDelta(text));

  /// The server's wait status; an empty [text] is its clearing frame.
  void status(String text) => controller.add(TurnStatus(text));

  /// Emits a `sonder_tool` event during the live turn.
  void tool(ChatStreamToolEvent event) => controller.add(TurnTool(event));
  void done(String text, {ChatResponseMetadata? metadata}) {
    controller.add(TurnDone(ChatReply(text: text, metadata: metadata)));
    controller.close();
  }

  void fail(Object error) {
    controller.addError(error);
    controller.close();
  }
}

/// A scriptable [ChatBackend] that records every call.
class FakeChatBackend implements ChatBackend {
  @override
  String serverUrl;

  FakeChatBackend({this.serverUrl = 'http://127.0.0.1:11435'});

  final List<FakeTurn> turns = [];
  final List<String> feedback = [];
  final List<String> modePosts = [];
  final List<(String, bool)> modeRequests = [];
  final List<String> workRunGets = [];
  final List<String> workRunCancels = [];
  final List<(String, Duration)> approvals = [];
  final List<(String, String, String)> denials = [];
  final List<(String, Map<String, dynamic>, bool, String)> clientToolExecs = [];
  final List<(String, String)> clientApprovalTokens = [];
  final List<(String, bool, String, String, bool, String)> clientToolResults = [];

  ServerCapabilities? capabilities;
  WhoamiInfo? whoami;
  Future<ClientToolExecResult> Function(
    String callId,
    String tool,
    Map<String, dynamic> args,
    String risk,
    String mode,
    bool approved,
  )? clientExecHandler;

  /// `(tool, digest)` sent with each approval, in order.
  final List<(String, String)> approvalBindings = [];

  /// The server's pending approvals ledger, by call id.
  Map<String, PendingApproval> pendingCalls = {
    '3f9a12c0': const PendingApproval(
      callId: '3f9a12c0',
      digest:
          '3f9a12c0aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
      tool: 'write_file',
      preview: 'path=notes.txt content=hello',
      mode: 'manual',
    ),
  };

  /// Overrides the lookup result (e.g. unsupported, forbidden).
  PendingCallLookup? lookupOverride;
  final List<String> lookups = [];
  int statusCalls = 0;
  final List<String?> statusSessionIds = [];
  int activeStatusCalls = 0;
  int maxConcurrentStatus = 0;

  /// Replies to the next turn immediately when set.
  String? autoReply;
  ChatResponseMetadata? autoMetadata;

  Object? statusError;
  Duration statusDelay = Duration.zero;
  SystemInfo statusInfo = SystemInfo.fromJson(const {});
  SystemInfo Function(String? sessionId, String? project)? statusBuilder;
  PermissionMode? mode;
  Object? modeReadError;
  int modeReads = 0;
  Object? modeWriteError;
  ClientSchemaEnvelope? clientSchema;
  Object? clientSchemaError;
  Future<ClientReconnectResponse?> Function(ClientReconnectRequest request)?
      reconnectHandler;
  List<String> models = const ['sonder'];

  /// The provider bindings (`GET /v1/sonder/ecosystem`); the default is a
  /// runtime without the route.
  EcosystemReading ecosystem = const EcosystemReading.unsupportedRuntime();
  Object? ecosystemError;

  WorkRun Function(String id)? workRun;
  WorkRun Function(String id)? cancelWorkRunResult;
  SessionPage? serverSessions;
  Map<String, SessionReplay> serverReplays = <String, SessionReplay>{};
  int listServerSessionsCalls = 0;
  final List<String> replayServerSessionCalls = <String>[];
  final List<String> exportServerSessionCalls = <String>[];
  Object? exportServerSessionError;
  String? exportJson;
  bool exportTruncated = false;
  ApprovalOutcome approvalOutcome =
      const ApprovalOutcome(ApprovalStatus.approved, nonce: 'n_c41a');
  ApprovalOutcome denialOutcome =
      const ApprovalOutcome(ApprovalStatus.approved);

  FakeTurn get lastTurn => turns.last;

  @override
  ChatTurn startTurn(TurnRequest request) {
    final turn = FakeTurn(request);
    turns.add(turn);
    final reply = autoReply;
    if (reply != null) {
      scheduleMicrotask(() => turn.done(reply, metadata: autoMetadata));
    }
    return turn;
  }

  @override
  Future<void> recordFeedback(String command, TurnRequest context) async {
    feedback.add(command);
  }

  @override
  Future<SessionPage?> listServerSessions({int limit = 50}) async {
    listServerSessionsCalls++;
    return serverSessions;
  }

  @override
  Future<SessionReplay?> replayServerSession(String sessionId) async {
    replayServerSessionCalls.add(sessionId);
    return serverReplays[sessionId];
  }

  @override
  Future<SessionExport?> exportServerSession(String sessionId) async {
    exportServerSessionCalls.add(sessionId);
    if (exportServerSessionError != null) throw exportServerSessionError!;
    return SessionExport(
        fileName: 'sonder-session-$sessionId.json', json: exportJson ?? '{"id":"$sessionId"}',
        truncated: exportTruncated);
  }

  @override
  Future<SystemInfo> systemInfo({String? sessionId, String? project}) async {
    statusCalls++;
    statusSessionIds.add(sessionId);
    activeStatusCalls++;
    if (activeStatusCalls > maxConcurrentStatus) {
      maxConcurrentStatus = activeStatusCalls;
    }
    try {
      if (statusDelay > Duration.zero) await Future.delayed(statusDelay);
      final err = statusError;
      if (err != null) throw err;
      final builder = statusBuilder;
      return builder != null ? builder(sessionId, project) : statusInfo;
    } finally {
      activeStatusCalls--;
    }
  }

  @override
  Future<ServerCapabilities?> fetchCapabilities() async => capabilities;

  @override
  Future<WhoamiInfo?> fetchWhoami() async => whoami;

  @override
  Future<List<String>> listModels() async => models;

  /// Per-row routing fields of `/v1/models`, keyed by lower-case id.
  Map<String, ModelOrigin> origins = const {};

  @override
  Future<ModelCatalog> modelCatalog() async =>
      ModelCatalog(ids: models, origins: origins);

  @override
  Future<EcosystemReading> ecosystemStatus() async {
    final err = ecosystemError;
    if (err != null) throw err;
    return ecosystem;
  }

  @override
  Future<CommandCatalog> fetchCommands() async =>
      throw SonderException('offline');

  @override
  Future<PermissionMode?> fetchPermissionMode() async {
    modeReads++;
    final err = modeReadError;
    if (err != null) throw err;
    return mode;
  }

  @override
  Future<ClientSchemaEnvelope?> fetchClientSchema() async {
    final err = clientSchemaError;
    if (err != null) throw err;
    return clientSchema;
  }

  @override
  Future<ClientReconnectResponse?> reconnectClient(
      ClientReconnectRequest request) async {
    final handler = reconnectHandler;
    if (handler != null) return handler(request);
    return null;
  }

  @override
  Future<PermissionMode> setPermissionMode(String next,
      {bool confirmBypass = false}) async {
    modePosts.add(next);
    modeRequests.add((next, confirmBypass));
    final err = modeWriteError;
    if (err != null) throw err;
    mode = permissionModeFor(next, canBypass: mode?.canBypass ?? false);
    return mode!;
  }

  @override
  Future<WorkRun> getWorkRun(String id) async {
    workRunGets.add(id);
    return (workRun ?? (i) => WorkRun(id: i, status: 'running'))(id);
  }

  @override
  Future<WorkRun> cancelWorkRun(String id) async {
    workRunCancels.add(id);
    return (cancelWorkRunResult ??
        (i) => WorkRun(id: i, status: 'running', cancelRequested: true))(id);
  }

  List<WorkRun> runningWork = const [];

  @override
  Future<List<WorkRun>> listWorkRuns() async => runningWork;

  @override
  Future<PendingCallLookup> lookupPendingCall(String callId) async {
    lookups.add(callId);
    final override = lookupOverride;
    if (override != null) return override;
    final call = pendingCalls[callId];
    return call == null
        ? const PendingCallLookup(ApprovalStatus.failed,
            message: 'No refused call is waiting for approval.')
        : PendingCallLookup(ApprovalStatus.approved, call: call);
  }

  @override
  Future<ApprovalOutcome> approveCall(String callId,
      {Duration ttl = const Duration(minutes: 15),
      String tool = '',
      String digest = ''}) async {
    approvals.add((callId, ttl));
    approvalBindings.add((tool, digest));
    return approvalOutcome;
  }

  @override
  Future<ApprovalOutcome> denyCall(String callId,
      {String tool = '', String digest = ''}) async {
    denials.add((callId, tool, digest));
    return denialOutcome;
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
  }) async {
    clientToolExecs.add((tool, args, approved, mode));
    clientApprovalTokens.add((approvalToken, argsDigest));
    final handler = clientExecHandler;
    if (handler != null) {
      return handler(callId, tool, args, risk, mode, approved);
    }
    return ClientToolExecResult(ok: true, output: 'executed $tool');
  }

  @override
  Future<void> submitClientToolResult(
    String callId, {
    required bool ok,
    String output = '',
    String error = '',
    bool denied = false,
    String session = '',
  }) async {
    clientToolResults.add((callId, ok, output, error, denied, session));
  }

  @override
  void dispose() {}
}

/// A server-shaped permission mode record.
PermissionMode permissionModeFor(String mode,
    {bool elevated = false, bool canBypass = false}) {
  const blurbs = <String, String>{
    'plan': 'reads only - no writes, no commands',
    'manual': 'ask before anything that is not a read',
    'acceptEdits': 'file changes proceed; running programs still asks',
    'auto': 'file changes and programs proceed',
    'bypass': 'skips all confirmations and filesystem root containment',
  };
  return PermissionMode(
    mode: mode,
    label: mode,
    blurb: blurbs[mode] ?? '',
    elevated: elevated,
    canBypass: canBypass,
    modes: [
      for (final e in blurbs.entries)
        PermissionModeOption(name: e.key, label: e.key, blurb: e.value),
    ],
  );
}

/// Pump a [ChatScreen] on [backend] at [size], dark theme by default.
Future<Settings> pumpChat(
  dynamic tester,
  FakeChatBackend backend, {
  Size size = const Size(1200, 900),
  ThemeMode themeMode = ThemeMode.dark,
  Map<String, Object> prefs = const <String, Object>{},
}) async {
  SharedPreferences.setMockInitialValues(prefs);
  ChatStore.backend = PrefsChatStoreBackend();
  ChatStore.resetCache();
  tester.view.physicalSize = size;
  tester.view.devicePixelRatio = 1.0;
  final settings = await Settings.load();
  await tester.pumpWidget(MaterialApp(
    debugShowCheckedModeBanner: false,
    theme: SonderTheme.light,
    darkTheme: SonderTheme.dark,
    themeMode: themeMode,
    home: ChatScreen(
      settings: settings,
      onSettingsChanged: (_) {},
      backendFactory: (_) => backend,
    ),
  ));
  await tester.pump();
  await tester.pump(const Duration(milliseconds: 50));
  return settings;
}

/// Pump the app shell (sidebar or drawer around the destinations) with
/// its chat on [backend] at [size]. The approvals ledger answers "no route"
/// unless [approvals] is given, so no request leaves the test.
Future<Settings> pumpShell(
  dynamic tester,
  FakeChatBackend backend, {
  Size size = const Size(1440, 900),
  ThemeMode themeMode = ThemeMode.dark,
  Map<String, Object> prefs = const <String, Object>{},
  ShellPageBuilder? pageBuilder,
  ApprovalsReader? approvals,
  DateTime Function()? clock,
  bool collapsed = false,
  ValueChanged<Settings>? onSettingsChanged,
}) async {
  SharedPreferences.setMockInitialValues(prefs);
  ChatStore.backend = PrefsChatStoreBackend();
  ChatStore.resetCache();
  tester.view.physicalSize = size;
  tester.view.devicePixelRatio = 1.0;
  final settings = await Settings.load();
  await tester.pumpWidget(MaterialApp(
    debugShowCheckedModeBanner: false,
    theme: SonderTheme.light,
    darkTheme: SonderTheme.dark,
    themeMode: themeMode,
    home: AppShell(
      settings: settings,
      onSettingsChanged: onSettingsChanged ?? (_) {},
      backendFactory: (_) => backend,
      pageBuilder: pageBuilder,
      approvals: approvals ?? () async => null,
      clock: clock,
      initialSidebarCollapsed: collapsed,
    ),
  ));
  await tester.pump();
  await tester.pump(const Duration(milliseconds: 50));
  return settings;
}

/// Unmount the screen so its timers stop before the test ends.
Future<void> unmountChat(dynamic tester) async {
  await tester.pumpWidget(const SizedBox());
  tester.view.resetPhysicalSize();
  tester.view.resetDevicePixelRatio();
}

/// Everything the chat store holds, as one string, for leak checks.
Future<String> storedChatText() async {
  final prefs = await SharedPreferences.getInstance();
  return prefs.getKeys().map((k) => '$k=${prefs.get(k)}').join('\n');
}
