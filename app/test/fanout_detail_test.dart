import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:sonder_runtime/runtime/jobs_panel.dart';
import 'package:sonder_runtime/runtime/runtime_data.dart';
import 'package:sonder_runtime/theme.dart';

import 'runtime_fixtures.dart';

class _FakeFanoutSource extends FakeRuntimeData
    implements FanoutDetailDataSource {
  FanoutReceipt receipt;
  final List<String> cancelledIds = [];
  final List<(String, bool, bool)> resumedCalls = [];
  final List<(String, String)> synthCalls = [];

  _FakeFanoutSource({
    super.fanoutList,
    required this.receipt,
  });

  @override
  Future<FanoutReceipt> fanoutReceipt(String runId) async => receipt;

  @override
  Future<FanoutReceipt> cancelFanout(String runId,
      {String? idempotencyKey}) async {
    cancelledIds.add(runId);
    receipt = FanoutReceipt(
      runId: runId,
      status: 'cancelled',
      selected: receipt.selected,
      answered: receipt.answered,
      failed: receipt.failed,
      answers: receipt.answers,
      failures: receipt.failures,
    );
    return receipt;
  }

  @override
  Future<FanoutReceipt> resumeFanout(
    String runId, {
    bool includeFailed = false,
    bool retryUnknown = false,
    String? idempotencyKey,
  }) async {
    resumedCalls.add((runId, includeFailed, retryUnknown));
    receipt = FanoutReceipt(
      runId: runId,
      status: 'running',
      selected: receipt.selected,
      answered: receipt.answered,
      running: 1,
      answers: receipt.answers,
    );
    return receipt;
  }

  @override
  Future<FanoutSynthesis> synthesizeFanout(
    String runId, {
    String synthModel = '',
    String? idempotencyKey,
  }) async {
    synthCalls.add((runId, synthModel));
    return FanoutSynthesis(
      runId: runId,
      synthModel: synthModel.isEmpty ? 'sonder:latest' : synthModel,
      answer: 'Merged consensus answer.',
      sourceCount: receipt.answers.length,
    );
  }
}

void main() {
  test('HttpRuntimeDataSource calls fanout get, cancel, resume and synthesize with Idempotency-Key',
      () async {
    final recorded = <(String, String, String?, Map<String, dynamic>?)>[];
    final client = MockClient((request) async {
      final body = request.method == 'POST'
          ? jsonDecode(request.body) as Map<String, dynamic>
          : null;
      recorded.add((
        request.method,
        request.url.path,
        request.headers['Idempotency-Key'],
        body,
      ));
      if (request.url.path == '/v1/fanout/fan-1/synthesize') {
        return http.Response(
          jsonEncode({
            'run_id': 'fan-1',
            'synth_model': 'qwen:14b',
            'answer': 'Combined answer',
            'provenance': {'source_count': 2, 'source_previews': []},
          }),
          200,
        );
      }
      return http.Response(
        jsonEncode({
          'run_id': 'fan-1',
          'status': request.url.path.endsWith('/cancel')
              ? 'cancelled'
              : request.url.path.endsWith('/resume')
                  ? 'running'
                  : 'completed',
          'scope': 'local',
          'models_selected': 2,
          'models_answered': 2,
          'models_failed': 0,
          'models_unknown': 0,
          'models_pending': 0,
          'models_running': 0,
          'models_skipped': 0,
          'total_elapsed_ms': 1250,
          'answers': [
            {
              'model': 'model-a',
              'answer': 'Answer A',
              'elapsed_ms': 600,
              'tokens_in': 20,
              'tokens_out': 40,
            },
            {
              'model': 'model-b',
              'answer': 'Answer B',
              'elapsed_ms': 800,
            },
          ],
          'failures': [],
          'skipped': [],
        }),
        200,
      );
    });

    await http.runWithClient(() async {
      const source = HttpRuntimeDataSource(baseUrl: 'http://127.0.0.1:11435');
      final receipt = await source.fanoutReceipt('fan-1');
      expect(receipt.runId, 'fan-1');
      expect(receipt.answers.length, 2);
      expect(receipt.answers.first.model, 'model-a');

      final cancelled = await source.cancelFanout('fan-1');
      expect(cancelled.status, 'cancelled');
      expect(recorded.last.$2, '/v1/fanout/fan-1/cancel');
      expect(recorded.last.$3, isNotEmpty);

      final resumed = await source.resumeFanout(
        'fan-1',
        includeFailed: true,
        retryUnknown: false,
      );
      expect(resumed.status, 'running');
      expect(recorded.last.$2, '/v1/fanout/fan-1/resume');
      expect(recorded.last.$3, isNotEmpty);
      expect(recorded.last.$4, {'include_failed': true, 'retry_unknown': false});

      final synth = await source.synthesizeFanout('fan-1', synthModel: 'qwen:14b');
      expect(synth.synthModel, 'qwen:14b');
      expect(synth.answer, 'Combined answer');
      expect(synth.sourceCount, 2);
      expect(recorded.last.$2, '/v1/fanout/fan-1/synthesize');
      expect(recorded.last.$3, isNotEmpty);
      expect(recorded.last.$4, {'synth_model': 'qwen:14b'});
    }, () => client);
  });

  testWidgets('tapping a FanoutList row opens comparison view with Resume and Synthesize',
      (tester) async {
    tester.view.physicalSize = const Size(1280, 1000);
    tester.view.devicePixelRatio = 1;
    addTearDown(() {
      tester.view.resetPhysicalSize();
      tester.view.resetDevicePixelRatio();
    });

    final source = _FakeFanoutSource(
      fanoutList: const [
        FanoutSummary(
          id: 'fan-42',
          status: 'partial',
          selected: 3,
          answered: 2,
          failed: 1,
        ),
      ],
      receipt: const FanoutReceipt(
        runId: 'fan-42',
        status: 'partial',
        selected: 3,
        answered: 2,
        failed: 1,
        answers: [
          FanoutAnswer(model: 'alpha:7b', answer: 'Alpha says yes.', elapsedMs: 420),
          FanoutAnswer(model: 'beta:14b', answer: 'Beta says maybe.', elapsedMs: 910),
        ],
        failures: [
          FanoutFailure(
            model: 'gamma:32b',
            error: 'timeout after 30s',
            status: 'failed',
            failureClass: 'timeout',
          ),
        ],
      ),
    );

    await tester.pumpWidget(MaterialApp(
      theme: SonderTheme.dark,
      home: Scaffold(
        body: ListView(children: [FanoutList(source: source)]),
      ),
    ));
    await tester.pumpAndSettle();

    await tester.tap(find.text('Recent fanout runs'));
    await tester.pumpAndSettle();
    await tester.tap(find.byKey(const Key('fanout-row-fan-42')));
    await tester.pumpAndSettle();

    expect(find.byKey(const Key('fanout-detail-page')), findsOneWidget);
    expect(find.byKey(const Key('fanout-comparison')), findsOneWidget);
    expect(find.textContaining('Alpha says yes.'), findsOneWidget);
    expect(find.textContaining('Beta says maybe.'), findsOneWidget);
    expect(find.textContaining('timeout after 30s'), findsOneWidget);

    // Synthesize with a chosen model.
    await tester.tap(find.byKey(const Key('fanout-synth-button')));
    await tester.pumpAndSettle();
    await tester.enterText(find.byKey(const Key('fanout-synth-model')), 'code');
    await tester.tap(find.byKey(const Key('fanout-synth-confirm')));
    await tester.pumpAndSettle();

    expect(source.synthCalls, [('fan-42', 'code')]);
    expect(find.byKey(const Key('fanout-synthesis-section')), findsOneWidget);
    expect(find.textContaining('Merged consensus answer.'), findsOneWidget);

    // Resume with default options (include_failed=true because failed > 0).
    await tester.tap(find.byKey(const Key('fanout-resume-button')));
    await tester.pumpAndSettle();
    await tester.tap(find.byKey(const Key('fanout-resume-confirm')));
    await tester.pumpAndSettle();

    expect(source.resumedCalls, [('fan-42', true, false)]);
    // Now running -> Cancel button appears.
    expect(find.byKey(const Key('fanout-cancel-button')), findsOneWidget);

    await tester.tap(find.byKey(const Key('fanout-cancel-button')));
    await tester.pumpAndSettle();
    await tester.tap(find.byKey(const Key('fanout-cancel-confirm')));
    await tester.pumpAndSettle();

    expect(source.cancelledIds, ['fan-42']);
  });
}
