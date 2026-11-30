import 'package:flutter/foundation.dart';
import 'package:flutter/material.dart';

import '../theme.dart';
import '../workspace_ui.dart' show StatusKind, WorkspaceNotice;
import 'connection.dart';
import '../ui/sonder_mark.dart';
import 'drawer.dart' show connectionColor;

/// A starter prompt on the empty conversation.
class ChatSuggestion {
  final IconData icon;

  /// What the chip says.
  final String label;

  /// What it sends; defaults to [label].
  final String? prompt;

  const ChatSuggestion(this.icon, this.label, {this.prompt});

  String get text => prompt ?? label;
}

/// The starter prompts: two plain questions and one command, so the chips
/// also show that slash commands exist.
const chatSuggestions = <ChatSuggestion>[
  ChatSuggestion(Icons.code, 'Write a Python function to parse a CSV'),
  ChatSuggestion(Icons.lightbulb_outline, 'Explain async/await simply'),
  ChatSuggestion(Icons.insights_outlined, 'Show runtime stats',
      prompt: '/stats'),
];

/// The empty conversation: the mark, a greeting, the connection line and
/// a few starter prompts above the composer. The connection line is driven by the same state as the rail
/// (P0-3): `Connecting…` (muted), `Connected to X` (ok), or the failure
/// with its word plus Retry and Settings.
class ChatEmptyState extends StatelessWidget {
  final ValueListenable<ConnectionStatus> connection;
  final ValueChanged<String> onQuick;
  final VoidCallback onRetry;
  final VoidCallback onSettings;

  /// Optional count of pending tool approvals waiting for human review
  /// (reuses [ApprovalsWatch.waiting]). Null or 0 hides the control.
  final ValueListenable<int?>? pendingApprovals;

  /// Optional count of returned work runs the person has not seen yet
  /// (their answers sit in other conversations). Null or 0 hides the control.
  final ValueListenable<int?>? returnedWorkRuns;

  /// Opens the Runtime page, where pending approvals are reviewed.
  final VoidCallback? onOpenRuntime;

  /// Opens the conversation that holds the newest unseen work-run answer.
  final VoidCallback? onOpenReturnedWork;

  const ChatEmptyState({
    super.key,
    required this.connection,
    required this.onQuick,
    required this.onRetry,
    required this.onSettings,
    this.pendingApprovals,
    this.returnedWorkRuns,
    this.onOpenRuntime,
    this.onOpenReturnedWork,
  });

  @override
  Widget build(BuildContext context) {
    final text = Theme.of(context).textTheme;
    return LayoutBuilder(
      builder: (context, constraints) {
        final narrow = constraints.maxWidth < 600;
        final pad = narrow ? SonderSpace.xl : SonderSpace.x3;
        final minHeight = constraints.maxHeight > 2 * pad
            ? constraints.maxHeight - 2 * pad
            : 0.0;
        return SingleChildScrollView(
          padding: EdgeInsets.all(pad),
          child: ConstrainedBox(
            constraints: BoxConstraints(minHeight: minHeight),
            child: Center(
              child: ConstrainedBox(
                constraints: const BoxConstraints(maxWidth: 560),
                child: Column(
                  key: const Key('chat-empty-state'),
                  mainAxisSize: MainAxisSize.min,
                  children: [
                    const SonderMark(size: SonderSpace.x5),
                    const SizedBox(height: SonderSpace.xxl),
                    Semantics(
                      header: true,
                      child: Text('What should we work on?',
                          textAlign: TextAlign.center,
                          style: narrow
                              ? text.headlineSmall
                              : text.headlineMedium),
                    ),
                    const SizedBox(height: SonderSpace.md),
                    ValueListenableBuilder<ConnectionStatus>(
                      valueListenable: connection,
                      builder: (context, c, _) => _ConnectionLine(
                        status: c,
                        onRetry: onRetry,
                        onSettings: onSettings,
                      ),
                    ),
                    if (pendingApprovals != null || returnedWorkRuns != null)
                      _NeedsYouRow(
                        pendingApprovals: pendingApprovals,
                        returnedWorkRuns: returnedWorkRuns,
                        onOpenRuntime: onOpenRuntime,
                        onOpenReturnedWork: onOpenReturnedWork,
                      ),
                    const SizedBox(height: SonderSpace.x3),
                    Wrap(
                      alignment: WrapAlignment.center,
                      spacing: SonderSpace.sm,
                      runSpacing: SonderSpace.sm,
                      children: [
                        for (final s in chatSuggestions)
                          _Suggestion(suggestion: s, onQuick: onQuick),
                      ],
                    ),
                  ],
                ),
              ),
            ),
          ),
        );
      },
    );
  }
}

class _ConnectionLine extends StatelessWidget {
  final ConnectionStatus status;
  final VoidCallback onRetry;
  final VoidCallback onSettings;

  const _ConnectionLine({
    required this.status,
    required this.onRetry,
    required this.onSettings,
  });

  @override
  Widget build(BuildContext context) {
    final tokens = SonderTokens.of(context);
    final text = Theme.of(context).textTheme;
    final tone = connectionColor(tokens, status.state);
    if (status.state == ConnState.connecting ||
        status.state == ConnState.connected) {
      return Semantics(
        key: const Key('empty-connection'),
        label: status.sentence,
        child: ExcludeSemantics(
          child: Row(
            mainAxisSize: MainAxisSize.min,
            children: [
              Text(status.glyph,
                  style: tokens.mono(12, color: tone, weight: FontWeight.w600)),
              const SizedBox(width: SonderSpace.sm),
              Flexible(
                child: Text(
                  status.sentence,
                  style: text.bodySmall?.copyWith(
                      color: status.isConnected ? tokens.text2 : tokens.muted),
                  overflow: TextOverflow.ellipsis,
                ),
              ),
            ],
          ),
        ),
      );
    }
    // A failure gets its notice on a card, left-aligned for reading.
    return Container(
      key: const Key('empty-connection'),
      width: double.infinity,
      padding: const EdgeInsets.fromLTRB(
          SonderSpace.lg, SonderSpace.md, SonderSpace.lg, SonderSpace.md),
      decoration: BoxDecoration(
        color: tokens.panel,
        borderRadius: BorderRadius.circular(SonderRadius.card),
        border: Border.all(color: tokens.hairline),
      ),
      child: OfflineNotice(
        status: status,
        onRetry: onRetry,
        onSettings: onSettings,
      ),
    );
  }
}

/// `! refused  mypc.local refused this address` or `✗ error  Can't reach
/// mypc`, with the remedy and Retry / Settings (P0-3, P2-13).
class OfflineNotice extends StatelessWidget {
  final ConnectionStatus status;
  final VoidCallback onRetry;
  final VoidCallback onSettings;

  const OfflineNotice({
    super.key,
    required this.status,
    required this.onRetry,
    required this.onSettings,
  });

  @override
  Widget build(BuildContext context) {
    final kind = status.state == ConnState.unreachable
        ? StatusKind.fail
        : StatusKind.warn;
    return WorkspaceNotice(
      framed: false,
      kind: kind,
      // The REPL's words: "✗ error  Can't reach mypc", "! refused  …".
      word: status.state == ConnState.unreachable ? 'error' : status.word,
      liveRegion: true,
      title: status.sentence,
      detail: status.remedy,
      actions: [
        OutlinedButton(
          key: const Key('connection-retry'),
          onPressed: onRetry,
          child: const Text('Retry'),
        ),
        TextButton(
          key: const Key('connection-settings'),
          onPressed: onSettings,
          child: const Text('Settings'),
        ),
      ],
    );
  }
}

class _Suggestion extends StatelessWidget {
  final ChatSuggestion suggestion;
  final ValueChanged<String> onQuick;
  const _Suggestion({required this.suggestion, required this.onQuick});

  @override
  Widget build(BuildContext context) {
    final tokens = SonderTokens.of(context);
    final text = Theme.of(context).textTheme;
    return ActionChip(
      key: Key('suggestion-${suggestion.text}'),
      avatar: Icon(suggestion.icon, size: 16, color: tokens.text2),
      label: Text(suggestion.label,
          style: text.labelLarge?.copyWith(color: tokens.text)),
      tooltip: suggestion.prompt,
      backgroundColor: tokens.panel,
      padding: const EdgeInsets.symmetric(
          horizontal: SonderSpace.sm, vertical: SonderSpace.sm),
      onPressed: () => onQuick(suggestion.text),
    );
  }
}

/// Compact actionable row shown above the starter chips only when pending
/// approvals or returned work runs need attention.
class _NeedsYouRow extends StatelessWidget {
  final ValueListenable<int?>? pendingApprovals;
  final ValueListenable<int?>? returnedWorkRuns;
  final VoidCallback? onOpenRuntime;
  final VoidCallback? onOpenReturnedWork;

  const _NeedsYouRow({
    required this.pendingApprovals,
    required this.returnedWorkRuns,
    required this.onOpenRuntime,
    required this.onOpenReturnedWork,
  });

  @override
  Widget build(BuildContext context) {
    final listenables = <Listenable>[
      if (pendingApprovals != null) pendingApprovals!,
      if (returnedWorkRuns != null) returnedWorkRuns!,
    ];
    return ListenableBuilder(
      listenable: Listenable.merge(listenables),
      builder: (context, _) {
        final approvals = pendingApprovals?.value ?? 0;
        final returned = returnedWorkRuns?.value ?? 0;
        if (approvals <= 0 && returned <= 0) return const SizedBox.shrink();
        final tokens = SonderTokens.of(context);
        final text = Theme.of(context).textTheme;
        final approvalsLabel =
            '$approvals ${approvals == 1 ? 'approval' : 'approvals'} waiting';
        final returnedLabel =
            '$returned returned work ${returned == 1 ? 'run' : 'runs'}';
        return Padding(
          padding: const EdgeInsets.only(top: SonderSpace.xl),
          child: Column(
            key: const Key('empty-needs-you'),
            mainAxisSize: MainAxisSize.min,
            children: [
              Text(
                'Needs you',
                style: text.labelSmall?.copyWith(color: tokens.muted),
              ),
              const SizedBox(height: SonderSpace.sm),
              Wrap(
                alignment: WrapAlignment.center,
                spacing: SonderSpace.sm,
                runSpacing: SonderSpace.sm,
                children: [
                  if (approvals > 0)
                    _NeedsYouButton(
                      buttonKey: const Key('empty-needs-approvals'),
                      icon: Icons.gpp_maybe_outlined,
                      iconColor: tokens.warn,
                      label: approvalsLabel,
                      semanticLabel: '$approvalsLabel — open Runtime',
                      onPressed: onOpenRuntime,
                    ),
                  if (returned > 0)
                    _NeedsYouButton(
                      buttonKey: const Key('empty-needs-work-runs'),
                      icon: Icons.assignment_turned_in_outlined,
                      iconColor: tokens.accentText,
                      label: returnedLabel,
                      semanticLabel: '$returnedLabel — open the conversation',
                      onPressed: onOpenReturnedWork,
                    ),
                ],
              ),
            ],
          ),
        );
      },
    );
  }
}

class _NeedsYouButton extends StatelessWidget {
  final Key buttonKey;
  final IconData icon;
  final Color iconColor;
  final String label;
  final String semanticLabel;
  final VoidCallback? onPressed;

  const _NeedsYouButton({
    required this.buttonKey,
    required this.icon,
    required this.iconColor,
    required this.label,
    required this.semanticLabel,
    required this.onPressed,
  });

  @override
  Widget build(BuildContext context) {
    final tokens = SonderTokens.of(context);
    final text = Theme.of(context).textTheme;
    return Semantics(
      label: semanticLabel,
      child: OutlinedButton.icon(
        key: buttonKey,
        onPressed: onPressed,
        style: OutlinedButton.styleFrom(
          minimumSize: const Size(0, 44),
          backgroundColor: tokens.panel,
          side: BorderSide(color: tokens.hairlineStrong),
          padding: const EdgeInsets.symmetric(
              horizontal: SonderSpace.md, vertical: SonderSpace.sm),
        ),
        icon: ExcludeSemantics(child: Icon(icon, size: 16, color: iconColor)),
        label: ExcludeSemantics(
          child: Text(label,
              style: text.labelLarge?.copyWith(color: tokens.text)),
        ),
      ),
    );
  }
}
