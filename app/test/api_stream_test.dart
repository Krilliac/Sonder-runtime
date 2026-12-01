// P1-1: SSE client. Fixtures mirror serve.py `_chunk` / keep-alive framing.
import 'dart:async';
import 'dart:convert';
import 'dart:io' show SocketException;

import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:sonder_runtime/api.dart';
import 'package:sonder_runtime/models.dart';

import 'fixtures/server_fixtures.dart';

const _hi = [ChatMessage(role: Role.user, content: 'hi')];
const _sse = {'content-type': 'text/event-stream'};

/// A streamed response that emits [chunks] (each after [gapMs]) and then
/// either ends or, with [hang], stays open.
http.StreamedResponse _streamed(List<String> chunks,
    {int gapMs = 1, bool hang = false, Map<String, String> headers = _sse}) {
  final controller = StreamController<List<int>>();
  () async {
    for (final chunk in chunks) {
      await pause(gapMs);
      if (controller.isClosed) return;
      controller.add(utf8.encode(chunk));
    }
    if (!hang) await controller.close();
  }();
  return http.StreamedResponse(controller.stream, 200, headers: headers);
}

/// Split a fixture into small pieces so frames straddle chunk boundaries.
List<String> _pieces(String text, [int size = 17]) => [
      for (var i = 0; i < text.length; i += size)
        text.substring(i, i + size > text.length ? text.length : i + size),
    ];

Future<(List<ChatStreamEvent>, Object?)> _collect(
    Stream<ChatStreamEvent> s) async {
  final events = <ChatStreamEvent>[];
  Object? error;
  try {
    await for (final e in s) {
      events.add(e);
    }
  } catch (e) {
    error = e;
  }
  return (events, error);
}

class _FakeTimer implements Timer {
  _FakeTimer(this.due, this.callback, {this.period});

  Duration due;
  final void Function() callback;
  final Duration? period;
  bool _active = true;
  int _tick = 0;

  @override
  bool get isActive => _active;

  @override
  int get tick => _tick;

  @override
  void cancel() {
    _active = false;
  }
}

/// Deterministic virtual clock for timer-driven stream tests.
class _FakeClock {
  Duration now = Duration.zero;
  final List<_FakeTimer> _timers = [];

  Timer _createTimer(Zone self, ZoneDelegate parent, Zone zone,
      Duration duration, void Function() f) {
    final timer = _FakeTimer(now + duration, () => zone.run(f));
    _timers.add(timer);
    return timer;
  }

  Timer _createPeriodicTimer(Zone self, ZoneDelegate parent, Zone zone,
      Duration period, void Function(Timer) f) {
    late final _FakeTimer timer;
    timer =
        _FakeTimer(now + period, () => zone.runUnary(f, timer), period: period);
    _timers.add(timer);
    return timer;
  }

  Future<T> run<T>(Future<T> Function() body) {
    return runZoned(
      body,
      zoneSpecification: ZoneSpecification(
        createTimer: _createTimer,
        createPeriodicTimer: _createPeriodicTimer,
      ),
    );
  }

  Future<void> flushMicrotasks() async {
    for (var i = 0; i < 20; i++) {
      await Future<void>.microtask(() {});
    }
  }

  Future<void> elapse(Duration delta) async {
    final target = now + delta;
    while (true) {
      await flushMicrotasks();
      _timers.removeWhere((t) => !t.isActive);
      final due = _timers.where((t) => t.due <= target).toList()
        ..sort((a, b) => a.due.compareTo(b.due));
      if (due.isEmpty) break;
      final next = due.first;
      now = next.due;
      if (!next.isActive) continue;
      next._tick++;
      if (next.period != null) {
        next.due = now + next.period!;
      } else {
        next._active = false;
      }
      next.callback();
    }
    now = target;
    await flushMicrotasks();
  }
}

void main() {
  group('SseFrameParser', () {
    test('data, comments, multi-line data and [DONE]', () {
      final p = SseFrameParser();
      expect(p.addLine(': keep-alive').single.comment, isTrue);
      expect(p.addLine(''), isEmpty);
      expect(p.addLine('data: {"a":1}'), isEmpty);
      expect(p.addLine('data: {"b":2}'), isEmpty);
      final frame = p.addLine('').single;
      expect(frame.data, '{"a":1}\n{"b":2}');
      p.addLine('event: ignored');
      p.addLine('data:[DONE]');
      expect(p.close().single.isDone, isTrue);
    });

    test('a sonder-status comment carries its text; other comments do not', () {
      final p = SseFrameParser();
      final status = p
          .addLine(': sonder-status waiting for memory to load m: '
              '4.2 GiB free, needs ~6.5 GiB')
          .single;
      expect(status.comment, isTrue);
      expect(status.status,
          'waiting for memory to load m: 4.2 GiB free, needs ~6.5 GiB');
      expect(p.addLine(': keep-alive').single.status, isNull);
      expect(p.addLine(': sonder-statusX y').single.status, isNull);
    });

    test('an empty sonder-status comment is the clearing frame', () {
      final p = SseFrameParser();
      for (final line in [
        ': sonder-status',
        ':sonder-status',
        ': sonder-status '
      ]) {
        final frame = p.addLine(line).single;
        expect(frame.comment, isTrue, reason: line);
        expect(frame.status, '', reason: line);
      }
    });

    test('an overlong status is trimmed; markup stays plain text', () {
      final p = SseFrameParser();
      final long = p.addLine(': sonder-status ${'x' * 500}').single;
      expect(long.status, hasLength(maxStatusChars));
      const markup = '<b>bold</b> **x** [a](http://e.example) <script>';
      final frame = p.addLine(': sonder-status $markup').single;
      expect(frame.status, markup);
    });
  });

  test('status comments become ChatStreamStatus; keep-alives stay', () async {
    late (List<ChatStreamEvent>, Object?) result;
    await recordStreamingClients(() async {
      result = await _collect(
          SonderApi(baseUrl: 'http://127.0.0.1:11435').chatStream(_hi));
    }, (request, body) async {
      return _streamed([
        ': keep-alive\n\n',
        ': sonder-status every pool GPU slot is busy\n\n',
        ': sonder-status\n\n',
        'data: {"choices":[{"delta":{"content":"Hi"}}]}\n\n',
        'data: [DONE]\n\n',
      ]);
    });
    final (events, error) = result;
    expect(error, isNull);
    expect(events.whereType<ChatStreamKeepAlive>(), hasLength(1));
    expect(events.whereType<ChatStreamStatus>().map((e) => e.text),
        ['every pool GPU slot is busy', '']);
  });

  test('content + finish + usage + [DONE]: deltas then the reply', () async {
    http.BaseRequest? seen;
    late (List<ChatStreamEvent>, Object?) result;
    final clients = await recordStreamingClients(() async {
      result = await _collect(
          SonderApi(baseUrl: 'http://127.0.0.1:11435').chatStream(_hi));
    }, (request, body) async {
      seen = request;
      return _streamed(_pieces(serverFixture('stream_ok.sse')));
    });
    final (events, error) = result;
    expect(error, isNull);
    final body = jsonDecode((seen! as http.Request).body) as Map;
    expect(body['stream'], isTrue);
    expect(seen!.headers['Accept'], 'text/event-stream');
    expect(events.first, isA<ChatStreamOpened>());
    expect(events.whereType<ChatStreamKeepAlive>(), hasLength(2));
    final deltas = events.whereType<ChatStreamDelta>().toList();
    expect(deltas.map((d) => d.text), ['PELI', 'CAN']);
    expect(deltas.last.accumulated, 'PELICAN');
    final done = events.last as ChatStreamDone;
    expect(done.reply.text, 'PELICAN');
    final m = done.reply.metadata!;
    expect(m.finishReason, 'stop');
    expect(m.requestId, 'req_c4303a90110e42eb967f40b997a7c088');
    expect(m.promptTokens, 2600);
    expect(m.completionTokens, 143);
    expect(m.modelCalls, 1);
    expect(m.status, 'complete');
    expect(m.elapsedMs, 136293);
    expect(clients.single.closes, 1);
  });

  test('partial text is visible before [DONE]', () async {
    final seen = <String>[];
    await recordStreamingClients(() async {
      await for (final e
          in SonderApi(baseUrl: 'http://127.0.0.1:11435').chatStream(_hi)) {
        if (e is ChatStreamDelta) seen.add(e.accumulated);
        if (e is ChatStreamDone) seen.add('DONE');
      }
    }, (request, body) async {
      final text = serverFixture('stream_ok.sse');
      final cut = text.indexOf('data: [DONE]');
      return _streamed([text.substring(0, cut), text.substring(cut)],
          gapMs: 30);
    });
    expect(seen, ['PELI', 'PELICAN', 'DONE']);
  });

  test('keep-alives reset the stall timer; silence then stalls', () async {
    final clock = _FakeClock();
    final pieces = _pieces(serverFixture('stream_keepalive_only.sse'), 13);
    late (List<ChatStreamEvent>, Object?) result;
    var done = false;
    final controller = StreamController<List<int>>();

    await clock.run(() async {
      await recordStreamingClients(() async {
        final collecting = _collect(SonderApi(
          baseUrl: 'http://127.0.0.1:11435',
          streamStallTimeout: const Duration(milliseconds: 150),
        ).chatStream(_hi)).then((value) {
          result = value;
          done = true;
        });

        await clock.flushMicrotasks();
        // Send each chunk 60 ms apart in virtual time (well inside the 150 ms
        // budget, 240 ms total), then keep the connection open and silent.
        for (final piece in pieces) {
          await clock.elapse(const Duration(milliseconds: 60));
          expect(done, isFalse);
          controller.add(utf8.encode(piece));
          await clock.flushMicrotasks();
        }

        // Still open just before the stall timeout expires after the last chunk.
        await clock.elapse(const Duration(milliseconds: 149));
        expect(done, isFalse);

        // One more millisecond of silence trips the stall timer.
        await clock.elapse(const Duration(milliseconds: 1));
        expect(done, isTrue);
        await collecting;
      }, (request, body) async {
        return http.StreamedResponse(controller.stream, 200, headers: _sse);
      });
    });
    await controller.close();

    final (events, error) = result;
    expect(events.whereType<ChatStreamKeepAlive>(), hasLength(3));
    expect(
        error,
        isA<SonderException>()
            .having((e) => e.code, 'code', SonderException.stalledCode));
  });

  group('chat timeout is the wait for headers, not the whole turn', () {
    test('chatStream passes the configured value as the header timeout',
        () async {
      late (List<ChatStreamEvent>, Object?) result;
      await recordStreamingClients(() async {
        result = await _collect(SonderApi(
          baseUrl: 'http://127.0.0.1:11435',
          localFallbackUrl: '',
          chatTimeout: const Duration(milliseconds: 150),
        ).chatStream(_hi));
      }, (request, body) async {
        // Headers come after the 150 ms limit; the 45 s stall limit and the
        // 30 min overall limit are far away, so only the chat timeout acts.
        await pause(600);
        return _streamed([serverFixture('stream_ok.sse')]);
      });
      final error = result.$2;
      expect(error, isA<SonderException>());
      expect((error as SonderException).message,
          contains('did not respond in time'));
    });

    test('a streamed reply runs past the chat timeout once headers arrive',
        () async {
      late (List<ChatStreamEvent>, Object?) result;
      await recordStreamingClients(() async {
        result = await _collect(SonderApi(
          baseUrl: 'http://127.0.0.1:11435',
          localFallbackUrl: '',
          chatTimeout: const Duration(milliseconds: 150),
        ).chatStream(_hi));
      }, (request, body) async {
        // About 400 ms in total: well past the 150 ms chat timeout.
        return _streamed(_pieces(serverFixture('stream_ok.sse'), 40),
            gapMs: 40);
      });
      expect(result.$2, isNull);
      expect(result.$1.last, isA<ChatStreamDone>());
    });

    test('the localhost fallback keeps the limits the turn started with',
        () async {
      late (List<ChatStreamEvent>, Object?) result;
      final api = SonderApi(
        baseUrl: 'http://192.0.2.1:9',
        chatTimeout: const Duration(milliseconds: 150),
      );
      var calls = 0;
      await recordStreamingClients(() async {
        result = await _collect(api.chatStream(_hi));
      }, (request, body) async {
        calls++;
        if (calls == 1) {
          // A Settings save lands while the first attempt is failing.
          api.chatTimeout = const Duration(seconds: 30);
          throw const SocketException('Connection refused');
        }
        await pause(600);
        return _streamed([serverFixture('stream_ok.sse')]);
      });
      expect(calls, 2);
      expect(result.$2, isA<SonderException>());
    });

    test('the overall stream limit stays 30 minutes', () {
      final request = ChatStreamRequest(
          uri: Uri.parse('http://127.0.0.1:11435/v1/chat/completions'),
          headers: const {},
          body: '{}');
      expect(request.maxDuration, const Duration(minutes: 30));
    });
  });

  test('keep-alive only, then the connection closes -> interrupted', () async {
    late (List<ChatStreamEvent>, Object?) result;
    await recordStreamingClients(() async {
      result = await _collect(
          SonderApi(baseUrl: 'http://127.0.0.1:11435').chatStream(_hi));
    },
        (request, body) async =>
            _streamed([serverFixture('stream_keepalive_only.sse')]));
    expect(
        result.$2,
        isA<SonderException>()
            .having((e) => e.code, 'code', 'STREAM_INTERRUPTED'));
  });

  test('content then object:error -> SonderException(code)', () async {
    late (List<ChatStreamEvent>, Object?) result;
    await recordStreamingClients(() async {
      result = await _collect(
          SonderApi(baseUrl: 'http://127.0.0.1:11435').chatStream(_hi));
    }, (request, body) async => _streamed([serverFixture('stream_error.sse')]));
    final (events, error) = result;
    expect(events.whereType<ChatStreamDelta>().single.text, 'partial ');
    expect(events.whereType<ChatStreamDone>(), isEmpty);
    expect(
        error,
        isA<SonderException>()
            .having((e) => e.code, 'code', 'MODEL_BACKEND_ERROR')
            .having((e) => e.message, 'message',
                'the model backend failed while generating'));
  });

  test('connection dropping mid-stream -> interrupted after partial text',
      () async {
    late (List<ChatStreamEvent>, Object?) result;
    await recordStreamingClients(() async {
      result = await _collect(
          SonderApi(baseUrl: 'http://127.0.0.1:11435').chatStream(_hi));
    }, (request, body) async {
      final controller = StreamController<List<int>>();
      () async {
        controller.add(utf8.encode(serverFixture('stream_dropped.sse')));
        await pause(5);
        controller.addError(http.ClientException('Connection reset by peer'));
        await controller.close();
      }();
      return http.StreamedResponse(controller.stream, 200, headers: _sse);
    });
    final (events, error) = result;
    expect(
        events.whereType<ChatStreamDelta>().single.accumulated, 'half an ans');
    expect(
        error,
        isA<SonderException>()
            .having((e) => e.code, 'code', 'STREAM_INTERRUPTED'));
  });

  test('an error before the headers keeps the JSON envelope path', () async {
    late (List<ChatStreamEvent>, Object?) result;
    await recordStreamingClients(() async {
      result = await _collect(
          SonderApi(baseUrl: 'http://mypc.local:11435').chatStream(_hi));
    },
        (request, body) async => http.StreamedResponse(
            Stream.value(
                utf8.encode(serverFixture('host_not_allowed_421.json'))),
            421,
            headers: jsonHeaders));
    expect(result.$1, isEmpty);
    expect(
        result.$2,
        isA<SonderException>()
            .having((e) => e.code, 'code', 'HOST_NOT_ALLOWED')
            .having((e) => e.status, 'status', 421));
  });

  test('a JSON answer to a stream request is read as one completion', () async {
    late (List<ChatStreamEvent>, Object?) result;
    await recordStreamingClients(() async {
      result = await _collect(
          SonderApi(baseUrl: 'http://127.0.0.1:11435').chatStream(_hi));
    },
        (request, body) async => http.StreamedResponse(
            Stream.value(utf8.encode(serverFixture('chat_work_running.json'))),
            200,
            headers: jsonHeaders));
    final done = result.$1.whereType<ChatStreamDone>().single;
    expect(done.reply.pendingWorkRunId, startsWith('wr-'));
    expect(done.reply.text, isNot(contains('GET /v1/work-runs')));
  });

  test('Stop closes the stream and its client', () async {
    final token = CancelToken();
    late (List<ChatStreamEvent>, Object?) result;
    final clients = await recordStreamingClients(() async {
      final collecting = _collect(SonderApi(baseUrl: 'http://127.0.0.1:11435')
          .chatStream(_hi, cancel: token));
      await pause(40);
      token.cancel();
      result = await collecting;
    }, (request, body) async {
      final text = serverFixture('stream_ok.sse');
      return _streamed([text.substring(0, text.indexOf('data:')), text],
          gapMs: 20, hang: true);
    });
    expect(
        result.$2,
        isA<SonderException>()
            .having((e) => e.isCancelled, 'cancelled', isTrue));
    expect(clients.single.closes, 1);
  });

  test('refused connection falls back once, without credentials', () async {
    final hosts = <String>[];
    late (List<ChatStreamEvent>, Object?) result;
    await recordStreamingClients(() async {
      result = await _collect(
          SonderApi(baseUrl: 'https://pc.example', apiKey: 'k')
              .chatStream(_hi));
    }, (request, body) async {
      hosts.add(request.url.host);
      if (request.url.host == 'pc.example') {
        throw http.ClientException('Connection refused');
      }
      expect(request.headers.containsKey('Authorization'), isFalse);
      return _streamed([serverFixture('stream_ok.sse')]);
    });
    expect(hosts, ['pc.example', '127.0.0.1']);
    final done = result.$1.whereType<ChatStreamDone>().single;
    expect(done.reply.text, startsWith('Warning: hosted server'));
    expect(done.reply.text, endsWith('PELICAN'));
  });

  group('bounds', () {
    ChatStreamRequest req({
      Duration maxDuration = const Duration(minutes: 30),
      int maxLineChars = 64,
      int maxAnswerChars = 1 << 20,
    }) =>
        ChatStreamRequest(
          uri: Uri.parse('http://127.0.0.1:11435/v1/chat/completions'),
          headers: const {},
          body: '{}',
          stallTimeout: const Duration(milliseconds: 150),
          maxDuration: maxDuration,
          maxLineChars: maxLineChars,
          maxAnswerChars: maxAnswerChars,
        );

    Future<(List<ChatStreamEvent>, Object?, List<RecordingClient>)> run(
        ChatStreamRequest request,
        http.StreamedResponse Function() respond) async {
      late (List<ChatStreamEvent>, Object?) result;
      final clients = await recordStreamingClients(() async {
        result = await _collect(openChatStream(request));
      }, (_, __) async => respond());
      return (result.$1, result.$2, clients);
    }

    Matcher tooLarge = isA<SonderException>()
        .having((e) => e.code, 'code', streamTooLargeCode);

    test('a huge line with no newline fails instead of buffering', () async {
      // 10 chunks of 20 chars, never a line break, connection kept open.
      final (_, error, clients) = await run(
          req(), () => _streamed(List.filled(10, 'x' * 20), hang: true));
      expect(error, tooLarge);
      expect(clients.single.closes, 1);
    });

    test('a frame of many short data lines is bounded too', () async {
      final (_, error, _) = await run(
          req(), () => _streamed(List.filled(10, 'data: 0123456789\n')));
      expect(error, tooLarge);
    });

    test('an answer over the cap fails', () async {
      String chunk(String t) => 'data: ${jsonEncode({
                'choices': [
                  {
                    'delta': {'content': t}
                  }
                ]
              })}\n\n';
      final (events, error, _) = await run(
          req(maxLineChars: 1024, maxAnswerChars: 8),
          () => _streamed([chunk('12345'), chunk('67890')]));
      expect(events.whereType<ChatStreamDelta>(), hasLength(1));
      expect(error, tooLarge);
    });

    test('never-ending keep-alives end at maxDuration', () async {
      // A keep-alive every 30 ms keeps the stall timer (150 ms) happy
      // forever; the hard cap still ends the turn.
      final controller = StreamController<List<int>>();
      final ticker = Timer.periodic(const Duration(milliseconds: 30), (_) {
        if (!controller.isClosed) controller.add(utf8.encode(': ka\n\n'));
      });
      final (events, error, clients) = await run(
          req(maxDuration: const Duration(milliseconds: 400)),
          () => http.StreamedResponse(controller.stream, 200, headers: _sse));
      ticker.cancel();
      await controller.close();
      expect(events.whereType<ChatStreamKeepAlive>().length, greaterThan(5));
      expect(
          error,
          isA<SonderException>()
              .having((e) => e.code, 'code', SonderException.timeoutCode));
      expect(clients.single.closes, 1);
    });

    test('malformed JSON frames are skipped, the answer still completes',
        () async {
      final (events, error, _) = await run(
          req(maxLineChars: 4096),
          () => _streamed([
                'data: {not json\n\n',
                'data: [1,2]\n\n',
                serverFixture('stream_ok.sse'),
              ]));
      expect(error, isNull);
      expect(events.whereType<ChatStreamDone>().single.reply.text,
          endsWith('PELICAN'));
    });

    test('sonder_tool SSE chunks emit ChatStreamToolEvent with full fields',
        () async {
      final digest = 'a' * 64;
      final awaitChunk = jsonEncode({
        'object': 'chat.completion.chunk',
        'choices': [
          {'index': 0, 'delta': {}, 'finish_reason': null}
        ],
        'sonder_tool': {
          'id': 'tc_1',
          'call_id': 'c03cd79321b5f7a2',
          'digest': digest,
          'tool': 'run_code',
          'language': 'python',
          'code': 'print("hi\u202e")',
          'args': {'language': 'python'},
          'preview': 'language=python',
          'timeout': 10,
          'backend': 'host',
          'bidi_warning': true,
          'bidi_chars': ['U+202E'],
          'state': 'awaiting_approval',
          'error': null,
          'result': null,
        },
      });
      final doneChunk = jsonEncode({
        'object': 'chat.completion.chunk',
        'choices': [
          {'index': 0, 'delta': {}, 'finish_reason': null}
        ],
        'sonder_tool': {
          'id': 'tc_1',
          'call_id': 'c03cd79321b5f7a2',
          'digest': digest,
          'tool': 'run_code',
          'language': 'python',
          'code': 'print("hi")',
          'backend': 'container',
          'state': 'done',
          'result': {
            'ok': true,
            'returncode': 0,
            'timed_out': false,
            'elapsed_ms': 42,
            'stdout_tail': 'hi\n',
            'stderr_tail': '',
            'output': 'hi\n',
            'truncated': false,
          },
        },
      });
      final (events, error, _) = await run(
        req(maxLineChars: 16384),
        () => _streamed([
          'data: $awaitChunk\n\n',
          'data: $doneChunk\n\n',
          'data: {"choices":[{"delta":{"content":"Done"}}]}\n\n',
          'data: [DONE]\n\n',
        ]),
      );
      expect(error, isNull);
      final tools = events.whereType<ChatStreamToolEvent>().toList();
      expect(tools, hasLength(2));
      expect(tools.first.id, 'tc_1');
      expect(tools.first.callId, 'c03cd79321b5f7a2');
      expect(tools.first.digest, digest);
      expect(tools.first.tool, 'run_code');
      expect(tools.first.language, 'python');
      expect(tools.first.backend, 'host');
      expect(tools.first.bidiWarning, isTrue);
      expect(tools.first.bidiChars, ['U+202E']);
      expect(tools.first.state, 'awaiting_approval');
      expect(tools.first.isAwaitingApproval, isTrue);
      expect(tools.last.state, 'done');
      expect(tools.last.backend, 'container');
      expect(tools.last.result!.ok, isTrue);
      expect(tools.last.result!.elapsedMs, 42);
      expect(tools.last.result!.output, 'hi\n');
    });
  });
}
