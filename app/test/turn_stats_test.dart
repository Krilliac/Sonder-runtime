import 'dart:async';
import 'dart:convert';
import 'dart:io' show SocketException;

import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:shared_preferences/shared_preferences.dart';
import 'package:sonder_runtime/api.dart';
import 'package:sonder_runtime/chat/backend.dart';
import 'package:sonder_runtime/chat/controller.dart';
import 'package:sonder_runtime/chat/turn_stats.dart';
import 'package:sonder_runtime/chat_store.dart';
import 'package:sonder_runtime/models.dart';

import 'chat_fakes.dart';
import 'fixtures/server_fixtures.dart';

const _user = ChatMessage(role: Role.user, content: 'test');
const _prefill = {
  'seq': 1,
  'prompt_tokens': 20,
  'prompt_cached_tokens': 8,
  'prompt_uncached_tokens': 12,
  'prompt_processed_tokens': 4,
  'prompt_eval_ms': 50,
};
const _decode = {
  'seq': 2,
  'prompt_tokens': 20,
  'output_tokens': 3,
  'eval_ms': 300,
  'ttft_ms': 160,
  'load_ms': 85,
  'reasoning': 'private-reasoning',
  'arguments': 'private-arguments',
};

Future<ChatController> _controller(ChatBackend backend) async {
  SharedPreferences.setMockInitialValues({});
  ChatStore.backend = PrefsChatStoreBackend();
  ChatStore.resetCache();
  final chat = ChatController(backend, model: 'fast');
  await chat.loadThreads();
  return chat;
}

void main() {
  test('chat SSE forwards only fresh snapshots for the selected completion',
      () async {
    String frame(Map<String, Object> data) {
      final chunk = {
        'object': 'chat.completion.chunk',
        'id': 'chatcmpl-a',
        'model': 'model-a',
        'choices': [
          {'index': 0, 'delta': {}},
        ],
        ...data,
      };
      return 'data: ${jsonEncode(chunk)}\n\n';
    }

    final wire = [
      frame({'sonder_telemetry': _prefill}),
      frame({
        'id': 'chatcmpl-b',
        'sonder_telemetry': {'seq': 8, 'output_tokens': 800}
      }),
      frame({
        'model': 'model-b',
        'sonder_telemetry': {'seq': 7, 'output_tokens': 700}
      }),
      frame({
        'sonder_telemetry': {'seq': 9, 'output_tokens': -5, 'eval_ms': 0},
      }),
      frame({'sonder_telemetry': _decode}),
      frame({'sonder_telemetry': _decode}),
      frame({'sonder_telemetry': _prefill}),
      frame({
        'choices': [
          {
            'index': 0,
            'delta': {'content': 'hi'},
            'finish_reason': 'stop',
          },
        ],
        'sonder_receipt': {'telemetry': _decode, 'request_id': 'turn-a'},
        'sonder_elapsed_ms': 1500,
      }),
      frame({
        'choices': [],
        'usage': {'prompt_tokens': 20, 'completion_tokens': 3},
      }),
      'data: [DONE]\n\n',
    ];
    late List<TurnEvent> events;
    await recordStreamingClients(() async {
      final backend = SonderApiChatBackend(baseUrl: 'http://127.0.0.1:11435');
      final turn = backend.startTurn(
        const TurnRequest(history: [_user], model: 'fast'),
      );
      events = await turn.events.toList();
    }, (request, body) async {
      final posted = jsonDecode(await body.bytesToString());
      expect(posted['stream_options']['include_usage'], isTrue);
      return http.StreamedResponse(
        Stream.fromIterable(wire.map(utf8.encode)),
        200,
        headers: const {'content-type': 'text/event-stream'},
      );
    });
    final samples = events.whereType<TurnTelemetry>().toList();
    expect(samples.map((e) => e.sequence), [1, 2]);
    final prefill = samples.first.stats;
    expect(prefill.readingPrompt, isTrue);
    expect(prefill.promptProcessed, 12);
    expect(prefill.promptRate, 80); // Only the four newly evaluated tokens.
    expect(prefill.decodeRate, isNull);
    expect(samples.last.stats.readingPrompt, isFalse);
    expect(samples.last.stats.outputTokens, 3);
    expect(events.whereType<TurnDelta>().single.text, 'hi');
    final reply = events.whereType<TurnDone>().single.reply;
    expect(reply.text, 'hi');
    expect(reply.metadata!.requestId, 'turn-a');
    expect(reply.metadata!.model, 'model-a');
    expect(reply.metadata!.elapsedMs, 1500);
    expect(reply.stats!.ttftMs, 160);
    expect(reply.stats!.loadMs, 85);
    expect(reply.stats!.decodeRate, 10);
    expect(jsonEncode(reply.stats), isNot(contains('private-')));
  });

  test('interleaved providers keep post-finish counts scoped and cumulative',
      () {
    final a = ChatStreamAccumulator();
    final b = ChatStreamAccumulator();
    for (final stream in [a, b]) {
      stream.apply({
        'id': stream == a ? 'a' : 'b',
        'choices': [
          {
            'delta': {'content': 'ok'},
            'finish_reason': 'stop',
          },
        ],
      });
    }
    void usage(
        ChatStreamAccumulator stream, String id, Map<String, int> counts) {
      stream.apply({'id': id, 'choices': [], 'usage': counts});
    }

    usage(a, 'a', {'prompt_tokens': 17});
    usage(b, 'b', {'prompt_tokens': 5, 'completion_tokens': 0});
    usage(a, 'b', {'completion_tokens': 999});
    expect(a.reply().stats!.outputTokens, isNull);
    usage(a, 'a', {'completion_tokens': 11});
    usage(a, 'a', {'completion_tokens': 11});
    usage(a, 'a', {'completion_tokens': 3});
    expect(a.reply().stats!.promptTokens, 17);
    expect(a.reply().stats!.outputTokens, 11);
    expect(a.reply().stats!.decodeRate, isNull);
    expect(b.reply().stats!.outputTokens, 0);
    expect(b.reply().stats!.promptTokens, 5);
  });

  test('synthetic and multi-call usage cannot confirm answer measurements', () {
    final estimated = ChatStreamAccumulator()
      ..apply({
        'sonder': {'token_counts_from_backend': false},
      })
      ..apply({
        'choices': [],
        'usage': {'prompt_tokens': 50, 'completion_tokens': 90},
      });
    expect(estimated.reply().stats?.outputTokens, isNull);
    final projected = ChatStreamAccumulator()
      ..apply({
        'sonder_receipt': {'usage_estimated': true, 'request_id': 'test'},
      })
      ..apply({
        'choices': [],
        'usage': {'completion_tokens': 6},
      });
    expect(projected.reply().stats?.outputTokens, isNull);
    expect(
        projected.reply().metadata!.diagnosticText, isNot(contains('tokens:')));
    final parallel = ChatStreamAccumulator()
      ..apply({'sonder_telemetry': _decode});
    expect(parallel.lastTelemetry!.stats.outputTokens, 3);
    parallel.apply({
      'sonder_activity': {'model_calls': 2},
      'usage': {'completion_tokens': 901},
    });
    expect(parallel.reply().stats?.outputTokens, isNull);
  });

  test('new text retires partial output totals but keeps the prompt count', () {
    final direct = ChatStreamAccumulator()
      ..apply({
        'usage': {
          'prompt_tokens': 8,
          'completion_tokens': 2,
          'total_tokens': 10
        },
      })
      ..apply({
        'choices': [
          {
            'delta': {'content': 'more'}
          }
        ],
      });
    expect(direct.reply().stats!.promptTokens, 8);
    expect(direct.reply().stats!.outputTokens, isNull);
    expect(direct.reply().metadata?.diagnosticText ?? '',
        isNot(contains('tokens:')));
    direct.apply({
      'usage': {'completion_tokens': 2}
    });
    expect(direct.reply().stats!.outputTokens, 2);

    final runtime = ChatStreamAccumulator()
      ..apply({
        'sonder_receipt': {
          'output_usage_incomplete': true,
          'telemetry': {'seq': 3, 'prompt_tokens': 8},
          'request_id': 'test',
        },
      })
      ..apply({
        'choices': [],
        'usage': {
          'prompt_tokens': 8,
          'completion_tokens': 2,
          'total_tokens': 10
        },
      });
    expect(runtime.reply().stats!.promptTokens, 8);
    expect(runtime.reply().stats!.outputTokens, isNull);
    expect(
        runtime.reply().metadata!.diagnosticText, isNot(contains('tokens:')));
    direct.apply({'synthetic': true});
    expect(direct.reply().stats, isNull);
  });

  testWidgets('local fallback is separate from the remote context and warning',
      (tester) async {
    final events = StreamController<List<int>>();
    final attempts = <String>[];
    await recordStreamingClients(() async {
      final chat = await _controller(
          SonderApiChatBackend(baseUrl: 'http://192.0.2.1:9'));
      final sent = chat.send('hi');
      events.add(
          utf8.encode('data: {"sonder_telemetry":{"seq":1,"prompt_tokens":128},'
              '"choices":[{"delta":{"content":"okay"}}]}\n\n'));
      await tester.pump();
      expect(attempts, ['192.0.2.1', '127.0.0.1']);
      expect(chat.live.value!.stats!.promptTokens, 128);
      expect(chat.contextStats, isNull);
      events.add(utf8.encode(
          'data: {"choices":[{"delta":{},"finish_reason":"stop"}],'
          '"sonder_receipt":{"telemetry":{"seq":1,"prompt_tokens":128}}}\n\n'
          'data: [DONE]\n\n'));
      unawaited(events.close());
      await tester.pump();
      expect(chat.sending, isFalse);
      await sent;
      final message = chat.messages.last;
      expect(message.content, contains('Fell back to local server'));
      expect(message.content, endsWith('okay'));
      expect(message.stats!.outputTokens, 1);
      expect(message.stats!.outputEstimated, isTrue);
      expect(message.stats!.promptTokens, 128);
      expect(chat.contextStats, isNull);
      chat.dispose();
    }, (request, body) async {
      if (request.url.path != '/v1/chat/completions') {
        return http.StreamedResponse(Stream.value(utf8.encode('{}')), 200);
      }
      attempts.add(request.url.host);
      if (attempts.length == 1) {
        throw const SocketException('Connection refused');
      }
      return http.StreamedResponse(events.stream, 200,
          headers: const {'content-type': 'text/event-stream'});
    });
  });

  test('estimates use visible text and its delivery span, never chunk count',
      () {
    final meter = TurnMeter(12, 'fast')..answer(4, 900);
    expect(meter.snapshot(950).decodeRate, isNull);
    meter
      ..answer(4, 1200)
      ..answer(16, 1400);
    final estimate = meter.snapshot(4000);
    expect(estimate.outputTokens, 4);
    expect(estimate.outputEstimated, isTrue);
    expect(estimate.decodeRate, 6);
    expect(estimate.rateEstimated, isTrue);
    expect(estimate.ttftMs, 900);
    expect(estimate.ttftEstimated, isTrue);
    expect(estimate.elapsedMs, 4000);

    final revised = chatReplyFrom(
      content: 'new',
      streamed: true,
      completion: {
        'sonder_receipt': {
          'telemetry': _decode,
          'live_stream': {'revised': true},
        },
        'usage': {'completion_tokens': 999},
      },
    );
    final result = meter.snapshot(
      4000,
      finished: true,
      confirmed: revised.stats,
      answerChars: revised.text.length,
      allowStreamTiming: revised.allowStreamTiming,
    );
    expect(result.outputTokens, 1);
    expect(result.outputEstimated, isTrue);
    expect(result.ttftMs, isNull);
    expect(result.decodeRate, isNull);
  });

  test('a prefill zero yields to visible text but a confirmed zero stays exact',
      () {
    final meter = TurnMeter(20, 'fast');
    final zero = TurnStats.fromTelemetry({..._prefill, 'output_tokens': 0});
    meter.observe(zero, 1);
    expect(meter.snapshot(50).readingPrompt, isTrue);
    meter.answer(4, 100);
    meter.answer(24, 600);
    final live = meter.snapshot(600);
    expect(live.readingPrompt, isFalse);
    expect(live.outputTokens, 6);
    expect(live.outputEstimated, isTrue);
    expect(live.decodeRate, 10);
    expect(live.rateEstimated, isTrue);
    final finished = meter.snapshot(650, finished: true, confirmed: zero);
    expect(finished.outputTokens, 0);
    expect(finished.outputEstimated, isFalse);
    for (final marker in [
      {'synthetic': true},
      {'token_counts_from_backend': false}
    ]) {
      final acc = ChatStreamAccumulator();
      acc.apply({
        ...marker,
        'usage': {'completion_tokens': 54}
      });
      expect(acc.reply().stats?.outputTokens, isNull);
    }
  });

  testWidgets('cancel, connection failure and retry start fresh measurements',
      (tester) async {
    final backend = FakeChatBackend();
    final chat = await _controller(backend);
    final cancelled = chat.send('test');
    final old = backend.lastTurn;
    old.controller
        .add(const TurnTelemetry(TurnStats(outputTokens: 40), sequence: 8));
    await tester.pump();
    expect(chat.live.value!.stats!.outputTokens, 40);
    expect(chat.cancel(), 'test');
    await cancelled;
    expect(chat.live.value, isNull);
    expect(chat.messages, isEmpty);

    final failed = chat.send('again');
    final turn = backend.lastTurn;
    expect(turn.request.sessionId, isNot(old.request.sessionId));
    expect(chat.live.value!.stats!.outputTokens, isNull);
    turn.controller
        .add(const TurnTelemetry(TurnStats(outputTokens: 9), sequence: 1));
    await tester.pump();
    expect(chat.live.value!.stats!.outputTokens, 9);
    turn.fail(SonderException('Dropped', retryable: true));
    await failed;
    expect(chat.live.value, isNull);
    expect(chat.entries.last.retryable, isTrue);
    chat.selectModel('code');
    final retry = chat.retry(chat.entries.last.id);
    expect(chat.live.value!.stats!.outputTokens, isNull);
    backend.lastTurn.done('good');
    await retry;
    final stats = chat.messages.last.stats!;
    expect(stats.requestedModel, 'code');
    expect(stats.outputTokens, 1);
    expect(stats.outputEstimated, isTrue);
    expect(stats.decodeRate, isNull);
    chat.dispose();
  });

  testWidgets('switching provider discards the old stream and its measurements',
      (tester) async {
    final first = FakeChatBackend();
    final chat = await _controller(first);
    final pending = chat.send('first');
    first.lastTurn.controller.add(
      const TurnTelemetry(TurnStats(outputTokens: 98), sequence: 5),
    );
    await tester.pump();
    expect(chat.live.value!.stats!.outputTokens, 98);
    final second = FakeChatBackend(serverUrl: 'https://second.example')
      ..models = ['model-b'];
    chat.updateBackend(second, identityChanged: true);
    await pending;
    await tester.pump();
    expect(first.lastTurn.cancels, 1);
    expect(chat.live.value, isNull);
    chat.selectModel('model-b');
    final sent = chat.send('second');
    final turn = second.lastTurn;
    expect(chat.live.value!.stats!.outputTokens, isNull);
    turn.controller
        .add(const TurnTelemetry(TurnStats(outputTokens: 1), sequence: 1));
    await tester.pump();
    expect(chat.live.value!.stats!.outputTokens, 1);
    turn.controller.add(TurnDone(ChatReply(
      text: 'new answer',
      stats: TurnStats.fromTelemetry(_decode),
      metadata:
          const ChatResponseMetadata(requestId: 'new-id', model: 'model-b'),
    )));
    // Queue EOF with the terminal frame, as the HTTP adapter does. Waiting
    // for EOF after the controller cancelled its subscription can hang.
    turn.controller.close();
    await tester.pump();
    expect(chat.sending, isFalse);
    await sent;
    expect(chat.contextStats!.outputTokens, 3);
    // Same selector and history, different server. A new context limit
    // must never be paired with the earlier provider's measured usage.
    final third = FakeChatBackend(serverUrl: 'https://third.example')
      ..models = ['model-b']
      ..statusInfo = SystemInfo.fromJson({
        'context': {'estimated_tokens': 42, 'context_limit': 4096},
      });
    chat.updateBackend(third, identityChanged: true);
    await tester.pump();
    expect(chat.live.value, isNull);
    expect(chat.status.value?.context?.contextLimit, 4096);
    expect(chat.contextStats, isNull);
    expect(chat.messages.last.stats!.outputTokens, 3);
    chat.dispose();

    ChatStore.resetCache();
    final last = (await ChatStore.load()).single.messages.last;
    expect(last.responseMetadata!.requestId, 'new-id');
    expect(last.stats!.requestedModel, 'model-b');
    expect(last.stats!.outputTokens, 3);
    expect(last.stats!.outputEstimated, isFalse);
    expect(last.stats!.decodeRate, 10);
    expect(last.stats!.rateEstimated, isFalse);
    expect(jsonEncode(last), isNot(contains('private-')));
  });

  testWidgets('tool timings follow their thread and stay out of replay history',
      (tester) async {
    final backend = FakeChatBackend();
    final chat = await _controller(backend);
    final threadId = chat.currentThreadId;
    final sent = chat.send(_user.content);
    final turn = backend.lastTurn;
    expect(chat.live.value!.stats!.promptEstimated, isTrue);
    expect(chat.live.value!.stats!.promptTokens, 5);
    turn.controller.add(const TurnReasoningDelta('a long reasoning fragment'));
    for (final (id, ms) in [('alpha', 17), ('beta', 23), ('alpha', 17)]) {
      turn.tool(ChatStreamToolEvent(
        id: id,
        callId: id,
        tool: 'read_file',
        state: 'done',
        result: ToolRunResult(ok: true, elapsedMs: ms),
      ));
    }
    await tester.pump();
    expect(chat.live.value!.stats!.outputTokens, isNull);
    chat.newChat();
    chat.selectModel('code');
    turn.done('done');
    await sent;
    await tester.pump();
    expect(chat.messages, isEmpty);
    expect(chat.currentThreadId, isNot(threadId));
    chat.dispose();

    ChatStore.resetCache();
    final threads = await ChatStore.load();
    final messages = threads.singleWhere((t) => t.id == threadId).messages;
    final answer = messages.last;
    expect(answer.content, 'done');
    expect(answer.stats!.requestedModel, 'fast');
    expect(answer.stats!.toolCount, 2);
    expect(answer.stats!.toolMs, 40);
    expect(answer.toolRuns.map((run) => run.elapsedMs), [17, 23]);
    expect(answer.stats!.outputTokens, 1);
    expect(answer.toWire(), {'role': 'assistant', 'content': 'done'});
    final changed = mergeReplayedTranscript(messages, const [
      _user,
      ChatMessage(role: Role.assistant, content: 'replaced on server'),
    ]);
    expect(changed.last.content, 'replaced on server');
    expect(changed.last.stats, isNull);
  });
}
