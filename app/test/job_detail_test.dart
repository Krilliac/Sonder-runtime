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

void main() {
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
    expect(source.requestedAfter, [0]);

    // Mark result ready before next poll tick.
    source.resultReady = true;
    await tester.pump(const Duration(milliseconds: 550));
    await tester.pumpAndSettle();

    expect(source.requestedAfter, [0, 1]);
    expect(find.textContaining('step 2 ok'), findsOneWidget);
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
