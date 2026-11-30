import 'dart:async';
import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:sonder_runtime/api.dart';
import 'package:sonder_runtime/runtime/job_detail.dart';
import 'package:sonder_runtime/runtime/jobs_panel.dart';
import 'package:sonder_runtime/runtime/runtime_data.dart';
import 'package:sonder_runtime/theme.dart';

import 'runtime_fixtures.dart';

class _FakeJobSource extends FakeRuntimeData implements JobDetailDataSource {
  final List<JobStreamPage> streamPages;
  int streamIndex = 0;
  final List<int> requestedAfter = [];
  JobResultSnapshot? resultSnapshot;
  bool resultReady = false;
  final List<(String, String)> cancelCalls = [];

  _FakeJobSource({
    super.jobList,
    this.streamPages = const [],
    this.resultSnapshot,
    this.resultReady = false,
  });

  @override
  Future<JobStreamPage> jobStream(
    String jobId, {
    int after = 0,
    int maxEvents = 100,
    int maxBytes = 65536,
  }) async {
    requestedAfter.add(after);
    if (streamPages.isEmpty) {
      return JobStreamPage(jobId: jobId, nextWatermark: after);
    }
    final page = streamPages[streamIndex < streamPages.length
        ? streamIndex++
        : streamPages.length - 1];
    return page;
  }

  @override
  Future<JobResultSnapshot> jobResult(String jobId) async {
    if (!resultReady || resultSnapshot == null) {
      throw SonderException('job is still running', httpStatus: 409);
    }
    return resultSnapshot!;
  }

  @override
  Future<JobSummary?> cancelJob(String jobId, {required String reason}) async {
    cancelCalls.add((jobId, reason));
    resultReady = true;
    resultSnapshot = JobResultSnapshot(
      jobId: jobId,
      status: 'cancelled',
      job: JobSummary(id: jobId, kind: 'build', status: 'cancelled'),
    );
    return JobSummary(id: jobId, kind: 'build', status: 'cancelled');
  }
}

/// A job registry seen through the real routes' payloads: `/stream` pages
/// by `after` exactly as `job_registry().stream` does (at most `max_events`
/// events, `has_more` while output remains) and `/result` answers 409
/// "job is not terminal" until the job has finished
/// (sonder_runtime/interfaces/http/facades/read_routes.py).
class _ServerJobSource extends FakeRuntimeData implements JobDetailDataSource {
  final List<Map<String, dynamic>> log;
  String status;
  final String kind;
  final String? error;
  final Object? result;
  final List<int> requestedAfter = [];
  final List<(String, String)> cancelCalls = [];

  /// When set, every stream read waits on it (a slow server).
  Future<void>? streamGate;

  _ServerJobSource({
    required int lines,
    required this.status,
    this.kind = 'process',
    this.error,
    this.result,
    String lastLine = '',
  }) : log = [
          for (var i = 1; i <= lines; i++)
            {
              'sequence': i,
              'stream': i == lines && lastLine.isNotEmpty ? 'stderr' : 'stdout',
              'data': i == lines && lastLine.isNotEmpty
                  ? '$lastLine\n'
                  : 'line $i\n',
              'spill': null,
            },
        ];

  bool get _terminal =>
      const {'succeeded', 'failed', 'cancelled'}.contains(status);

  Map<String, dynamic> _record(String jobId) => {
        'job_id': jobId,
        'kind': kind,
        'operation_id': 'op-1',
        'idempotency_key': '',
        'parent_job_id': null,
        'parent_session_id': null,
        'status': status,
        'revision': 7,
        'created_at': '2026-11-30T10:00:00+00:00',
        'updated_at': '2026-11-30T10:04:00+00:00',
        'result': result,
        'error': error,
      };

  @override
  Future<JobStreamPage> jobStream(
    String jobId, {
    int after = 0,
    int maxEvents = 100,
    int maxBytes = 65536,
  }) async {
    requestedAfter.add(after);
    final gate = streamGate;
    if (gate != null) await gate;
    final rest = log.where((e) => (e['sequence'] as int) > after).toList();
    final page = rest.take(maxEvents).toList();
    return JobStreamPage.fromJson({
      'object': 'job_output',
      'job_id': jobId,
      'events': page,
      'next_watermark': page.isEmpty ? after : page.last['sequence'],
      'has_more': rest.length > page.length,
      'truncated': false,
    });
  }

  @override
  Future<JobResultSnapshot> jobResult(String jobId) async {
    if (!_terminal) {
      throw SonderException('job is not terminal', httpStatus: 409);
    }
    return JobResultSnapshot.fromJson({
      'object': 'job_result',
      'job_id': jobId,
      'status': status,
      'result': result,
      'error': error,
      'job': _record(jobId),
    });
  }

  @override
  Future<JobSummary?> cancelJob(String jobId, {required String reason}) async {
    cancelCalls.add((jobId, reason));
    status = 'cancelled';
    return JobSummary.fromJson(_record(jobId));
  }
}

Widget _jobPage(JobDetailDataSource source, JobSummary job,
        {Duration pollInterval = const Duration(seconds: 30)}) =>
    MaterialApp(
      theme: SonderTheme.dark,
      home: JobDetailPage(job: job, source: source, pollInterval: pollInterval),
    );

void main() {
  test('interrupted is not a terminal job status (server: TERMINAL_JOB_STATUSES)',
      () {
    for (final status in ['succeeded', 'failed', 'cancelled']) {
      expect(JobSummary(id: 'j', kind: 'k', status: status).isTerminal, isTrue,
          reason: status);
    }
    for (final status in [
      'running',
      'cancellation_requested',
      'paused',
      'interrupted',
    ]) {
      expect(JobSummary(id: 'j', kind: 'k', status: status).isTerminal, isFalse,
          reason: status);
    }
  });

  testWidgets('an interrupted job keeps Cancel available', (tester) async {
    final source = _ServerJobSource(lines: 2, status: 'interrupted');
    await tester.pumpWidget(_jobPage(
      source,
      const JobSummary(id: 'job-int', kind: 'process', status: 'interrupted'),
    ));
    await tester.pump();
    await tester.pump();
    expect(find.byKey(const Key('job-cancel-button')), findsOneWidget);
    await tester.pumpWidget(const SizedBox());
  });

  testWidgets(
      'a failed job opened after it finished loads every output page, so its last lines show',
      (tester) async {
    // 250 events: three server pages of at most 100. The error is the last
    // line, on the third page.
    final source = _ServerJobSource(
      lines: 250,
      status: 'failed',
      error: 'process exited with code 2',
      result: {'exit_code': 2},
      lastLine: 'fatal: link error LNK2019 in pso_cache.obj',
    );
    await tester.pumpWidget(_jobPage(
      source,
      const JobSummary(id: 'job-f', kind: 'process', status: 'failed'),
    ));
    await tester.pumpAndSettle();

    expect(source.requestedAfter.take(3), [0, 100, 200]);
    expect(find.textContaining('fatal: link error LNK2019'), findsOneWidget);
    expect(find.byKey(const Key('job-output-load-more')), findsNothing);
    expect(find.textContaining('More output is available'), findsNothing);
    await tester.scrollUntilVisible(
      find.byKey(const Key('job-result-section')),
      600,
      scrollable: find.byType(Scrollable).first,
    );
    expect(find.textContaining('process exited with code 2'), findsOneWidget);
  });

  testWidgets(
      'a refresh reads a bounded number of pages, then Load more continues',
      (tester) async {
    // 450 events = five server pages; this page reads two per refresh.
    final source = _ServerJobSource(
      lines: 450,
      status: 'failed',
      error: 'process exited with code 1',
      lastLine: 'error: out of disk space',
    );
    await tester.pumpWidget(MaterialApp(
      theme: SonderTheme.dark,
      home: JobDetailPage(
        job: const JobSummary(id: 'job-big', kind: 'process', status: 'failed'),
        source: source,
        pollInterval: const Duration(seconds: 30),
        maxPagesPerRefresh: 2,
      ),
    ));
    await tester.pumpAndSettle();

    expect(source.requestedAfter, [0, 100]);
    expect(find.textContaining('error: out of disk space'), findsNothing);
    expect(find.textContaining('More output is available'), findsOneWidget);

    final loadMore = find.byKey(const Key('job-output-load-more'));
    await tester.ensureVisible(loadMore);
    await tester.pump();
    await tester.tap(loadMore);
    await tester.pumpAndSettle();
    expect(source.requestedAfter, [0, 100, 200, 300]);
    expect(find.textContaining('error: out of disk space'), findsNothing);

    await tester.ensureVisible(loadMore);
    await tester.pump();
    await tester.tap(loadMore);
    await tester.pumpAndSettle();
    expect(source.requestedAfter, [0, 100, 200, 300, 400]);
    expect(find.textContaining('error: out of disk space'), findsOneWidget);
    expect(find.byKey(const Key('job-output-load-more')), findsNothing);
    expect(find.textContaining('More output is available'), findsNothing);
  });

  testWidgets(
      'a result arriving while output remains does not stop the output from loading',
      (tester) async {
    final source = _ServerJobSource(lines: 150, status: 'running');
    await tester.pumpWidget(_jobPage(
      source,
      const JobSummary(id: 'job-r', kind: 'process', status: 'running'),
      pollInterval: const Duration(milliseconds: 500),
    ));
    await tester.pump();
    await tester.pump();
    await tester.pump();

    // The job finishes and writes its last lines between two polls.
    source.log.addAll([
      for (var i = 151; i <= 320; i++)
        {'sequence': i, 'stream': 'stdout', 'data': 'line $i\n', 'spill': null},
      {
        'sequence': 321,
        'stream': 'stderr',
        'data': 'error: tests failed (3 of 40)\n',
        'spill': null,
      },
    ]);
    source.status = 'failed';
    await tester.pump(const Duration(milliseconds: 550));
    await tester.pumpAndSettle();

    expect(find.textContaining('error: tests failed (3 of 40)'), findsOneWidget);
    expect(source.requestedAfter.last, greaterThanOrEqualTo(300));
    expect(find.textContaining('More output is available'), findsNothing);
  });

  testWidgets('Refresh renders disabled while a refresh is in flight',
      (tester) async {
    final source = _ServerJobSource(lines: 3, status: 'running');
    await tester.pumpWidget(_jobPage(
      source,
      const JobSummary(id: 'job-s', kind: 'process', status: 'running'),
    ));
    await tester.pumpAndSettle();
    IconButton refresh() => tester
        .widget<IconButton>(find.byKey(const Key('job-detail-refresh')));
    expect(refresh().onPressed, isNotNull);

    final gate = Completer<void>();
    source.streamGate = gate.future;
    await tester.tap(find.byKey(const Key('job-detail-refresh')));
    await tester.pump();
    expect(refresh().onPressed, isNull,
        reason: 'the button must show that a refresh is running');

    source.streamGate = null;
    gate.complete();
    await tester.pumpAndSettle();
    expect(refresh().onPressed, isNotNull);
    await tester.pumpWidget(const SizedBox());
  });

  testWidgets(
      'job detail at phone width with 1.5x text: no overflow, Refresh and Cancel reachable',
      (tester) async {
    tester.view.physicalSize = const Size(390, 844);
    tester.view.devicePixelRatio = 1;
    addTearDown(() {
      tester.view.resetPhysicalSize();
      tester.view.resetDevicePixelRatio();
    });
    final source = _ServerJobSource(
      lines: 40,
      status: 'running',
      kind: 'workspace_inventory',
    );
    await tester.pumpWidget(MaterialApp(
      theme: SonderTheme.dark,
      builder: (context, child) => MediaQuery(
        data: MediaQuery.of(context)
            .copyWith(textScaler: const TextScaler.linear(1.5)),
        child: child!,
      ),
      home: JobDetailPage(
        job: const JobSummary(
          id: 'job-0f3a9c2e7b1d4a5f8e6c',
          kind: 'workspace_inventory',
          status: 'running',
        ),
        source: source,
        pollInterval: const Duration(seconds: 30),
      ),
    ));
    await tester.pumpAndSettle();

    expect(tester.takeException(), isNull);
    expect(find.byKey(const Key('job-detail-refresh')).hitTestable(),
        findsOneWidget);
    expect(find.byKey(const Key('job-cancel-button')).hitTestable(),
        findsOneWidget);

    await tester.tap(find.byKey(const Key('job-cancel-button')));
    await tester.pumpAndSettle();
    expect(tester.takeException(), isNull);
    expect(find.byKey(const Key('job-cancel-confirm')).hitTestable(),
        findsOneWidget);
    await tester.tap(find.byKey(const Key('job-cancel-confirm')));
    await tester.pumpAndSettle();
    expect(tester.takeException(), isNull);
    expect(source.cancelCalls.single.$1, 'job-0f3a9c2e7b1d4a5f8e6c');
    await tester.pumpWidget(const SizedBox());
  });

  test('HttpRuntimeDataSource calls job stream, result and cancel routes',
      () async {
    final seen = <String>[];
    Map<String, dynamic>? cancelBody;
    final client = MockClient((request) async {
      seen.add('${request.method} ${request.url.path}?${request.url.query}');
      if (request.url.path == '/v1/jobs/job-1/stream') {
        return http.Response(
          jsonEncode({
            'object': 'job_output',
            'job_id': 'job-1',
            'events': [
              {'sequence': 4, 'stream': 'stdout', 'data': 'line 4\n', 'spill': null},
            ],
            'next_watermark': 4,
            'has_more': false,
            'truncated': true,
          }),
          200,
        );
      }
      if (request.url.path == '/v1/jobs/job-1/result') {
        return http.Response(
          jsonEncode({
            'object': 'job_result',
            'job_id': 'job-1',
            'status': 'completed',
            'result': {'exit_code': 0},
            'error': null,
            'job': {'job_id': 'job-1', 'kind': 'build', 'status': 'completed'},
          }),
          200,
        );
      }
      if (request.url.path == '/v1/jobs/job-1/cancel') {
        cancelBody = jsonDecode(request.body) as Map<String, dynamic>;
        return http.Response(
          jsonEncode({
            'object': 'job_cancel',
            'job': {'job_id': 'job-1', 'kind': 'build', 'status': 'cancelled'},
            'cancelled_count': 1,
          }),
          200,
        );
      }
      return http.Response('{}', 404);
    });

    await http.runWithClient(() async {
      const source = HttpRuntimeDataSource(baseUrl: 'http://127.0.0.1:11435');
      final page = await source.jobStream('job-1', after: 3, maxEvents: 50, maxBytes: 4096);
      expect(page.nextWatermark, 4);
      expect(page.truncated, isTrue);
      expect(page.events.single.data, 'line 4\n');

      final res = await source.jobResult('job-1');
      expect(res.status, 'completed');
      expect(res.result, {'exit_code': 0});

      final cancelled = await source.cancelJob('job-1', reason: 'operator stop');
      expect(cancelled?.status, 'cancelled');
      expect(cancelBody, {'reason': 'operator stop'});
      expect(seen.first, contains('/v1/jobs/job-1/stream'));
      expect(seen.first, contains('after=3'));
    }, () => client);
  });

  testWidgets('tapping a JobsList row opens JobDetailPage, polls stream and shows result',
      (tester) async {
    final source = _FakeJobSource(
      jobList: const [
        JobSummary(id: 'job-42', kind: 'compile', status: 'running'),
      ],
      streamPages: const [
        JobStreamPage(
          jobId: 'job-42',
          events: [
            JobOutputEvent(sequence: 1, stream: 'stdout', data: 'step 1 ok\n'),
          ],
          nextWatermark: 1,
          hasMore: true,
        ),
        JobStreamPage(
          jobId: 'job-42',
          events: [
            JobOutputEvent(sequence: 2, stream: 'stdout', data: 'step 2 ok\n'),
          ],
          nextWatermark: 2,
          truncated: true,
        ),
      ],
      resultReady: false,
      resultSnapshot: const JobResultSnapshot(
        jobId: 'job-42',
        status: 'completed',
        result: {'summary': 'built 12 targets'},
        job: JobSummary(id: 'job-42', kind: 'compile', status: 'completed'),
      ),
    );

    await tester.pumpWidget(MaterialApp(
      theme: SonderTheme.dark,
      home: Scaffold(
        body: ListView(
          children: [
            JobsList(
              source: source,
              now: runtimeNow,
              detailPollInterval: const Duration(milliseconds: 500),
            ),
          ],
        ),
      ),
    ));
    await tester.pumpAndSettle();

    // Expand the Jobs disclosure and tap the job row.
    await tester.tap(find.text('Recent jobs'));
    await tester.pumpAndSettle();
    await tester.tap(find.byKey(const Key('job-row-job-42')));
    await tester.pumpAndSettle();

    expect(find.byKey(const Key('job-detail-page')), findsOneWidget);
    expect(find.textContaining('step 1 ok'), findsOneWidget);
    // The first page said has_more, so the same refresh read the next one.
    expect(source.requestedAfter, [0, 1]);
    expect(find.textContaining('step 2 ok'), findsOneWidget);

    // Mark result ready before next poll tick.
    source.resultReady = true;
    await tester.pump(const Duration(milliseconds: 550));
    await tester.pumpAndSettle();

    // The poll reads output, sees the result, then reads output once more
    // for lines written between those two requests.
    expect(source.requestedAfter, [0, 1, 2, 2]);
    expect(find.textContaining('built 12 targets'), findsOneWidget);
    expect(find.byKey(const Key('job-cancel-button')), findsNothing);
  });

  testWidgets('Cancel button asks for confirmation before posting cancel',
      (tester) async {
    final source = _FakeJobSource(
      streamPages: const [
        JobStreamPage(jobId: 'job-99', nextWatermark: 0),
      ],
      resultReady: false,
    );

    await tester.pumpWidget(MaterialApp(
      theme: SonderTheme.dark,
      home: JobDetailPage(
        job: const JobSummary(id: 'job-99', kind: 'build', status: 'running'),
        source: source,
        pollInterval: const Duration(seconds: 30),
      ),
    ));
    await tester.pumpAndSettle();

    expect(find.byKey(const Key('job-cancel-button')), findsOneWidget);
    await tester.tap(find.byKey(const Key('job-cancel-button')));
    await tester.pumpAndSettle();

    expect(find.byKey(const Key('job-cancel-dialog')), findsOneWidget);
    expect(source.cancelCalls, isEmpty);

    await tester.tap(find.byKey(const Key('job-cancel-confirm')));
    await tester.pumpAndSettle();

    expect(source.cancelCalls.length, 1);
    expect(source.cancelCalls.single.$1, 'job-99');
    expect(source.cancelCalls.single.$2, isNotEmpty);
    expect(find.byKey(const Key('job-cancel-button')), findsNothing);
  });
}
