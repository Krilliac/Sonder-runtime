import 'dart:async';

import 'package:flutter/material.dart';

import '../api.dart';
import '../theme.dart';
import '../workspace_ui.dart'
    show ConversationContent, StatusKind, WorkspaceNotice;
import 'backend.dart' show PendingCallLookup;
import 'classify.dart';
import 'refusal.dart' show ApproveCallback, RefusalNotice;
import '../ui/status_line.dart';

export 'classify.dart' show WorkRunRef, workRunOf;

/// Replaces a long workbench turn's hand-off text while its work run is
/// still going (P0-8):
///
///     ◈ working  work run wr-7c1e… · 4m 12s of 30m budget
///        Still running on the PC. The answer will appear here.
///        [Refresh]  [Stop run…]
///
/// While the card is on screen it polls `GET /v1/work-runs/<id>` with a
/// 2 → 5 → 15 s backoff; when the run finishes, [onResolved] swaps the
/// persisted answer into the same message. The raw route instructions are
/// never shown.
class WorkRunCard extends StatefulWidget {
  final WorkRunRef run;
  final Future<WorkRun> Function(String id) fetch;
  final Future<WorkRun> Function(String id) cancel;
  final ValueChanged<WorkRun> onResolved;
  final String acknowledgement;
  final Future<PendingCallLookup> Function(String callId)? onLookupApproval;
  final ApproveCallback? onApprove;
  final VoidCallback? onChangeMode;

  /// Poll delays, in order; the last one repeats.
  final List<Duration> backoff;

  const WorkRunCard({
    super.key,
    required this.run,
    required this.fetch,
    required this.cancel,
    required this.onResolved,
    this.acknowledgement = '',
    this.onLookupApproval,
    this.onApprove,
    this.onChangeMode,
    this.backoff = const [
      Duration(seconds: 2),
      Duration(seconds: 5),
      Duration(seconds: 15),
    ],
  });

  @override
  State<WorkRunCard> createState() => _WorkRunCardState();
}

class _WorkRunCardState extends State<WorkRunCard> with WidgetsBindingObserver {
  WorkRun? _info;

  /// Seconds on screen, for runs whose start the server has not told us yet.
  int _ticks = 0;
  String _error = '';
  bool _forbidden = false;
  bool _stopping = false;
  bool _stopRequested = false;
  bool _inFlight = false;
  int _step = 0;
  Timer? _poll;
  Timer? _tick;
  bool _resolved = false;
  int _requestGeneration = 0;

  /// False while the app is backgrounded or a route covers the chat
  /// (TickerMode off): the card then issues no requests and no rebuilds.
  bool _appVisible = true;
  bool _tickersOn = true;

  bool get _visible => _appVisible && _tickersOn;

  @override
  void initState() {
    super.initState();
    final state = WidgetsBinding.instance.lifecycleState;
    _appVisible = state == null || state == AppLifecycleState.resumed;
    WidgetsBinding.instance.addObserver(this);
    _resume(refreshNow: false);
  }

  @override
  void didChangeDependencies() {
    super.didChangeDependencies();
    final on = TickerMode.valuesOf(context).enabled;
    if (on == _tickersOn) return;
    _tickersOn = on;
    _visible ? _resume(refreshNow: true) : _pause();
  }

  @override
  void didUpdateWidget(covariant WorkRunCard oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (oldWidget.run.id == widget.run.id) return;
    _requestGeneration++;
    _poll?.cancel();
    _info = null;
    _error = '';
    _forbidden = false;
    _stopping = false;
    _stopRequested = false;
    _inFlight = false;
    _step = 0;
    _resolved = false;
    if (_visible) _resume(refreshNow: true);
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    final visible = state == AppLifecycleState.resumed;
    if (visible == _appVisible) return;
    _appVisible = visible;
    _visible ? _resume(refreshNow: true) : _pause();
  }

  void _pause() {
    _poll?.cancel();
    _tick?.cancel();
    _poll = null;
    _tick = null;
  }

  void _resume({required bool refreshNow}) {
    if (!_visible || _resolved || !mounted) return;
    _tick?.cancel();
    _tick = Timer.periodic(const Duration(seconds: 1), (_) {
      if (mounted) setState(() => _ticks++);
    });
    if (refreshNow) {
      unawaited(_refresh(manual: true));
    } else {
      _schedule();
    }
  }

  @override
  void dispose() {
    WidgetsBinding.instance.removeObserver(this);
    _poll?.cancel();
    _tick?.cancel();
    super.dispose();
  }

  void _schedule() {
    _poll?.cancel();
    if (_forbidden || _resolved || !_visible || !mounted) return;
    final delays = widget.backoff;
    final delay = delays[_step < delays.length ? _step : delays.length - 1];
    _step++;
    _poll = Timer(delay, _refresh);
  }

  Future<void> _refresh({bool manual = false}) async {
    if (_inFlight) return;
    final requestGeneration = _requestGeneration;
    final requestedRunId = widget.run.id;
    _inFlight = true;
    if (manual) {
      _step = 0;
      _poll?.cancel();
    }
    try {
      final info = await widget.fetch(requestedRunId);
      if (!mounted ||
          requestGeneration != _requestGeneration ||
          requestedRunId != widget.run.id) {
        return;
      }
      setState(() {
        _info = info;
        _error = '';
      });
      if (!info.isRunning && info.narrationComplete) {
        _resolved = true;
        _poll?.cancel();
        _tick?.cancel();
        widget.onResolved(info);
        return;
      }
    } on SonderException catch (e) {
      if (!mounted ||
          requestGeneration != _requestGeneration ||
          requestedRunId != widget.run.id) {
        return;
      }
      setState(() {
        _forbidden = e.httpStatus == 403;
        _error = e.message;
      });
    } catch (e) {
      if (!mounted) return;
      setState(() => _error = 'Could not refresh the work run.');
    } finally {
      _inFlight = false;
    }
    if (mounted &&
        requestGeneration == _requestGeneration &&
        requestedRunId == widget.run.id) {
      _schedule();
    }
  }

  Future<void> _stop() async {
    if (_stopping || _stopRequested) return;
    final targetRun = widget.run;
    final requestGeneration = _requestGeneration;
    final confirmed = await showDialog<bool>(
      context: context,
      builder: (ctx) => AlertDialog(
        key: const Key('work-run-stop-confirm'),
        title: const Text('Stop this work run?'),
        content: Text(
          'Work run ${targetRun.shortId} stops making changes at its next '
          'step. A model step already running finishes first.',
        ),
        actions: [
          TextButton(
            onPressed: () => Navigator.of(ctx).pop(false),
            child: const Text('Keep running'),
          ),
          FilledButton(
            key: const Key('work-run-stop-yes'),
            onPressed: () => Navigator.of(ctx).pop(true),
            child: const Text('Stop run'),
          ),
        ],
      ),
    );
    if (confirmed != true ||
        !mounted ||
        requestGeneration != _requestGeneration ||
        widget.run.id != targetRun.id ||
        _resolved ||
        _stopping ||
        _stopRequested) {
      return;
    }
    setState(() => _stopping = true);
    try {
      final info = await widget.cancel(targetRun.id);
      if (!mounted ||
          requestGeneration != _requestGeneration ||
          widget.run.id != targetRun.id) {
        return;
      }
      setState(() {
        _info = info;
        _stopRequested = true;
        _error = '';
      });
      if (!info.isRunning && info.narrationComplete) {
        _resolved = true;
        _poll?.cancel();
        _tick?.cancel();
        widget.onResolved(info);
        return;
      }
      _step = 0;
      _schedule();
    } on SonderException catch (e) {
      if (mounted &&
          requestGeneration == _requestGeneration &&
          widget.run.id == targetRun.id) {
        setState(() => _error = e.message);
      }
    } finally {
      if (mounted &&
          requestGeneration == _requestGeneration &&
          widget.run.id == targetRun.id) {
        setState(() => _stopping = false);
      }
    }
  }

  @override
  Widget build(BuildContext context) {
    final tokens = SonderTokens.of(context);
    final info = _info;
    final created = info?.createdAt;
    final elapsed =
        created == null ? _ticks : DateTime.now().difference(created).inSeconds;
    final budget = widget.run.budgetSeconds ??
        (info?.deadlineAt != null && info?.createdAt != null
            ? info!.deadlineAt!.difference(info.createdAt!).inSeconds
            : null);
    final budgetText = budget == null
        ? ''
        : ' of ${elapsedLabel(budget).replaceAll(' 00s', '')} budget';
    final title = 'work run ${widget.run.shortId} · '
        '${elapsedLabel(elapsed)}$budgetText';
    if (_forbidden) {
      return const WorkspaceNotice(
        framed: false,
        liveRegion: false,
        key: Key('work-run-forbidden'),
        kind: StatusKind.warn,
        title: 'Work runs need a developer or admin account',
        detail: 'This turn is still running on the PC. Sign in with a '
            'developer or admin account to follow it here.',
      );
    }
    return Semantics(
      key: const Key('work-run-card'),
      container: true,
      label: 'working: $title',
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          if (widget.acknowledgement.isNotEmpty &&
              !widget.acknowledgement.startsWith('Work is still running'))
            ConversationContent(
              key: const Key('work-run-acknowledgement'),
              content: widget.acknowledgement,
              fullWidthCode: true,
            ),
          WorkspaceNotice(
            framed: false,
            liveRegion: false,
            kind: StatusKind.running,
            title: title,
            detail: _stopRequested
                ? 'Stop requested. Waiting for the run to finish its current step.'
                : 'Still running on the PC. The answer will appear here.',
            hint: _error.isEmpty ? '' : "couldn't refresh: $_error",
            actions: [
              OutlinedButton(
                key: const Key('work-run-refresh'),
                onPressed: _inFlight ? null : () => _refresh(manual: true),
                child: const Text('Refresh'),
              ),
              OutlinedButton(
                key: const Key('work-run-stop'),
                style: OutlinedButton.styleFrom(foregroundColor: tokens.danger),
                onPressed: _stopping || _stopRequested ? null : _stop,
                child: Text(_stopRequested ? 'Stopping…' : 'Stop run…'),
              ),
            ],
          ),
          if (info?.pendingRefusal != null) ...[
            const SizedBox(height: SonderSpace.sm),
            Container(
              key: const Key('work-run-pending-refusal'),
              child: RefusalNotice(
                refusal: RefusalInfo(
                  subject: info!.pendingRefusal!.tool,
                  reason: info.pendingRefusal!.reason,
                  mode: info.pendingRefusal!.mode,
                  callId: info.pendingRefusal!.callId,
                ),
                onLookup: widget.onLookupApproval,
                onApprove: widget.onApprove,
                onChangeMode: widget.onChangeMode,
                onRetry: () => unawaited(_refresh(manual: true)),
              ),
            ),
          ],
          if (info?.progress.isNotEmpty == true) ...[
            const SizedBox(height: SonderSpace.tight),
            Semantics(
              liveRegion: true,
              label: 'Work progress',
              child: Container(
                key: const Key('work-run-progress'),
                padding: const EdgeInsets.only(left: SonderSpace.md),
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    for (final line in info!.progress)
                      Padding(
                        padding: const EdgeInsets.symmetric(vertical: SonderSpace.xxs),
                        child: Text(
                          line.text,
                          key: Key('work-progress-${line.id}'),
                          style: tokens.mono(12, color: tokens.muted),
                        ),
                      ),
                  ],
                ),
              ),
            ),
          ],
        ],
      ),
    );
  }
}

/// The running work runs, each with Stop (after a confirm), for a 429
/// WORK_CAPACITY_EXHAUSTED.
Future<void> showRunningWork(
  BuildContext context, {
  required Future<List<WorkRun>> Function() list,
  required Future<WorkRun> Function(String id) cancel,
}) =>
    showDialog<void>(
      context: context,
      builder: (_) => _RunningWorkDialog(list: list, cancel: cancel),
    );

class _RunningWorkDialog extends StatefulWidget {
  final Future<List<WorkRun>> Function() list;
  final Future<WorkRun> Function(String id) cancel;
  const _RunningWorkDialog({required this.list, required this.cancel});

  @override
  State<_RunningWorkDialog> createState() => _RunningWorkDialogState();
}

class _RunningWorkDialogState extends State<_RunningWorkDialog> {
  List<WorkRun>? _runs;
  String _error = '';
  final Set<String> _stopping = <String>{};

  @override
  void initState() {
    super.initState();
    _load();
  }

  Future<void> _load() async {
    try {
      final runs = await widget.list();
      if (!mounted) return;
      setState(() => _runs = runs.where((r) => r.isRunning).toList());
    } on SonderException catch (e) {
      if (mounted) setState(() => _error = e.message);
    } catch (_) {
      if (mounted) setState(() => _error = 'Could not list work runs.');
    }
  }

  Future<void> _stop(WorkRun run) async {
    final ok = await showDialog<bool>(
      context: context,
      builder: (ctx) => AlertDialog(
        title: const Text('Stop this work run?'),
        content: Text('Work run ${WorkRunRef(run.id).shortId} stops making '
            'changes at its next step.'),
        actions: [
          TextButton(
              onPressed: () => Navigator.of(ctx).pop(false),
              child: const Text('Keep running')),
          FilledButton(
              onPressed: () => Navigator.of(ctx).pop(true),
              child: const Text('Stop run')),
        ],
      ),
    );
    if (ok != true || !mounted) return;
    setState(() => _stopping.add(run.id));
    try {
      await widget.cancel(run.id);
    } on SonderException catch (e) {
      if (mounted) setState(() => _error = e.message);
    }
  }

  @override
  Widget build(BuildContext context) {
    final tokens = SonderTokens.of(context);
    final runs = _runs;
    return AlertDialog(
      key: const Key('running-work'),
      title: const Text('Running work'),
      content: SizedBox(
        width: 420,
        child: runs == null && _error.isEmpty
            ? const LinearProgressIndicator()
            : Column(
                mainAxisSize: MainAxisSize.min,
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  if (_error.isNotEmpty)
                    WorkspaceNotice(
                        framed: false,
                        liveRegion: false,
                        kind: StatusKind.warn,
                        title: _error),
                  if (runs != null && runs.isEmpty)
                    const WorkspaceNotice(
                        framed: false,
                        liveRegion: false,
                        kind: StatusKind.note,
                        title: 'No work runs'),
                  for (final run in runs ?? const <WorkRun>[])
                    Row(children: [
                      Expanded(
                        child: Text(
                          '◈ working  ${WorkRunRef(run.id).shortId}',
                          style: tokens.mono(12, color: tokens.text),
                        ),
                      ),
                      TextButton(
                        onPressed: _stopping.contains(run.id)
                            ? null
                            : () => _stop(run),
                        child: Text(
                            _stopping.contains(run.id) ? 'Stopping…' : 'Stop…'),
                      ),
                    ]),
                ],
              ),
      ),
      actions: [
        TextButton(
            onPressed: () => Navigator.of(context).pop(),
            child: const Text('Close')),
      ],
    );
  }
}
