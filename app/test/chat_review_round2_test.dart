import 'dart:convert';

import 'package:flutter_test/flutter_test.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:sonder_runtime/api.dart';
import 'package:sonder_runtime/chat/controller.dart';
import 'package:sonder_runtime/chat_store.dart';
import 'package:sonder_runtime/models.dart';

import 'chat_fakes.dart';

const _run = ChatToolRun(
  id: 'run-a2',
  callId: 'cccc3333dddd4444',
  name: 'read_file',
  state: 'done',
  summary: 'path=notes.txt',
  ok: true,
  output: 'notes',
);

const _metadata = ChatResponseMetadata(
  completionId: 'cmpl-a2',
  model: 'sonder',
  tier: 'local',
  totalTokens: 42,
);

const _droppedText = 'The connection dropped before the answer finished.';

const _u1 = ChatMessage(role: Role.user, content: 'u1');
const _err1 = ChatMessage(
  role: Role.assistant,
  content: _droppedText,
  error: true,
  diagnostic: 'code: STREAM_DROPPED',
);
const _u2 = ChatMessage(role: Role.user, content: 'u2');
const _a2 = ChatMessage(
  role: Role.assistant,
  content: 'a2',
  reasoning: 'thought about a2',
  responseMetadata: _metadata,
  toolRuns: [_run],
);

ChatMessage _user(String text) => ChatMessage(role: Role.user, content: text);
ChatMessage _assistant(String text) =>
    ChatMessage(role: Role.assistant, content: text);

class _FailingStore implements ChatStoreBackend {
  final Map<String, String> files = <String, String>{};
  final Set<String> failWrites = <String>{};

  @override
  Future<List<String>> list() async => files.keys.toList();

  @override
  Future<String?> read(String name) async => files[name];

  @override
  Future<void> write(String name, String data) async {
    if (failWrites.contains(name)) throw StateError('write failed');
    files[name] = data;
  }

  @override
  Future<void> delete(String name) async {
    files.remove(name);
  }

  @override
  Future<void> rename(String from, String to) async {
    final value = files.remove(from);
    if (value != null) files[to] = value;
  }
}

/// Microseconds of the fastest of three runs, so one scheduler hiccup on a
/// busy machine does not fail a linear scan.
int _bestUs(String input) {
  int? best;
  for (var i = 0; i < 3; i++) {
    final watch = Stopwatch()..start();
    redactCredentials(input);
    watch.stop();
    final us = watch.elapsedMicroseconds;
    if (best == null || us < best) best = us;
  }
  return best!;
}

/// Asserts the scan is not superlinear: the 64K input is 16x the 4K input, so
/// a linear scan costs about 16x and a quadratic one about 256x. A ratio is
/// used instead of an absolute millisecond bound because hosted CI runners
/// differ several-fold in speed (a macOS runner measured 105 ms best-of-3 for 64K chars of
/// repeated "a=", run 48089410252, against the old 100 ms bound). The 1 ms
/// floor on the 4K time keeps a near-zero measurement from making the bound
/// noise, and the 400 ms ceiling catches a scan that is slow at both sizes.
void _expectGrowth(int t4, int t64, String what) {
  final base4 = t4 > 1000 ? t4 : 1000;
  expect(t64, lessThanOrEqualTo(40 * base4),
      reason: '$what: 4K took $t4 us, 64K took $t64 us '
          '(limit 40x of max(4K, 1000) us)');
  expect(t64, lessThan(400000),
      reason: '$what: 64K took $t64 us (ceiling 400000 us)');
}

void main() {
  setUp(() {
    SharedPreferences.setMockInitialValues(<String, Object>{});
    ChatStore.backend = PrefsChatStoreBackend();
    ChatStore.resetCache();
  });

  group('redactCredentials scan time', () {
    // Each unit is repeated to 4K and 64K chars; _expectGrowth compares the
    // two timings, so a superlinear scan fails on the growth between them.
    const units = <String>[
      '-token',
      'a-',
      'token',
      '"-token',
      "'a-",
      'a=',
      'a: ',
      'auth:',
      'password ',
      '--password ',
      '--a ',
      ' -p',
      'mysql ',
      '://a',
      'a://',
      'x="',
      'token="',
      '{"auth":{',
      'eyJaaaaaa-',
      '-eyJ',
      'curl -u ',
      'api key ',
      'bearer',
      'sk-',
      r'token="\',
      '-----BEGIN PRIVATE KEY-----',
    ];
    for (final unit in units) {
      test('linear on repeated ${unit.trim()}', () {
        // Warm the patterns so the first measurement is not compilation.
        redactCredentials(unit * 8);
        final times = <int>[];
        for (final size in const [4 * 1024, 64 * 1024]) {
          final input = unit * (size ~/ unit.length + 1);
          expect(input.length, greaterThanOrEqualTo(size));
          times.add(_bestUs(input));
        }
        _expectGrowth(times[0], times[1], 'repeated "$unit"');
      });
    }

    for (final unit in const [' -u a', ' -u "a', ' -uа']) {
      test('linear on curl then repeated ${unit.trim()}', () {
        redactCredentials('curl${unit * 8}');
        final times = <int>[];
        for (final size in const [4 * 1024, 64 * 1024]) {
          final input = 'curl${unit * (size ~/ unit.length + 1)}';
          expect(input.length, greaterThanOrEqualTo(size));
          times.add(_bestUs(input));
        }
        _expectGrowth(times[0], times[1], 'curl then "$unit"');
      });
    }

    test('a long adversarial input still redacts its real credential', () {
      final input = '${'a-' * 30000} password=hunter2 ${'a-' * 500}';
      final out = redactCredentials(input);
      expect(out, isNot(contains('hunter2')));
      expect(out, contains('password=[redacted]'));
    });
  });

  group('redactCredentials coverage', () {
    test('--password with a space or an equals sign', () {
      final spaced =
          redactCredentials('mytool --user bob --password hunter2 run');
      expect(spaced, 'mytool --user bob --password [redacted] run');

      final equals = redactCredentials('mytool --password=hunter2 --verbose');
      expect(equals, 'mytool --password=[redacted] --verbose');

      final quoted = redactCredentials('mytool --password "two words" run');
      expect(quoted, 'mytool --password "[redacted]" run');
    });

    test('mysql -pSECRET', () {
      final out = redactCredentials('mysql -u root -pS3cretPw -h db shop');
      expect(out, 'mysql -u root -p[redacted] -h db shop');
      expect(redactCredentials('mysqldump -uroot -p"two words" shop'),
          isNot(contains('two words')));
    });

    test('JSON keys pass, pwd and passwd', () {
      final out = redactCredentials(
          '{"user": "bob", "pass": "hunter2", "pwd": "hunter3", '
          '"passwd": "hunter4", "db_pass": "hunter5"}');
      for (final secret in ['hunter2', 'hunter3', 'hunter4', 'hunter5']) {
        expect(out, isNot(contains(secret)), reason: secret);
      }
      expect(out, contains('"user": "bob"'));
      expect(out, contains('"pass": "[redacted]"'));
      expect(redactCredentials('DB_PASS=hunter6'), 'DB_PASS=[redacted]');
      expect(
          redactCredentials('Uid=app;Pwd=hunter7;'), 'Uid=app;Pwd=[redacted];');
    });

    test('credentials nested in JSON objects', () {
      final deep = redactCredentials(
          '{"config": {"db": {"host": "db1", "password": "hunter2"}}}');
      expect(deep, isNot(contains('hunter2')));
      expect(deep, contains('"host": "db1"'));

      final object = redactCredentials(
          '{"name": "svc", "credentials": {"user": "bob", "value": "hunter3", '
          '"extra": ["hunter4", {"k": "hunter5"}]}, "region": "eu"}');
      for (final secret in ['hunter3', 'hunter4', 'hunter5', 'bob']) {
        expect(object, isNot(contains(secret)), reason: secret);
      }
      expect(object, contains('"name": "svc"'));
      expect(object, contains('"region": "eu"'));

      // Cut off mid-object (a bounded preview): everything behind the key goes.
      final cut = redactCredentials('{"auth": {"user": "bob", "value": "hunt');
      expect(cut, isNot(contains('hunt')));
      expect(cut, isNot(contains('bob')));
    });

    test('token prefixes AIza, glpat-, npm_ and hf_', () {
      const tokens = [
        'AIzaSyA1234567890abcdefghijklmnopqrstuvw',
        'glpat-abcdefghij0123456789',
        'npm_abcdefghijklmnopqrstuvwxyz0123456789',
        'hf_abcdefghijklmnopqrstuvwxyzABCDEFGH',
      ];
      for (final token in tokens) {
        final out = redactCredentials('sent $token to the server');
        expect(out, 'sent [redacted] to the server', reason: token);
      }
    });

    test('a pair inside quotes and an unterminated quoted value', () {
      expect(redactCredentials("curl -d 'password=hunter2' host"),
          "curl -d 'password=[redacted]' host");
      final cut = redactCredentials('password="two words that were cut');
      expect(cut, isNot(contains('two')));
      expect(cut, isNot(contains('cut')));
    });

    test('ordinary prose and value-less flags are left alone', () {
      for (final text in [
        'Send a password reset email to the user.',
        'docker run -p 8080 -it image',
        'ssh -p 2222 host',
        'mysql -p shop',
        'The tool also takes --password',
        'mytool --password --verbose',
        'mytool --token\nnext line',
        'max_tokens=512 tokenizer=bpe author: bob',
        'PWD=/home/bob',
        'tests: 12 pass: 12 fail: 0',
        'see https://example.com:8443/path?page=2',
      ]) {
        expect(redactCredentials(text), text, reason: text);
      }
    });

    test('curl -u / --user user:pass redacts only the password', () {
      expect(
        redactCredentials('curl -u alice:s3cretPw https://api.example.com'),
        'curl -u alice:[redacted] https://api.example.com',
      );
      expect(
        redactCredentials('curl --user bob:hunter2 https://api.example.com'),
        'curl --user bob:[redacted] https://api.example.com',
      );
      expect(
        redactCredentials('curl --user=bob:hunter2 https://api.example.com'),
        'curl --user=bob:[redacted] https://api.example.com',
      );
      expect(
        redactCredentials('curl -ualice:s3cretPw https://api.example.com'),
        'curl -ualice:[redacted] https://api.example.com',
      );
      expect(
        redactCredentials('curl -u "alice:two words" https://api.example.com'),
        'curl -u "alice:[redacted]" https://api.example.com',
      );
      expect(
        redactCredentials('curl -u alice https://api.example.com'),
        'curl -u alice https://api.example.com',
      );
    });

    test('bare api key / access key / private key labels redact values', () {
      expect(redactCredentials('api key: secret-val-123'), 'api key: [redacted]');
      expect(redactCredentials('API Key: secret-val-456'), 'API Key: [redacted]');
      expect(redactCredentials('api key=secret-val-789'), 'api key=[redacted]');
      expect(redactCredentials('access key: secret-acc-123'), 'access key: [redacted]');
      expect(redactCredentials('private key: secret-prv-123'), 'private key: [redacted]');
    });

    test('JWT preceded by a hyphen is redacted', () {
      const jwt = 'eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3OCJ9.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV';
      expect(redactCredentials('prefix-$jwt'), 'prefix-[redacted]');
      expect(redactCredentials('-$jwt done'), '-[redacted] done');
    });
  });

  group('mergeReplayedTranscript alignment', () {
    test('a server transcript that starts later keeps the local head', () {
      final merged = mergeReplayedTranscript(
        const [_u1, _err1, _u2, _a2],
        [_user('u2'), _assistant('a2'), _user('u3'), _assistant('a3')],
      );
      expect(merged.map((m) => m.content),
          ['u1', _droppedText, 'u2', 'a2', 'u3', 'a3']);
      // The local-only rows are the local objects, untouched.
      expect(identical(merged[0], _u1), isTrue);
      expect(identical(merged[1], _err1), isTrue);
      expect(merged[1].error, isTrue);
      expect(merged[1].diagnostic, 'code: STREAM_DROPPED');
      expect(identical(merged[2], _u2), isTrue);
      // a2 keeps its own local fields; nothing of err1 moved onto it.
      expect(identical(merged[3], _a2), isTrue);
      expect(merged[3].toolRuns, [_run]);
      // The server's new turn carries no local fields at all.
      expect(merged[4].toolRuns, isEmpty);
      expect(merged[5].reasoning, isEmpty);
      expect(merged[5].responseMetadata, isNull);
      expect(merged[5].diagnostic, isEmpty);
      expect(merged[5].toolRuns, isEmpty);
      expect(merged[5].error, isFalse);
    });

    test('a shorter server transcript drops nothing', () {
      const local = [_u1, _err1, _u2, _a2];
      final onlyTail =
          mergeReplayedTranscript(local, [_user('u2'), _assistant('a2')]);
      expect(onlyTail, hasLength(4));
      for (var i = 0; i < local.length; i++) {
        expect(identical(onlyTail[i], local[i]), isTrue, reason: 'row $i');
      }

      // The server finished turn 1, which only failed locally: the answer
      // replaces the error bubble; the later local turn stays.
      final finished = mergeReplayedTranscript(
          local, [_user('u1'), _assistant('a1 completed')]);
      expect(finished.map((m) => m.content),
          ['u1', 'a1 completed', 'u2', 'a2']);
      expect(finished[1].error, isFalse);
      expect(identical(finished[3], _a2), isTrue);

      expect(mergeReplayedTranscript(local, const []), hasLength(4));
    });

    test('identical transcripts return the local messages themselves', () {
      const local = [_u1, _err1, _u2, _a2];
      final merged = mergeReplayedTranscript(local, [
        _user('u1'),
        _assistant(_droppedText),
        _user('u2'),
        _assistant('a2'),
      ]);
      expect(merged, hasLength(4));
      for (var i = 0; i < local.length; i++) {
        expect(identical(merged[i], local[i]), isTrue, reason: 'row $i');
      }
    });

    test('a local-only failed turn is kept beside a turn made elsewhere', () {
      final local = [
        _user('u1'),
        _assistant('a1'),
        _user('local only'),
        const ChatMessage(
            role: Role.assistant,
            content: 'Request failed',
            error: true,
            diagnostic: 'code: OFFLINE',
            toolRuns: [_run]),
      ];
      final merged = mergeReplayedTranscript(local, [
        _user('u1'),
        _assistant('a1'),
        _user('from the tui'),
        _assistant('tui answer'),
      ]);
      expect(merged.map((m) => m.content), [
        'u1',
        'a1',
        'local only',
        'Request failed',
        'from the tui',
        'tui answer',
      ]);
      expect(merged[3].error, isTrue);
      expect(merged[3].toolRuns, [_run]);
      expect(merged[5].toolRuns, isEmpty);
      expect(merged[5].diagnostic, isEmpty);
    });

    test('an answer the server finished drops the error diagnostic only', () {
      final merged = mergeReplayedTranscript(const [
        _u1,
        ChatMessage(
          role: Role.assistant,
          content: _droppedText,
          error: true,
          diagnostic: 'code: STREAM_DROPPED',
          reasoning: 'partial thought',
          toolRuns: [_run],
        ),
      ], [
        _user('u1'),
        _assistant('a1 completed'),
      ]);
      expect(merged[1].content, 'a1 completed');
      expect(merged[1].error, isFalse);
      expect(merged[1].diagnostic, isEmpty);
      expect(merged[1].reasoning, 'partial thought');
      expect(merged[1].toolRuns, [_run]);

      // A diagnostic on an answer that did not fail is not an error
      // diagnostic and stays.
      final kept = mergeReplayedTranscript(const [
        _u1,
        ChatMessage(
            role: Role.assistant, content: 'old', diagnostic: 'route: local'),
      ], [
        _user('u1'),
        _assistant('regenerated'),
      ]);
      expect(kept[1].content, 'regenerated');
      expect(kept[1].diagnostic, 'route: local');
    });

    test('syncThreadFromServer applies a shorter, shifted server transcript',
        () async {
      const threadId = 'chat-shift';
      expect(
          await ChatStore.save([
            ChatThread(
              id: threadId,
              title: 'u1',
              project: 'default',
              createdAt: DateTime(2026, 11, 30, 9),
              updatedAt: DateTime(2026, 11, 30, 9),
              messages: const [
                _u1,
                _err1,
                _u2,
                ChatMessage(
                    role: Role.assistant,
                    content: 'Stream dropped',
                    error: true,
                    diagnostic: 'code: STREAM_DROPPED'),
                ChatMessage(role: Role.user, content: 'never sent'),
              ],
            ),
          ]),
          isTrue);
      ChatStore.resetCache();
      final backend = FakeChatBackend()
        ..serverReplays[threadId] = const SessionReplay(
          sessionId: threadId,
          integrityValid: true,
          crashSafe: true,
          transcript: [
            ReplayMessage(role: 'user', content: 'u2', sequence: 1),
            ReplayMessage(role: 'assistant', content: 'a2 done', sequence: 2),
          ],
        );
      final c = ChatController(backend, model: 'sonder');
      await c.loadThreads();
      await c.syncThreadFromServer(threadId);
      expect(c.messages.map((m) => m.content),
          ['u1', _droppedText, 'u2', 'a2 done', 'never sent']);
      expect(c.messages[1].error, isTrue);
      expect(c.messages[3].error, isFalse);
      expect(c.messages[3].diagnostic, isEmpty);
      c.dispose();
    });
  });

  test('the in-memory thread list is capped, oldest first, open thread kept',
      () async {
    final old = ChatThread(
      id: 'chat-open-old',
      title: 'old but open',
      project: 'default',
      createdAt: DateTime.utc(2020, 1, 1),
      updatedAt: DateTime.utc(2020, 1, 1),
      messages: const [_u1, _a2],
    );
    expect(await ChatStore.save([old]), isTrue);
    ChatStore.resetCache();
    final backend = FakeChatBackend()
      ..serverSessions = SessionPage(sessions: [
        for (var i = 0; i < 400; i++)
          SessionSummary(
            id: 'srv-$i',
            title: 'Remote $i',
            turns: 1,
            updatedAt: DateTime.utc(2026, 11, 22).add(Duration(minutes: i)),
          ),
      ]);
    final c = ChatController(backend, model: 'sonder');
    await c.loadThreads();
    await c.syncServerSessions(force: true);
    expect(c.currentThreadId, 'chat-open-old');
    expect(c.threads.length, lessThan(401));
    expect(c.threads.any((t) => t.id == 'chat-open-old'), isTrue,
        reason: 'the open thread is the oldest and must survive');
    // The newest remote sessions stay; the oldest were let go.
    expect(c.threads.any((t) => t.id == 'srv-399'), isTrue);
    expect(c.threads.any((t) => t.id == 'srv-0'), isFalse);

    // A second sync of the same list changes nothing (no save/notify churn).
    final before = c.threads;
    var notified = 0;
    c.addListener(() => notified++);
    await c.syncServerSessions(force: true);
    expect(identical(c.threads, before), isTrue);
    expect(notified, 0);
    c.dispose();
  });

  test('the unsaved warning stays on while a v1 migration is still pending',
      () async {
    final legacy = ChatThread(
      id: 'legacy-1',
      title: 'legacy',
      project: 'default',
      createdAt: DateTime(2026, 9, 1),
      updatedAt: DateTime(2026, 9, 1),
      messages: const [_u1],
    );
    SharedPreferences.setMockInitialValues(<String, Object>{
      ChatStore.legacyKey: jsonEncode([legacy.toJson()]),
    });
    final store = _FailingStore()
      ..failWrites.addAll(['thread-legacy-1.json', 'migrated-v1']);
    ChatStore.backend = store;
    ChatStore.resetCache();
    final seen = <bool>[];
    void record() => seen.add(ChatStore.persistFailed.value);
    ChatStore.persistFailed.addListener(record);
    addTearDown(() => ChatStore.persistFailed.removeListener(record));

    final loaded = await ChatStore.load();
    expect(loaded.map((t) => t.id), ['legacy-1']);
    expect(ChatStore.persistFailed.value, isTrue);

    // The thread now writes, but the migration marker still cannot: the
    // migration is not complete, so the warning must not go away.
    store.failWrites.remove('thread-legacy-1.json');
    expect(await ChatStore.save(loaded), isTrue);
    await Future<void>.delayed(Duration.zero);
    expect(ChatStore.persistFailed.value, isTrue);
    expect(await ChatStore.save(loaded), isTrue);
    await Future<void>.delayed(Duration.zero);
    expect(ChatStore.persistFailed.value, isTrue);

    store.failWrites.clear();
    expect(await ChatStore.save(loaded), isTrue);
    await Future<void>.delayed(Duration.zero);
    expect(ChatStore.persistFailed.value, isFalse);
    // One edge up, one edge down: no flicker in between.
    expect(seen, [true, false]);
  });
}
