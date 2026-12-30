import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'dart:ui' as ui;

import 'package:flutter/material.dart';
import 'package:flutter/rendering.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:shared_preferences/shared_preferences.dart';
import 'package:sonder_runtime/chat/turn_statistics.dart';
import 'package:sonder_runtime/chat/turn_stats.dart';
import 'package:sonder_runtime/chat_store.dart';
import 'package:sonder_runtime/main.dart';
import 'package:sonder_runtime/theme.dart';

import 'fixtures/server_fixtures.dart';
import 'goldens/golden_fonts.dart';

// Run with --dart-define=SONDER_CHAT_PREVIEW=true for app-rendered previews.
// The fixture uses only in-memory preferences, credentials and HTTP clients.
Future<void> _capture(WidgetTester tester, String name) async {
  if (!const bool.fromEnvironment('SONDER_CHAT_PREVIEW')) return;
  final boundary = tester.renderObject<RenderRepaintBoundary>(
      find.byKey(const Key('preview-boundary')));
  await tester.runAsync(() async {
    final image = await boundary.toImage();
    try {
      final bytes = (await image.toByteData(format: ui.ImageByteFormat.png))!;
      final file = File('build/chat-preview/$name.png');
      file.parent.createSync(recursive: true);
      file.writeAsBytesSync(bytes.buffer.asUint8List());
      expect(file.lengthSync(), greaterThan(5000));
    } finally {
      image.dispose();
    }
  });
}

void main() {
  setUpAll(loadGoldenFonts);
  testWidgets('large type on a narrow screen keeps estimates and tools legible',
      (tester) async {
    setGoldenSurface(tester, const Size(320, 720));
    final meter = TurnMeter(120, 'fast')
      ..answer(8, 200)
      ..answer(64, 1200)
      ..tool('t1', 32)
      ..tool('t2', 18);
    final estimate = meter.snapshot(1500);
    await tester.pumpWidget(MaterialApp(
      theme: SonderTheme.dark,
      home: MediaQuery(
        data: const MediaQueryData(textScaler: TextScaler.linear(1.8)),
        child: Scaffold(
          body: SingleChildScrollView(
            padding: const EdgeInsets.all(20),
            child: Column(children: [
              LiveStatistics(estimate),
              TurnSummary(estimate),
              TurnStatistics(estimate),
            ]),
          ),
        ),
      ),
    ));
    expect(find.text('Est. 16 tokens'), findsNWidgets(2));
    expect(find.text('Est. 14.0 tok/s'), findsNWidgets(2));
    expect(find.text('First text 200ms'), findsNWidgets(2));
    expect(find.text('Est. 120 tokens'), findsOneWidget);
    expect(find.text('2 calls'), findsOneWidget);
    expect(find.text('50ms summed'), findsOneWidget);
    expect(find.byKey(const Key('prompt-progress')), findsNothing);
    expect(tester.takeException(), isNull);
  });

  for (final mode in ['dark', 'light']) {
    testWidgets('Chat entry point streams, measures and reloads a $mode reply',
        (tester) async {
      final phone = mode == 'light';
      setGoldenSurface(
          tester, phone ? const Size(390, 844) : const Size(1280, 830));
      SharedPreferences.setMockInitialValues({'sonder_theme_mode': mode});
      ChatStore.backend = PrefsChatStoreBackend();
      ChatStore.resetCache();
      final stream = StreamController<List<int>>();
      var sends = 0;
      const prompt = 'How does prompt caching speed up a conversation?';
      const answer =
          'The model can **reuse the shared prefix** of a conversation. '
          'It only needs to process the new part of your prompt before it starts answering.';
      const tail = 'The answer itself is still generated one token at a time.';
      const prefill = {
        'seq': 1,
        'prompt_tokens': 2048,
        'prompt_cached_tokens': 1536,
        'prompt_processed_tokens': 256,
        'prompt_uncached_tokens': 512,
        'prompt_eval_ms': 200,
      };
      final generated = {
        ...prefill,
        'seq': 2,
        'prompt_processed_tokens': 512,
        'prompt_eval_ms': 400,
        'output_tokens': 32,
        'eval_ms': 800,
        'ttft_ms': 450,
      };
      final finalUsage = {
        ...generated,
        'seq': 3,
        'output_tokens': 56,
        'eval_ms': 1400,
      };
      void sendFrame(Map<String, Object> extra,
          {String? text, bool finish = false}) {
        final data = {
          'object': 'chat.completion.chunk',
          'id': 'chatcmpl-conversation',
          'model': 'sonder',
          'choices': [
            {
              'index': 0,
              'delta': {if (text != null) 'content': text},
              'finish_reason': finish ? 'stop' : null,
            },
          ],
          ...extra,
        };
        stream.add(utf8.encode('data: ${jsonEncode(data)}\n\n'));
      }

      Future<void> mount() async {
        await tester.pumpWidget(const RepaintBoundary(
          key: Key('preview-boundary'),
          child: SonderRuntimeApp(manageLocalServer: false),
        ));
        await tester.pumpAndSettle();
      }

      Future<void> step() async {
        await tester.pump();
        await tester.pump(const Duration(milliseconds: 300));
        await tester.pump();
        expect(tester.takeException(), isNull);
      }

      await recordStreamingClients(() async {
        await mount();
        await tester.enterText(find.byType(TextField).last, prompt);
        await tester.pump();
        final send =
            tester.widget<IconButton>(find.byKey(const Key('composer-send')));
        expect(send.onPressed, isNotNull);
        await tester.tap(find.byKey(const Key('composer-send')));
        await step();
        expect(sends, 1);
        sendFrame({'sonder_telemetry': prefill});
        await step();
        expect(find.text('Processing prompt'), findsOneWidget);
        expect(find.text('1792 / 2048 tokens'), findsOneWidget);
        expect(find.text('1280.0 tok/s'), findsOneWidget);
        expect(find.byKey(const Key('live-ttft-badge')), findsNothing);
        await _capture(tester, '$mode-prompt');
        // The 32-token sample already includes 800ms of decoding after
        // the 450ms first token. Let the app clock run between samples.
        await tester.pump(const Duration(milliseconds: 650));
        sendFrame({'sonder_telemetry': generated}, text: answer);
        await step();
        expect(find.text('Generating'), findsOneWidget);
        expect(find.text('32 tokens'), findsOneWidget);
        expect(find.text('40.0 tok/s'), findsOneWidget);
        expect(find.text('TTFT 450ms'), findsOneWidget);
        await _capture(tester, '$mode-live');
        await tester.tap(find.byKey(const Key('context-ring')));
        await step();
        expect(find.text('Context: 2,080 of 8,192 tokens used (25%)'),
            findsOneWidget);
        expect(find.text('Available when the reply finishes.'), findsOneWidget);
        sendFrame({'sonder_telemetry': finalUsage}, text: '\n\n$tail');
        await step();
        expect(find.text('6,088 tokens remaining'), findsOneWidget);
        await _capture(tester, '$mode-context');
        await tester.tap(find.byTooltip('Close').last);
        await step();
        sendFrame({
          'sonder_elapsed_ms': 2000,
          'sonder_receipt': {
            'model': 'local-chat',
            'request_id': 'request-test',
            'telemetry': finalUsage,
            'live_stream': {'ttft_ms': 450, 'revised': false},
          },
          'sonder_activity': {'model_calls': 1, 'status': 'complete'},
        }, finish: true);
        sendFrame({
          'choices': [],
          'usage': {
            'prompt_tokens': 2048,
            'completion_tokens': 56,
            'total_tokens': 2104
          },
        });
        stream.add(utf8.encode('data: [DONE]\n\n'));
        unawaited(stream.close());
        await step();
        expect(find.byKey(const Key('live-line')), findsNothing);
        expect(find.textContaining(tail, findRichText: true), findsOneWidget);
        expect(find.textContaining('56 tokens · 40.0 tok/s'), findsOneWidget);
        await _capture(tester, '$mode-answer');
        await tester.pumpWidget(const SizedBox());
        ChatStore.resetCache();
        await mount();
        expect(sends, 1, reason: 'Reload must not send the prompt again.');
        expect(find.textContaining(tail, findRichText: true), findsOneWidget);
        await tester.tap(find.byKey(const Key('detail-details')).last);
        await step();
        expect(find.byKey(const Key('turn-statistics')), findsOneWidget);
        expect(find.text('1536 cached'), findsOneWidget);
        expect(find.text('1280.0 tok/s'), findsOneWidget);
        expect(find.text('40.0 tok/s'), findsOneWidget);
        expect(find.text('TTFT 450ms'), findsOneWidget);
        await tester.ensureVisible(find.text('Runtime receipt'));
        await step();
        await _capture(tester, '$mode-statistics');
        await tester.tap(find.text('Runtime receipt'));
        await step();
        expect(find.textContaining('request: request-test'), findsOneWidget);
        expect(find.textContaining('tokens: 2104 total'), findsOneWidget);
        await tester.pumpWidget(const SizedBox());
      }, (request, body) async {
        final raw = await utf8.decodeStream(body);
        if (request.url.path == '/v1/chat/completions') {
          sends++;
          final data = jsonDecode(raw) as Map;
          expect(data['stream_options']['include_usage'], isTrue);
          expect(data['messages'].last['content'], prompt);
          return http.StreamedResponse(stream.stream, 200,
              headers: const {'content-type': 'text/event-stream'});
        }
        final response = switch (request.url.path) {
          '/v1/sonder/status' => {
              'status': 'ok',
              'context': {
                'context_limit': 8192,
                'estimated_tokens': 1832,
                'live_turns': 1,
                'max_live_turns': 16,
                'status': 'healthy',
              },
            },
          '/v1/models' => {
              'data': [
                {'id': 'sonder'}
              ]
            },
          '/v1/permission-mode' => {'mode': 'manual', 'label': 'Manual'},
          _ => <String, Object>{},
        };
        return http.StreamedResponse(
            Stream.value(utf8.encode(jsonEncode(response))), 200,
            headers: jsonHeaders);
      });
    });
  }
}
