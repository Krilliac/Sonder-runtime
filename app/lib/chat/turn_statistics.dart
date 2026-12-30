import 'package:flutter/material.dart';

import '../theme.dart';
import '../ui/status_line.dart' show durationLabel;
import 'turn_stats.dart';

String _tokens(int n, bool estimated) =>
    '${estimated ? 'Est. ' : ''}$n ${n == 1 ? 'token' : 'tokens'}';

String _rate(double value, {bool estimated = false}) {
  final speed = value < 0.1 ? '<0.1' : value.toStringAsFixed(1);
  return '${estimated ? 'Est. ' : ''}$speed tok/s';
}

String _time(num ms) => ms > 0 && ms < 1 ? '<1ms' : durationLabel(ms.round());

/// Only report processing after receiving actual prefill progress. A socket
/// opening or an activity poll is not evidence that a prompt is being read.
class LiveStatistics extends StatelessWidget {
  final TurnStats stats;
  const LiveStatistics(this.stats, {super.key});

  @override
  Widget build(BuildContext context) {
    final t = SonderTokens.of(context);
    final generated = (stats.outputTokens ?? 0) > 0;
    final processing = !generated && stats.readingPrompt;
    final count = generated ? stats.outputTokens : stats.promptTokens;
    final speed = generated
        ? stats.decodeRate
        : processing
            ? stats.promptRate
            : null;
    final processed = processing ? stats.promptProcessed : null;
    final total = stats.promptEstimated ? null : stats.promptTokens;
    final first = stats.ttftMs;
    final stage = generated
        ? 'Generating'
        : processing
            ? 'Processing prompt'
            : 'Prompt';
    if (count == null && speed == null && first == null) {
      return const SizedBox.shrink();
    }
    final progress = processed != null && total != null && total > 0
        ? (processed / total).clamp(0.0, 1.0)
        : null;
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Wrap(
          key: const Key('live-metrics-badge'),
          spacing: SonderSpace.md,
          runSpacing: SonderSpace.xs,
          crossAxisAlignment: WrapCrossAlignment.center,
          children: [
            _PhaseLabel(
                generated ? Icons.bolt_rounded : Icons.menu_book_rounded,
                stage),
            if (count != null)
              Text(
                  progress != null
                      ? '$processed / $total tokens'
                      : _tokens(
                          count,
                          generated
                              ? stats.outputEstimated
                              : stats.promptEstimated),
                  key: const Key('live-token-count'),
                  style: t.mono(12)),
            if (speed != null && speed.isFinite && speed > 0)
              Text(_rate(speed, estimated: generated && stats.rateEstimated),
                  key: const Key('live-tps-badge'),
                  style:
                      t.mono(12, color: t.accentText, weight: FontWeight.w500)),
            if (first != null)
              Text(
                  '${stats.ttftEstimated ? 'First text' : 'TTFT'} ${_time(first)}',
                  key: const Key('live-ttft-badge'),
                  style: t.mono(11.5, color: t.muted)),
          ],
        ),
        if (progress != null)
          Padding(
            padding: const EdgeInsets.only(top: SonderSpace.sm),
            child: LinearProgressIndicator(
              key: const Key('prompt-progress'),
              value: progress,
              semanticsLabel: 'Prompt processed',
              color: t.accent,
              backgroundColor: t.raised,
              borderRadius: BorderRadius.circular(SonderRadius.pill),
            ),
          ),
      ],
    );
  }
}

class _PhaseLabel extends StatelessWidget {
  final IconData icon;
  final String label;
  const _PhaseLabel(this.icon, this.label);

  @override
  Widget build(BuildContext context) {
    final t = SonderTokens.of(context);
    return DecoratedBox(
      decoration: BoxDecoration(
        color: t.accentDim,
        borderRadius: BorderRadius.circular(SonderRadius.control),
      ),
      child: Padding(
        padding: const EdgeInsets.symmetric(
            horizontal: SonderSpace.sm, vertical: SonderSpace.xs),
        child: Row(
          mainAxisSize: MainAxisSize.min,
          children: [
            Icon(icon, size: 16, color: t.accentText),
            const SizedBox(width: SonderSpace.xs),
            Flexible(
                child: Text(label,
                    style: Theme.of(context)
                        .textTheme
                        .labelMedium
                        ?.copyWith(color: t.accentText))),
          ],
        ),
      ),
    );
  }
}

/// Keep the result visible in the existing action row. Detail and provenance
/// live inside the disclosure alongside the existing response receipt.
class TurnSummary extends StatelessWidget {
  final TurnStats stats;
  const TurnSummary(this.stats, {super.key});

  @override
  Widget build(BuildContext context) {
    final t = SonderTokens.of(context);
    final output = stats.outputTokens;
    final speed = stats.decodeRate;
    final fields = [
      if (output != null) _tokens(output, stats.outputEstimated),
      if (speed != null && speed.isFinite && speed > 0)
        _rate(speed, estimated: stats.rateEstimated),
      if (stats.elapsedMs > 0) _time(stats.elapsedMs),
    ];
    return Text(fields.join(' · '),
        key: const Key('answer-footer-text'),
        style: t.mono(11.5, color: t.muted));
  }
}

class TurnStatistics extends StatelessWidget {
  final TurnStats stats;
  final String receipt;

  const TurnStatistics(this.stats, {super.key, this.receipt = ''});

  @override
  Widget build(BuildContext context) {
    final t = SonderTokens.of(context);
    final s = stats;
    final prompt = [
      if (s.promptTokens case final n?) _tokens(n, s.promptEstimated),
      if (s.cachedTokens case final n?) '$n cached',
      if (s.promptMs case final ms?) _time(ms),
      if (s.promptRate case final r?) _rate(r),
    ];
    final output = [
      if (s.outputTokens case final n?) _tokens(n, s.outputEstimated),
      if (s.decodeMs case final ms?) _time(ms),
      if (s.decodeRate case final r?) _rate(r, estimated: s.rateEstimated),
    ];
    final task = [
      if (s.elapsedMs > 0) '${_time(s.elapsedMs)} elapsed',
      if (s.ttftMs case final ms?)
        '${s.ttftEstimated ? 'First text' : 'TTFT'} ${_time(ms)}',
      if (s.loadMs case final ms?) 'Load ${_time(ms)}',
    ];
    final tools = [
      if (s.toolCount case final n?) '$n ${n == 1 ? 'call' : 'calls'}',
      if (s.toolMs case final ms?) '${_time(ms)} summed',
    ];
    return Column(
      key: const Key('turn-statistics'),
      crossAxisAlignment: CrossAxisAlignment.stretch,
      mainAxisSize: MainAxisSize.min,
      children: [
        if (prompt.isNotEmpty)
          _StatRow(Icons.menu_book_rounded, 'Prompt', prompt),
        if (output.isNotEmpty)
          _StatRow(Icons.bolt_rounded, 'Generation', output),
        if (task.isNotEmpty) _StatRow(Icons.schedule_rounded, 'Task', task),
        if (tools.isNotEmpty) _StatRow(Icons.build_outlined, 'Tools', tools),
        Padding(
          padding: const EdgeInsets.only(top: SonderSpace.sm),
          child: Text(
              [
                if (s.promptEstimated || s.outputEstimated || s.rateEstimated)
                  'Est. uses local text length and delivery time.',
                if (!s.promptEstimated ||
                    (!s.outputEstimated && s.outputTokens != null))
                  'Unmarked token counts come from the provider.',
                if (s.promptRate != null && (s.cachedTokens ?? 0) > 0)
                  'Prompt speed excludes cached tokens.',
                if (s.ttftMs != null)
                  s.ttftEstimated
                      ? 'First text measures arrival in the app.'
                      : 'TTFT is server time to first token.',
              ].join(' '),
              style: Theme.of(context)
                  .textTheme
                  .bodySmall
                  ?.copyWith(color: t.muted)),
        ),
        if (receipt.isNotEmpty)
          Material(
            type: MaterialType.transparency,
            child: ExpansionTile(
              title: Text('Runtime receipt',
                  style: Theme.of(context).textTheme.labelMedium),
              tilePadding: EdgeInsets.zero,
              childrenPadding: const EdgeInsets.only(bottom: SonderSpace.xs),
              expandedCrossAxisAlignment: CrossAxisAlignment.stretch,
              children: [
                SelectableText(receipt, style: t.mono(11.5, color: t.text2))
              ],
            ),
          ),
      ],
    );
  }
}

class _StatRow extends StatelessWidget {
  final IconData icon;
  final String label;
  final List<String> values;
  const _StatRow(this.icon, this.label, this.values);

  @override
  Widget build(BuildContext context) {
    final t = SonderTokens.of(context);
    final title = Row(mainAxisSize: MainAxisSize.min, children: [
      Icon(icon, size: 16, color: t.accentText),
      const SizedBox(width: SonderSpace.sm),
      Flexible(
          child: Text(label, style: Theme.of(context).textTheme.labelMedium)),
    ]);
    final metrics = Wrap(
      spacing: SonderSpace.lg,
      runSpacing: SonderSpace.xs,
      children: [
        for (final value in values)
          Text(value, style: t.mono(12, color: t.text2))
      ],
    );
    return Padding(
      padding: const EdgeInsets.symmetric(vertical: SonderSpace.tight),
      child: LayoutBuilder(builder: (context, constraints) {
        if (constraints.maxWidth < 480 ||
            MediaQuery.textScalerOf(context).scale(12) > 16) {
          return Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [title, const SizedBox(height: SonderSpace.xs), metrics],
          );
        }
        return Row(children: [
          SizedBox(width: 132, child: title),
          Expanded(child: metrics),
        ]);
      }),
    );
  }
}
