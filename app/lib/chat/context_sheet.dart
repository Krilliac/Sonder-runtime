import 'package:flutter/foundation.dart' show ValueListenable;
import 'package:flutter/material.dart';

import '../api.dart';
import '../theme.dart';
import '../ui/kit.dart' show Meter, StatusPill;
import '../workspace_ui.dart' show StatusKind;
import 'turn_stats.dart';

/// A request's input already includes its history. Never add it to the
/// session estimate, or sum the usage across earlier turns.
class ContextReading {
  final ContextHealth health;
  final String source;
  final bool sessionOnly;

  const ContextReading._(this.health, this.source, {this.sessionOnly = false});

  factory ContextReading(ContextHealth session, TurnStats? stats,
      {required bool live}) {
    final input = stats?.promptTokens;
    final output = stats?.outputTokens;
    if (stats == null ||
        input == null ||
        (!live && (stats.promptEstimated || output == null))) {
      return ContextReading._(session, 'Session estimate', sessionOnly: true);
    }
    final exact = !stats.promptEstimated &&
        !stats.outputEstimated &&
        (output != null || stats.readingPrompt);
    // A session estimate can include server context invisible to the app.
    final baseline = stats.promptEstimated && input < session.estimatedTokens
        ? session.estimatedTokens
        : input;
    final used = baseline + (output ?? 0);
    final when = live ? 'Live' : 'Last request';
    return ContextReading._(
      session.copyWithUsage(estimatedTokens: used),
      exact ? '$when · Provider usage' : '$when · Estimated usage',
    );
  }
}

String _grouped(int n) {
  final digits = n.abs().toString();
  final out = StringBuffer(n < 0 ? '-' : '');
  for (var i = 0; i < digits.length; i++) {
    if (i > 0 && (digits.length - i) % 3 == 0) out.write(',');
    out.write(digits[i]);
  }
  return out.toString();
}

/// Opens the context usage breakdown as a bottom sheet on narrow viewports
/// and a compact dialog on wider ones. While [replyStreaming] is true the
/// compaction preview is disabled and says why.
Future<void> showContextSheet(
  BuildContext context, {
  required ValueListenable<ContextReading?> reading,
  VoidCallback? onPreviewCompaction,
  ValueListenable<bool>? replyStreaming,
}) {
  final initial = reading.value?.health;
  final content = SingleChildScrollView(
    child: ValueListenableBuilder<ContextReading?>(
      valueListenable: reading,
      builder: (context, current, _) {
        if (current == null ||
            current.health.session != initial?.session ||
            current.health.project != initial?.project) {
          return const Text('Context unavailable for this conversation.');
        }
        return ContextSheet(
          health: current.health,
          source: current.source,
          onPreviewCompaction: onPreviewCompaction,
          replyStreaming: replyStreaming,
        );
      },
    ),
  );
  final narrow = MediaQuery.sizeOf(context).width < 600;
  if (narrow) {
    return showModalBottomSheet<void>(
      context: context,
      showDragHandle: true,
      isScrollControlled: true,
      builder: (_) => SafeArea(
        child: Padding(
          padding: const EdgeInsets.fromLTRB(
              SonderSpace.xl, 0, SonderSpace.xl, SonderSpace.xl),
          child: content,
        ),
      ),
    );
  }
  return showDialog<void>(
    context: context,
    builder: (_) => Dialog(
      insetPadding: const EdgeInsets.all(SonderSpace.xxl),
      child: ConstrainedBox(
        constraints: const BoxConstraints(maxWidth: 420),
        // A bare Dialog does not name its route; the bottom sheet does.
        child: Semantics(
          scopesRoute: true,
          namesRoute: true,
          explicitChildNodes: true,
          label: 'Context breakdown',
          child: Padding(
            padding: const EdgeInsets.all(SonderSpace.xl),
            child: content,
          ),
        ),
      ),
    ),
  );
}

/// Session context breakdown: token usage, live turns, status, and a preview
/// compaction trigger that submits `/compact`.
class ContextSheet extends StatelessWidget {
  final ContextHealth health;
  final String source;
  final VoidCallback? onPreviewCompaction;

  /// True while a reply is streaming: `/compact` cannot be sent then, so the
  /// preview button is disabled and says why. Null reads as never.
  final ValueListenable<bool>? replyStreaming;

  const ContextSheet({
    super.key,
    required this.health,
    required this.source,
    this.onPreviewCompaction,
    this.replyStreaming,
  });

  static const ValueListenable<bool> _idle =
      AlwaysStoppedAnimation<bool>(false);

  @override
  Widget build(BuildContext context) {
    final tokens = SonderTokens.of(context);
    final text = Theme.of(context).textTheme;
    final limit = health.contextLimit > 0
        ? health.contextLimit
        : health.nativeContextLimit;
    final used = health.estimatedTokens < 0 ? 0 : health.estimatedTokens;
    final fraction = limit > 0 ? (used / limit).clamp(0.0, 1.0) : 0.0;
    final percent = limit > 0 ? (used * 100 / limit).round() : 0;
    final summary = limit > 0
        ? 'Context: ${_grouped(used)} of ${_grouped(limit)} tokens used '
            '($percent%)'
        : 'Context usage unavailable';
    final statusWord = fraction >= 0.90
        ? 'hot'
        : fraction >= 0.75
            ? 'warm'
            : health.status.isEmpty
                ? 'unknown'
                : health.status;
    final statusKind = switch (statusWord) {
      'healthy' => StatusKind.ok,
      'warm' => StatusKind.warn,
      'hot' => StatusKind.fail,
      _ => StatusKind.unknown,
    };
    final turnRatio = health.maxLiveTurns > 0
        ? (health.liveTurns / health.maxLiveTurns).clamp(0.0, 1.0)
        : (health.turnPercent / 100).clamp(0.0, 1.0);
    final turnValueLabel = health.maxLiveTurns > 0
        ? '${health.liveTurns} / ${health.maxLiveTurns}'
        : '${health.liveTurns}';
    final preview = onPreviewCompaction;

    // The route showing this (dialog or bottom sheet) scopes and names
    // itself, so the sheet adds no route semantics of its own.
    return Column(
      key: const Key('context-sheet'),
      mainAxisSize: MainAxisSize.min,
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        Row(
          children: [
            Expanded(
              child: Text(
                'Context',
                style: text.titleMedium?.copyWith(fontWeight: FontWeight.w600),
              ),
            ),
            StatusPill(statusKind, word: statusWord, dense: true),
            const SizedBox(width: SonderSpace.xs),
            IconButton(
              tooltip: 'Close',
              icon: const Icon(Icons.close, size: 18),
              onPressed: () => Navigator.of(context).pop(),
            ),
          ],
        ),
        Text(source,
            key: const Key('context-source'),
            style: text.labelMedium?.copyWith(color: tokens.accentText)),
        const SizedBox(height: SonderSpace.xs),
        Text(summary, style: text.bodySmall?.copyWith(color: tokens.text2)),
        if (limit > 0)
          Text(
            used > limit
                ? '${_grouped(used - limit)} tokens over the limit'
                : '${_grouped(limit - used)} tokens remaining',
            key: const Key('context-remaining'),
            style: text.bodySmall?.copyWith(color: tokens.muted),
          ),
        const SizedBox(height: SonderSpace.lg),
        Meter(
          value: fraction,
          label: 'Tokens',
          valueLabel: limit > 0
              ? '${_grouped(used)} / ${_grouped(limit)} ($percent%)'
              : _grouped(used),
          warnAt: 0.75,
          dangerAt: 0.90,
        ),
        const SizedBox(height: SonderSpace.lg),
        Meter(
          value: turnRatio,
          label: 'Live turns',
          valueLabel: turnValueLabel,
        ),
        if (health.totalTurns > 0)
          Padding(
            padding: const EdgeInsets.only(top: SonderSpace.xs),
            child: Text(
              '${health.liveTurns} live of ${health.totalTurns} total turns',
              style: text.bodySmall?.copyWith(color: tokens.muted),
            ),
          ),
        if (preview != null) ...[
          const SizedBox(height: SonderSpace.lg),
          Divider(height: 1, color: tokens.hairline),
          const SizedBox(height: SonderSpace.md),
          Text(
            'Preview only — runs /compact without modifying the session.',
            style: text.bodySmall?.copyWith(color: tokens.muted),
          ),
          const SizedBox(height: SonderSpace.sm),
          ValueListenableBuilder<bool>(
            valueListenable: replyStreaming ?? _idle,
            builder: (context, streaming, _) => Column(
              mainAxisSize: MainAxisSize.min,
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                OutlinedButton.icon(
                  key: const Key('context-sheet-preview-compact'),
                  icon: const Icon(Icons.compress_rounded, size: 18),
                  label: const Text('Preview compaction'),
                  onPressed: streaming
                      ? null
                      : () {
                          Navigator.of(context).pop();
                          preview();
                        },
                ),
                if (streaming)
                  Padding(
                    padding: const EdgeInsets.only(top: SonderSpace.xs),
                    child: Text(
                      'Available when the reply finishes.',
                      key: const Key('context-sheet-preview-blocked'),
                      style: text.bodySmall?.copyWith(color: tokens.muted),
                    ),
                  ),
              ],
            ),
          ),
        ],
      ],
    );
  }
}
