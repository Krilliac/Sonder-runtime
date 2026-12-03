import 'dart:async';
import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:sonder_runtime/api.dart';
import 'package:sonder_runtime/runtime/fanout_detail.dart';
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
    Duration? timeout,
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

/// `GET /v1/fanout/<id>` as `build_receipt` writes it
/// (sonder_runtime/adapters/fanout_receipt.py), with the `admission` record
/// from sonder_runtime/domain/fanout_admission.py. [answered], [failed],
/// [unknown], [running] and [pending] are model names per slot state.
Map<String, dynamic> serverFanoutReceipt({
  String runId = 'fan-42',
  required String status,
  List<String> answered = const [],
  List<String> failed = const [],
  List<String> unknown = const [],
  List<String> running = const [],
  List<String> pending = const [],
  bool cloudOptIn = false,
  int requestTimeoutS = 45,
}) {
  final selected = [...answered, ...failed, ...unknown, ...running, ...pending]
    ..sort();
  final cloud = selected.where((m) => m.endsWith(':cloud')).toList();
  final local = selected.length - cloud.length;
  const cloudWorkers = 2;
  final wallSeconds =
      requestTimeoutS * (local + (cloud.length / cloudWorkers).ceil());
  Map<String, dynamic> tokens(String model) => {
        'requested_model': model,
        'served_model': model,
        'tokens_in': 120,
        'tokens_out': 48,
        'token_source': 'provider',
      };
  Map<String, dynamic> usage(String answer) => {
        'answer_chars': answer.length,
        'stored_answer_chars': answer.length,
        'answer_truncation_known': true,
        'answer_truncated': false,
        'thinking_chars': 0,
        'done_reason': 'stop',
      };
  return {
    'run_id': runId,
    'status': status,
    'scope': cloud.isEmpty ? 'local' : 'all',
    'selection_profile': null,
    'models_selected': selected.length,
    'models_answered': answered.length,
    'models_failed': failed.length,
    'models_unknown': unknown.length,
    'models_pending': pending.length,
    'models_running': running.length,
    'models_skipped': 0,
    'skipped': <dynamic>[],
    'resident_before': <String>[],
    'resident_snapshot_known': true,
    'total_elapsed_ms': 61250,
    'cloud_workers': cloudWorkers,
    'usage': {
      'answer_chars': answered.length * 20,
      'stored_answer_chars': answered.length * 20,
      'answer_chars_known_models': answered.length,
      'thinking_chars': 0,
      'models_with_observed_thinking': 0,
      'tokens_in_provider': answered.length * 120,
      'tokens_out_provider': answered.length * 48,
      'tokens_in_estimated': 0,
      'tokens_out_estimated': 0,
      'rows_with_estimated_tokens': 0,
      'rows_with_unknown_tokens': 0,
    },
    'admission': {
      'selected_models': selected,
      'targets': {
        'total': selected.length,
        'local': local,
        'cloud': cloud.length,
      },
      'execution': {
        'num_predict': 512,
        'requested_num_predict': 512,
        'request_timeout_s': requestTimeoutS,
        'local_concurrency': 1,
        'cloud_concurrency': cloudWorkers,
      },
      'upper_bounds': {
        'initial_request_attempts_total': selected.length,
        'initial_cloud_request_attempts': cloud.length,
        'scheduled_request_phase_wall_ms': wallSeconds * 1000,
        'excludes': [
          'catalog discovery',
          'queue or lease wait',
          'model load or unload',
          'provider retry or throttle beyond a request timeout',
          'explicit later resume attempts',
        ],
      },
      'cost': {
        'provider_pricing': 'not_estimated',
        'reason': 'the runtime has no trustworthy provider price schedule',
      },
      'privacy': {
        'cloud_opt_in': cloudOptIn,
        'cloud_targets': cloud,
        'prompt_leaves_machine': cloud.isNotEmpty,
        'notice': cloud.isNotEmpty
            ? 'selected cloud targets receive the prompt; cloud calls require explicit operator opt-in'
            : 'no selected cloud target receives the prompt',
      },
    },
    'answers': [
      for (final model in answered)
        {
          'model': model,
          'answer': 'Answer from $model.',
          'elapsed_ms': 900,
          ...tokens(model),
          ...usage('Answer from $model.'),
        },
    ],
    'failures': [
      for (final model in failed)
        {
          'model': model,
          'error': 'request timed out after ${requestTimeoutS}s',
          'elapsed_ms': requestTimeoutS * 1000,
          'status': 'failed',
          'failure_class': 'timeout',
          ...tokens(model),
          ...usage(''),
        },
      for (final model in unknown)
        {
          'model': model,
          'error': 'worker lease expired before the request outcome was recorded',
          'elapsed_ms': 0,
          'status': 'unknown',
          'failure_class': null,
          ...tokens(model),
          ...usage(''),
        },
    ],
    'progress': <String, dynamic>{},
  };
}

/// What a caller sees when its own deadline passes before the server
/// answers: [HttpRuntimeDataSource] wraps the transport's
/// [TimeoutException] in a [SonderException] with no HTTP status.
SonderException _clientTimeout(String what, Duration after) => SonderException(
      'Could not $what fanout run: the server did not answer in time.',
      cause: TimeoutException('request timed out', after),
    );

/// A fanout source driven by server-shaped receipts, recording the
/// Idempotency-Key and deadline of every follow-up action.
class _ScriptedFanoutSource extends FakeRuntimeData
    implements FanoutDetailDataSource {
  Map<String, dynamic> receiptJson;
  int receiptReads = 0;
  final List<(String, String?)> synthCalls = [];
  final List<(bool, bool, String?, Duration?)> resumeCalls = [];

  /// One entry per synthesize call, consumed in order; when it runs out the
  /// call succeeds with the server's response shape.
  final List<Future<FanoutSynthesis> Function()> synthScript = [];

  /// Same for resume; when it runs out the call returns the current receipt.
  final List<Future<FanoutReceipt> Function()> resumeScript = [];

  _ScriptedFanoutSource(this.receiptJson);

  FanoutSynthesis synthesisOk(String model) => FanoutSynthesis.fromJson({
        'run_id': receiptJson['run_id'],
        'synth_model': model.isEmpty ? 'sonder:latest' : model,
        'answer': 'Merged consensus answer.',
        'provenance': {
          'source_count': (receiptJson['answers'] as List).length,
          'source_previews': <dynamic>[],
        },
      });

  @override
  Future<FanoutReceipt> fanoutReceipt(String runId) async {
    receiptReads++;
    return FanoutReceipt.fromJson(receiptJson);
  }

  @override
  Future<FanoutReceipt> cancelFanout(String runId,
      {String? idempotencyKey}) async {
    receiptJson = {...receiptJson, 'status': 'cancelling'};
    return FanoutReceipt.fromJson(receiptJson);
  }

  @override
  Future<FanoutReceipt> resumeFanout(
    String runId, {
    bool includeFailed = false,
    bool retryUnknown = false,
    String? idempotencyKey,
    Duration? timeout,
  }) {
    resumeCalls.add((includeFailed, retryUnknown, idempotencyKey, timeout));
    if (resumeScript.isNotEmpty) return resumeScript.removeAt(0)();
    return Future.value(FanoutReceipt.fromJson(receiptJson));
  }

  @override
  Future<FanoutSynthesis> synthesizeFanout(
    String runId, {
    String synthModel = '',
    String? idempotencyKey,
  }) {
    synthCalls.add((synthModel, idempotencyKey));
    if (synthScript.isNotEmpty) return synthScript.removeAt(0)();
    return Future.value(synthesisOk(synthModel));
  }
}

Widget _fanoutPage(_ScriptedFanoutSource source) => MaterialApp(
      theme: SonderTheme.dark,
      home: FanoutDetailPage(
        run: FanoutSummary(
          id: source.receiptJson['run_id'] as String,
          status: source.receiptJson['status'] as String,
        ),
        source: source,
      ),
    );

Future<void> _tapVisible(WidgetTester tester, Key key) async {
  await tester.ensureVisible(find.byKey(key));
  await tester.pump();
  await tester.tap(find.byKey(key));
}

void main() {
  testWidgets('synthesize and resume wait as long as the server works, not 20 s',
      (tester) async {
    // The server answers both synchronously: synthesis after up to
    // FANOUT_SYNTHESIS_TIMEOUT_SECONDS (120), resume once every resumed
    // model has finished or hit its own request timeout.
    final client = MockClient((request) async {
      await Future<void>.delayed(const Duration(seconds: 100));
      if (request.url.path.endsWith('/synthesize')) {
        return http.Response(
          jsonEncode({
            'run_id': 'fan-42',
            'synth_model': 'sonder:latest',
            'answer': 'Merged consensus answer.',
            'provenance': {'source_count': 2, 'source_previews': []},
          }),
          200,
        );
      }
      return http.Response(
        jsonEncode(serverFanoutReceipt(
          status: 'completed',
          answered: ['alpha:7b', 'beta:14b', 'gamma:32b'],
        )),
        200,
      );
    });
    // testWidgets runs on a fake clock, so the 100 s below cost no real time.
    await http.runWithClient(() async {
      const source = HttpRuntimeDataSource(baseUrl: 'http://127.0.0.1:11435');
      FanoutSynthesis? synthesis;
      Object? synthError;
      unawaited(source
          .synthesizeFanout('fan-42')
          .then<void>((v) => synthesis = v,
              onError: (Object e) => synthError = e));
      FanoutReceipt? resumed;
      Object? resumeError;
      unawaited(source
          .resumeFanout('fan-42', includeFailed: true)
          .then<void>((v) => resumed = v,
              onError: (Object e) => resumeError = e));
      await tester.pump(const Duration(seconds: 101));
      await tester.pump();
      expect(synthError, isNull,
          reason: synthError is SonderException
              ? (synthError! as SonderException).message
              : '$synthError');
      expect(synthesis?.answer, 'Merged consensus answer.');
      expect(resumeError, isNull,
          reason: resumeError is SonderException
              ? (resumeError! as SonderException).message
              : '$resumeError');
      expect(resumed?.status, 'completed');
    }, () => client);
  });

  testWidgets(
      'resume gives up at the caller\'s deadline and sends the caller\'s Idempotency-Key',
      (tester) async {
    final keys = <String?>[];
    final client = MockClient((request) async {
      keys.add(request.headers['Idempotency-Key']);
      await Future<void>.delayed(const Duration(seconds: 100));
      return http.Response(
        jsonEncode(serverFanoutReceipt(
          status: 'completed',
          answered: ['alpha:7b'],
        )),
        200,
      );
    });
    await http.runWithClient(() async {
      const source = HttpRuntimeDataSource(baseUrl: 'http://127.0.0.1:11435');
      Object? error;
      unawaited(source
          .resumeFanout(
            'fan-42',
            idempotencyKey: 'fanout-resume-fixed-key',
            timeout: const Duration(seconds: 30),
          )
          .then<void>((_) {}, onError: (Object e) => error = e));
      await tester.pump(const Duration(seconds: 29));
      expect(error, isNull);
      await tester.pump(const Duration(seconds: 2));
      expect(
        error,
        isA<SonderException>()
            .having((e) => e.httpStatus, 'httpStatus', isNull)
            .having((e) => e.cause, 'cause', isA<TimeoutException>()),
      );
      expect(keys, ['fanout-resume-fixed-key']);
      // Let the mock's pending reply drain before the test ends.
      await tester.pump(const Duration(seconds: 100));
    }, () => client);
  });

  test('a receipt sets the resume deadline from the server\'s own bound', () {
    // Three local models at 90 s each: 270 s scheduled, plus slack.
    final bounded = FanoutReceipt.fromJson(serverFanoutReceipt(
      status: 'partial',
      answered: ['alpha:7b', 'beta:14b'],
      failed: ['gamma:32b'],
      requestTimeoutS: 90,
    ));
    expect(bounded.requestTimeoutSeconds, 90);
    expect(bounded.scheduledWallMs, 270000);
    expect(bounded.resumeDeadline, const Duration(seconds: 330));
    expect(bounded.mayDispatchToCloud, isFalse);

    // A receipt without an admission record gets the generous fallback.
    final bare = FanoutReceipt.fromJson(const {
      'run_id': 'fan-old',
      'status': 'partial',
      'models_selected': 2,
    });
    expect(bare.resumeDeadline, fanoutResumeFallbackTimeout);

    // Never shorter than a single synthesis, never unbounded.
    final quick = FanoutReceipt.fromJson(serverFanoutReceipt(
      status: 'partial',
      failed: ['alpha:7b'],
      requestTimeoutS: 5,
    ));
    expect(quick.resumeDeadline, fanoutSynthesisTimeout);
    final huge = FanoutReceipt.fromJson({
      ...serverFanoutReceipt(status: 'partial', failed: ['alpha:7b']),
      'admission': {
        'upper_bounds': {'scheduled_request_phase_wall_ms': 36000000},
      },
    });
    expect(huge.resumeDeadline, const Duration(minutes: 30));

    // Cloud targets only count when the run was created with cloud allowed.
    final cloudOff = FanoutReceipt.fromJson(serverFanoutReceipt(
      status: 'partial',
      answered: ['alpha:7b'],
      failed: ['kimi-k3:cloud'],
    ));
    expect(cloudOff.cloudTargets, ['kimi-k3:cloud']);
    expect(cloudOff.mayDispatchToCloud, isFalse);
  });

  test('cancelling is an active fanout status (server: ACTIVE_RUNS)', () {
    final receipt = FanoutReceipt.fromJson(serverFanoutReceipt(
      status: 'cancelling',
      answered: ['alpha:7b'],
      failed: ['beta:14b'],
    ));
    expect(receipt.isActive, isTrue);
    for (final status in ['queued', 'running']) {
      expect(
        FanoutReceipt.fromJson(
                serverFanoutReceipt(status: status, pending: ['alpha:7b']))
            .isActive,
        isTrue,
        reason: status,
      );
    }
    expect(
      FanoutReceipt.fromJson(
              serverFanoutReceipt(status: 'completed', answered: ['alpha:7b']))
          .isActive,
      isFalse,
    );
  });

  testWidgets('Resume is hidden while the server is cancelling the run',
      (tester) async {
    final source = _ScriptedFanoutSource(serverFanoutReceipt(
      status: 'cancelling',
      answered: ['alpha:7b'],
      failed: ['beta:14b'],
    ));
    await tester.pumpWidget(_fanoutPage(source));
    await tester.pumpAndSettle();
    expect(find.byKey(const Key('fanout-resume-button')), findsNothing);
  });

  testWidgets('Synthesize shows a long-running state while the server works',
      (tester) async {
    final source = _ScriptedFanoutSource(serverFanoutReceipt(
      status: 'completed',
      answered: ['alpha:7b', 'beta:14b'],
    ));
    final reply = Completer<FanoutSynthesis>();
    source.synthScript.add(() => reply.future);
    await tester.pumpWidget(_fanoutPage(source));
    await tester.pumpAndSettle();

    await _tapVisible(tester, const Key('fanout-synth-button'));
    await tester.pumpAndSettle();
    await tester.tap(find.byKey(const Key('fanout-synth-confirm')));
    await tester.pump();
    await tester.pump(const Duration(milliseconds: 400));

    expect(find.byKey(const Key('fanout-action-progress')), findsOneWidget);
    expect(find.textContaining('this can take up to 2 minutes'), findsOneWidget);

    reply.complete(source.synthesisOk(''));
    await tester.pumpAndSettle();
    expect(find.byKey(const Key('fanout-action-progress')), findsNothing);
    expect(find.textContaining('Merged consensus answer.'), findsOneWidget);
  });

  testWidgets(
      'a synthesis the client stops waiting for is not declared failed, and a retry reuses the Idempotency-Key',
      (tester) async {
    final source = _ScriptedFanoutSource(serverFanoutReceipt(
      status: 'completed',
      answered: ['alpha:7b', 'beta:14b'],
    ));
    source.synthScript.add(
        () async => throw _clientTimeout('synthesize', const Duration(seconds: 130)));
    await tester.pumpWidget(_fanoutPage(source));
    await tester.pumpAndSettle();
    final readsBefore = source.receiptReads;

    Future<void> synthesize(String model) async {
      await _tapVisible(tester, const Key('fanout-synth-button'));
      await tester.pumpAndSettle();
      await tester.enterText(find.byKey(const Key('fanout-synth-model')), model);
      await tester.tap(find.byKey(const Key('fanout-synth-confirm')));
      await tester.pumpAndSettle();
    }

    await synthesize('qwen:14b');

    // The run's real state was re-read, and the page does not say "failed".
    expect(source.receiptReads, greaterThan(readsBefore));
    expect(find.byKey(const Key('fanout-action-error')), findsNothing);
    expect(find.byKey(const Key('fanout-action-pending')), findsOneWidget);
    expect(find.textContaining('2/2 answered'), findsWidgets);

    // Same action again: same key, so the server joins or replays the first
    // request instead of starting a second generation.
    await synthesize('qwen:14b');
    expect(source.synthCalls.length, 2);
    expect(source.synthCalls[0].$2, isNotNull);
    expect(source.synthCalls[0].$2, isNotEmpty);
    expect(source.synthCalls[1].$2, source.synthCalls[0].$2);
    expect(find.textContaining('Merged consensus answer.'), findsOneWidget);
    expect(find.byKey(const Key('fanout-action-pending')), findsNothing);

    // A new synthesis after that one finished is a new action.
    await synthesize('qwen:14b');
    expect(source.synthCalls[2].$2, isNot(source.synthCalls[0].$2));

    // So is a different model: the server binds the key to the payload.
    await synthesize('code');
    expect(source.synthCalls[3].$2, isNot(source.synthCalls[2].$2));
  });

  testWidgets('a definitive server error is shown and its key is not reused',
      (tester) async {
    final source = _ScriptedFanoutSource(serverFanoutReceipt(
      status: 'completed',
      answered: ['alpha:7b', 'beta:14b'],
    ));
    // fanout.py maps a ModelCallError of kind "timeout" to 504 with its detail.
    source.synthScript.add(() async => throw SonderException(
          'local synthesis model timed out',
          httpStatus: 504,
          type: 'server_error',
          retryAfterSeconds: 1,
        ));
    await tester.pumpWidget(_fanoutPage(source));
    await tester.pumpAndSettle();

    for (var i = 0; i < 2; i++) {
      await _tapVisible(tester, const Key('fanout-synth-button'));
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(const Key('fanout-synth-confirm')));
      await tester.pumpAndSettle();
      if (i == 0) {
        expect(find.byKey(const Key('fanout-action-error')), findsOneWidget);
        expect(find.textContaining('local synthesis model timed out'),
            findsOneWidget);
      }
    }
    expect(source.synthCalls[0].$2, isNotNull);
    expect(source.synthCalls[1].$2, isNot(source.synthCalls[0].$2));
  });

  testWidgets(
      'a resume the client stops waiting for reports the run\'s real state, with a deadline from the receipt',
      (tester) async {
    final source = _ScriptedFanoutSource(serverFanoutReceipt(
      status: 'partial',
      answered: ['alpha:7b', 'beta:14b'],
      failed: ['gamma:32b'],
      requestTimeoutS: 90,
    ));
    source.resumeScript.add(() async {
      // The server is still running the resumed model when the client gives up.
      source.receiptJson = serverFanoutReceipt(
        status: 'running',
        answered: ['alpha:7b', 'beta:14b'],
        running: ['gamma:32b'],
        requestTimeoutS: 90,
      );
      throw _clientTimeout('resume', const Duration(seconds: 330));
    });
    await tester.pumpWidget(_fanoutPage(source));
    await tester.pumpAndSettle();
    final readsBefore = source.receiptReads;

    await _tapVisible(tester, const Key('fanout-resume-button'));
    await tester.pumpAndSettle();
    await tester.tap(find.byKey(const Key('fanout-resume-confirm')));
    await tester.pumpAndSettle();

    // Three local models at 90 s each is the server's own upper bound
    // (admission.upper_bounds.scheduled_request_phase_wall_ms = 270 s); the
    // client waits longer than that, never the 20 s panel default.
    final call = source.resumeCalls.single;
    expect(call.$1, isTrue);
    expect(call.$3, isNotEmpty);
    expect(call.$4, isNotNull);
    expect(call.$4!, greaterThan(const Duration(seconds: 270)));

    expect(source.receiptReads, greaterThan(readsBefore));
    expect(find.byKey(const Key('fanout-action-error')), findsNothing);
    expect(find.byKey(const Key('fanout-action-pending')), findsOneWidget);
    expect(find.textContaining('still running on the server'), findsOneWidget);
    // The receipt is live again: Cancel is offered, Resume is not.
    expect(find.byKey(const Key('fanout-cancel-button')), findsOneWidget);
    expect(find.byKey(const Key('fanout-resume-button')), findsNothing);
  });

  testWidgets('Resume confirm says when resuming may dispatch to cloud models',
      (tester) async {
    final cloud = _ScriptedFanoutSource(serverFanoutReceipt(
      status: 'partial',
      answered: ['alpha:7b'],
      failed: ['kimi-k3:cloud'],
      cloudOptIn: true,
    ));
    await tester.pumpWidget(_fanoutPage(cloud));
    await tester.pumpAndSettle();
    await _tapVisible(tester, const Key('fanout-resume-button'));
    await tester.pumpAndSettle();
    expect(find.byKey(const Key('fanout-resume-cloud-notice')), findsOneWidget);
    expect(find.textContaining('may send the prompt to cloud models'),
        findsOneWidget);
    expect(find.textContaining('kimi-k3:cloud'), findsWidgets);
    await tester.tap(find.text('Cancel'));
    await tester.pumpAndSettle();

    final local = _ScriptedFanoutSource(serverFanoutReceipt(
      status: 'partial',
      answered: ['alpha:7b'],
      failed: ['beta:14b'],
    ));
    await tester.pumpWidget(MaterialApp(
      key: UniqueKey(),
      theme: SonderTheme.dark,
      home: FanoutDetailPage(
        run: const FanoutSummary(id: 'fan-42', status: 'partial'),
        source: local,
      ),
    ));
    await tester.pumpAndSettle();
    await _tapVisible(tester, const Key('fanout-resume-button'));
    await tester.pumpAndSettle();
    expect(find.byKey(const Key('fanout-resume-dialog')), findsOneWidget);
    expect(find.byKey(const Key('fanout-resume-cloud-notice')), findsNothing);
  });

  testWidgets(
      'fanout detail at phone width with 1.5x text: no overflow, actions reachable',
      (tester) async {
    tester.view.physicalSize = const Size(390, 844);
    tester.view.devicePixelRatio = 1;
    addTearDown(() {
      tester.view.resetPhysicalSize();
      tester.view.resetDevicePixelRatio();
    });
    final source = _ScriptedFanoutSource(serverFanoutReceipt(
      status: 'partial',
      answered: ['alpha:7b', 'qwen2.5-coder:32b-instruct-q4_K_M'],
      failed: ['kimi-k3:cloud'],
      unknown: ['gamma:32b'],
      cloudOptIn: true,
    ));
    await tester.pumpWidget(MaterialApp(
      theme: SonderTheme.dark,
      builder: (context, child) => MediaQuery(
        data: MediaQuery.of(context)
            .copyWith(textScaler: const TextScaler.linear(1.5)),
        child: child!,
      ),
      home: FanoutDetailPage(
        run: const FanoutSummary(id: 'fan-42', status: 'partial'),
        source: source,
      ),
    ));
    await tester.pumpAndSettle();
    expect(tester.takeException(), isNull);

    for (final key in const [
      Key('fanout-resume-button'),
      Key('fanout-synth-button'),
    ]) {
      await tester.ensureVisible(find.byKey(key));
      await tester.pump();
      expect(find.byKey(key).hitTestable(), findsOneWidget);
    }
    expect(find.byKey(const Key('fanout-detail-refresh')).hitTestable(),
        findsOneWidget);

    // Both dialogs fit and their primary action can be tapped.
    await _tapVisible(tester, const Key('fanout-resume-button'));
    await tester.pumpAndSettle();
    expect(tester.takeException(), isNull);
    await tester.ensureVisible(find.byKey(const Key('fanout-resume-confirm')));
    expect(find.byKey(const Key('fanout-resume-confirm')).hitTestable(),
        findsOneWidget);
    await tester.tap(find.byKey(const Key('fanout-resume-confirm')));
    await tester.pumpAndSettle();
    expect(tester.takeException(), isNull);
    expect(source.resumeCalls.length, 1);

    await tester.ensureVisible(find.byKey(const Key('fanout-synth-button')));
    await tester.pump();
    await tester.tap(find.byKey(const Key('fanout-synth-button')));
    await tester.pumpAndSettle();
    expect(tester.takeException(), isNull);
    expect(find.byKey(const Key('fanout-synth-confirm')).hitTestable(),
        findsOneWidget);
    await tester.tap(find.byKey(const Key('fanout-synth-confirm')));
    await tester.pumpAndSettle();
    expect(tester.takeException(), isNull);
    expect(source.synthCalls.length, 1);

    // Scrolling the whole page raises no layout error either.
    await tester.drag(find.byType(ListView).first, const Offset(0, -2000));
    await tester.pumpAndSettle();
    expect(tester.takeException(), isNull);
  });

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

  testWidgets(
      'Cancel on a running row with a detail source cancels without '
      'opening the detail page', (tester) async {
    final source = _FakeFanoutSource(
      fanoutList: const [
        FanoutSummary(
          id: 'fan-run',
          status: 'running',
          selected: 3,
          answered: 1,
          running: 2,
        ),
      ],
      receipt: const FanoutReceipt(
        runId: 'fan-run',
        status: 'running',
        selected: 3,
        answered: 1,
        failed: 0,
        answers: [
          FanoutAnswer(model: 'alpha:7b', answer: 'Alpha says yes.', elapsedMs: 420),
        ],
        failures: [],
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

    // Both sides of the row: the tappable row with its chevron, and Cancel.
    final row = find.byKey(const Key('fanout-row-fan-run'));
    final cancel = find.byKey(const Key('fanout-cancel-fan-run'));
    expect(row, findsOneWidget);
    expect(cancel, findsOneWidget);
    expect(find.descendant(of: row, matching: cancel), findsOneWidget);
    expect(
      find.descendant(of: row, matching: find.byIcon(Icons.chevron_right)),
      findsOneWidget,
    );

    // Cancel sits inside the row's InkWell; its tap must not navigate.
    await tester.tap(cancel);
    await tester.pumpAndSettle();
    expect(find.byKey(const Key('fanout-detail-page')), findsNothing);
    expect(find.text('Cancel this fanout run?'), findsOneWidget);

    await tester.tap(find.byKey(const Key('fanout-cancel-confirm')));
    await tester.pumpAndSettle();
    expect(source.cancelledIds, ['fan-run']);
    expect(find.byKey(const Key('fanout-detail-page')), findsNothing);

    // The rest of the row still opens the detail page.
    await tester.tap(find.text('fan-run'));
    await tester.pumpAndSettle();
    expect(find.byKey(const Key('fanout-detail-page')), findsOneWidget);
  });
}
