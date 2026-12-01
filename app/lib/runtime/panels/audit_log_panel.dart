/// Earlier activity / operational audit log backed by admin-only
/// `GET /v1/observability/operations-events` with cursor paging.
library;

import 'dart:async';

import 'package:flutter/material.dart';

import '../../api.dart';
import '../../theme.dart';
import '../../ui/kit.dart';
import '../overview.dart';
import '../runtime_data.dart';
import '../runtime_rows.dart';
import '../status_word.dart';

StatusKind _severityKind(String severity) => switch (severity.toUpperCase()) {
      'CRITICAL' || 'ERROR' => StatusKind.fail,
      'WARNING' || 'WARN' => StatusKind.warn,
      'INFO' => StatusKind.ok,
      'DEBUG' => StatusKind.note,
      _ => StatusKind.note,
    };

String _severityWord(String severity) => switch (severity.toUpperCase()) {
      'CRITICAL' => 'critical',
      'ERROR' => 'error',
      'WARNING' || 'WARN' => 'warn',
      'INFO' => 'info',
      'DEBUG' => 'debug',
      _ => 'event',
    };

/// Lazy-loaded operational history behind a disclosure on the Activity page.
class AuditLogPanel extends StatefulWidget {
  final RuntimeDataSource source;
  final DateTime? now;
  final int pageSize;

  const AuditLogPanel({
    super.key,
    required this.source,
    this.now,
    this.pageSize = 50,
  });

  @override
  State<AuditLogPanel> createState() => _AuditLogPanelState();
}

class _AuditLogPanelState extends State<AuditLogPanel> {
  static const _maxRetainedEvents = 1000;

  List<OperationEventRecord>? _events;
  String? _nextCursor;
  Object? _error;
  bool _loading = false;
  bool _loadingMore = false;
  bool _expanded = false;
  int _generation = 0;

  OperationsEventsDataSource? get _eventsSource =>
      widget.source is OperationsEventsDataSource
          ? widget.source as OperationsEventsDataSource
          : null;

  @override
  void didUpdateWidget(covariant AuditLogPanel oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (widget.source != oldWidget.source) {
      _generation++;
      _events = null;
      _nextCursor = null;
      _error = null;
      _loading = false;
      _loadingMore = false;
      if (_expanded) {
        final gen = _generation;
        WidgetsBinding.instance.addPostFrameCallback((_) {
          if (mounted && gen == _generation) unawaited(_loadFirstPage());
        });
      }
    }
  }

  Future<void> _loadFirstPage() async {
    final source = _eventsSource;
    if (source == null || _loading) return;
    final gen = ++_generation;
    setState(() {
      _loading = true;
      _loadingMore = false;
      _error = null;
    });
    try {
      final page = await source.operationsEvents(limit: widget.pageSize);
      if (!mounted || gen != _generation) return;
      setState(() {
        _events = List<OperationEventRecord>.of(page.events);
        _nextCursor = page.nextCursor;
      });
    } catch (e) {
      if (!mounted || gen != _generation) return;
      setState(() => _error = e);
    } finally {
      if (mounted && gen == _generation) {
        setState(() => _loading = false);
      }
    }
  }

  Future<void> _loadMore() async {
    final source = _eventsSource;
    final cursor = _nextCursor;
    if (source == null ||
        cursor == null ||
        cursor.isEmpty ||
        _loading ||
        _loadingMore) {
      return;
    }
    final gen = _generation;
    setState(() {
      _loadingMore = true;
      _error = null;
    });
    try {
      final page = await source.operationsEvents(
        limit: widget.pageSize,
        cursor: cursor,
      );
      if (!mounted || gen != _generation) return;
      setState(() {
        final current = _events ?? <OperationEventRecord>[];
        final combined = <OperationEventRecord>[...current, ...page.events];
        if (combined.length > _maxRetainedEvents) {
          combined.removeRange(_maxRetainedEvents, combined.length);
          _nextCursor = null;
        } else {
          _nextCursor = page.nextCursor;
        }
        _events = combined;
      });
    } catch (e) {
      if (!mounted || gen != _generation) return;
      setState(() => _error = e);
    } finally {
      if (mounted && gen == _generation) {
        setState(() => _loadingMore = false);
      }
    }
  }

  List<Widget> _body(BuildContext context) {
    if (_eventsSource == null) {
      return const [
        RuntimePanelNote(
          status: StatusKind.skipped,
          word: 'n/a',
          text: 'Not available on this server.',
        ),
      ];
    }
    final error = _error;
    if (error is SonderException &&
        (error.httpStatus == 403 || error.httpStatus == 401)) {
      return const [
        RuntimePanelNote(
          key: Key('audit-log-admin-only'),
          status: StatusKind.skipped,
          word: 'n/a',
          text: 'Admin only — needs an administrator account.',
        ),
      ];
    }
    if (error is SonderException &&
        (error.httpStatus == 404 || error.httpStatus == 503)) {
      return const [
        RuntimePanelNote(
          status: StatusKind.skipped,
          word: 'n/a',
          text: 'Not available on this server.',
        ),
      ];
    }
    if (error != null && _events == null) {
      return [
        RuntimePanelNote(
          status: StatusKind.fail,
          text: error is SonderException
              ? error.message
              : 'Could not load audit log.',
          action: TextButton(
            onPressed: _loadFirstPage,
            child: const Text('Retry'),
          ),
        ),
      ];
    }
    final events = _events;
    if (events == null) {
      return const [
        SkeletonRows(rows: 2, semanticLabel: 'Loading audit log'),
      ];
    }
    if (events.isEmpty) {
      return const [
        RuntimeEmptyRow('No operational events recorded yet.'),
      ];
    }
    final clock = widget.now ?? DateTime.now();
    return [
      for (final event in events)
        RuntimeRow(
          kind: _severityKind(event.severity),
          word: _severityWord(event.severity),
          title: RuntimeRowTitle(
            [
              if (event.component.isNotEmpty) event.component,
              if (event.eventCode.isNotEmpty) event.eventCode,
            ].join(' · '),
            mono: true,
          ),
          subtitle: RuntimeRowDetail(
            [
              if (event.summary.isNotEmpty) event.summary,
              if (event.occurredAt != null)
                '${compactDuration(clock.difference(event.occurredAt!))} ago',
              if (event.principalId != null) event.principalId!,
              if (event.detailSummary.isNotEmpty) event.detailSummary,
            ].join(' · '),
          ),
        ),
      if (error != null)
        RuntimePanelNote(
          status: StatusKind.fail,
          text: error is SonderException
              ? error.message
              : 'Could not load more events.',
          action: TextButton(
            onPressed: _loadMore,
            child: const Text('Retry'),
          ),
        ),
      if (_nextCursor != null && _nextCursor!.isNotEmpty)
        Padding(
          padding: const EdgeInsets.all(SonderSpace.md),
          child: Align(
            alignment: Alignment.centerLeft,
            child: OutlinedButton(
              key: const Key('audit-log-load-more'),
              onPressed: _loadingMore ? null : _loadMore,
              child: Text(_loadingMore ? 'Loading…' : 'Load more'),
            ),
          ),
        ),
    ];
  }

  @override
  Widget build(BuildContext context) {
    final loaded = _events != null || _error != null;
    return SettingsSection(
      key: const Key('audit-log-section'),
      title: 'Earlier activity',
      description: 'Durable operational audit log, newest first.',
      children: [
        Disclosure(
          key: const Key('audit-log-disclosure'),
          title: 'Audit log',
          subtitle: loaded
              ? (_events == null ? null : '${_events!.length} shown')
              : 'Loads when opened',
          trailing: loaded && _eventsSource != null
              ? IconButton(
                  tooltip: 'Refresh audit log',
                  onPressed: _loading ? null : _loadFirstPage,
                  icon: const Icon(Icons.refresh, size: 18),
                )
              : null,
          onChanged: (open) {
            _expanded = open;
            if (open && _events == null && !_loading) {
              unawaited(_loadFirstPage());
            }
          },
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: dividedRows(
              context,
              [const SizedBox.shrink(), ..._body(context)],
            ),
          ),
        ),
      ],
    );
  }
}
