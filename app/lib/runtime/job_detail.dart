/// Detail page for one durable job: bounded streaming output, terminal result
/// and confirmed cancellation.
library;

import 'dart:async';
import 'dart:convert';

import 'package:flutter/material.dart';

import '../api.dart';
import '../theme.dart';
import '../ui/kit.dart';
import '../workspace_ui.dart';
import 'jobs_panel.dart';
import 'runtime_data.dart';
import 'runtime_rows.dart';

/// Detail view for one durable job (`GET /v1/jobs/<id>/stream`,
/// `GET /v1/jobs/<id>/result`, `POST /v1/jobs/<id>/cancel`).
class JobDetailPage extends StatefulWidget {
  final JobSummary job;
  final JobDetailDataSource source;
  final Duration pollInterval;

  const JobDetailPage({
    super.key,
    required this.job,
    required this.source,
    this.pollInterval = const Duration(seconds: 1),
  });

  @override
  State<JobDetailPage> createState() => _JobDetailPageState();
}

class _JobDetailPageState extends State<JobDetailPage> {
  static const _maxRetainedEvents = 500;

  late JobSummary _job = widget.job;
  final List<JobOutputEvent> _events = [];
  int _nextWatermark = 0;
  bool _hasMore = false;
  bool _truncated = false;
  JobResultSnapshot? _result;
  Object? _streamError;
  Object? _resultError;
  String? _cancelError;
  bool _loading = false;
  bool _polling = false;
  bool _cancelling = false;
  Timer? _pollTimer;

  @override
  void initState() {
    super.initState();
    unawaited(_initialLoad());
  }

  @override
  void dispose() {
    _pollTimer?.cancel();
    super.dispose();
  }

  Future<void> _initialLoad() async {
    setState(() => _loading = true);
    await _pollOnce();
    if (!mounted) return;
    setState(() => _loading = false);
    if (!_job.isTerminal) {
      _startPolling();
    }
  }

  void _startPolling() {
    _pollTimer?.cancel();
    _pollTimer = Timer.periodic(widget.pollInterval, (_) {
      if (!mounted || _job.isTerminal) {
        _pollTimer?.cancel();
        return;
      }
      unawaited(_pollOnce());
    });
  }

  Future<void> _pollOnce() async {
    if (_polling) return;
    _polling = true;
    try {
      await _fetchStream();
      await _fetchResult();
    } finally {
      _polling = false;
    }
  }

  Future<void> _fetchStream() async {
    try {
      final page = await widget.source.jobStream(
        _job.id,
        after: _nextWatermark,
      );
      if (!mounted) return;
      setState(() {
        _streamError = null;
        if (page.events.isNotEmpty) {
          _events.addAll(page.events);
          if (_events.length > _maxRetainedEvents) {
            _events.removeRange(0, _events.length - _maxRetainedEvents);
          }
        }
        if (page.nextWatermark > _nextWatermark) {
          _nextWatermark = page.nextWatermark;
        }
        _hasMore = page.hasMore;
        _truncated = _truncated || page.truncated;
      });
    } catch (e) {
      if (!mounted) return;
      setState(() => _streamError = e);
    }
  }

  Future<void> _fetchResult() async {
    try {
      final snapshot = await widget.source.jobResult(_job.id);
      if (!mounted) return;
      _pollTimer?.cancel();
      setState(() {
        _resultError = null;
        _result = snapshot;
        if (snapshot.job != null) {
          _job = snapshot.job!;
        } else if (snapshot.status.isNotEmpty) {
          _job = JobSummary(
            id: _job.id,
            kind: _job.kind,
            status: snapshot.status,
            updatedAt: _job.updatedAt,
          );
        }
      });
    } on SonderException catch (e) {
      if (!mounted) return;
      // 409 means the job is still running and does not have a terminal result yet.
      if (e.httpStatus == 409) return;
      setState(() => _resultError = e);
    } catch (e) {
      if (!mounted) return;
      setState(() => _resultError = e);
    }
  }

  Future<void> _confirmCancel() async {
    if (_cancelling || _job.isTerminal) return;
    final controller =
        TextEditingController(text: 'Cancelled from Runtime UI');
    final confirmedReason = await showDialog<String>(
      context: context,
      builder: (context) => AlertDialog(
        key: const Key('job-cancel-dialog'),
        title: const Text('Cancel job?'),
        content: Column(
          mainAxisSize: MainAxisSize.min,
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            Text(
              'Cancel durable job ${_job.id}? Running work will be asked to stop.',
            ),
            const SizedBox(height: SonderSpace.md),
            TextField(
              key: const Key('job-cancel-reason'),
              controller: controller,
              maxLength: 256,
              decoration: const InputDecoration(
                labelText: 'Reason',
                isDense: true,
              ),
            ),
          ],
        ),
        actions: [
          TextButton(
            onPressed: () => Navigator.of(context).pop(),
            child: const Text('Keep running'),
          ),
          FilledButton(
            key: const Key('job-cancel-confirm'),
            onPressed: () => Navigator.of(context).pop(controller.text.trim()),
            child: const Text('Cancel job'),
          ),
        ],
      ),
    );
    controller.dispose();
    if (confirmedReason == null || !mounted) return;
    final reason = confirmedReason.isEmpty
        ? 'Cancelled from Runtime UI'
        : confirmedReason;
    setState(() {
      _cancelling = true;
      _cancelError = null;
    });
    try {
      final updated = await widget.source.cancelJob(_job.id, reason: reason);
      if (!mounted) return;
      setState(() {
        _job = updated ??
            JobSummary(
              id: _job.id,
              kind: _job.kind,
              status: 'cancelled',
              updatedAt: _job.updatedAt,
            );
      });
      await _pollOnce();
    } on SonderException catch (e) {
      if (!mounted) return;
      setState(() => _cancelError = e.message);
    } catch (e) {
      if (!mounted) return;
      setState(() => _cancelError = 'Could not cancel job: $e');
    } finally {
      if (mounted) setState(() => _cancelling = false);
    }
  }

  static String _formatResult(Object? value) {
    if (value == null) return '(no result payload)';
    String text;
    if (value is String) {
      text = value;
    } else {
      try {
        text = const JsonEncoder.withIndent('  ').convert(value);
      } catch (_) {
        text = value.toString();
      }
    }
    return text.length <= 8192 ? text : '${text.substring(0, 8192)}…';
  }

  @override
  Widget build(BuildContext context) {
    final kind = lifecycleStatus(_job.status);
    return Scaffold(
      key: const Key('job-detail-page'),
      appBar: AppBar(
        title: Text(_job.kind.isEmpty ? 'Job ${_job.id}' : '${_job.kind} · ${_job.id}'),
        actions: [
          IconButton(
            key: const Key('job-detail-refresh'),
            tooltip: 'Refresh job',
            onPressed: _polling ? null : _pollOnce,
            icon: const Icon(Icons.refresh),
          ),
          if (!_job.isTerminal)
            Padding(
              padding: const EdgeInsets.only(right: SonderSpace.sm),
              child: OutlinedButton.icon(
                key: const Key('job-cancel-button'),
                onPressed: _cancelling ? null : _confirmCancel,
                icon: const Icon(Icons.cancel_outlined, size: 18),
                label: Text(_cancelling ? 'Cancelling…' : 'Cancel'),
              ),
            ),
        ],
      ),
      body: ListView(
        padding: const EdgeInsets.all(SonderSpace.lg),
        children: [
          SettingsSection(
            title: 'Job summary',
            children: [
              StatusValueRow(
                label: 'Status',
                kind: kind,
                word: _job.status.isEmpty ? 'unknown' : _job.status,
                value: _job.id,
              ),
              if (_job.kind.isNotEmpty)
                ValueRow(label: 'Kind', value: _job.kind),
            ],
          ),
          if (_cancelError != null) ...[
            const SizedBox(height: SonderSpace.md),
            WorkspaceNotice(
              key: const Key('job-cancel-error'),
              kind: StatusKind.fail,
              title: _cancelError!,
            ),
          ],
          const SizedBox(height: SonderSpace.lg),
          SettingsSection(
            key: const Key('job-output-section'),
            title: 'Output',
            description: _truncated
                ? 'Output was truncated to stay within the server byte budget.'
                : _hasMore
                    ? 'More output is available on the server.'
                    : 'Bounded output events from this job.',
            children: [
              if (_streamError != null)
                Padding(
                  padding: const EdgeInsets.all(SonderSpace.md),
                  child: WorkspaceNotice(
                    kind: StatusKind.fail,
                    title: _streamError is SonderException
                        ? (_streamError! as SonderException).message
                        : 'Could not read job output.',
                  ),
                )
              else if (_loading && _events.isEmpty)
                const Padding(
                  padding: EdgeInsets.all(SonderSpace.lg),
                  child: Center(child: CircularProgressIndicator()),
                )
              else if (_events.isEmpty)
                const RuntimeEmptyRow('No output events recorded yet.')
              else
                Padding(
                  padding: const EdgeInsets.all(SonderSpace.md),
                  child: SelectableText(
                    _events.map((e) {
                      final prefix =
                          e.stream.isEmpty ? '' : '[${e.stream}] ';
                      final body = e.data.isNotEmpty
                          ? e.data
                          : (e.spillPreview ?? '(spilled ${e.spillSize ?? 0} B)');
                      return '$prefix$body';
                    }).join(''),
                    style: Theme.of(context)
                        .textTheme
                        .bodySmall
                        ?.copyWith(fontFamily: 'monospace'),
                  ),
                ),
            ],
          ),
          if (_result != null || _resultError != null) ...[
            const SizedBox(height: SonderSpace.lg),
            SettingsSection(
              key: const Key('job-result-section'),
              title: 'Result',
              children: [
                if (_resultError != null)
                  Padding(
                    padding: const EdgeInsets.all(SonderSpace.md),
                    child: WorkspaceNotice(
                      kind: StatusKind.fail,
                      title: _resultError is SonderException
                          ? (_resultError! as SonderException).message
                          : 'Could not read job result.',
                    ),
                  )
                else ...[
                  if (_result!.error != null && _result!.error!.isNotEmpty)
                    Padding(
                      padding: const EdgeInsets.all(SonderSpace.md),
                      child: WorkspaceNotice(
                        kind: StatusKind.fail,
                        title: _result!.error!,
                      ),
                    ),
                  Padding(
                    padding: const EdgeInsets.all(SonderSpace.md),
                    child: SelectableText(
                      _formatResult(_result!.result),
                      style: Theme.of(context)
                          .textTheme
                          .bodySmall
                          ?.copyWith(fontFamily: 'monospace'),
                    ),
                  ),
                ],
              ],
            ),
          ],
        ],
      ),
    );
  }
}
