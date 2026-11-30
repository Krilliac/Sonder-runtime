/// Comparison view for one model fanout run (`GET /v1/fanout/<id>`), with
/// idempotent Cancel, Resume and Synthesize follow-ups.
library;

import 'dart:async';

import 'package:flutter/material.dart';

import '../api.dart';
import '../theme.dart';
import '../ui/kit.dart';
import '../workspace_ui.dart';
import 'jobs_panel.dart';
import 'runtime_data.dart';
import 'runtime_rows.dart';

/// Detail page for a single fanout run: per-model outputs side by side,
/// failure/skip diagnostics, and Cancel / Resume / Synthesize controls.
class FanoutDetailPage extends StatefulWidget {
  final FanoutSummary run;
  final FanoutDetailDataSource source;

  const FanoutDetailPage({
    super.key,
    required this.run,
    required this.source,
  });

  @override
  State<FanoutDetailPage> createState() => _FanoutDetailPageState();
}

class _FanoutDetailPageState extends State<FanoutDetailPage> {
  FanoutReceipt? _receipt;
  FanoutSynthesis? _synthesis;
  Object? _loadError;
  String? _actionError;
  bool _loading = false;
  bool _acting = false;

  @override
  void initState() {
    super.initState();
    unawaited(_load());
  }

  Future<void> _load() async {
    if (_loading) return;
    setState(() {
      _loading = true;
      _loadError = null;
    });
    try {
      final receipt = await widget.source.fanoutReceipt(widget.run.id);
      if (!mounted) return;
      setState(() => _receipt = receipt);
    } catch (e) {
      if (!mounted) return;
      setState(() => _loadError = e);
    } finally {
      if (mounted) setState(() => _loading = false);
    }
  }

  Future<void> _confirmCancel() async {
    if (_acting) return;
    final confirmed = await showDialog<bool>(
      context: context,
      builder: (context) => AlertDialog(
        key: const Key('fanout-cancel-dialog'),
        title: const Text('Cancel fanout run?'),
        content: Text(
          'Stop remaining workers for fanout run ${widget.run.id}? '
          'Completed answers stay in the receipt.',
        ),
        actions: [
          TextButton(
            onPressed: () => Navigator.of(context).pop(false),
            child: const Text('Keep running'),
          ),
          FilledButton(
            key: const Key('fanout-cancel-confirm'),
            onPressed: () => Navigator.of(context).pop(true),
            child: const Text('Cancel run'),
          ),
        ],
      ),
    );
    if (confirmed != true || !mounted) return;
    setState(() {
      _acting = true;
      _actionError = null;
    });
    try {
      final updated = await widget.source.cancelFanout(widget.run.id);
      if (!mounted) return;
      setState(() => _receipt = updated);
    } on SonderException catch (e) {
      if (!mounted) return;
      setState(() => _actionError = e.message);
    } catch (e) {
      if (!mounted) return;
      setState(() => _actionError = 'Could not cancel fanout run: $e');
    } finally {
      if (mounted) setState(() => _acting = false);
    }
  }

  Future<void> _confirmResume() async {
    final receipt = _receipt;
    if (_acting || receipt == null) return;
    var includeFailed = receipt.failed > 0;
    var retryUnknown = false;
    final options = await showDialog<(bool, bool)>(
      context: context,
      builder: (context) => StatefulBuilder(
        builder: (context, setDialogState) => AlertDialog(
          key: const Key('fanout-resume-dialog'),
          title: const Text('Resume fanout run'),
          content: Column(
            mainAxisSize: MainAxisSize.min,
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              const Text(
                'Re-run unfinished slots for this fanout receipt.',
              ),
              const SizedBox(height: SonderSpace.sm),
              CheckboxListTile(
                key: const Key('fanout-resume-include-failed'),
                contentPadding: EdgeInsets.zero,
                title: const Text('Retry failed models'),
                value: includeFailed,
                onChanged: (v) =>
                    setDialogState(() => includeFailed = v ?? false),
              ),
              CheckboxListTile(
                key: const Key('fanout-resume-retry-unknown'),
                contentPadding: EdgeInsets.zero,
                title: const Text('Retry unknown-status models'),
                subtitle: const Text(
                  'Only enable if you accept re-sending requests whose status '
                  'could not be confirmed.',
                ),
                value: retryUnknown,
                onChanged: (v) =>
                    setDialogState(() => retryUnknown = v ?? false),
              ),
            ],
          ),
          actions: [
            TextButton(
              onPressed: () => Navigator.of(context).pop(),
              child: const Text('Cancel'),
            ),
            FilledButton(
              key: const Key('fanout-resume-confirm'),
              onPressed: () =>
                  Navigator.of(context).pop((includeFailed, retryUnknown)),
              child: const Text('Resume'),
            ),
          ],
        ),
      ),
    );
    if (options == null || !mounted) return;
    setState(() {
      _acting = true;
      _actionError = null;
    });
    try {
      final updated = await widget.source.resumeFanout(
        widget.run.id,
        includeFailed: options.$1,
        retryUnknown: options.$2,
      );
      if (!mounted) return;
      setState(() => _receipt = updated);
    } on SonderException catch (e) {
      if (!mounted) return;
      setState(() => _actionError = e.message);
    } catch (e) {
      if (!mounted) return;
      setState(() => _actionError = 'Could not resume fanout run: $e');
    } finally {
      if (mounted) setState(() => _acting = false);
    }
  }

  Future<void> _confirmSynthesize() async {
    if (_acting) return;
    var synthModelInput = '';
    final synthModel = await showDialog<String>(
      context: context,
      builder: (context) => AlertDialog(
        key: const Key('fanout-synth-dialog'),
        title: const Text('Synthesize outputs'),
        content: Column(
          mainAxisSize: MainAxisSize.min,
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            const Text(
              'Combine the answered model outputs using a local synthesis '
              'model. Leave blank to use the server default.',
            ),
            const SizedBox(height: SonderSpace.md),
            TextField(
              key: const Key('fanout-synth-model'),
              onChanged: (value) => synthModelInput = value,
              decoration: const InputDecoration(
                labelText: 'Synthesis model (optional)',
                isDense: true,
              ),
            ),
          ],
        ),
        actions: [
          TextButton(
            onPressed: () => Navigator.of(context).pop(),
            child: const Text('Cancel'),
          ),
          FilledButton(
            key: const Key('fanout-synth-confirm'),
            onPressed: () => Navigator.of(context).pop(synthModelInput.trim()),
            child: const Text('Synthesize'),
          ),
        ],
      ),
    );
    if (synthModel == null || !mounted) return;
    setState(() {
      _acting = true;
      _actionError = null;
    });
    try {
      final result = await widget.source.synthesizeFanout(
        widget.run.id,
        synthModel: synthModel,
      );
      if (!mounted) return;
      setState(() => _synthesis = result);
    } on SonderException catch (e) {
      if (!mounted) return;
      setState(() => _actionError = e.message);
    } catch (e) {
      if (!mounted) return;
      setState(() => _actionError = 'Could not synthesize fanout run: $e');
    } finally {
      if (mounted) setState(() => _acting = false);
    }
  }

  Widget _answerCard(BuildContext context, FanoutAnswer item) {
    final meta = <String>[
      if (item.elapsedMs > 0) '${item.elapsedMs} ms',
      if (item.tokensIn != null || item.tokensOut != null)
        '${item.tokensIn ?? 0} in / ${item.tokensOut ?? 0} out tok',
      if (item.truncated) 'truncated',
      if (item.doneReason != null) item.doneReason!,
    ];
    return Card(
      key: Key('fanout-answer-${item.model}'),
      margin: EdgeInsets.zero,
      child: Padding(
        padding: const EdgeInsets.all(SonderSpace.md),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            Text(
              item.model,
              style: Theme.of(context)
                  .textTheme
                  .titleSmall
                  ?.copyWith(fontFamily: 'monospace'),
            ),
            if (meta.isNotEmpty) ...[
              const SizedBox(height: SonderSpace.xxs),
              Text(
                meta.join(' · '),
                style: Theme.of(context).textTheme.bodySmall,
              ),
            ],
            const Divider(height: SonderSpace.lg),
            SelectableText(
              item.answer.isEmpty ? '(empty answer)' : item.answer,
              style: Theme.of(context).textTheme.bodyMedium,
            ),
          ],
        ),
      ),
    );
  }

  Widget _comparisonGrid(BuildContext context, List<FanoutAnswer> answers) {
    if (answers.isEmpty) {
      return const RuntimeEmptyRow('No model answers recorded yet.');
    }
    return Padding(
      key: const Key('fanout-comparison'),
      padding: const EdgeInsets.all(SonderSpace.md),
      child: LayoutBuilder(builder: (context, constraints) {
        final sideBySide = constraints.maxWidth >= 720 && answers.length >= 2;
        if (!sideBySide) {
          return Column(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              for (var i = 0; i < answers.length; i++) ...[
                if (i > 0) const SizedBox(height: SonderSpace.md),
                _answerCard(context, answers[i]),
              ],
            ],
          );
        }
        final rows = <Widget>[];
        for (var i = 0; i < answers.length; i += 2) {
          final left = answers[i];
          final right = i + 1 < answers.length ? answers[i + 1] : null;
          if (rows.isNotEmpty) {
            rows.add(const SizedBox(height: SonderSpace.md));
          }
          rows.add(
            Row(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Expanded(child: _answerCard(context, left)),
                const SizedBox(width: SonderSpace.md),
                Expanded(
                  child: right == null
                      ? const SizedBox.shrink()
                      : _answerCard(context, right),
                ),
              ],
            ),
          );
        }
        return Column(
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: rows,
        );
      }),
    );
  }

  @override
  Widget build(BuildContext context) {
    final receipt = _receipt;
    final statusWord = receipt?.status ?? widget.run.status;
    return Scaffold(
      key: const Key('fanout-detail-page'),
      appBar: AppBar(
        title: Text('Fanout · ${widget.run.id}'),
        actions: [
          IconButton(
            key: const Key('fanout-detail-refresh'),
            tooltip: 'Refresh fanout receipt',
            onPressed: _loading ? null : _load,
            icon: const Icon(Icons.refresh),
          ),
        ],
      ),
      body: _loading && receipt == null
          ? const Center(child: CircularProgressIndicator())
          : _loadError != null && receipt == null
              ? Padding(
                  padding: const EdgeInsets.all(SonderSpace.lg),
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.stretch,
                    children: [
                      WorkspaceNotice(
                        kind: StatusKind.fail,
                        title: _loadError is SonderException
                            ? (_loadError! as SonderException).message
                            : 'Could not load fanout receipt.',
                      ),
                      const SizedBox(height: SonderSpace.md),
                      Align(
                        alignment: Alignment.centerLeft,
                        child: OutlinedButton(
                          onPressed: _load,
                          child: const Text('Retry'),
                        ),
                      ),
                    ],
                  ),
                )
              : ListView(
                  padding: const EdgeInsets.all(SonderSpace.lg),
                  children: [
                    SettingsSection(
                      title: 'Run summary',
                      children: [
                        StatusValueRow(
                          label: 'Status',
                          kind: lifecycleStatus(statusWord),
                          word: statusWord.isEmpty ? 'unknown' : statusWord,
                          value: receipt == null
                              ? widget.run.id
                              : '${receipt.answered}/${receipt.selected} answered'
                                  '${receipt.failed > 0 ? ' · ${receipt.failed} failed' : ''}'
                                  '${receipt.unknown > 0 ? ' · ${receipt.unknown} unknown' : ''}'
                                  '${receipt.running > 0 ? ' · ${receipt.running} running' : ''}',
                        ),
                        if (receipt != null)
                          SettingRow(
                            label: 'Actions',
                            trailing: Wrap(
                              spacing: SonderSpace.sm,
                              runSpacing: SonderSpace.sm,
                              children: [
                                if (receipt.isActive)
                                  OutlinedButton.icon(
                                    key: const Key('fanout-cancel-button'),
                                    onPressed: _acting ? null : _confirmCancel,
                                    icon: const Icon(Icons.cancel_outlined,
                                        size: 18),
                                    label: const Text('Cancel'),
                                  ),
                                if (!receipt.isActive)
                                  OutlinedButton.icon(
                                    key: const Key('fanout-resume-button'),
                                    onPressed: _acting ? null : _confirmResume,
                                    icon: const Icon(Icons.play_arrow_outlined,
                                        size: 18),
                                    label: const Text('Resume'),
                                  ),
                                if (receipt.answers.isNotEmpty)
                                  FilledButton.icon(
                                    key: const Key('fanout-synth-button'),
                                    onPressed:
                                        _acting ? null : _confirmSynthesize,
                                    icon: const Icon(Icons.auto_awesome_outlined,
                                        size: 18),
                                    label: const Text('Synthesize'),
                                  ),
                              ],
                            ),
                          ),
                      ],
                    ),
                    if (_actionError != null) ...[
                      const SizedBox(height: SonderSpace.md),
                      WorkspaceNotice(
                        key: const Key('fanout-action-error'),
                        kind: StatusKind.fail,
                        title: _actionError!,
                      ),
                    ],
                    if (_synthesis != null) ...[
                      const SizedBox(height: SonderSpace.lg),
                      SettingsSection(
                        key: const Key('fanout-synthesis-section'),
                        title: 'Synthesized answer',
                        description:
                            'Model: ${_synthesis!.synthModel} · ${_synthesis!.sourceCount} sources',
                        children: [
                          Padding(
                            padding: const EdgeInsets.all(SonderSpace.md),
                            child: SelectableText(_synthesis!.answer),
                          ),
                        ],
                      ),
                    ],
                    if (receipt != null) ...[
                      const SizedBox(height: SonderSpace.lg),
                      SettingsSection(
                        title: 'Model outputs',
                        description:
                            'Per-model responses shown side by side when space allows.',
                        children: [
                          _comparisonGrid(context, receipt.answers),
                        ],
                      ),
                      if (receipt.failures.isNotEmpty) ...[
                        const SizedBox(height: SonderSpace.lg),
                        SettingsSection(
                          title: 'Failures & unknown',
                          children: [
                            for (final failure in receipt.failures)
                              RuntimeRow(
                                kind: failure.status == 'unknown'
                                    ? StatusKind.warn
                                    : StatusKind.fail,
                                word: failure.status,
                                title: RuntimeRowTitle(failure.model,
                                    mono: true),
                                subtitle: RuntimeRowDetail([
                                  if (failure.failureClass != null)
                                    failure.failureClass!,
                                  if (failure.error.isNotEmpty) failure.error,
                                ].join(' · ')),
                              ),
                          ],
                        ),
                      ],
                      if (receipt.skipped.isNotEmpty) ...[
                        const SizedBox(height: SonderSpace.lg),
                        SettingsSection(
                          title: 'Skipped',
                          children: [
                            for (final skip in receipt.skipped)
                              RuntimeRow(
                                kind: StatusKind.skipped,
                                word: 'skipped',
                                title: RuntimeRowTitle(skip.model, mono: true),
                                subtitle: RuntimeRowDetail(skip.reason),
                              ),
                          ],
                        ),
                      ],
                    ],
                  ],
                ),
    );
  }
}
