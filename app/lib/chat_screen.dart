import 'dart:async';

import 'package:flutter/foundation.dart' show ValueListenable;
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';

import 'agent_screen.dart';
import 'api.dart';
import 'app_control.dart';
import 'app_control_screen.dart';
import 'chat/composer.dart';
import 'chat/connection.dart';
import 'chat/context_sheet.dart';
import 'chat/controller.dart';
import 'chat/empty_state.dart';
import 'chat/permission_mode.dart';
import 'chat/status_strip.dart';
import 'chat/transcript.dart';
import 'models.dart';
import 'settings.dart';
import 'settings/execution_mode_choice.dart'
    show
        agentExecutionMode,
        confirmAgentExecutionMode,
        executionModeDescription,
        executionModeOptionsFor,
        executionModeShortLabel;
import 'settings/persona_choice.dart'
    show
        personaDescription,
        personaLabel,
        personaNames,
        personaOptions,
        personaShortLabel;
import 'settings/reasoning_effort.dart'
    show effortDescription, effortLabel, effortOptions, effortShortLabel;
import 'settings_screen.dart';
import 'shell/chat_session.dart';
import 'system_screen.dart';
import 'theme.dart';
import 'ui/kit.dart';
import 'workspace_ui.dart';

export 'shell/chat_session.dart' show ChatBackendFactory, ChatSession;

/// The Chat destination: the conversation header, the transcript, the
/// composer and the status strip. Navigation lives in the app shell
/// (`lib/shell/`); state and behaviour live in [ChatController]
/// (`lib/chat/`), held by a [ChatSession].
class ChatScreen extends StatefulWidget {
  final Settings settings;
  final ValueChanged<Settings> onSettingsChanged;
  final ChatBackendFactory? backendFactory;

  /// The chat session to show. The app shell owns one, so its sidebar
  /// shares the threads and a streaming turn outlives this page being
  /// hidden. Null (tests that pump the page alone): the page makes and owns
  /// its own, built with [backendFactory].
  final ChatSession? session;

  /// Optional count of pending tool approvals from the shell's shared
  /// [ApprovalsWatch.waiting] notifier.
  final ValueListenable<int?>? pendingApprovals;

  const ChatScreen({
    super.key,
    required this.settings,
    required this.onSettingsChanged,
    this.backendFactory,
    this.session,
    this.pendingApprovals,
  });

  @override
  State<ChatScreen> createState() => _ChatScreenState();
}

class _ChatScreenState extends State<ChatScreen>
    with WidgetsBindingObserver
    implements ChatPageHandle {
  late final ChatSession _session = widget.session ??
      ChatSession(
          settings: widget.settings, backendFactory: widget.backendFactory);
  late final bool _ownsSession = widget.session == null;

  ChatController get _chat => _session.chat;
  AppControlClient get _appControl => _session.appControl;

  /// The one [SonderApi] for the current server identity, shared with the
  /// session (see [ChatSession.api]).
  SonderApi get _api => _session.api;

  final _input = TextEditingController();
  final _scroll = ScrollController();
  final _inputFocus = FocusNode();

  /// Returned work runs waiting unseen in other threads, for the empty
  /// state's "Needs you" row; null when there are none.
  final _returnedWorkRuns = ValueNotifier<int?>(null);
  List<ChatThread>? _countedThreads;
  String _countedThreadId = '';

  /// Whether a reply is streaming, for surfaces that outlive a rebuild of
  /// this page (the context sheet).
  final _replyStreaming = ValueNotifier<bool>(false);
  final _contextReading = ValueNotifier<ContextReading?>(null);

  // Only the active thread and route can contribute a request count. Polls
  // and stream samples update the gauge without rebuilding the transcript.
  void _refreshContext() {
    final health = _chat.status.value?.context;
    if (health == null || _chat.loadingThreads) {
      _contextReading.value = null;
      return;
    }
    _contextReading.value = ContextReading(
      health,
      _chat.contextStats,
      live: _chat.turnThreadId == _chat.currentThreadId,
    );
  }

  List<SonderCommand> _paletteMatches = const [];
  int _paletteSelected = 0;
  bool _paletteGrouped = false;
  int? _historyIndex;
  String? _historyText;
  int _seenEntries = 0;
  int _seenPendingLength = 0;
  String _seenThreadId = '';

  void _controlChanged() {
    if (mounted) setState(() {});
  }

  @override
  void initState() {
    super.initState();
    if (_ownsSession) {
      _chat.onAnnounce = (message) {
        if (mounted) announceToScreenReader(context, message);
      };
      WidgetsBinding.instance.addObserver(this);
    }
    _session.page = this;
    _appControl.addListener(_controlChanged);
    _chat.addListener(_chatChanged);
    _chat.status.addListener(_refreshContext);
    _chat.live.addListener(_refreshContext);
    _session.start();
    _refreshContext();
    _replyStreaming.value = _chat.sending;
    _updateReturnedWorkRuns();
    _input.addListener(_updatePalette);
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    super.didChangeAppLifecycleState(state);
    // A shell-owned session follows the shell's lifecycle observer.
    if (_ownsSession) _session.handleLifecycle(state);
  }

  @override
  void didUpdateWidget(covariant ChatScreen oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (_ownsSession) _session.syncSettings(widget.settings);
  }

  @override
  void dispose() {
    _appControl.removeListener(_controlChanged);
    _chat.removeListener(_chatChanged);
    _chat.status.removeListener(_refreshContext);
    _chat.live.removeListener(_refreshContext);
    _contextReading.dispose();
    if (identical(_session.page, this)) _session.page = null;
    if (_ownsSession) {
      WidgetsBinding.instance.removeObserver(this);
      _session.dispose();
    }
    _input.removeListener(_updatePalette);
    _input.dispose();
    _scroll.dispose();
    _inputFocus.dispose();
    _returnedWorkRuns.dispose();
    _replyStreaming.dispose();
    super.dispose();
  }

  // -- Shell hooks (ChatPageHandle) -------------------------------------------

  @override
  void openCommandBrowser() => unawaited(_openCommandBrowser());

  @override
  void openPermissionModePicker() => unawaited(_openPermissionModePicker());

  @override
  void focusComposer() {
    if (mounted) _inputFocus.requestFocus();
  }

  /// Follow a growing transcript, but only while the reader is at the end;
  /// a different conversation opens at its end.
  void _chatChanged() {
    _refreshContext();
    final entries = _chat.entries;
    final threadId = _chat.currentThreadId;
    if (threadId != _seenThreadId) {
      // The first load keeps the reader's position rules below; switching
      // to another conversation (sidebar, search) opens it at its end.
      final switched = _seenThreadId.isNotEmpty;
      _seenThreadId = threadId;
      _historyIndex = null;
      _historyText = null;
      if (switched) {
        _seenEntries = entries.length;
        _seenPendingLength = 0;
        scrollTranscriptToEnd(_scroll, force: true);
      }
    }
    final pendingLength = entries.isNotEmpty && entries.last.message.pending
        ? entries.last.message.content.length
        : 0;
    if (entries.length != _seenEntries || pendingLength != _seenPendingLength) {
      final grew = entries.length > _seenEntries;
      _seenEntries = entries.length;
      _seenPendingLength = pendingLength;
      if (grew || pendingLength > 0) scrollTranscriptToEnd(_scroll);
    }
    // The palette follows the catalog when it lands.
    if (_input.text.startsWith('/')) _updatePalette(force: true);
    _replyStreaming.value = _chat.sending;
    _updateReturnedWorkRuns();
  }

  /// Recount the unseen returned work runs, but only when the thread list
  /// or the open thread changed: the controller replaces its list on every
  /// thread change and leaves it alone while a reply streams.
  void _updateReturnedWorkRuns() {
    final threads = _chat.threads;
    final threadId = _chat.currentThreadId;
    if (identical(threads, _countedThreads) && threadId == _countedThreadId) {
      return;
    }
    _countedThreads = threads;
    _countedThreadId = threadId;
    final count = _chat.unseenWorkRunCount;
    _returnedWorkRuns.value = count > 0 ? count : null;
  }

  /// Open the thread that holds the newest unseen returned work run, which
  /// also marks it seen.
  void _openReturnedWork() {
    final thread = _chat.unseenWorkThread;
    if (thread != null) _chat.switchThread(thread);
  }

  // -- Palette ---------------------------------------------------------------

  void _updatePalette({bool force = false}) {
    final text = _input.text;
    if (_historyText != null && text != _historyText) {
      _historyIndex = null;
      _historyText = null;
    }
    List<SonderCommand> matches = const [];
    var grouped = false;
    final catalog = _chat.catalog;
    if (text.startsWith('/') && !text.contains(RegExp(r'[\s\n]'))) {
      final query = text.toLowerCase();
      if (query == '/') {
        matches = catalog.popularCommands;
        grouped = true;
      } else {
        matches =
            catalog.commands.where((c) => c.matchesPrefix(query)).toList();
        if (matches.isEmpty) {
          final needle = query.substring(1);
          matches =
              catalog.commands.where((c) => c.matchesLoose(needle)).toList();
        }
      }
    }
    if (!force &&
        grouped == _paletteGrouped &&
        matches.length == _paletteMatches.length &&
        (matches.isEmpty || matches.first.name == _paletteMatches.first.name)) {
      return;
    }
    if (!mounted) return;
    setState(() {
      _paletteMatches = matches;
      _paletteGrouped = grouped;
      if (!force) _paletteSelected = 0;
      if (_paletteSelected >= matches.length) _paletteSelected = 0;
    });
  }

  void _pickCommand(String command) {
    _historyIndex = null;
    _historyText = null;
    final insert = command.contains(' ') ? command : '$command ';
    _input.value = TextEditingValue(
      text: insert,
      selection: TextSelection.collapsed(offset: insert.length),
    );
    setState(() {
      _paletteMatches = const [];
      _paletteGrouped = false;
      _paletteSelected = 0;
    });
    _inputFocus.requestFocus();
  }

  List<String> get _userPromptHistory => [
        for (final e in _chat.entries)
          if (e.message.role == Role.user && e.message.content.isNotEmpty)
            e.message.content,
      ];

  /// The composer still shows a recalled prompt exactly as recalled.
  bool get _recalledUnchanged =>
      _historyIndex != null &&
      _historyText != null &&
      _input.text == _historyText &&
      _input.selection.isCollapsed;

  /// The caret's offset; an unset selection reads as the end of the text.
  int get _caretOffset {
    final offset = _input.selection.baseOffset;
    final length = _input.text.length;
    return offset < 0 || offset > length ? length : offset;
  }

  /// No line break before the caret. Lines are the typed ones: a long line
  /// that wraps on screen still counts as one.
  bool get _caretOnFirstLine =>
      !_input.text.substring(0, _caretOffset).contains('\n');

  /// No line break after the caret.
  bool get _caretOnLastLine =>
      !_input.text.substring(_caretOffset).contains('\n');

  void _setRecalledPrompt(int index, String text) {
    _historyIndex = index;
    _historyText = text;
    _input.value = TextEditingValue(
      text: text,
      selection: TextSelection.collapsed(offset: text.length),
    );
  }

  KeyEventResult _onComposerKey(KeyEvent event) {
    if (event is! KeyDownEvent) return KeyEventResult.ignored;
    final key = event.logicalKey;
    // An input method is composing: Esc cancels its candidate and the
    // arrows move through its candidates, so none of them is ours.
    final composing = _input.value.composing;
    if (composing.isValid &&
        !composing.isCollapsed &&
        (key == LogicalKeyboardKey.escape ||
            key == LogicalKeyboardKey.arrowUp ||
            key == LogicalKeyboardKey.arrowDown)) {
      return KeyEventResult.ignored;
    }
    // Shift+Tab cycles the permission mode here in the composer only (with
    // the palette closed), so it moves focus backwards everywhere else.
    // Raising the mode still goes through the raise sheet.
    if (key == LogicalKeyboardKey.tab &&
        HardwareKeyboard.instance.isShiftPressed &&
        _paletteMatches.isEmpty) {
      return _cycleMode() ? KeyEventResult.handled : KeyEventResult.ignored;
    }
    if (_paletteMatches.isEmpty && key == LogicalKeyboardKey.enter) {
      if (HardwareKeyboard.instance.isShiftPressed) {
        final value = _input.value;
        final start = value.selection.start < 0
            ? value.text.length
            : value.selection.start;
        final end = value.selection.end < 0 ? start : value.selection.end;
        _input.value = value.copyWith(
          text: value.text.replaceRange(start, end, '\n'),
          selection: TextSelection.collapsed(offset: start + 1),
          composing: TextRange.empty,
        );
      } else {
        _submit();
      }
      return KeyEventResult.handled;
    }
    if (_paletteMatches.isEmpty) {
      if (key == LogicalKeyboardKey.escape) {
        if (_chat.sending) {
          _cancelSend();
          return KeyEventResult.handled;
        }
        return KeyEventResult.ignored;
      }
      final hw = HardwareKeyboard.instance;
      final bare = !hw.isShiftPressed &&
          !hw.isControlPressed &&
          !hw.isMetaPressed &&
          !hw.isAltPressed;
      // History steps only from an empty box or from the edge of a prompt
      // still as recalled; inside a multi-line one the arrows move the caret.
      if (bare && key == LogicalKeyboardKey.arrowUp) {
        final recalling = _recalledUnchanged;
        if (_input.text.isEmpty || (recalling && _caretOnFirstLine)) {
          final history = _userPromptHistory;
          if (history.isEmpty) return KeyEventResult.ignored;
          final next = recalling
              ? (_historyIndex! > 0
                  ? (_historyIndex! - 1).clamp(0, history.length - 1)
                  : 0)
              : history.length - 1;
          _setRecalledPrompt(next, history[next]);
          return KeyEventResult.handled;
        }
      }
      if (bare &&
          key == LogicalKeyboardKey.arrowDown &&
          _recalledUnchanged &&
          _caretOnLastLine) {
        final history = _userPromptHistory;
        final next = _historyIndex! + 1;
        if (next < history.length) {
          _setRecalledPrompt(next, history[next]);
        } else {
          _historyIndex = null;
          _historyText = null;
          _input.clear();
        }
        return KeyEventResult.handled;
      }
      return KeyEventResult.ignored;
    }
    if (key == LogicalKeyboardKey.arrowDown) {
      setState(() =>
          _paletteSelected = (_paletteSelected + 1) % _paletteMatches.length);
      return KeyEventResult.handled;
    }
    if (key == LogicalKeyboardKey.arrowUp) {
      setState(() => _paletteSelected =
          (_paletteSelected - 1 + _paletteMatches.length) %
              _paletteMatches.length);
      return KeyEventResult.handled;
    }
    if (key == LogicalKeyboardKey.enter || key == LogicalKeyboardKey.tab) {
      _pickCommand(_paletteMatches[_paletteSelected].name);
      return KeyEventResult.handled;
    }
    if (key == LogicalKeyboardKey.escape) {
      setState(() {
        _paletteMatches = const [];
        _paletteGrouped = false;
      });
      return KeyEventResult.handled;
    }
    return KeyEventResult.ignored;
  }

  // -- Send, intercepts, cancel ------------------------------------------

  void _submit([String? preset]) {
    final text = (preset ?? _input.text).trim();
    if (text.isEmpty) return;
    _historyIndex = null;
    _historyText = null;
    final intercept = classifyIntercept(text);
    if (intercept != null) {
      // Cleared first: a typed password must not linger in the composer.
      if (preset == null) _input.clear();
      unawaited(_handleIntercept(intercept));
      return;
    }
    if (_chat.sending) return;
    if (preset == null) _input.clear();
    unawaited(_chat.send(text).whenComplete(() {
      if (mounted) _inputFocus.requestFocus();
    }));
    scrollTranscriptToEnd(_scroll, force: true);
  }

  Future<void> _handleIntercept(ComposerIntercept intercept) async {
    switch (intercept) {
      case AccountIntercept(:final command, :final username):
        final messenger = ScaffoldMessenger.of(context);
        messenger.showSnackBar(SnackBar(
          content: Text(command == '/register'
              ? 'Create accounts in Settings > Account. Passwords never go '
                  'into the chat.'
              : 'Sign in from Settings > Account. Passwords never go into '
                  'the chat.'),
        ));
        _go(WorkspaceDestination.settings,
            section: 'account',
            params: {if (username.isNotEmpty) 'username': username});
      case ModeIntercept(:final target):
        if (target == null) {
          await _openPermissionModePicker();
        } else {
          await _changeMode(target);
        }
      case EffortIntercept(:final hasValue, :final target, :final invalidArg):
        if (invalidArg != null) {
          _snack("Unknown effort '$invalidArg'. Use: off, minimal, low, "
              'medium, high, xhigh, or auto.');
        } else if (hasValue) {
          _selectReasoningEffort(target);
          _snack('Reasoning effort set to ${effortLabel(target)}.');
        } else {
          await _openEffortPicker();
        }
      case PersonaIntercept(:final hasValue, :final target, :final invalidArg):
        if (invalidArg != null) {
          _snack("Unknown persona '$invalidArg'. Use: auto, off, or "
              '${personaNames.join(', ')}.');
        } else if (hasValue) {
          _selectPersona(target);
          _snack('Persona set to ${personaLabel(target)}.');
        } else {
          await _openPersonaPicker();
        }
      case ExecutionModeIntercept(
          :final hasValue,
          :final target,
          :final invalidArg,
        ):
        if (invalidArg != null) {
          _snack("Unknown execution mode '$invalidArg'. Use: auto, single, "
              'ensemble, fanout, or agent.');
        } else if (hasValue) {
          if (await _applyExecutionMode(target)) {
            _snack('Execution mode set to ${executionModeShortLabel(target)}.');
          }
        } else {
          await _openExecutionModePicker();
        }
    }
  }

  void _selectReasoningEffort(String? effort) {
    _chat.selectReasoningEffort(effort);
    widget.settings.reasoningEffort = _chat.reasoningEffort;
    widget.onSettingsChanged(widget.settings);
  }

  Future<void> _openEffortPicker() async {
    final current = _chat.reasoningEffort;
    final picked = await showDialog<String>(
      context: context,
      builder: (ctx) => SimpleDialog(
        title: const Text('Reasoning effort'),
        children: [
          for (final opt in effortOptions)
            SimpleDialogOption(
              onPressed: () => Navigator.of(ctx).pop(opt ?? 'auto'),
              child: ListTile(
                dense: true,
                contentPadding: EdgeInsets.zero,
                leading: Icon(
                  opt == current ? Icons.check_circle : Icons.circle_outlined,
                  size: 18,
                ),
                title: Text(effortShortLabel(opt)),
                subtitle: Text(effortDescription(opt)),
              ),
            ),
        ],
      ),
    );
    if (picked == null || !mounted) return;
    final next = picked == 'auto' ? null : picked;
    _selectReasoningEffort(next);
    _snack('Reasoning effort set to ${effortLabel(next)}.');
  }

  void _selectPersona(String? persona) {
    _chat.selectPersona(persona);
    widget.settings.persona = _chat.persona;
    widget.onSettingsChanged(widget.settings);
  }

  Future<void> _openPersonaPicker() async {
    final current = _chat.persona;
    final picked = await showDialog<String>(
      context: context,
      builder: (ctx) => SimpleDialog(
        title: const Text('Persona'),
        children: [
          for (final opt in personaOptions)
            SimpleDialogOption(
              onPressed: () => Navigator.of(ctx).pop(opt ?? 'auto'),
              child: ListTile(
                dense: true,
                contentPadding: EdgeInsets.zero,
                leading: Icon(
                  opt == current ? Icons.check_circle : Icons.circle_outlined,
                  size: 18,
                ),
                title: Text(personaShortLabel(opt)),
                subtitle: Text(personaDescription(opt)),
              ),
            ),
        ],
      ),
    );
    if (picked == null || !mounted) return;
    final next = picked == 'auto' ? null : picked;
    _selectPersona(next);
    _snack('Persona set to ${personaLabel(next)}.');
  }

  void _selectExecutionMode(String? mode) {
    _chat.selectExecutionMode(mode);
    widget.settings.executionMode = _chat.executionMode;
    widget.onSettingsChanged(widget.settings);
  }

  /// Switches the mode. Turning agent mode on needs a developer or admin
  /// sign-in and a confirm; false when that was refused or cancelled, with
  /// the mode left as it was.
  Future<bool> _applyExecutionMode(String? mode) async {
    if (mode == agentExecutionMode && _chat.executionMode != mode) {
      if (!_chat.agentModeAllowed) {
        _snack('Agent mode needs a developer or administrator sign-in.');
        return false;
      }
      final accepted = await confirmAgentExecutionMode(context);
      if (!accepted || !mounted) return false;
    }
    _selectExecutionMode(mode);
    return true;
  }

  Future<void> _openExecutionModePicker() async {
    final current = _chat.executionMode;
    final picked = await showDialog<String>(
      context: context,
      builder: (ctx) => SimpleDialog(
        key: const Key('execution-mode-dialog'),
        title: const Text('Execution mode'),
        children: [
          for (final opt
              in executionModeOptionsFor(agentAllowed: _chat.agentModeAllowed))
            SimpleDialogOption(
              key: Key('execution-mode-dialog-${opt ?? 'auto'}'),
              onPressed: () => Navigator.of(ctx).pop(opt ?? 'auto'),
              child: ListTile(
                dense: true,
                contentPadding: EdgeInsets.zero,
                leading: Icon(
                  opt == current ? Icons.check_circle : Icons.circle_outlined,
                  size: 18,
                ),
                title: Text(executionModeShortLabel(opt)),
                subtitle: Text(executionModeDescription(opt)),
              ),
            ),
        ],
      ),
    );
    if (picked == null || !mounted) return;
    final next = picked == 'auto' ? null : picked;
    if (!await _applyExecutionMode(next)) return;
    _snack('Execution mode set to ${executionModeShortLabel(next)}.');
  }

  void _cancelSend() {
    final text = _chat.cancel();
    if (text != null && _input.text.trim().isEmpty) {
      _input.value = TextEditingValue(
          text: text, selection: TextSelection.collapsed(offset: text.length));
    }
  }

  // -- Permission mode ---------------------------------------------------

  Future<void> _openPermissionModePicker() async {
    if (_chat.isRestrictedUser && _chat.isClientExecActive) {
      await _openClientPermissionModePicker();
      return;
    }
    final current = _chat.permissionMode;
    if (current == null) {
      _snack(_chat.connection.value.isOffline
          ? "The mode can't be changed while the server is unreachable."
          : 'This server does not report a permission mode.');
      return;
    }
    if (_chat.modeReadOnly) {
      _snack(modeReadOnlyText);
      return;
    }
    if (_chat.switchingMode) return;
    final picked = await showDialog<String>(
      context: context,
      builder: (_) => PermissionModeDialog(state: current),
    );
    if (picked == null || !mounted) return;
    await _changeMode(picked);
  }

  Future<void> _openClientPermissionModePicker() async {
    final picked = await showDialog<String>(
      context: context,
      builder: (_) => PermissionModeDialog(state: _chat.clientModeState),
    );
    if (picked == null || !mounted) return;
    await _changeClientMode(picked);
  }

  Future<void> _changeClientMode(String target) async {
    final (outcome, message) = await _chat.requestClientModeChange(
      target,
      confirm: (from, to) => confirmModeChange(context,
          from: from, to: to, host: 'this PC'),
    );
    if (!mounted) return;
    if (outcome == ModeChangeOutcome.changed) {
      widget.settings.clientPermissionMode = _chat.clientPermissionMode;
      unawaited(widget.settings.save());
      widget.onSettingsChanged(widget.settings);
    } else if (outcome == ModeChangeOutcome.failed) {
      _snack(message);
    }
  }

  Future<void> _changeMode(String target) async {
    if (_chat.isRestrictedUser && _chat.isClientExecActive) {
      await _changeClientMode(target);
      return;
    }
    final (outcome, message) = await _chat.requestModeChange(
      target,
      confirm: (from, to) => confirmModeChange(context,
          from: from,
          to: to,
          host: ConnectionStatus.hostOf(widget.settings.serverUrl)),
    );
    if (!mounted) return;
    if (outcome == ModeChangeOutcome.failed ||
        outcome == ModeChangeOutcome.readOnly) {
      _snack(message);
    }
  }

  /// Move to the next mode; false when there is no mode to cycle (the
  /// server has not said, or is unreachable).
  bool _cycleMode() {
    if (_chat.isRestrictedUser && _chat.isClientExecActive) {
      final next = _chat.nextClientModeInCycle();
      if (next == null) return false;
      unawaited(_changeClientMode(next));
      return true;
    }
    final next = _chat.nextModeInCycle();
    if (next == null) return false;
    unawaited(_changeMode(next));
    return true;
  }

  void _snack(String message) {
    if (message.isEmpty) return;
    ScaffoldMessenger.of(context)
      ..hideCurrentSnackBar()
      ..showSnackBar(SnackBar(content: Text(message)));
  }

  // -- Navigation -------------------------------------------------------------

  Future<void> _openCommandBrowser({String? initialCategory}) async {
    final picked = await showDialog<String>(
      context: context,
      builder: (_) => CommandBrowser(
        catalog: _chat.catalog,
        fromServer: _chat.catalogFromServer,
        initialCategory: initialCategory,
      ),
    );
    if (picked == null || !mounted) return;
    _pickCommand(picked);
  }

  bool _catalogHasCommand(Set<String> names) {
    for (final cmd in _chat.catalog.commands) {
      final lower = cmd.name.toLowerCase();
      final head = lower.split(RegExp(r'\s+')).first;
      if (names.contains(lower) || names.contains(head)) return true;
    }
    return false;
  }

  List<ComposerAction> _composerActions() {
    // Only the server's own catalog says what it can generate. Without it
    // (offline, or a server that publishes none) the entries stay visible
    // but disabled, with the reason, rather than offer what may not exist.
    final known = _chat.catalogFromServer;
    final unavailable = known ? null : 'Needs a connected runtime';
    final hasImage = !known || _catalogHasCommand(const {'/img', '/image'});
    final hasGif = !known || _catalogHasCommand(const {'/gif'});
    final has3d = !known || _catalogHasCommand(const {'/3d', '/model3d'});
    final hasMoreAssets = !known ||
        _chat.catalog.byCategory.containsKey('creative') ||
        _catalogHasCommand(
            const {'/asset', '/assets', '/assetgen', '/artifact'});
    return [
      ComposerAction(
        id: 'commands',
        icon: Icons.terminal_rounded,
        label: 'Browse commands',
        onSelected: () => unawaited(_openCommandBrowser()),
      ),
      ComposerAction(
        id: 'project',
        icon: Icons.folder_outlined,
        label: 'Set project',
        onSelected: () => unawaited(_editProject()),
      ),
      ComposerAction(
        id: 'server-conversations',
        icon: Icons.link_outlined,
        label: 'Server conversations',
        onSelected: () => unawaited(_openAppControl()),
      ),
      ComposerAction(
        id: 'execution-mode',
        icon: Icons.alt_route_rounded,
        label:
            'Execution mode (${executionModeShortLabel(_chat.executionMode)})',
        onSelected: () => unawaited(_openExecutionModePicker()),
      ),
      if (hasImage)
        ComposerAction(
          id: 'create-image',
          icon: Icons.image_outlined,
          label: 'Image',
          group: 'Create',
          disabledReason: unavailable,
          onSelected: () => _pickCommand('/img'),
        ),
      if (hasGif)
        ComposerAction(
          id: 'create-gif',
          icon: Icons.gif_box_outlined,
          label: 'GIF',
          group: 'Create',
          disabledReason: unavailable,
          onSelected: () => _pickCommand('/gif'),
        ),
      if (has3d)
        ComposerAction(
          id: 'create-3d',
          icon: Icons.view_in_ar_outlined,
          label: '3D model',
          group: 'Create',
          disabledReason: unavailable,
          onSelected: () => _pickCommand('/3d'),
        ),
      if (hasMoreAssets)
        ComposerAction(
          id: 'create-more-assets',
          icon: Icons.auto_awesome_outlined,
          label: 'More assets',
          group: 'Create',
          disabledReason: unavailable,
          onSelected: () =>
              unawaited(_openCommandBrowser(initialCategory: 'creative')),
        ),
    ];
  }

  void _selectModel(String m) {
    _chat.selectModel(m);
    widget.settings.model = m;
    widget.settings.save();
  }

  Future<void> _editProject() async {
    final value = await showDialog<String>(
      context: context,
      builder: (context) => _ProjectDialog(initial: _chat.project),
    );
    if (value == null) return;
    await _chat.saveCurrentThread(project: value);
  }

  /// Go to a peer destination, optionally at one of its sections (a
  /// Settings category, an agent lane). Inside the app shell the shell does
  /// it and runs its leave guards; pumped alone, this page pushes the
  /// destination as a route.
  void _go(WorkspaceDestination destination,
      {String? section, Map<String, String> params = const {}}) {
    final shell = context.getInheritedWidgetOfExactType<ShellScope>();
    if (shell != null) {
      final open = shell.openSection;
      if (section != null && open != null) {
        open(destination, section, params: params);
      } else {
        shell.navigate(destination);
      }
      return;
    }
    switch (destination) {
      case WorkspaceDestination.chat:
        return;
      case WorkspaceDestination.agents:
        unawaited(_pushAgents(initialLaneId: section));
      case WorkspaceDestination.runtime:
        unawaited(_pushRuntime());
      case WorkspaceDestination.settings:
        unawaited(
            _pushSettings(category: section, username: params['username']));
    }
  }

  /// The New chat button on narrow layouts. An untouched new chat is
  /// already open: keep it rather than pile up empty conversations.
  void _newChat() {
    final untouched = _chat.entries.isEmpty &&
        !_chat.sending &&
        _chat.currentThread.messages.isEmpty;
    if (!untouched) _chat.newChat();
  }

  // Pushed routes, for this page outside the shell (tests pump it alone).

  Future<void> _pushSettings({String? category, String? username}) async {
    await Navigator.of(context).push(
      MaterialPageRoute<void>(
        builder: (_) => SettingsScreen(
          settings: widget.settings,
          initialCategory: category,
          initialUsername: username,
          onChanged: (next) {
            _session.settingsSaved(next);
            widget.onSettingsChanged(next);
          },
          onNavigate: _pushedNavigate,
        ),
      ),
    );
    if (!mounted) return;
    // Settings may have mutated the same object in place.
    _session.syncSettings(widget.settings);
  }

  Future<void> _pushRuntime() => Navigator.of(context).push<void>(
        MaterialPageRoute(
          builder: (_) => SystemScreen(
              settings: widget.settings, onNavigate: _pushedNavigate),
        ),
      );

  Future<void> _pushAgents({String? initialLaneId}) =>
      Navigator.of(context).push<void>(
        MaterialPageRoute(
            builder: (_) => AgentScreen(
                api: _api,
                initialLaneId: initialLaneId,
                initialProject: _chat.project,
                onNavigate: _pushedNavigate)),
      );

  void _pushedNavigate(WorkspaceDestination destination) {
    Navigator.of(context).popUntil((route) => route.isFirst);
    _go(destination);
  }

  Future<void> _openAppControl() => Navigator.of(context).push<void>(
        MaterialPageRoute(
            builder: (_) => AppControlScreen(
                  client: _appControl,
                  initialProject: _chat.project,
                  localHistoryAlias: _chat.currentThreadId,
                  onSettings: () {
                    Navigator.of(context).pop();
                    _go(WorkspaceDestination.settings, section: 'account');
                  },
                )),
      );

  TranscriptActions get _transcriptActions => TranscriptActions(
        onStop: _cancelSend,
        onFeedback: (command) => unawaited(_chat.recordFeedback(command)),
        onRetry: (id) => unawaited(_chat.retry(id)),
        onChangeMode: () => unawaited(_openPermissionModePicker()),
        onLookupApproval: (callId) => _chat.backend.lookupPendingCall(callId),
        onApprove: (callId, ttl, tool, digest) => _chat.backend
            .approveCall(callId, ttl: ttl, tool: tool, digest: digest),
        onDeny: (callId, tool, digest) =>
            _chat.backend.denyCall(callId, tool: tool, digest: digest),
        onApproveClient: (callId, tool, digest) =>
            _chat.approveClientTool(callId, tool, digest),
        onDenyClient: (callId, tool, digest) =>
            _chat.denyClientTool(callId, tool, digest),
        onChangeClientMode: () => unawaited(_openClientPermissionModePicker()),
        fetchWorkRun: (id) => _chat.backend.getWorkRun(id),
        cancelWorkRun: (id) => _chat.backend.cancelWorkRun(id),
        listWorkRuns: () => _chat.backend.listWorkRuns(),
        onWorkRunResolved: (entryId, run) =>
            unawaited(_chat.resolveWorkRun(entryId, run)),
        onOpenAgentLane: (id) => _go(WorkspaceDestination.agents, section: id),
        onSendCommand: _submit,
      );

  Widget? _modeChip() {
    if (_chat.isRestrictedUser && _chat.isClientExecActive) {
      return PermissionModeChip(
        key: const Key('client-permission-mode-chip'),
        state: _chat.clientModeState,
        busy: false,
        readOnly: false,
        onTap: () => unawaited(_openClientPermissionModePicker()),
      );
    }
    final mode = _chat.permissionMode;
    if (mode != null) {
      return PermissionModeChip(
        state: mode,
        busy: _chat.switchingMode,
        readOnly: _chat.modeReadOnly,
        onTap: () => unawaited(_openPermissionModePicker()),
      );
    }
    if (_chat.connection.value.isOffline && _chat.lastKnownMode != null) {
      return const OfflineModeChip();
    }
    return null;
  }

  @override
  Widget build(BuildContext context) {
    return ListenableBuilder(
      listenable: _chat,
      builder: (context, _) => _buildScreen(context),
    );
  }

  Widget _buildScreen(BuildContext context) {
    final currentTitle = _chat.loadingThreads
        ? 'Loading chats...'
        : _chat.currentThread.displayTitle;
    final entries = _chat.entries;
    final shell = ShellScope.maybeOf(context);
    // Narrow layouts inside the shell: the sidebar is a drawer behind the
    // menu button, and New chat stays one tap away in the header.
    final menu = shell != null && !shell.sidebarVisible;
    // The composer's keyboard hints follow the window, not this pane.
    final desktop = MediaQuery.sizeOf(context).width >= 1000;
    return LayoutBuilder(
      builder: (context, constraints) {
        final compact = constraints.maxWidth < 600;
        return Scaffold(
          appBar: AppBar(
            automaticallyImplyLeading: false,
            leading: menu ? const ShellMenuButton() : null,
            titleSpacing:
                menu ? 0 : (compact ? SonderSpace.lg : SonderSpace.xl),
            title: _ChatHeader(
              title: currentTitle,
              project: _chat.project,
              messageCount: entries.where((e) => !e.message.pending).length,
              onEditProject: _editProject,
            ),
            actions: [
              if (menu)
                IconButton(
                  key: const Key('chat-new-chat'),
                  tooltip: 'New chat',
                  icon: const Icon(Icons.maps_ugc_outlined),
                  onPressed: _newChat,
                ),
              IconButton(
                  tooltip: 'Server conversations',
                  icon: const Icon(Icons.link_outlined),
                  onPressed: _openAppControl),
              const SizedBox(width: SonderSpace.sm),
            ],
          ),
          body: Column(
            children: [
              ValueListenableBuilder<bool>(
                valueListenable: _chat.persistFailed,
                builder: (context, failed, _) => !failed
                    ? const SizedBox.shrink()
                    : Padding(
                        padding: const EdgeInsets.fromLTRB(
                            SonderSpace.lg, SonderSpace.sm, SonderSpace.lg, 0),
                        child: WorkspaceNotice(
                          key: const Key('persist-failed-notice'),
                          message: "Chats aren't being saved",
                          detail: _chat.historyUnread
                              ? 'Your saved chats could not be read, so they are left untouched. New messages are kept only while the app is open.'
                              : 'The device refused the write (storage may be full). Recent messages could be lost when the app closes.',
                          tone: NoticeTone.warning,
                        ),
                      ),
              ),
              if (_appControl.hasSession &&
                  _appControl.selectionKnown &&
                  _appControl.selection?.bindingId != null)
                Padding(
                    padding: const EdgeInsets.fromLTRB(
                        SonderSpace.lg, SonderSpace.sm, SonderSpace.lg, 0),
                    child: ServerConversationNotice(onManage: _openAppControl)),
              // Pinned while the server is unreachable and there is a
              // conversation to read (P2-13); the empty state carries the
              // same notice itself.
              if (entries.isNotEmpty)
                ValueListenableBuilder<ConnectionStatus>(
                  valueListenable: _chat.connection,
                  builder: (context, c, _) => !c.isOffline
                      ? const SizedBox.shrink()
                      : Padding(
                          padding: const EdgeInsets.fromLTRB(
                              SonderSpace.lg, SonderSpace.md, SonderSpace.lg, 0),
                          child: Center(
                            child: ConstrainedBox(
                              constraints: BoxConstraints(maxWidth: ReadingWidth.of(context)),
                              child: OfflineNotice(
                                key: const Key('offline-notice'),
                                status: c,
                                onRetry: () =>
                                    unawaited(_chat.retryConnection()),
                                onSettings: () => _go(
                                    WorkspaceDestination.settings,
                                    section: 'connection'),
                              ),
                            ),
                          ),
                        ),
                ),
              Expanded(
                child: entries.isEmpty
                    ? ChatEmptyState(
                        connection: _chat.connection,
                        onQuick: _submit,
                        onRetry: () => unawaited(_chat.retryConnection()),
                        onSettings: () => _go(WorkspaceDestination.settings,
                            section: 'connection'),
                        pendingApprovals: widget.pendingApprovals,
                        returnedWorkRuns: _returnedWorkRuns,
                        onOpenRuntime: () => _go(WorkspaceDestination.runtime),
                        onOpenReturnedWork: _openReturnedWork,
                      )
                    : Transcript(
                        entries: entries,
                        scroll: _scroll,
                        live: _chat.live,
                        actions: _transcriptActions,
                      ),
              ),
              ChatComposer(
                controller: _input,
                focusNode: _inputFocus,
                sending: _chat.sending,
                replyStreaming: _replyStreaming,
                onSend: () => _submit(),
                onCancel: _cancelSend,
                paletteMatches: _paletteMatches,
                paletteSelected: _paletteSelected,
                paletteGrouped: _paletteGrouped,
                paletteOffline: !_chat.catalogFromServer,
                paletteCategories: _chat.catalog.categories,
                onPalettePick: _pickCommand,
                onKey: _onComposerKey,
                modeChip: _modeChip(),
                onOpenCommands: _openCommandBrowser,
                actions: _composerActions(),
                desktop: desktop,
                models: _chat.models,
                model: _chat.model,
                routing: _chat.routing,
                onModelChanged: _selectModel,
                modelsOffline: _chat.connection.value.isOffline,
                onRetryModels: () => unawaited(_chat.retryConnection()),
                reasoningEffort: _chat.reasoningEffort,
                onReasoningEffortChanged: _selectReasoningEffort,
                persona: _chat.persona,
                onPersonaChanged: _selectPersona,
                executionMode: _chat.executionMode,
                onExecutionModeChanged: (mode) =>
                    unawaited(_applyExecutionMode(mode)),
                executionModeAgentAllowed: _chat.agentModeAllowed,
                reading: _contextReading,
                onSubmitCommand: _submit,
              ),
              ChatStatusStrip(
                info: _chat.status,
                reading: _contextReading,
                mode: _chat.permissionMode,
                model: _chat.model,
                tier: _chat.lastTier,
                project: _chat.project,
              ),
            ],
          ),
        );
      },
    );
  }
}

/// Names the conversation's project. The dialog owns its text controller:
/// the field is still on screen while the dialog animates out, so the
/// controller must outlive the pop that closes it.
class _ProjectDialog extends StatefulWidget {
  final String initial;
  const _ProjectDialog({required this.initial});

  @override
  State<_ProjectDialog> createState() => _ProjectDialogState();
}

class _ProjectDialogState extends State<_ProjectDialog> {
  late final TextEditingController _controller =
      TextEditingController(text: widget.initial);

  /// The field and the buttons stay live while the dialog animates out, so
  /// a second Enter or tap would pop the route underneath. Close once.
  bool _closed = false;

  void _close([String? value]) {
    if (_closed) return;
    _closed = true;
    Navigator.of(context).pop(value);
  }

  @override
  void dispose() {
    _controller.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    return AlertDialog(
      title: const Text('Project'),
      content: TextField(
        controller: _controller,
        autofocus: true,
        decoration: const InputDecoration(
          labelText: 'Project name',
          hintText: 'default, app-ui, engine...',
        ),
        onSubmitted: _close,
      ),
      actions: [
        TextButton(
          onPressed: _close,
          child: const Text('Cancel'),
        ),
        FilledButton(
          onPressed: () => _close(_controller.text),
          child: const Text('Save'),
        ),
      ],
    );
  }
}

class _ChatHeader extends StatelessWidget {
  final String title;
  final String project;
  final int messageCount;
  final VoidCallback onEditProject;

  const _ChatHeader({
    required this.title,
    required this.project,
    required this.messageCount,
    required this.onEditProject,
  });

  String get _count => '$messageCount message${messageCount == 1 ? '' : 's'}';

  @override
  Widget build(BuildContext context) {
    final text = Theme.of(context).textTheme;
    // The title names the conversation; how long it is rides in its tooltip
    // so the bar stays a title and one quiet control.
    final heading = Tooltip(
      message: '$title / $_count',
      child: Text(title,
          maxLines: 1, overflow: TextOverflow.ellipsis, style: text.titleSmall),
    );
    return LayoutBuilder(builder: (context, constraints) {
      if (constraints.maxWidth < 320) {
        // Tight phone headers keep the title readable first; the project
        // button returns as soon as there is room for both.
        final roomForProject = constraints.maxWidth >= 200;
        return Row(children: [
          Expanded(child: heading),
          if (roomForProject)
            IconButton(
                tooltip: 'Project: $project - tap to change',
                onPressed: onEditProject,
                icon: const Icon(Icons.folder_outlined)),
        ]);
      }
      return Row(
        children: [
          Flexible(child: heading),
          const SizedBox(width: SonderSpace.xs),
          ConstrainedBox(
            constraints: const BoxConstraints(maxWidth: _projectWidth),
            child: QuietAction(
              key: const Key('chat-project'),
              icon: Icons.folder_outlined,
              label: project.trim().isEmpty ? 'default' : project,
              tooltip: 'Project: tap to change',
              semanticLabel: 'Project: '
                  '${project.trim().isEmpty ? 'default' : project}, '
                  'tap to change',
              onPressed: onEditProject,
            ),
          ),
        ],
      );
    });
  }

  /// The project name ellipsizes past this, so a long one cannot push the
  /// title out of the bar.
  static const double _projectWidth = 220;
}

/// Shown above the transcript while a server conversation is selected: what
/// that means, and the way to its managed work (Manage selection, then Open
/// managed work).
class ServerConversationNotice extends StatelessWidget {
  final VoidCallback onManage;
  const ServerConversationNotice({super.key, required this.onManage});

  @override
  Widget build(BuildContext context) => WorkspaceNotice(
        key: const Key('server-conversation-notice'),
        message:
            'A server conversation is selected. Use Manage selection to open its managed work.',
        action: TextButton(
            onPressed: onManage, child: const Text('Manage selection')),
      );
}
