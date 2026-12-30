import 'dart:async';

import 'package:flutter/foundation.dart';
import 'package:flutter/material.dart';

import '../api.dart';
import '../runtime/model_routing.dart';
import '../safety_colors.dart';
import '../settings/execution_mode_choice.dart'
    show
        ExecutionModePickerButton,
        normalizeExecutionMode,
        parseExecutionModeInput;
import '../settings/persona_choice.dart'
    show PersonaPickerButton, parsePersonaInput;
import '../settings/reasoning_effort.dart'
    show EffortPickerButton, parseEffortInput;
import '../theme.dart';
import '../ui/kit.dart' show QuietAction, RingMeter;
import '../workspace_ui.dart' show ReadingWidth;
import 'context_sheet.dart';
import 'model_picker.dart';

// ---------------------------------------------------------------------------
// Slash intercepts (P0-5)
// ---------------------------------------------------------------------------

/// A composer line that must not be sent as a chat message.
sealed class ComposerIntercept {
  const ComposerIntercept();
}

/// `/login`, `/register`, `/admin_login`: a password must never enter the
/// transcript (it would be stored and re-sent as history on every turn), so
/// these open Settings > Account instead.
class AccountIntercept extends ComposerIntercept {
  final String command;

  /// The first argument, when it looks like a user name. Never the password.
  final String username;
  const AccountIntercept(this.command, {this.username = ''});
}

/// `/mode`, `/permission_mode`, `/permissions <mode>`, `/elevate`: the chat
/// route is unattended and refuses a raise, so these go to the chip flow
/// (P0-4), where the app itself is the attended surface.
class ModeIntercept extends ComposerIntercept {
  /// The mode asked for, or null to open the picker.
  final String? target;
  const ModeIntercept(this.target);
}

/// `/effort [off|minimal|low|medium|high|xhigh|auto]`: updates the UI pill,
/// persists the choice, and queues `session_reasoning_effort` for the session.
class EffortIntercept extends ComposerIntercept {
  final bool hasValue;
  final String? target;
  final String? invalidArg;
  const EffortIntercept({this.hasValue = false, this.target, this.invalidArg});
}

/// `/persona [auto|off|<name>]`: updates the UI pill, persists the choice, and
/// queues `persona` for the session.
class PersonaIntercept extends ComposerIntercept {
  final bool hasValue;
  final String? target;
  final String? invalidArg;
  const PersonaIntercept({this.hasValue = false, this.target, this.invalidArg});
}

/// `/exec_mode` / `/execution_mode [auto|single|ensemble|fanout|agent]` (agent
/// needs a developer or administrator sign-in): updates the
/// execution-mode override sent on `/v1/chat/completions` when non-default.
class ExecutionModeIntercept extends ComposerIntercept {
  final bool hasValue;
  final String? target;
  final String? invalidArg;
  const ExecutionModeIntercept(
      {this.hasValue = false, this.target, this.invalidArg});
}

const _accountCommands = {'/login', '/register', '/admin_login'};
const _modeCommands = {'/mode', '/permission_mode'};

/// Canonical mode name for a typed one, or null.
String? canonicalMode(String typed) => switch (typed.toLowerCase()) {
      'plan' => 'plan',
      'manual' || 'default' => 'manual',
      'acceptedits' ||
      'accept-edits' ||
      'accept_edits' ||
      'edits' =>
        'acceptEdits',
      'auto' => 'auto',
      'bypass' => 'bypass',
      _ => null,
    };

final _nlPersonaSetRe = RegExp(
  r'^(?:(?:please|can\s+you|could\s+you)\s+)?'
  r'(?:set|switch|change)\s+(?:the\s+|your\s+)?(?:persona|voice)\s+to\s+'
  r'([A-Za-z][A-Za-z0-9_-]{0,31})\s*[?!.]*$',
  caseSensitive: false,
);
final _nlPersonaModeRe = RegExp(
  r'^(?:(?:please|can\s+you|could\s+you)\s+)?'
  r'(?:switch\s+to|use)\s+(?:the\s+)?([A-Za-z][A-Za-z0-9_-]{0,31})\s+'
  r'(?:persona|mode|voice)\s*[?!.]*$',
  caseSensitive: false,
);
final _nlPersonaResetRe = RegExp(
  r'^(?:(?:please|can\s+you|could\s+you)\s+)?'
  r'(?:reset|clear)\s+(?:the\s+|your\s+)?(?:persona|voice)'
  r'(?:\s+to\s+auto)?\s*[?!.]*$',
  caseSensitive: false,
);
final _nlPersonaShowRe = RegExp(
  r'^(?:(?:please|can\s+you|could\s+you)\s+)?'
  r"(?:(?:show|what(?:'s|\s+is))\s+(?:the\s+|my\s+|your\s+)?(?:current\s+|active\s+)?persona|"
  r'(?:list|show)\s+(?:me\s+)?(?:the\s+|all\s+|available\s+)?personas)\s*[?!.]*$',
  caseSensitive: false,
);
final _nlThinkingToggleRe = RegExp(
  r'^(?:(?:please|can\s+you|could\s+you)\s+)?'
  r'(?:turn|switch)\s+(?:extended\s+)?(?:thinking|reasoning)\s+(on|off)\s*[?!.]*$',
  caseSensitive: false,
);
final _nlThinkingVerbRe = RegExp(
  r'^(?:(?:please|can\s+you|could\s+you)\s+)?'
  r'(disable|enable)\s+(?:extended\s+)?(?:thinking|reasoning)\s*[?!.]*$',
  caseSensitive: false,
);
final _nlEffortSetRe = RegExp(
  r'^(?:(?:please|can\s+you|could\s+you)\s+)?'
  r'(?:set|change|use)\s+(?:the\s+|your\s+)?(?:(?:reasoning|thinking)\s+)?effort\s+'
  r'(?:to\s+)?([A-Za-z][A-Za-z0-9_-]{0,16})\s*[?!.]*$',
  caseSensitive: false,
);
final _nlThinkingLevelRe = RegExp(
  r'^(?:(?:please|can\s+you|could\s+you)\s+)?'
  r'(?:set|change)\s+(?:the\s+|your\s+)?(?:thinking|reasoning)(?:\s+level)?\s+to\s+'
  r'([A-Za-z][A-Za-z0-9_-]{0,16})\s*[?!.]*$',
  caseSensitive: false,
);
final _nlEffortResetRe = RegExp(
  r'^(?:(?:please|can\s+you|could\s+you)\s+)?'
  r'(?:reset|clear)\s+(?:the\s+|your\s+)?(?:(?:reasoning|thinking)\s+)?effort'
  r'(?:\s+to\s+auto)?\s*[?!.]*$',
  caseSensitive: false,
);
final _nlEffortShowRe = RegExp(
  r'^(?:(?:please|can\s+you|could\s+you)\s+)?'
  r"(?:show|what(?:'s|\s+is))\s+(?:the\s+|my\s+|your\s+)?(?:current\s+)?"
  r'(?:reasoning|thinking)\s+effort\s*[?!.]*$',
  caseSensitive: false,
);

ComposerIntercept? _classifyNaturalControlIntercept(String trimmed) {
  if (trimmed.isEmpty || trimmed.length > 120) return null;

  final pSet = _nlPersonaSetRe.firstMatch(trimmed);
  if (pSet != null) {
    final arg = pSet.group(1)!;
    final (ok, parsed) = parsePersonaInput(arg);
    if (!ok) return PersonaIntercept(invalidArg: arg);
    return PersonaIntercept(hasValue: true, target: parsed);
  }
  final pMode = _nlPersonaModeRe.firstMatch(trimmed);
  if (pMode != null) {
    // Only intercept recognized personas/aliases so prose like "switch to dark
    // mode" or "use strict mode" falls through untouched.
    final (ok, parsed) = parsePersonaInput(pMode.group(1));
    if (ok) return PersonaIntercept(hasValue: true, target: parsed);
  }
  if (_nlPersonaResetRe.hasMatch(trimmed)) {
    return const PersonaIntercept(hasValue: true, target: null);
  }
  if (_nlPersonaShowRe.hasMatch(trimmed)) {
    return const PersonaIntercept();
  }

  final tToggle = _nlThinkingToggleRe.firstMatch(trimmed);
  if (tToggle != null) {
    final on = tToggle.group(1)!.toLowerCase() == 'on';
    return EffortIntercept(hasValue: true, target: on ? 'medium' : 'off');
  }
  final tVerb = _nlThinkingVerbRe.firstMatch(trimmed);
  if (tVerb != null) {
    final enable = tVerb.group(1)!.toLowerCase() == 'enable';
    return EffortIntercept(hasValue: true, target: enable ? 'medium' : 'off');
  }
  final eSet = _nlEffortSetRe.firstMatch(trimmed) ??
      _nlThinkingLevelRe.firstMatch(trimmed);
  if (eSet != null) {
    final (ok, parsed) = parseEffortInput(eSet.group(1));
    if (ok) return EffortIntercept(hasValue: true, target: parsed);
  }
  if (_nlEffortResetRe.hasMatch(trimmed)) {
    return const EffortIntercept(hasValue: true, target: null);
  }
  if (_nlEffortShowRe.hasMatch(trimmed)) {
    return const EffortIntercept();
  }
  return null;
}

/// Classify a composer line; null means "send it".
ComposerIntercept? classifyIntercept(String text) {
  final trimmed = text.trim();
  if (!trimmed.startsWith('/')) {
    return _classifyNaturalControlIntercept(trimmed);
  }
  final parts = trimmed.split(RegExp(r'\s+'));
  final command = parts.first.toLowerCase();
  final args = parts.skip(1).toList();
  if (_accountCommands.contains(command)) {
    final user = args.isEmpty ? '' : args.first;
    return AccountIntercept(command,
        username:
            RegExp(r'^[A-Za-z0-9_.@-]{1,64}$').hasMatch(user) ? user : '');
  }
  if (_modeCommands.contains(command)) {
    return ModeIntercept(args.isEmpty ? null : canonicalMode(args.first));
  }
  if ((command == '/permissions' || command == '/perms') && args.isNotEmpty) {
    final mode = canonicalMode(args.first);
    if (mode != null) return ModeIntercept(mode);
  }
  if (command == '/elevate') return const ModeIntercept(null);
  if (command == '/effort') {
    if (args.isEmpty) return const EffortIntercept();
    final (ok, parsed) = parseEffortInput(args.first);
    if (!ok) return EffortIntercept(invalidArg: args.first);
    return EffortIntercept(hasValue: true, target: parsed);
  }
  if (command == '/persona') {
    if (args.isEmpty) return const PersonaIntercept();
    final (ok, parsed) = parsePersonaInput(args.first);
    if (!ok) return PersonaIntercept(invalidArg: args.first);
    return PersonaIntercept(hasValue: true, target: parsed);
  }
  if (command == '/exec_mode' || command == '/execution_mode') {
    if (args.isEmpty) return const ExecutionModeIntercept();
    final (ok, parsed) = parseExecutionModeInput(args.first);
    if (!ok) return ExecutionModeIntercept(invalidArg: args.first);
    return ExecutionModeIntercept(hasValue: true, target: parsed);
  }
  return null;
}

/// The palette's trailing label for commands the composer intercepts.
String? interceptLabel(String commandName) {
  final name = commandName.split(' ').first.toLowerCase();
  if (_accountCommands.contains(name)) return 'opens Settings';
  if (_modeCommands.contains(name) || name == '/elevate') return 'opens mode';
  if (name == '/effort') return 'sets effort';
  if (name == '/persona') return 'sets persona';
  if (name == '/exec_mode' || name == '/execution_mode') {
    return 'sets execution mode';
  }
  return null;
}

// ---------------------------------------------------------------------------
// Composer
// ---------------------------------------------------------------------------

/// The message box and its control strip:
///
/// ```
/// ┌──────────────────────────────────────────────────────────────┐
/// │ Ask Sonder…                                                  │
/// │ ● manual ⌄  sonder ⌄  ◔ 26%     Enter to send · …        (↑) │
/// └──────────────────────────────────────────────────────────────┘
/// ```
///
/// The permission mode chip (built by the shell; its contract and keys are
/// unchanged), the model picker and the context ring sit on the left; a
/// keyboard hint (wide layouts, when it fits whole) and Send, which becomes
/// Stop while a turn runs, on the right. Enter sends and Shift+Enter adds a
/// newline ([onKey]); a leading "/" opens the command palette above the
/// box, whose footer opens the full browser ([onOpenCommands]).
class ChatComposer extends StatelessWidget {
  final TextEditingController controller;

  /// What the "+" menu at the start of the bar offers; empty leaves the
  /// menu out.
  final List<ComposerAction> actions;
  final FocusNode focusNode;
  final bool sending;
  final VoidCallback onSend;
  final VoidCallback onCancel;
  final List<SonderCommand> paletteMatches;
  final int paletteSelected;
  final bool paletteGrouped;
  final Map<String, String> paletteCategories;

  /// True while the palette is the built-in fallback, not the server's
  /// catalog; the palette then says so.
  final bool paletteOffline;
  final ValueChanged<String> onPalettePick;
  final KeyEventResult Function(KeyEvent) onKey;
  final VoidCallback onOpenCommands;
  final bool desktop;

  /// The mode chip (or its offline stand-in), built by the shell; null when
  /// the server publishes no mode.
  final Widget? modeChip;

  /// The `/v1/models` ids, the selected one and how routes are bound. The
  /// picker shows when [onModelChanged] is set.
  final List<String> models;
  final String model;
  final ModelRouting routing;
  final ValueChanged<String>? onModelChanged;

  /// The model list could not be read, so the picker shows the fallback.
  /// With [onRetryModels] set, a Retry control sits beside the picker.
  final bool modelsOffline;
  final VoidCallback? onRetryModels;

  /// Reasoning effort (`off`..`xhigh`, or null for Auto). Shown beside the
  /// model picker when [onReasoningEffortChanged] is set.
  final String? reasoningEffort;
  final ValueChanged<String?>? onReasoningEffortChanged;

  /// Persona (`off` or one of the 9 canonical personas, or null for Auto).
  /// Shown beside the effort picker when [onPersonaChanged] is set.
  final String? persona;
  final ValueChanged<String?>? onPersonaChanged;

  /// Execution mode override (`single`, `ensemble`, `fanout`, or `agent` for
  /// a developer/administrator sign-in), or null for
  /// Auto (default). Shown inline when a non-default override is active (or
  /// when [alwaysShowExecutionMode] is true) and accessible from the composer
  /// actions menu.
  final String? executionMode;
  final ValueChanged<String?>? onExecutionModeChanged;
  final bool alwaysShowExecutionMode;

  /// Lists agent mode in the execution-mode picker (developer or admin).
  final bool executionModeAgentAllowed;

  /// One thread-scoped projection shared with the open sheet and status line.
  final ValueListenable<ContextReading?>? reading;

  /// Submits a slash command (such as `/compact` from the context sheet)
  /// through the composer's normal submit path.
  final ValueChanged<String>? onSubmitCommand;

  /// Whether a reply is streaming, as something the context sheet can keep
  /// listening to after this widget rebuilds; null reads as never.
  final ValueListenable<bool>? replyStreaming;

  const ChatComposer({
    super.key,
    required this.controller,
    required this.focusNode,
    required this.sending,
    required this.onSend,
    required this.onCancel,
    required this.paletteMatches,
    required this.paletteSelected,
    required this.paletteGrouped,
    required this.paletteCategories,
    this.paletteOffline = false,
    required this.onPalettePick,
    required this.onKey,
    required this.onOpenCommands,
    this.actions = const <ComposerAction>[],
    this.modeChip,
    this.desktop = false,
    this.models = const <String>[],
    this.model = '',
    this.routing = const ModelRouting(),
    this.onModelChanged,
    this.modelsOffline = false,
    this.onRetryModels,
    this.reasoningEffort,
    this.onReasoningEffortChanged,
    this.persona,
    this.onPersonaChanged,
    this.executionMode,
    this.onExecutionModeChanged,
    this.alwaysShowExecutionMode = false,
    this.executionModeAgentAllowed = false,
    this.reading,
    this.onSubmitCommand,
    this.replyStreaming,
  });

  @override
  Widget build(BuildContext context) {
    final text = Theme.of(context).textTheme;
    return SafeArea(
      top: false,
      bottom: false,
      child: Padding(
        padding: const EdgeInsets.fromLTRB(
            SonderSpace.md, SonderSpace.sm, SonderSpace.md, SonderSpace.sm),
        child: Center(
          child: ConstrainedBox(
            constraints: BoxConstraints(maxWidth: ReadingWidth.of(context)),
            child: Column(
              mainAxisSize: MainAxisSize.min,
              children: [
                if (paletteMatches.isNotEmpty)
                  CommandPalette(
                    matches: paletteMatches,
                    selected: paletteSelected,
                    grouped: paletteGrouped,
                    categories: paletteCategories,
                    offline: paletteOffline,
                    onPick: onPalettePick,
                    onBrowse: onOpenCommands,
                  ),
                _ComposerSurface(
                  focusNode: focusNode,
                  child: Column(
                    mainAxisSize: MainAxisSize.min,
                    children: [
                      Focus(
                        onKeyEvent: (node, event) => onKey(event),
                        child: TextField(
                          controller: controller,
                          focusNode: focusNode,
                          minLines: 1,
                          maxLines: 8,
                          textInputAction: TextInputAction.send,
                          onSubmitted: (_) => onSend(),
                          style: text.bodyLarge,
                          decoration: InputDecoration(
                            hintText: 'Ask Sonder…',
                            hintStyle: text.bodyLarge?.copyWith(
                                color: SonderTokens.of(context).muted),
                            filled: false,
                            contentPadding: const EdgeInsets.fromLTRB(
                                SonderSpace.xl,
                                SonderSpace.lg,
                                SonderSpace.xl,
                                SonderSpace.xs),
                            border: InputBorder.none,
                            enabledBorder: InputBorder.none,
                            focusedBorder: InputBorder.none,
                          ),
                        ),
                      ),
                      // The bar sits inside the frame's rounded corners:
                      // the first control and Send keep the same inset.
                      Padding(
                        padding: const EdgeInsets.fromLTRB(
                            SonderSpace.sm, 0, SonderSpace.sm, SonderSpace.xs),
                        child: _ControlStrip(composer: this),
                      ),
                    ],
                  ),
                ),
              ],
            ),
          ),
        ),
      ),
    );
  }
}

/// One entry of the composer's "+" menu: something the conversation can
/// do besides sending text (browse commands, change the project, attach a
/// server conversation).
@immutable
class ComposerAction {
  final String id;
  final IconData icon;
  final String label;
  final VoidCallback onSelected;

  /// Optional section heading rendered above a contiguous run of actions in
  /// the composer's "+" menu.
  final String? group;

  /// Why the action cannot be used right now, shown under its label; null
  /// when it can.
  final String? disabledReason;

  const ComposerAction({
    required this.id,
    required this.icon,
    required this.label,
    required this.onSelected,
    this.group,
    this.disabledReason,
  });

  bool get enabled => disabledReason == null;
}

/// The composer's frame: a large rounded surface lifted off the page by a
/// soft shadow. Its edge darkens while the box has focus.
class _ComposerSurface extends StatefulWidget {
  final FocusNode focusNode;
  final Widget child;
  const _ComposerSurface({required this.focusNode, required this.child});

  @override
  State<_ComposerSurface> createState() => _ComposerSurfaceState();
}

class _ComposerSurfaceState extends State<_ComposerSurface> {
  @override
  void initState() {
    super.initState();
    widget.focusNode.addListener(_changed);
  }

  @override
  void didUpdateWidget(covariant _ComposerSurface oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (!identical(oldWidget.focusNode, widget.focusNode)) {
      oldWidget.focusNode.removeListener(_changed);
      widget.focusNode.addListener(_changed);
    }
  }

  @override
  void dispose() {
    widget.focusNode.removeListener(_changed);
    super.dispose();
  }

  void _changed() {
    if (mounted) setState(() {});
  }

  @override
  Widget build(BuildContext context) {
    final tokens = SonderTokens.of(context);
    final focused = widget.focusNode.hasFocus;
    return AnimatedContainer(
      key: const Key('composer-surface'),
      duration: SonderMotion.of(context, SonderMotion.fast),
      curve: SonderMotion.standard,
      decoration: tokens.chatSurface(
        radius: SonderRadius.composer,
        focused: focused,
      ),
      child: widget.child,
    );
  }
}

/// The "+" menu, mode, model and context on the left; the keyboard hint
/// and Send/Stop on the right ([_StripLayout] gives each its width).
class _ControlStrip extends StatelessWidget {
  final ChatComposer composer;
  const _ControlStrip({required this.composer});

  @override
  Widget build(BuildContext context) {
    final c = composer;
    final onModelChanged = c.onModelChanged;
    return LayoutBuilder(builder: (context, constraints) {
      // A very narrow strip leaves the ring out; the status line under the
      // composer still states the context.
      final reading = constraints.maxWidth >= 320 ? c.reading : null;
      final showExecutionMode = c.onExecutionModeChanged != null &&
          (c.alwaysShowExecutionMode ||
              normalizeExecutionMode(c.executionMode) != null) &&
          constraints.maxWidth >= 380;
      final showEffort = c.onReasoningEffortChanged != null &&
          constraints.maxWidth >= (showExecutionMode ? 460 : 380);
      final showPersona = c.onPersonaChanged != null &&
          constraints.maxWidth >=
              (showExecutionMode
                  ? (showEffort ? 560 : 460)
                  : (showEffort ? 452 : 380));
      final densePills = !c.desktop || constraints.maxWidth < 600;
      return SizedBox(
        height: 48,
        child: CustomMultiChildLayout(
          delegate: _StripLayout(),
          children: [
            if (c.actions.isNotEmpty)
              LayoutId(
                id: _StripSlot.actions,
                child: _ActionsMenu(actions: c.actions),
              ),
            if (c.modeChip != null)
              LayoutId(id: _StripSlot.mode, child: c.modeChip!),
            if (onModelChanged != null && c.models.isNotEmpty)
              LayoutId(
                id: _StripSlot.model,
                child: c.modelsOffline && c.onRetryModels != null
                    ? Row(mainAxisSize: MainAxisSize.min, children: [
                        Flexible(
                          child: ModelPickerButton(
                            models: c.models,
                            current: c.model,
                            routing: c.routing,
                            onSelected: onModelChanged,
                            dense: !c.desktop,
                          ),
                        ),
                        IconButton(
                          key: const Key('composer-models-retry'),
                          tooltip: 'Models offline: showing the built-in '
                              'list. Retry',
                          icon: const Icon(Icons.refresh, size: 18),
                          visualDensity: VisualDensity.compact,
                          onPressed: c.onRetryModels,
                        ),
                      ])
                    : ModelPickerButton(
                        models: c.models,
                        current: c.model,
                        routing: c.routing,
                        onSelected: onModelChanged,
                        dense: !c.desktop,
                      ),
              ),
            if (showEffort)
              LayoutId(
                id: _StripSlot.effort,
                child: EffortPickerButton(
                  value: c.reasoningEffort,
                  onSelected: c.onReasoningEffortChanged!,
                  dense: densePills,
                ),
              ),
            if (showPersona)
              LayoutId(
                id: _StripSlot.persona,
                child: PersonaPickerButton(
                  value: c.persona,
                  onSelected: c.onPersonaChanged!,
                  dense: densePills,
                ),
              ),
            if (showExecutionMode)
              LayoutId(
                id: _StripSlot.executionMode,
                child: ExecutionModePickerButton(
                  value: c.executionMode,
                  onSelected: c.onExecutionModeChanged!,
                  dense: densePills,
                  agentAllowed: c.executionModeAgentAllowed,
                ),
              ),
            if (reading != null)
              LayoutId(
                id: _StripSlot.ring,
                child: _ContextRing(
                  reading: reading,
                  showPercent: c.desktop,
                  replyStreaming: c.replyStreaming,
                  onPreviewCompaction: c.onSubmitCommand == null
                      ? null
                      : () => c.onSubmitCommand!('/compact'),
                ),
              ),
            if (c.desktop)
              LayoutId(id: _StripSlot.hint, child: const _KeyboardHint()),
            LayoutId(
              id: _StripSlot.send,
              child: _SendButton(
                controller: c.controller,
                sending: c.sending,
                onSend: c.onSend,
                onStop: c.onCancel,
              ),
            ),
          ],
        ),
      );
    });
  }
}

enum _StripSlot {
  actions,
  mode,
  model,
  effort,
  persona,
  executionMode,
  ring,
  hint,
  send,
}

/// Lays the strip out in priority order: Send at the end and the "+" menu
/// at the start; the mode chip at its natural width (it is the contract,
/// and its label ellipsizes only when it must); the model picker in what
/// the chip leaves; the effort, persona, and execution-mode pickers beside it;
/// the ring when there is still room; the hint in whatever is left between them.
class _StripLayout extends MultiChildLayoutDelegate {
  static const _gap = SonderSpace.xs;
  static const _pickerMin = 96.0;
  static const _effortMin = 68.0;
  static const _personaMin = 68.0;
  static const _executionModeMin = 68.0;
  static const _chipMin = 72.0;

  @override
  void performLayout(Size size) {
    final height = size.height;
    Size layout(_StripSlot slot, double maxWidth) => layoutChild(
          slot,
          BoxConstraints(
              maxWidth: maxWidth < 0 ? 0 : maxWidth, maxHeight: height),
        );
    double centre(Size child) => (height - child.height) / 2;

    final send = layout(_StripSlot.send, size.width);
    var left = 0.0;
    var room = size.width - send.width - _gap;

    if (hasChild(_StripSlot.actions)) {
      final menu = layout(_StripSlot.actions, room);
      positionChild(_StripSlot.actions, Offset(left, centre(menu)));
      left += menu.width;
      room -= menu.width;
    }

    final hasRing = hasChild(_StripSlot.ring);
    final hasModel = hasChild(_StripSlot.model);
    final hasEffort = hasChild(_StripSlot.effort);
    final hasPersona = hasChild(_StripSlot.persona);
    final hasExecutionMode = hasChild(_StripSlot.executionMode);
    final ring = hasRing ? layout(_StripSlot.ring, room) : Size.zero;
    final ringWidth = ring.width;

    if (hasChild(_StripSlot.mode)) {
      final reserve = (hasModel ? _pickerMin + _gap : 0.0) +
          (hasEffort ? _effortMin + _gap : 0.0) +
          (hasPersona ? _personaMin + _gap : 0.0) +
          (hasExecutionMode ? _executionModeMin + _gap : 0.0);
      final max = (room - ringWidth - reserve).clamp(_chipMin, 260.0);
      final chip = layout(_StripSlot.mode, max);
      positionChild(_StripSlot.mode, Offset(left, centre(chip)));
      left += chip.width + _gap;
      room -= chip.width + _gap;
    }
    if (hasModel) {
      final reserve = (hasEffort ? _effortMin + _gap : 0.0) +
          (hasPersona ? _personaMin + _gap : 0.0) +
          (hasExecutionMode ? _executionModeMin + _gap : 0.0);
      final max = (room - ringWidth - reserve).clamp(0.0, 260.0);
      final picker = layout(_StripSlot.model, max);
      positionChild(_StripSlot.model, Offset(left, centre(picker)));
      final sep = (hasEffort || hasPersona || hasExecutionMode) ? _gap : 0.0;
      left += picker.width + sep;
      room -= picker.width + sep;
    }
    if (hasEffort) {
      final reserveAfter = (hasPersona ? _personaMin + _gap : 0.0) +
          (hasExecutionMode ? _executionModeMin + _gap : 0.0);
      final max = (room - ringWidth - reserveAfter).clamp(0.0, 180.0);
      final effort = layout(_StripSlot.effort, max);
      positionChild(_StripSlot.effort, Offset(left, centre(effort)));
      left += effort.width + _gap;
      room -= effort.width + _gap;
    }
    if (hasPersona) {
      final reserveExec = hasExecutionMode ? _executionModeMin + _gap : 0.0;
      final max = (room - ringWidth - reserveExec).clamp(0.0, 180.0);
      final persona = layout(_StripSlot.persona, max);
      positionChild(_StripSlot.persona, Offset(left, centre(persona)));
      left += persona.width + _gap;
      room -= persona.width + _gap;
    }
    if (hasExecutionMode) {
      final max = (room - ringWidth).clamp(0.0, 180.0);
      final execMode = layout(_StripSlot.executionMode, max);
      positionChild(_StripSlot.executionMode, Offset(left, centre(execMode)));
      left += execMode.width + _gap;
      room -= execMode.width + _gap;
    }
    if (hasRing) {
      positionChild(_StripSlot.ring, Offset(left, centre(ring)));
      left += ringWidth;
      room -= ringWidth;
    }
    if (hasChild(_StripSlot.hint)) {
      final hint = layout(_StripSlot.hint, room - SonderSpace.sm);
      positionChild(_StripSlot.hint,
          Offset(size.width - send.width - _gap - hint.width, centre(hint)));
    }
    positionChild(
        _StripSlot.send, Offset(size.width - send.width, centre(send)));
  }

  @override
  bool shouldRelayout(_StripLayout oldDelegate) => false;
}

/// "Enter to send · Shift+Enter for a new line", shown only when it fits
/// whole: a cut hint is noise.
class _KeyboardHint extends StatelessWidget {
  const _KeyboardHint();

  static const text = 'Enter to send · Shift+Enter for a new line';

  @override
  Widget build(BuildContext context) {
    final tokens = SonderTokens.of(context);
    final style =
        Theme.of(context).textTheme.bodySmall?.copyWith(color: tokens.muted);
    return LayoutBuilder(builder: (context, constraints) {
      final painter = TextPainter(
        text: TextSpan(text: text, style: style),
        textDirection: TextDirection.ltr,
        textScaler: MediaQuery.textScalerOf(context),
        maxLines: 1,
      )..layout();
      final fits = painter.width <= constraints.maxWidth;
      final width = painter.width;
      painter.dispose();
      if (!fits) return const SizedBox.shrink();
      return SizedBox(
        width: width,
        child: Text(text,
            key: const Key('composer-hint'), maxLines: 1, style: style),
      );
    });
  }
}

/// The "+" at the start of the bar: a menu of [ComposerAction]s.
class _ActionsMenu extends StatelessWidget {
  final List<ComposerAction> actions;
  const _ActionsMenu({required this.actions});

  static const double _groupHeaderHeight = 28;
  static const double _dividerHeight = 8;

  @override
  Widget build(BuildContext context) {
    final tokens = SonderTokens.of(context);
    final text = Theme.of(context).textTheme;
    final labelStyle = text.labelSmall?.copyWith(
      color: tokens.muted,
      fontWeight: FontWeight.w600,
    );
    final reasonStyle = text.bodySmall?.copyWith(color: tokens.muted);
    var groupHeaders = 0;
    var dividers = 0;
    String? seenGroup;
    for (var i = 0; i < actions.length; i++) {
      final group = actions[i].group;
      if (group != seenGroup) {
        if (i > 0) dividers++;
        if (group != null) groupHeaders++;
        seenGroup = group;
      }
    }
    // The menu rises from the button, clear of the text being written.
    final menuHeight = actions.length * kMinInteractiveDimension +
        groupHeaders * _groupHeaderHeight +
        dividers * _dividerHeight +
        2 * SonderSpace.sm;
    return PopupMenuButton<ComposerAction>(
      key: const Key('composer-actions'),
      tooltip: 'More actions',
      popUpAnimationStyle: SonderMotion.menu(context),
      position: PopupMenuPosition.over,
      offset: Offset(0, -menuHeight),
      onSelected: (action) => action.onSelected(),
      itemBuilder: (context) {
        final items = <PopupMenuEntry<ComposerAction>>[];
        String? currentGroup;
        for (var i = 0; i < actions.length; i++) {
          final action = actions[i];
          if (action.group != currentGroup) {
            if (items.isNotEmpty) {
              items.add(const PopupMenuDivider(height: _dividerHeight));
            }
            if (action.group != null) {
              items.add(
                _MenuGroupHeader<ComposerAction>(
                  label: action.group!,
                  style: labelStyle,
                  height: _groupHeaderHeight,
                ),
              );
            }
            currentGroup = action.group;
          }
          final reason = action.disabledReason;
          items.add(
            PopupMenuItem<ComposerAction>(
              key: Key('composer-action-${action.id}'),
              value: action,
              enabled: action.enabled,
              child: Row(children: [
                Icon(action.icon,
                    size: 18,
                    color: action.enabled ? tokens.text2 : tokens.muted),
                const SizedBox(width: SonderSpace.md),
                Flexible(
                  child: reason == null
                      ? Text(action.label, overflow: TextOverflow.ellipsis)
                      : Column(
                          mainAxisSize: MainAxisSize.min,
                          crossAxisAlignment: CrossAxisAlignment.start,
                          children: [
                            Text(action.label,
                                overflow: TextOverflow.ellipsis),
                            Text(reason,
                                style: reasonStyle,
                                overflow: TextOverflow.ellipsis),
                          ],
                        ),
                ),
              ]),
            ),
          );
        }
        return items;
      },
      // A 48 dp target around a 36 dp circle, like Send at the other end.
      child: SizedBox.square(
        dimension: SonderSpace.x5,
        child: Center(
          child: Container(
            width: _controlSize,
            height: _controlSize,
            decoration:
                BoxDecoration(color: tokens.sunken, shape: BoxShape.circle),
            child: Icon(Icons.add_rounded, size: 20, color: tokens.text2),
          ),
        ),
      ),
    );
  }
}

/// A section heading inside a popup menu: read as a heading, not as a
/// menu item that happens to be disabled, and never focusable or selectable.
class _MenuGroupHeader<T> extends PopupMenuEntry<T> {
  final String label;
  final TextStyle? style;

  @override
  final double height;

  const _MenuGroupHeader({
    super.key,
    required this.label,
    required this.height,
    this.style,
  });

  @override
  bool represents(T? value) => false;

  @override
  State<_MenuGroupHeader<T>> createState() => _MenuGroupHeaderState<T>();
}

class _MenuGroupHeaderState<T> extends State<_MenuGroupHeader<T>> {
  @override
  Widget build(BuildContext context) {
    return Semantics(
      header: true,
      child: Container(
        height: widget.height,
        alignment: AlignmentDirectional.centerStart,
        padding: const EdgeInsets.symmetric(horizontal: SonderSpace.lg),
        child: Text(widget.label, style: widget.style),
      ),
    );
  }
}

/// The round controls at either end of the bar.
const double _controlSize = 36;

/// Send: an accent circle with an arrow, quiet while the box is empty.
/// While a turn runs it is Stop.
class _SendButton extends StatelessWidget {
  final TextEditingController controller;
  final bool sending;
  final VoidCallback onSend;
  final VoidCallback onStop;

  const _SendButton({
    required this.controller,
    required this.sending,
    required this.onSend,
    required this.onStop,
  });

  @override
  Widget build(BuildContext context) {
    final tokens = SonderTokens.of(context);
    return ValueListenableBuilder<TextEditingValue>(
      valueListenable: controller,
      builder: (context, value, _) {
        final empty = value.text.trim().isEmpty;
        return IconButton.filled(
          key: const Key('composer-send'),
          tooltip: sending ? 'Stop' : 'Send',
          onPressed: sending ? onStop : (empty ? null : onSend),
          style: IconButton.styleFrom(
            fixedSize: const Size.square(_controlSize),
            minimumSize: const Size.square(_controlSize),
            padding: EdgeInsets.zero,
            tapTargetSize: MaterialTapTargetSize.padded,
            shape: const CircleBorder(),
            backgroundColor: tokens.accent,
            foregroundColor: tokens.onAccent,
            disabledBackgroundColor: tokens.raised,
            disabledForegroundColor: tokens.muted,
          ),
          icon: AnimatedSwitcher(
            duration: SonderMotion.of(context, SonderMotion.fast),
            child: Icon(
              sending ? Icons.stop_rounded : Icons.arrow_upward_rounded,
              key: ValueKey<bool>(sending),
              size: 20,
            ),
          ),
        );
      },
    );
  }
}

/// `2100` → `2,100`.
String _grouped(int n) {
  final digits = n.abs().toString();
  final out = StringBuffer(n < 0 ? '-' : '');
  for (var i = 0; i < digits.length; i++) {
    if (i > 0 && (digits.length - i) % 3 == 0) out.write(',');
    out.write(digits[i]);
  }
  return out.toString();
}

/// The words of the context ring: `Context: 2,100 of 8,192 tokens used
/// (26%)`. Null when the server does not report context.
String? contextUsageText(ContextHealth? ctx) {
  if (ctx == null) return null;
  final limit =
      ctx.contextLimit > 0 ? ctx.contextLimit : ctx.nativeContextLimit;
  if (limit <= 0) return null;
  final used = ctx.estimatedTokens < 0 ? 0 : ctx.estimatedTokens;
  final percent = (used * 100 / limit).round();
  return 'Context: ${_grouped(used)} of ${_grouped(limit)} tokens used '
      '($percent%)';
}

/// How full the session's context is: a focusable button showing a small ring
/// (and, on wide layouts, the percentage) that opens [ContextSheet] with a
/// usage breakdown and `/compact` preview. It turns warn at 75% and danger at
/// 90%. Hidden while the server does not report context (an account without
/// host-wide status, offline).
class _ContextRing extends StatelessWidget {
  final ValueListenable<ContextReading?> reading;
  final bool showPercent;
  final VoidCallback? onPreviewCompaction;
  final ValueListenable<bool>? replyStreaming;
  const _ContextRing({
    required this.reading,
    this.showPercent = false,
    this.onPreviewCompaction,
    this.replyStreaming,
  });

  @override
  Widget build(BuildContext context) {
    final tokens = SonderTokens.of(context);
    return ValueListenableBuilder<ContextReading?>(
      valueListenable: reading,
      builder: (context, value, _) {
        final ctx = value?.health;
        final summary = contextUsageText(ctx);
        if (ctx == null || value == null || summary == null) {
          return const SizedBox.shrink();
        }
        final words = value.sessionOnly
            ? summary
            : '$summary\n${value.source}';
        final limit =
            ctx.contextLimit > 0 ? ctx.contextLimit : ctx.nativeContextLimit;
        final used = ctx.estimatedTokens < 0 ? 0 : ctx.estimatedTokens;
        final fraction = used / limit;
        return Tooltip(
          key: const Key('context-ring'),
          message: words,
          // The button's own label already says it.
          excludeFromSemantics: true,
          child: Semantics(
            button: true,
            label: '$summary, ${value.source}',
            child: Material(
              type: MaterialType.transparency,
              child: InkWell(
                borderRadius: BorderRadius.circular(SonderRadius.pill),
                onTap: () => unawaited(showContextSheet(
                  context,
                  reading: reading,
                  onPreviewCompaction: onPreviewCompaction,
                  replyStreaming: replyStreaming,
                )),
                child: Padding(
                  padding:
                      const EdgeInsets.symmetric(horizontal: SonderSpace.sm),
                  // Touch layouts (no percentage beside the ring) get a
                  // full 48 dp target around the same small ring.
                  child: ConstrainedBox(
                    constraints: showPercent
                        ? const BoxConstraints.tightFor(height: 40)
                        : const BoxConstraints(
                            minWidth: kMinInteractiveDimension -
                                2 * SonderSpace.sm,
                            minHeight: kMinInteractiveDimension,
                            maxHeight: kMinInteractiveDimension,
                          ),
                    child: Row(
                      mainAxisSize: MainAxisSize.min,
                      mainAxisAlignment: MainAxisAlignment.center,
                      children: [
                        ExcludeSemantics(
                          child:
                              RingMeter(value: fraction, semanticLabel: words),
                        ),
                        if (showPercent) ...[
                          const SizedBox(
                              width: SonderSpace.xs + SonderSpace.xxs),
                          ExcludeSemantics(
                            child: Text('${(fraction * 100).round()}%',
                                key: const Key('context-ring-percent'),
                                style: tokens.mono(11.5,
                                    color:
                                        RingMeter.colorFor(tokens, fraction) ==
                                                tokens.accentText
                                            ? tokens.muted
                                            : RingMeter.colorFor(
                                                tokens, fraction))),
                          ),
                        ],
                      ],
                    ),
                  ),
                ),
              ),
            ),
          ),
        );
      },
    );
  }
}

// ---------------------------------------------------------------------------
// Palette and browser
// ---------------------------------------------------------------------------

class _RiskDot extends StatelessWidget {
  final String risk;
  const _RiskDot({required this.risk});

  @override
  Widget build(BuildContext context) {
    final cs = Theme.of(context).colorScheme;
    final tokens = SonderTokens.of(context);
    final label = riskLabel(risk);
    return Tooltip(
      message: label,
      child: Semantics(
        label: 'Risk: $label',
        container: true,
        excludeSemantics: true,
        child: Row(
          mainAxisSize: MainAxisSize.min,
          children: [
            SizedBox(
              width: 24,
              height: 24,
              child: Center(
                child: Container(
                  width: SonderSpace.sm,
                  height: SonderSpace.sm,
                  decoration: BoxDecoration(
                      color: riskColor(cs, risk, tokens: tokens),
                      shape: BoxShape.circle),
                ),
              ),
            ),
            // The word beside the dot: colour is never the only signal.
            Text(riskWord(risk), style: tokens.mono(11, color: tokens.text2)),
          ],
        ),
      ),
    );
  }
}

class _CategoryTag extends StatelessWidget {
  final String category;
  const _CategoryTag({required this.category});

  @override
  Widget build(BuildContext context) {
    final tokens = SonderTokens.of(context);
    return Container(
      padding: const EdgeInsets.symmetric(horizontal: SonderSpace.sm),
      decoration: BoxDecoration(
        color: tokens.raised,
        borderRadius: BorderRadius.circular(SonderRadius.control),
        border: Border.all(color: tokens.hairline),
      ),
      child: Text(category,
          style: Theme.of(context)
              .textTheme
              .labelMedium
              ?.copyWith(color: tokens.text2)),
    );
  }
}

/// One command in the palette and the browser: risk dot, name, category,
/// summary, usage line, and — for intercepted commands — where it goes.
class CommandRow extends StatelessWidget {
  final SonderCommand command;
  final bool selected;
  final VoidCallback onTap;

  const CommandRow({
    super.key,
    required this.command,
    required this.selected,
    required this.onTap,
  });

  @override
  Widget build(BuildContext context) {
    final tokens = SonderTokens.of(context);
    final text = Theme.of(context).textTheme;
    final usage = command.usageLine;
    final aliases = command.aliases.where((a) => a.isNotEmpty).join(', ');
    final opens = interceptLabel(command.name);
    final semanticParts = <String>[
      command.displayName,
      if (command.summary.isNotEmpty) command.summary,
      if (opens != null) opens,
      if (command.category.isNotEmpty) 'category ${command.category}',
      if (command.risk.isNotEmpty) 'risk ${command.risk}',
      if (aliases.isNotEmpty) 'aliases $aliases',
      'usage $usage',
    ];
    final meta = tokens.mono(11, color: tokens.muted);
    return Semantics(
      button: true,
      selected: selected,
      label: semanticParts.join('. '),
      child: InkWell(
        onTap: onTap,
        child: Container(
          color: selected ? tokens.accentDim : null,
          padding: const EdgeInsets.symmetric(
              horizontal: SonderSpace.md, vertical: SonderSpace.sm),
          child: LayoutBuilder(
            builder: (context, constraints) {
              final compact = constraints.maxWidth < 480;
              final nameStyle = tokens.mono(
                13,
                color: tokens.accentText,
                weight: selected ? FontWeight.w600 : FontWeight.w500,
              );
              final summaryStyle = text.bodyMedium?.copyWith(
                color: tokens.text2,
              );
              if (compact) {
                return Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    Row(
                      crossAxisAlignment: CrossAxisAlignment.center,
                      children: [
                        _RiskDot(risk: command.risk),
                        const SizedBox(width: SonderSpace.sm),
                        Expanded(
                          child: Text(
                            command.displayName,
                            style: nameStyle,
                            softWrap: true,
                          ),
                        ),
                        if (command.category.isNotEmpty) ...[
                          const SizedBox(width: SonderSpace.sm),
                          _CategoryTag(category: command.category),
                        ],
                      ],
                    ),
                    if (command.summary.isNotEmpty ||
                        opens != null ||
                        usage != command.displayName ||
                        aliases.isNotEmpty)
                      Padding(
                        padding: const EdgeInsets.only(
                            left: SonderSpace.lg, top: SonderSpace.xxs),
                        child: Column(
                          crossAxisAlignment: CrossAxisAlignment.start,
                          children: [
                            if (command.summary.isNotEmpty)
                              Text(
                                command.summary,
                                style: summaryStyle,
                                softWrap: true,
                              ),
                            if (opens != null)
                              Padding(
                                padding:
                                    const EdgeInsets.only(top: SonderSpace.xxs),
                                child: Text(opens, style: meta, softWrap: true),
                              ),
                            if (usage != command.displayName)
                              Padding(
                                padding:
                                    const EdgeInsets.only(top: SonderSpace.xxs),
                                child: Text(usage, style: meta, softWrap: true),
                              ),
                            if (aliases.isNotEmpty)
                              Text('aliases: $aliases',
                                  style: meta, softWrap: true),
                          ],
                        ),
                      ),
                  ],
                );
              }
              return Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Row(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Padding(
                        padding: const EdgeInsets.only(top: SonderSpace.xs),
                        child: _RiskDot(risk: command.risk),
                      ),
                      const SizedBox(width: SonderSpace.sm),
                      ConstrainedBox(
                        constraints: const BoxConstraints(
                          minWidth: 150,
                          maxWidth: 220,
                        ),
                        child: Text(
                          command.displayName,
                          style: nameStyle,
                          overflow: TextOverflow.ellipsis,
                        ),
                      ),
                      if (command.category.isNotEmpty) ...[
                        const SizedBox(width: SonderSpace.sm),
                        _CategoryTag(category: command.category),
                      ],
                      const SizedBox(width: SonderSpace.md),
                      Expanded(
                        child: Text(
                          command.summary,
                          style: summaryStyle,
                          softWrap: true,
                          maxLines: 3,
                          overflow: TextOverflow.ellipsis,
                        ),
                      ),
                      if (opens != null) ...[
                        const SizedBox(width: SonderSpace.sm),
                        Text(opens, style: meta),
                      ],
                    ],
                  ),
                  if (usage != command.displayName || aliases.isNotEmpty)
                    Padding(
                      padding: const EdgeInsets.only(
                          left: SonderSpace.xxl + SonderSpace.sm,
                          top: SonderSpace.xxs),
                      child: Column(
                        crossAxisAlignment: CrossAxisAlignment.start,
                        children: [
                          if (usage != command.displayName)
                            Text(usage, style: meta, softWrap: true),
                          if (aliases.isNotEmpty)
                            Text('aliases: $aliases',
                                style: meta, softWrap: true),
                        ],
                      ),
                    ),
                ],
              );
            },
          ),
        ),
      ),
    );
  }
}

class _PaletteRow {
  final String? heading;
  final SonderCommand? command;
  final int matchIndex;

  const _PaletteRow.heading(this.heading)
      : command = null,
        matchIndex = -1;
  const _PaletteRow.command(this.command, this.matchIndex) : heading = null;
}

/// Command palette that opens when the composer starts with "/". A bare "/"
/// browses the popular shortlist under category headings; any further
/// character narrows to a flat ranked list.
class CommandPalette extends StatelessWidget {
  final List<SonderCommand> matches;
  final int selected;
  final bool grouped;
  final Map<String, String> categories;
  final ValueChanged<String> onPick;

  /// Opens the full command browser; null leaves the footer out.
  final VoidCallback? onBrowse;

  /// The server's catalog is not loaded: these are the built-in commands.
  final bool offline;

  const CommandPalette({
    super.key,
    required this.matches,
    required this.selected,
    required this.grouped,
    required this.categories,
    required this.onPick,
    this.onBrowse,
    this.offline = false,
  });

  List<_PaletteRow> get _rows {
    final rows = <_PaletteRow>[];
    String? lastCategory;
    for (var i = 0; i < matches.length; i++) {
      final command = matches[i];
      if (grouped && command.category != lastCategory) {
        lastCategory = command.category;
        rows.add(_PaletteRow.heading(command.category));
      }
      rows.add(_PaletteRow.command(command, i));
    }
    return rows;
  }

  @override
  Widget build(BuildContext context) {
    final tokens = SonderTokens.of(context);
    final text = Theme.of(context).textTheme;
    final rows = _rows;
    return Container(
      margin: const EdgeInsets.only(bottom: SonderSpace.sm),
      constraints: const BoxConstraints(maxHeight: 320),
      clipBehavior: Clip.antiAlias,
      // A floating card, like the frame it opens from.
      decoration: BoxDecoration(
        color: tokens.panel,
        borderRadius: BorderRadius.circular(SonderRadius.card),
        border: Border.all(color: tokens.hairline),
        boxShadow: tokens.lift,
      ),
      child: Column(
        mainAxisSize: MainAxisSize.min,
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          if (offline)
            Padding(
              key: const Key('command-palette-offline'),
              padding: const EdgeInsets.fromLTRB(SonderSpace.md, SonderSpace.sm,
                  SonderSpace.md, SonderSpace.xs),
              child: Text(
                'Offline — built-in commands only. The server catalog is '
                'not loaded.',
                style: text.bodySmall?.copyWith(color: tokens.muted),
              ),
            ),
          Flexible(child: _list(rows, text)),
          if (onBrowse != null) ...[
            Divider(height: 1, color: tokens.hairline),
            Row(children: [
              QuietAction(
                key: const Key('command-palette-browse'),
                icon: Icons.manage_search,
                label: 'Browse all commands',
                onPressed: onBrowse,
              ),
              const Spacer(),
              Padding(
                padding: const EdgeInsets.only(right: SonderSpace.md),
                child:
                    Text('Ctrl+K', style: tokens.mono(11, color: tokens.muted)),
              ),
            ]),
          ],
        ],
      ),
    );
  }

  Widget _list(List<_PaletteRow> rows, TextTheme text) {
    return ListView.builder(
      key: const Key('command-palette'),
      // The card is as tall as its matches, up to its maximum height.
      shrinkWrap: true,
      padding: const EdgeInsets.symmetric(vertical: SonderSpace.xs),
      itemCount: rows.length,
      itemBuilder: (context, i) {
        final row = rows[i];
        final command = row.command;
        if (command == null) {
          final key = row.heading ?? '';
          final blurb = categories[key] ?? '';
          // Catalog categories arrive lower-case; headings read as words.
          final title =
              key.isEmpty ? key : '${key[0].toUpperCase()}${key.substring(1)}';
          return Padding(
            padding: const EdgeInsets.fromLTRB(SonderSpace.md, SonderSpace.sm,
                SonderSpace.md, SonderSpace.xxs),
            child: Text(
              blurb.isEmpty ? title : '$title — $blurb',
              style: text.labelSmall,
              overflow: TextOverflow.ellipsis,
            ),
          );
        }
        return CommandRow(
          command: command,
          selected: row.matchIndex == selected,
          onTap: () => onPick(command.name),
        );
      },
    );
  }
}

/// Two-level browser for the whole command surface: categories, then the
/// commands in one, with a search across all of them. Pops the picked name.
class CommandBrowser extends StatefulWidget {
  final CommandCatalog catalog;
  final bool fromServer;

  /// Optional category to open directly (when present in [catalog]).
  final String? initialCategory;

  const CommandBrowser({
    super.key,
    required this.catalog,
    required this.fromServer,
    this.initialCategory,
  });

  @override
  State<CommandBrowser> createState() => _CommandBrowserState();
}

class _CommandBrowserState extends State<CommandBrowser> {
  final _search = TextEditingController();
  String? _category;
  String _query = '';

  @override
  void initState() {
    super.initState();
    final initial = widget.initialCategory;
    if (initial != null && widget.catalog.byCategory.containsKey(initial)) {
      _category = initial;
    }
    _search.addListener(() {
      final next = _search.text.trim().toLowerCase();
      if (next == _query) return;
      setState(() => _query = next);
    });
  }

  @override
  void dispose() {
    _search.dispose();
    super.dispose();
  }

  List<SonderCommand> get _results {
    if (_query.isNotEmpty) {
      final needle = _query.startsWith('/') ? _query.substring(1) : _query;
      return widget.catalog.commands
          .where((c) => c.matchesLoose(needle))
          .toList(growable: false);
    }
    final category = _category;
    if (category == null) return const [];
    return widget.catalog.byCategory[category] ?? const [];
  }

  @override
  Widget build(BuildContext context) {
    final tokens = SonderTokens.of(context);
    final text = Theme.of(context).textTheme;
    final grouped = widget.catalog.byCategory;
    final showingCategories = _query.isEmpty && _category == null;
    final results = _results;
    final total = widget.catalog.commands.length;

    final compactDialog = MediaQuery.sizeOf(context).width < 520;
    return Dialog(
      key: const Key('command-browser'),
      insetPadding: compactDialog
          ? const EdgeInsets.symmetric(
              horizontal: SonderSpace.md, vertical: SonderSpace.xl)
          : const EdgeInsets.symmetric(
              horizontal: SonderSpace.x4, vertical: SonderSpace.xxl),
      child: ConstrainedBox(
        constraints: const BoxConstraints(maxWidth: 760, maxHeight: 620),
        child: Padding(
          padding: EdgeInsets.fromLTRB(
              compactDialog ? SonderSpace.md : SonderSpace.lg,
              SonderSpace.md,
              compactDialog ? SonderSpace.md : SonderSpace.lg,
              SonderSpace.md),
          child: Column(
            mainAxisSize: MainAxisSize.min,
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              Row(
                children: [
                  if (!showingCategories)
                    IconButton(
                      tooltip: 'All categories',
                      icon: const Icon(Icons.arrow_back),
                      onPressed: () {
                        _search.clear();
                        setState(() {
                          _category = null;
                          _query = '';
                        });
                      },
                    ),
                  Expanded(
                    child: Text(
                      showingCategories
                          ? 'Commands'
                          : (_query.isNotEmpty
                              ? 'Search results'
                              : _category ?? 'Commands'),
                      style: text.titleMedium,
                      overflow: TextOverflow.ellipsis,
                    ),
                  ),
                  IconButton(
                    tooltip: 'Close',
                    icon: const Icon(Icons.close),
                    onPressed: () => Navigator.of(context).pop(),
                  ),
                ],
              ),
              TextField(
                key: const Key('command-browser-search'),
                controller: _search,
                decoration: const InputDecoration(
                  prefixIcon: Icon(Icons.search),
                  hintText: 'Search all commands…',
                  isDense: true,
                ),
              ),
              const SizedBox(height: SonderSpace.md),
              Flexible(
                child: showingCategories
                    ? Builder(builder: (context) {
                        final categoryEntries = grouped.entries.toList(
                          growable: false,
                        );
                        return ListView.builder(
                          key: const Key('command-browser-categories'),
                          shrinkWrap: true,
                          itemCount: categoryEntries.length,
                          itemBuilder: (context, i) {
                            final entry = categoryEntries[i];
                            return ListTile(
                              key: Key('command-category-${entry.key}'),
                              dense: true,
                              leading: const Icon(Icons.folder_outlined),
                              title: Text(entry.key),
                              subtitle: Text(
                                widget.catalog.categories[entry.key] ?? '',
                                maxLines: 2,
                                overflow: TextOverflow.ellipsis,
                              ),
                              trailing: Text('${entry.value.length}',
                                  style: tokens.mono(12, color: tokens.muted)),
                              onTap: () =>
                                  setState(() => _category = entry.key),
                            );
                          },
                        );
                      })
                    : ListView.builder(
                        key: const Key('command-browser-commands'),
                        shrinkWrap: true,
                        itemCount: results.length,
                        itemBuilder: (context, i) => CommandRow(
                          command: results[i],
                          selected: false,
                          onTap: () =>
                              Navigator.of(context).pop(results[i].name),
                        ),
                      ),
              ),
              const SizedBox(height: SonderSpace.sm),
              Text(
                widget.fromServer
                    ? '$total commands published by this server.'
                    : 'Server catalog unavailable — showing $total built-in '
                        'commands.',
                style: text.bodySmall,
              ),
            ],
          ),
        ),
      ),
    );
  }
}
