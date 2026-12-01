import 'dart:async';

import 'package:flutter/widgets.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:sonder_runtime/api.dart';
import 'package:sonder_runtime/chat/backend.dart';
import 'package:sonder_runtime/chat/connection.dart';
import 'package:sonder_runtime/chat/controller.dart';
import 'package:sonder_runtime/chat_store.dart';
import 'package:sonder_runtime/models.dart';

import 'chat_fakes.dart';

Future<ChatController> _start(
    WidgetTester tester, FakeChatBackend backend) async {
  SharedPreferences.setMockInitialValues(<String, Object>{});
  ChatStore.backend = PrefsChatStoreBackend();
  ChatStore.resetCache();
  final c = ChatController(backend, model: 'sonder');
  await c.start();
  await tester.pump();
  return c;
}

void main() {
  testWidgets('prose mentioning verbose errors is sent, not toggled locally',
      (tester) async {
    final backend = FakeChatBackend();
    final c = ChatController(backend, model: 'sonder');
    final before = c.verboseErrors;
    final sent = c.send('show the full traceback for this error');
    await tester.pump();
    expect(backend.lastTurn.request.history.last.content,
        'show the full traceback for this error');
    expect(c.verboseErrors, before);
    backend.lastTurn.done('answer');
    await sent;
    expect(c.localToggle('/verbose on'), contains('**on**'));
    expect(c.verboseErrors, isTrue);
    c.dispose();
  });

  testWidgets('switching to a non-admin identity drops server-only exports',
      (tester) async {
    final admin = FakeChatBackend()
      ..serverSessions = const SessionPage(
          sessions: [SessionSummary(id: 'x', title: 'Server chat')]);
    final c = ChatController(admin, model: 'sonder');
    await c.syncServerSessions(force: true);
    await tester.pump();
    expect(c.isServerSession('x'), isTrue);
    // The next identity gets a 403, which the backend reports as null.
    c.updateBackend(FakeChatBackend(serverUrl: 'https://other.example'),
        identityChanged: true);
    expect(c.isServerSession('x'), isFalse);
    await tester.pump();
    expect(c.isServerSession('x'), isFalse);
    // The new identity lists sessions, then is refused (null) or empty.
    final other = FakeChatBackend(serverUrl: 'https://other.example')
      ..serverSessions = admin.serverSessions;
    c.updateBackend(other, identityChanged: false);
    await c.syncServerSessions(force: true);
    expect(c.isServerSession('x'), isTrue);
    other.serverSessions = null;
    await c.syncServerSessions(force: true);
    expect(c.isServerSession('x'), isFalse);
    c.dispose();
  });

  testWidgets('control commands use runtime model despite concrete selection', (
    tester,
  ) async {
    final backend = FakeChatBackend();
    final c = ChatController(backend, model: 'qwen:27b');
    final control = c.send('/delegate make a file');
    await tester.pump();
    expect(backend.lastTurn.request.model, 'sonder');
    backend.lastTurn.done('started');
    await control;

    final ordinary = c.send('explain this code');
    await tester.pump();
    expect(backend.lastTurn.request.model, 'qwen:27b');
    backend.lastTurn.done('answer');
    await ordinary;
    c.dispose();
  });

  testWidgets(
      'slash commands route to sonder when code, fast, or named model selected; '
      'paths and comments keep selected model', (tester) async {
    final backend = FakeChatBackend();
    for (final selected in ['code', 'fast', 'qwen:27b']) {
      final c = ChatController(backend, model: selected);
      for (final cmd in [
        '/run',
        '/run_code print(1)',
        '/help',
        '/write notes.txt hi',
        '/test',
        '/build',
        '/stats',
      ]) {
        final t = c.send(cmd);
        await tester.pump();
        expect(backend.lastTurn.request.model, 'sonder',
            reason: '$cmd under $selected');
        backend.lastTurn.done('ok');
        await t;
      }
      for (final nonCmd in ['/etc/passwd', '// comment', 'hello world']) {
        final t = c.send(nonCmd);
        await tester.pump();
        expect(backend.lastTurn.request.model, selected,
            reason: '$nonCmd under $selected');
        backend.lastTurn.done('ok');
        await t;
      }
      c.dispose();
    }
  });
  testWidgets('a server wait status shows, repeats leave live untouched, a clear '
      'frame drops it', (tester) async {
    final backend = FakeChatBackend();
    final c = ChatController(backend, model: 'sonder');
    final sent = c.send('hello');
    await tester.pump();
    expect(c.live.value!.waitStatus, isNull);

    backend.lastTurn.status('waiting for memory to load m: need ~6.5 GiB');
    await tester.pump();
    final shown = c.live.value;
    expect(shown!.waitStatus, 'waiting for memory to load m: need ~6.5 GiB');

    // The same text again is not news: the live value is not even replaced.
    var notified = 0;
    c.live.addListener(() => notified++);
    backend.lastTurn.status('waiting for memory to load m: need ~6.5 GiB');
    await tester.pump();
    expect(notified, 0);
    expect(identical(c.live.value, shown), isTrue);

    // A changed text replaces it.
    backend.lastTurn.status('waiting to load m: every gpu GPU slot is busy');
    await tester.pump();
    expect(c.live.value!.waitStatus,
        'waiting to load m: every gpu GPU slot is busy');

    // The clearing frame drops it; a clear with nothing shown changes nothing.
    backend.lastTurn.status('');
    await tester.pump();
    expect(c.live.value!.waitStatus, isNull);
    final cleared = c.live.value;
    backend.lastTurn.status('');
    await tester.pump();
    expect(identical(c.live.value, cleared), isTrue);

    backend.lastTurn.done('answer');
    await sent;
    c.dispose();
  });

  testWidgets('the first answer text clears the wait status', (tester) async {
    final backend = FakeChatBackend();
    final c = ChatController(backend, model: 'sonder');
    final sent = c.send('hello');
    await tester.pump();
    backend.lastTurn.status('waiting for memory to load m');
    await tester.pump();
    expect(c.live.value!.waitStatus, 'waiting for memory to load m');
    backend.lastTurn.delta('Hi');
    await tester.pump();
    expect(c.live.value!.waitStatus, isNull);
    backend.lastTurn.done('Hi');
    await sent;
    c.dispose();
  });

  testWidgets('status poll never overlaps and idles at 5 s', (tester) async {
    final backend = FakeChatBackend()..statusDelay = const Duration(seconds: 3);
    final c = await _start(tester, backend);
    for (var i = 0; i < 30; i++) {
      await tester.pump(const Duration(seconds: 1));
    }
    expect(backend.maxConcurrentStatus, 1);
    // 3 s request + 5 s idle gap: about 4 requests in 30 s, never 30.
    expect(backend.statusCalls, inInclusiveRange(3, 5));
    c.dispose();
  });

  testWidgets('polls at 1 s only while a turn runs', (tester) async {
    final backend = FakeChatBackend();
    final c = await _start(tester, backend);
    await tester.pump(const Duration(seconds: 1));
    final idleStart = backend.statusCalls;
    await tester.pump(const Duration(seconds: 10));
    final idle = backend.statusCalls - idleStart;
    expect(idle, inInclusiveRange(1, 3));

    final sent = c.send('long question');
    await tester.pump();
    final busyStart = backend.statusCalls;
    for (var i = 0; i < 10; i++) {
      await tester.pump(const Duration(seconds: 1));
    }
    expect(backend.statusCalls - busyStart, inInclusiveRange(8, 11));
    backend.lastTurn.done('answer');
    await tester.pump();
    await sent;
    c.dispose();
  });

  testWidgets('no status requests while the app is paused', (tester) async {
    final backend = FakeChatBackend();
    final c = await _start(tester, backend);
    await tester.pump(const Duration(seconds: 1));
    c.handleLifecycle(AppLifecycleState.inactive);
    c.handleLifecycle(AppLifecycleState.hidden);
    c.handleLifecycle(AppLifecycleState.paused);
    final before = backend.statusCalls;
    await tester.pump(const Duration(minutes: 2));
    expect(backend.statusCalls, before);

    c.handleLifecycle(AppLifecycleState.resumed);
    await tester.pump();
    expect(backend.statusCalls, before + 1);
    c.dispose();
  });

  testWidgets('identical polls do not notify the controller', (tester) async {
    final backend = FakeChatBackend();
    final c = await _start(tester, backend);
    await tester.pump(const Duration(seconds: 1));
    var notifications = 0;
    var statusChanges = 0;
    c.addListener(() => notifications++);
    c.status.addListener(() => statusChanges++);
    for (var i = 0; i < 10; i++) {
      await c.pollStatus();
    }
    expect(notifications, 0);
    // The status notifier gets the fresh value; only the strip listens.
    expect(statusChanges, lessThanOrEqualTo(10));
    c.dispose();
  });

  testWidgets('a status failure is a word, not a green dot', (tester) async {
    final backend = FakeChatBackend()
      ..statusError = SonderException('Server returned HTTP 421.');
    final c = await _start(tester, backend);
    await tester.pump();
    expect(c.connection.value.state, ConnState.refused);
    expect(c.connection.value.sentence, contains('refused this address'));

    backend.statusError =
        SonderException('Cannot reach server: SocketException');
    await c.pollStatus();
    expect(c.connection.value.state, ConnState.unreachable);
    expect(c.connection.value.isOffline, isTrue);

    backend.statusError = null;
    await c.pollStatus();
    expect(c.connection.value.state, ConnState.connected);
    c.dispose();
  });

  testWidgets('streamed deltas build the pending reply, done replaces it',
      (tester) async {
    final backend = FakeChatBackend();
    final c = await _start(tester, backend);
    final sent = c.send('hello');
    await tester.pump();
    final turn = backend.lastTurn;
    turn.phase('routing');
    turn.delta('Hel');
    turn.delta('lo, ');
    await tester.pump();
    expect(c.entries.last.message.pending, isTrue);
    expect(c.entries.last.message.content, 'Hello, ');
    expect(c.live.value?.phase, 'routing');

    turn.done('Hello, world.');
    await tester.pump();
    await sent;
    expect(c.entries.last.message.pending, isFalse);
    expect(c.entries.last.message.content, 'Hello, world.');
    expect(c.sending, isFalse);
    expect(c.live.value, isNull);
    c.dispose();
  });

  testWidgets('send() itself refuses an account line with a password',
      (tester) async {
    final backend = FakeChatBackend();
    final c = await _start(tester, backend);
    final before = c.entries.length;
    await c.send('/login bob hunter2');
    await tester.pump();
    expect(backend.turns, isEmpty);
    expect(c.entries.length, before);
    c.dispose();
  });

  testWidgets('undo deleting an active first turn restores its prompt',
      (tester) async {
    final backend = FakeChatBackend();
    final c = await _start(tester, backend);
    final thread = c.currentThread;
    final sent = c.send('Keep this prompt');
    await tester.pump();
    expect(
        c.threads.firstWhere((t) => t.id == thread.id).messages.single.content,
        'Keep this prompt');

    final deleted = await c.deleteThread(thread);
    await tester.pump();
    await sent;
    await c.restoreThread(deleted);
    expect(
        c.currentThread.messages.map((m) => m.content), ['Keep this prompt']);
    expect((await ChatStore.load()).single.messages.map((m) => m.content),
        ['Keep this prompt']);
    c.dispose();
  });

  testWidgets('cancelling the first turn rotates the session', (tester) async {
    final backend = FakeChatBackend();
    final c = await _start(tester, backend);
    final thread = c.currentThreadId;
    final first = c.send('start something');
    await tester.pump();
    expect(backend.lastTurn.request.sessionId, thread);
    expect(backend.lastTurn.request.historyMode, isNull);

    final restored = c.cancel();
    await tester.pump();
    await first;
    expect(restored, 'start something');
    expect(backend.turns.first.cancels, 1);
    expect(c.entries, isEmpty);

    final second = c.send('something else');
    await tester.pump();
    final request = backend.lastTurn.request;
    expect(request.sessionId, isNot(thread));
    expect(request.sessionId, '$thread-1');
    expect(request.historyMode, 'client');
    expect(request.history.map((m) => m.content), ['something else']);
    backend.lastTurn.done('ok');
    await tester.pump();
    await second;

    // A later cancel is not a first turn: no second rotation.
    final third = c.send('again');
    await tester.pump();
    c.cancel();
    await tester.pump();
    await third;
    final fourth = c.send('once more');
    await tester.pump();
    expect(backend.lastTurn.request.sessionId, '$thread-1');
    backend.lastTurn.done('ok');
    await tester.pump();
    await fourth;
    c.dispose();
  });

  testWidgets('a transport failure is retryable and Retry resends once',
      (tester) async {
    final backend = FakeChatBackend();
    final c = await _start(tester, backend);
    final sent = c.send('question');
    await tester.pump();
    backend.lastTurn.fail(SonderException('Could not reach http://x.'));
    await tester.pump();
    await sent;
    final error = c.entries.last;
    expect(error.message.error, isTrue);
    expect(error.retryable, isTrue);
    expect(error.elapsedMs, isNotNull);

    final again = c.retry(error.id);
    await tester.pump();
    expect(backend.turns, hasLength(2));
    expect(backend.lastTurn.request.history.last.content, 'question');
    expect(c.entries.where((e) => e.message.role == Role.user), hasLength(1));
    backend.lastTurn.done('fine');
    await tester.pump();
    await again;
    c.dispose();
  });

  testWidgets(
      'a 403 on the mode route makes the chip read-only until the '
      'account changes', (tester) async {
    final backend = FakeChatBackend()
      ..mode = permissionModeFor('manual')
      ..modeWriteError = SonderException(
          "{message: permission mode changes need an administrator, code: FORBIDDEN}");
    final c = await _start(tester, backend);
    await tester.pump();
    final (outcome, text) =
        await c.requestModeChange('plan', confirm: (_, __) async => true);
    expect(outcome, ModeChangeOutcome.readOnly);
    expect(text, isNot(contains('{')));
    expect(c.modeReadOnly, isTrue);

    // Further requests are refused locally, with no POST.
    await c.requestModeChange('manual', confirm: (_, __) async => true);
    expect(backend.modePosts, ['plan']);

    c.updateBackend(
        FakeChatBackend(serverUrl: 'http://other:11435')
          ..mode = permissionModeFor('manual'),
        identityChanged: true);
    expect(c.modeReadOnly, isFalse);
    c.dispose();
  });

  testWidgets(
      'a local-open refusal of a raise shows the server text and leaves '
      'the chip writable', (tester) async {
    const serverText = 'raising the permission mode from manual to auto is '
        'refused: this server runs in local-open mode. Run /mode auto at the '
        'Sonder console. Lowering the mode is allowed here.';
    final backend = FakeChatBackend()
      ..mode = permissionModeFor('manual')
      ..modeWriteError = SonderException(serverText,
          httpStatus: 403, code: 'PERMISSION_MODE_ESCALATION_REFUSED');
    final c = await _start(tester, backend);
    await tester.pump();
    final (outcome, text) =
        await c.requestModeChange('auto', confirm: (_, __) async => true);
    expect(outcome, ModeChangeOutcome.failed);
    expect(text, serverText);
    expect(c.modeReadOnly, isFalse);
    expect(c.permissionMode?.mode, 'manual');

    // Lowering is still sent to the server.
    backend.modeWriteError = null;
    await c.requestModeChange('plan', confirm: (_, __) async => true);
    expect(backend.modePosts, ['auto', 'plan']);
    c.dispose();
  });

  testWidgets('a stale mode write error cannot change the new backend mode',
      (tester) async {
    for (final error in <Object>[
      SonderException('{message: denied, code: FORBIDDEN}'),
      SonderException('old backend failed'),
      StateError('old backend failed'),
    ]) {
      final old = _DelayedModeWriteBackend()
        ..mode = permissionModeFor('manual');
      final c = await _start(tester, old);
      final write = c.requestModeChange('auto', confirm: (_, __) async => true);
      await tester.pump();

      final next = FakeChatBackend(serverUrl: 'http://new-host:11435')
        ..mode = permissionModeFor('plan');
      c.updateBackend(next, identityChanged: true);
      await tester.pump();
      expect(c.permissionMode?.mode, 'plan');

      old.modeWrite.completeError(error);
      await write;
      await tester.pump();
      expect(c.permissionMode?.mode, 'plan');
      expect(c.modeReadOnly, isFalse);
      c.dispose();
    }
  });

  testWidgets('raising asks first; lowering does not', (tester) async {
    final backend = FakeChatBackend()..mode = permissionModeFor('manual');
    final c = await _start(tester, backend);
    await tester.pump();
    final asked = <String>[];
    Future<bool> decline(String from, String to) async {
      asked.add('$from->$to');
      return false;
    }

    var (outcome, _) = await c.requestModeChange('auto', confirm: decline);
    expect(outcome, ModeChangeOutcome.declined);
    expect(backend.modePosts, isEmpty);
    expect(asked, ['manual->auto']);

    (outcome, _) =
        await c.requestModeChange('auto', confirm: (_, __) async => true);
    expect(outcome, ModeChangeOutcome.changed);
    expect(backend.modePosts, ['auto']);

    (outcome, _) = await c.requestModeChange('plan', confirm: decline);
    expect(outcome, ModeChangeOutcome.changed);
    expect(backend.modePosts, ['auto', 'plan']);
    expect(asked, ['manual->auto']);
    c.dispose();
  });

  testWidgets(
      'late polls from the old server are dropped and the new one '
      'refreshes at once', (tester) async {
    final old = _GatedBackend(serverUrl: 'http://old-host:11435');
    final c = await _start(tester, old);
    await tester.pump();
    expect(old.status.isCompleted, isFalse);

    final next = FakeChatBackend(serverUrl: 'http://new-host:11435')
      ..mode = permissionModeFor('manual')
      ..models = const ['new-model'];
    c.updateBackend(next, identityChanged: true);
    await tester.pump();
    // The new identity's poll and mode read are not blocked by the old ones.
    expect(next.statusCalls, 1);
    expect(c.permissionMode?.mode, 'manual');
    expect(c.connection.value.isOffline, isFalse);

    // The old server answers late: a timeout, a high mode, its models.
    old.status.completeError(TimeoutException('old host'));
    old.modeGate.complete(permissionModeFor('auto'));
    old.modelsGate.complete(const ['old-model']);
    await tester.pump();
    await tester.pump();
    expect(c.permissionMode?.mode, 'manual');
    expect(c.connection.value.isOffline, isFalse);
    expect(c.models, isNot(contains('old-model')));

    // A raise on the new server is still confirmed.
    final asked = <String>[];
    await c.requestModeChange('auto', confirm: (from, to) async {
      asked.add('$from->$to');
      return false;
    });
    expect(asked, ['manual->auto']);
    c.dispose();
  });

  testWidgets(
      'Stop after switching away and back restores the prompt and rotates',
      (tester) async {
    final backend = FakeChatBackend();
    final c = await _start(tester, backend);
    final threadA = c.currentThread;
    final first = c.send('first question');
    await tester.pump();

    c.newChat();
    await tester.pump();
    c.switchThread(threadA);
    await tester.pump();

    final restored = c.cancel();
    await tester.pump();
    await first;
    expect(restored, 'first question');
    expect(c.entries, isEmpty);
    expect(c.currentThread.messages, isEmpty);

    final second = c.send('next');
    await tester.pump();
    expect(backend.lastTurn.request.sessionId, '${threadA.id}-1');
    expect(backend.lastTurn.request.historyMode, 'client');
    backend.lastTurn.done('ok');
    await tester.pump();
    await second;
    c.dispose();
  });

  testWidgets('deleteThread and restoreThread persist session rotation counters',
      (tester) async {
    final backend = FakeChatBackend();
    final c = await _start(tester, backend);
    final thread = c.currentThread;
    final first = c.send('first turn');
    await tester.pump();
    c.cancel();
    await tester.pump();
    await first;
    expect(await ChatStore.loadSessions(), {thread.id: 1});

    final deleted = await c.deleteThread(thread);
    expect(await ChatStore.loadSessions(), isEmpty);

    await c.restoreThread(deleted);
    expect(await ChatStore.loadSessions(), {thread.id: 1});
    c.dispose();
  });

  testWidgets(
      'context meter tracks active thread session instead of stale default',
      (tester) async {
    final backend = FakeChatBackend();
    backend.statusBuilder = (sessionId, project) => SystemInfo.fromJson({
          'context': {
            'session': 'default',
            'estimated_tokens': 8732,
            'context_limit': 32768,
            'context_percent': 26.6,
            'status': 'healthy',
          },
        });
    final c = await _start(tester, backend);
    final threadA = c.currentThread;

    // Fresh thread ignores stale 'default' session usage and passes its own session id.
    expect(backend.statusSessionIds, contains(threadA.id));
    expect(c.status.value?.context?.estimatedTokens, 0);
    expect(c.status.value?.context?.contextPercent, 0.0);

    // Sending a turn advances the context meter immediately.
    final replyText = List.filled(40, 'context measurement token').join(' ');
    final turn = c.send('Measure the active thread context usage please.');
    await tester.pump();
    backend.lastTurn.done(replyText);
    await tester.pump();
    await turn;
    final tokensAfterTurn = c.status.value?.context?.estimatedTokens ?? 0;
    expect(tokensAfterTurn, greaterThan(0));
    expect(c.status.value?.context?.contextPercent ?? 0, greaterThan(0));

    // Starting a new chat resets the meter to 0% and polls with the new session id.
    c.newChat();
    await tester.pump();
    final threadB = c.currentThread;
    expect(threadB.id, isNot(threadA.id));
    expect(c.status.value?.context?.estimatedTokens, 0);
    expect(c.status.value?.context?.contextPercent, 0.0);
    expect(backend.statusSessionIds.last, threadB.id);

    // Switching back restores thread A's context usage.
    c.switchThread(threadA);
    await tester.pump();
    expect(c.status.value?.context?.estimatedTokens, tokensAfterTurn);
    c.dispose();
  });

  testWidgets('syncServerSessions follows pagination cursors across pages',
      (tester) async {
    final backend = _PaginatedSessionsBackend({
      '': SessionPage(
        sessions: [
          SessionSummary(
            id: 'srv-1',
            title: 'First page session',
            turns: 1,
            updatedAt: DateTime.utc(2026, 11, 22, 12, 3),
          ),
        ],
        next: 'cur-2',
      ),
      'cur-2': SessionPage(
        sessions: [
          SessionSummary(
            id: 'srv-2',
            title: 'Second page session',
            turns: 1,
            updatedAt: DateTime.utc(2026, 11, 22, 12, 2),
          ),
        ],
        next: 'cur-3',
      ),
      'cur-3': SessionPage(
        sessions: [
          SessionSummary(
            id: 'srv-3',
            title: 'Third page session',
            turns: 1,
            updatedAt: DateTime.utc(2026, 11, 22, 12, 1),
          ),
        ],
        next: '',
      ),
    });

    final c = await _start(tester, backend);
    backend.requestedCursors.clear();
    await c.syncServerSessions(force: true);
    await tester.pump();

    expect(backend.requestedCursors, ['', 'cur-2', 'cur-3']);
    final ids = c.threads.map((t) => t.id).toSet();
    expect(ids, containsAll(['srv-1', 'srv-2', 'srv-3']));
    c.dispose();
  });

  testWidgets('syncServerSessions stops on repeating cursor and generation change',
      (tester) async {
    final page2Gate = Completer<SessionPage?>();
    final backend = _PaginatedSessionsBackend(
      {
        '': SessionPage(
          sessions: [
            SessionSummary(
              id: 'srv-old',
              title: 'Old server session',
              turns: 1,
              updatedAt: DateTime.utc(2026, 11, 22, 12, 0),
            ),
          ],
          next: 'cur-2',
        ),
      },
      delayedCursors: {'cur-2': page2Gate.future},
    );

    final c = await _start(tester, backend);
    // The startup sync is already awaiting page2Gate; switch identity before it resolves.
    final nextBackend = FakeChatBackend(serverUrl: 'http://127.0.0.1:11436');
    c.updateBackend(nextBackend, identityChanged: true);
    page2Gate.complete(SessionPage(
      sessions: [
        SessionSummary(
          id: 'srv-stale-page2',
          title: 'Stale',
          turns: 1,
          updatedAt: DateTime.utc(2026, 11, 22, 12, 1),
        ),
      ],
    ));
    await tester.pump();
    expect(c.threads.any((t) => t.id == 'srv-stale-page2'), isFalse);

    // Repeating cursor must not loop forever.
    final loopingBackend = _PaginatedSessionsBackend({
      '': const SessionPage(
        sessions: [SessionSummary(id: 'srv-loop', title: 'Loop', turns: 1)],
        next: 'same-cursor',
      ),
      'same-cursor': const SessionPage(
        sessions: [SessionSummary(id: 'srv-loop-2', title: 'Loop2', turns: 1)],
        next: 'same-cursor',
      ),
    });
    c.updateBackend(loopingBackend, identityChanged: true);
    await tester.pump();
    loopingBackend.requestedCursors.clear();
    await c.syncServerSessions(force: true);
    expect(loopingBackend.requestedCursors, ['', 'same-cursor']);
    c.dispose();
  });

  testWidgets(
      'syncThreadFromServer merges same-length replay when an earlier message changed',
      (tester) async {
    final backend = FakeChatBackend();
    final c = await _start(tester, backend);
    final t1 = c.send('first question');
    await tester.pump();
    backend.lastTurn.done('old first answer');
    await t1;
    final t2 = c.send('second question');
    await tester.pump();
    backend.lastTurn.done('same final answer');
    await t2;

    final threadId = c.currentThreadId;
    backend.serverReplays[threadId] = SessionReplay(
      sessionId: threadId,
      integrityValid: true,
      crashSafe: true,
      transcript: const [
        ReplayMessage(role: 'user', content: 'first question', sequence: 1),
        ReplayMessage(
            role: 'assistant', content: 'regenerated first answer', sequence: 2),
        ReplayMessage(role: 'user', content: 'second question', sequence: 3),
        ReplayMessage(
            role: 'assistant', content: 'same final answer', sequence: 4),
      ],
    );

    await c.syncThreadFromServer(threadId);
    await tester.pump();
    expect(c.messages, hasLength(4));
    expect(c.messages[1].content, 'regenerated first answer');
    c.dispose();
  });

  test('transcriptsDiffer checks every message role, content, and error state',
      () {
    const base = [
      ChatMessage(role: Role.user, content: 'q1'),
      ChatMessage(role: Role.assistant, content: 'a1'),
      ChatMessage(role: Role.user, content: 'q2'),
      ChatMessage(role: Role.assistant, content: 'a2'),
    ];
    expect(transcriptsDiffer(base, base), isFalse);
    expect(
      transcriptsDiffer(base, [
        base[0],
        const ChatMessage(role: Role.assistant, content: 'a1 edited'),
        base[2],
        base[3],
      ]),
      isTrue,
    );
    expect(
      transcriptsDiffer(base, [
        base[0],
        const ChatMessage(role: Role.user, content: 'a1'),
        base[2],
        base[3],
      ]),
      isTrue,
    );
    expect(
      transcriptsDiffer(base, [
        base[0],
        const ChatMessage(role: Role.assistant, content: 'a1', error: true),
        base[2],
        base[3],
      ]),
      isTrue,
    );
    expect(transcriptsDiffer(base, base.sublist(0, 3)), isTrue);
  });

  testWidgets(
      'tool-call cards persist across thread switch and restart without approval tokens',
      (tester) async {
    final backend = FakeChatBackend();
    final c = await _start(tester, backend);
    final originalThreadId = c.currentThreadId;

    final sent = c.send('run tools');
    await tester.pump();
    backend.lastTurn.tool(const ChatStreamToolEvent(
      id: 'call-done-1',
      callId: 'aaaa1111bbbb2222',
      digest:
          '1111111111111111111111111111111111111111111111111111111111111111',
      tool: 'run_code',
      language: 'python',
      preview: 'print(42)',
      backend: 'isolated',
      state: 'done',
      ok: true,
      result: ToolRunResult(ok: true, output: '42'),
    ));
    backend.lastTurn.tool(const ChatStreamToolEvent(
      id: 'call-client-2',
      callId: 'cccc3333dddd4444',
      digest:
          '2222222222222222222222222222222222222222222222222222222222222222',
      tool: 'write_file',
      preview: 'path=notes.txt',
      backend: 'client',
      executionTarget: 'client',
      phase: 'awaiting_client_result',
      state: 'awaiting_client_approval',
      risk: 'high',
      companionApprovalToken: 'secret-approval-token-never-store',
      companionArgsDigest: 'secret-args-digest',
    ));
    backend.lastTurn.done('Finished tool turn.');
    await tester.pump();
    await sent;
    await tester.pump();

    expect(c.entries.last.toolCalls, hasLength(2));

    // Switch away and back: tool cards must survive.
    c.newChat();
    await tester.pump();
    final originalThread =
        c.threads.firstWhere((t) => t.id == originalThreadId);
    c.switchThread(originalThread);
    await tester.pump();

    expect(c.entries.last.toolCalls, hasLength(2));
    expect(c.entries.last.toolCalls[0].tool, 'run_code');
    expect(c.entries.last.toolCalls[0].state, 'done');
    expect(c.entries.last.toolCalls[0].result?.output, '42');
    expect(c.entries.last.toolCalls[1].tool, 'write_file');
    expect(c.entries.last.toolCalls[1].state, 'expired');
    expect(c.entries.last.toolCalls[1].companionApprovalToken, isEmpty);

    // Persisted storage must never contain approval tokens.
    final stored = await storedChatText();
    expect(stored, isNot(contains('secret-approval-token-never-store')));
    expect(stored, isNot(contains('secret-args-digest')));

    // Simulate app restart with a brand-new controller.
    c.dispose();
    ChatStore.resetCache();
    final restarted = ChatController(backend, model: 'sonder');
    await restarted.loadThreads();
    await tester.pump();
    final reloadedThread =
        restarted.threads.firstWhere((t) => t.id == originalThreadId);
    restarted.switchThread(reloadedThread);
    await tester.pump();

    expect(restarted.entries.last.toolCalls, hasLength(2));
    expect(restarted.entries.last.toolCalls[0].tool, 'run_code');
    expect(restarted.entries.last.toolCalls[0].state, 'done');
    expect(
      restarted.entries.last.toolCalls[0].digest,
      '1111111111111111111111111111111111111111111111111111111111111111',
    );
    expect(restarted.entries.last.toolCalls[0].preview, 'print(42)');
    expect(restarted.entries.last.toolCalls[1].tool, 'write_file');
    expect(restarted.entries.last.toolCalls[1].state, 'expired');
    expect(restarted.entries.last.toolCalls[1].error, isNotEmpty);
    restarted.dispose();
  });

  testWidgets(
      'failed session rotation write retries, surfaces failure, keeps counter, and flushes on recovery',
      (tester) async {
    final storeBackend = _FailingSessionsStoreBackend();
    SharedPreferences.setMockInitialValues(<String, Object>{});
    ChatStore.backend = storeBackend;
    ChatStore.resetCache();

    final chatBackend = FakeChatBackend();
    final c = ChatController(chatBackend, model: 'sonder');
    await c.start();
    await tester.pump();
    final threadId = c.currentThreadId;

    // Fail writes to sessions.json, then cancel a first turn to trigger rotation.
    storeBackend.failSessionsWrites = true;
    final announcements = <String>[];
    c.onAnnounce = announcements.add;
    final sent = c.send('first prompt');
    await tester.pump();
    c.cancel();
    await sent;
    await tester.pump();

    expect(c.sessionFor(threadId), '$threadId-1');
    expect(storeBackend.sessionWriteAttempts, greaterThanOrEqualTo(2));
    expect(c.sessionRotationPersistFailed, isTrue);
    expect(c.sessionRotationNotice, isNotNull);
    expect(ChatStore.persistFailed.value, isTrue);
    expect(announcements.any((a) => a.toLowerCase().contains('session')), isTrue);

    // Recovering storage flushes the pending counter on the next turn save.
    storeBackend.failSessionsWrites = false;
    final second = c.send('retry prompt');
    await tester.pump();
    expect(chatBackend.lastTurn.request.sessionId, '$threadId-1');
    chatBackend.lastTurn.done('ok');
    await tester.pump();
    await second;
    await tester.pump();

    expect(await ChatStore.loadSessions(), {threadId: 1});
    expect(c.sessionRotationPersistFailed, isFalse);
    expect(c.sessionRotationNotice, isNull);
    expect(ChatStore.persistFailed.value, isFalse);
    c.dispose();
  });
}

class _DelayedModeWriteBackend extends FakeChatBackend {
  final modeWrite = Completer<PermissionMode>();

  @override
  Future<PermissionMode> setPermissionMode(String next,
      {bool confirmBypass = false}) {
    modePosts.add(next);
    modeRequests.add((next, confirmBypass));
    return modeWrite.future;
  }
}

/// A backend whose status, mode and model reads wait until completed.
class _GatedBackend extends FakeChatBackend {
  _GatedBackend({super.serverUrl});

  final status = Completer<SystemInfo>();
  final modeGate = Completer<PermissionMode?>();
  final modelsGate = Completer<List<String>>();

  @override
  Future<SystemInfo> systemInfo({String? sessionId, String? project}) => status.future;

  @override
  Future<PermissionMode?> fetchPermissionMode() => modeGate.future;

  @override
  Future<List<String>> listModels() => modelsGate.future;
}

class _PaginatedSessionsBackend extends FakeChatBackend
    implements PaginatedServerSessionsBackend {
  final Map<String, SessionPage> pages;
  final Map<String, Future<SessionPage?>> delayedCursors;
  final List<String> requestedCursors = <String>[];

  _PaginatedSessionsBackend(
    this.pages, {
    this.delayedCursors = const <String, Future<SessionPage?>>{},
  });

  @override
  Future<SessionPage?> listServerSessions({int limit = 50}) =>
      listServerSessionsPage(limit: limit);

  @override
  Future<SessionPage?> listServerSessionsPage({
    int limit = 50,
    String after = '',
  }) async {
    listServerSessionsCalls++;
    requestedCursors.add(after);
    final delayed = delayedCursors[after];
    if (delayed != null) return delayed;
    return pages[after];
  }
}

class _FailingSessionsStoreBackend implements ChatStoreBackend {
  final Map<String, String> files = <String, String>{};
  bool failSessionsWrites = false;
  int sessionWriteAttempts = 0;

  @override
  Future<List<String>> list() async => files.keys.toList();

  @override
  Future<String?> read(String name) async => files[name];

  @override
  Future<void> write(String name, String data) async {
    if (name == 'sessions.json') {
      sessionWriteAttempts++;
      if (failSessionsWrites) {
        throw StateError('sessions.json write rejected');
      }
    }
    files[name] = data;
  }

  @override
  Future<void> delete(String name) async => files.remove(name);

  @override
  Future<void> rename(String from, String to) async {
    final v = files.remove(from);
    if (v != null) files[to] = v;
  }
}
