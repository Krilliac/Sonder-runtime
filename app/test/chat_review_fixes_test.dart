import 'dart:convert';

import 'package:flutter_test/flutter_test.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:sonder_runtime/api.dart';
import 'package:sonder_runtime/chat/backend.dart';
import 'package:sonder_runtime/chat/controller.dart';
import 'package:sonder_runtime/chat_store.dart';
import 'package:sonder_runtime/local_manager_models.dart';
import 'package:sonder_runtime/models.dart';

import 'chat_fakes.dart';

const _metadata = ChatResponseMetadata(
  completionId: 'cmpl-a2',
  model: 'sonder',
  tier: 'local',
  totalTokens: 42,
);

const _a1Run = ChatToolRun(
  id: 'run-a1',
  callId: 'aaaa1111bbbb2222',
  name: 'run_code',
  state: 'error',
  summary: 'print(1)',
  ok: false,
  error: 'stream dropped',
);

const _a2Run = ChatToolRun(
  id: 'run-a2',
  callId: 'cccc3333dddd4444',
  name: 'read_file',
  state: 'done',
  summary: 'path=notes.txt',
  ok: true,
  output: 'notes',
);

Future<String> _storedThreadJson(String id) async =>
    (await ChatStore.backend.read('thread-$id.json'))!;

void main() {
  setUp(() {
    SharedPreferences.setMockInitialValues(<String, Object>{});
    ChatStore.backend = PrefsChatStoreBackend();
    ChatStore.resetCache();
  });

  test(
      'replay merge keeps local-only fields per position and only takes '
      'server content where it differs', () async {
    const threadId = 'chat-merge';
    final local = ChatThread(
      id: threadId,
      title: 'u1',
      project: 'default',
      createdAt: DateTime(2026, 11, 30, 9),
      updatedAt: DateTime(2026, 11, 30, 9),
      messages: const [
        ChatMessage(role: Role.user, content: 'u1'),
        ChatMessage(
          role: Role.assistant,
          content: 'The connection dropped before the answer finished.',
          error: true,
          diagnostic: 'code: STREAM_DROPPED',
          toolRuns: [_a1Run],
        ),
        ChatMessage(role: Role.user, content: 'u2'),
        ChatMessage(
          role: Role.assistant,
          content: 'a2',
          reasoning: 'thought about a2',
          responseMetadata: _metadata,
          diagnostic: 'a2 diagnostic',
          toolRuns: [_a2Run],
        ),
      ],
    );
    expect(await ChatStore.save([local]), isTrue);
    ChatStore.resetCache();

    final backend = FakeChatBackend()
      ..serverReplays[threadId] = const SessionReplay(
        sessionId: threadId,
        integrityValid: true,
        crashSafe: true,
        transcript: [
          ReplayMessage(role: 'user', content: 'u1', sequence: 1),
          ReplayMessage(
              role: 'assistant', content: 'a1 completed', sequence: 2),
          ReplayMessage(role: 'user', content: 'u2', sequence: 3),
          ReplayMessage(role: 'assistant', content: 'a2', sequence: 4),
          ReplayMessage(role: 'user', content: 'u3 from tui', sequence: 5),
        ],
      );
    final c = ChatController(backend, model: 'sonder');
    await c.loadThreads();
    expect(c.currentThreadId, threadId);

    await c.syncThreadFromServer(threadId);
    final merged = c.messages;
    expect(merged.map((m) => m.content),
        ['u1', 'a1 completed', 'u2', 'a2', 'u3 from tui']);

    final a1 = merged[1];
    expect(a1.error, isFalse);
    expect(a1.toolRuns, [_a1Run]);
    // The diagnostic described the failure the server's answer replaces.
    expect(a1.diagnostic, isEmpty);

    final a2 = merged[3];
    expect(a2.reasoning, 'thought about a2');
    expect(a2.responseMetadata?.completionId, 'cmpl-a2');
    expect(a2.responseMetadata?.totalTokens, 42);
    expect(a2.diagnostic, 'a2 diagnostic');
    expect(a2.toolRuns, [_a2Run]);
    // The live cards are rebuilt from the kept tool runs.
    expect(c.entries[3].toolCalls.single.tool, 'read_file');

    // What is on disk keeps them too.
    await ChatStore.save(c.threads);
    final saved = ChatThread.fromJson(
        jsonDecode(await _storedThreadJson(threadId)) as Map<String, dynamic>);
    expect(saved.messages, hasLength(5));
    expect(saved.messages[1].content, 'a1 completed');
    expect(saved.messages[1].toolRuns, [_a1Run]);
    expect(saved.messages[3].reasoning, 'thought about a2');
    expect(saved.messages[3].responseMetadata?.completionId, 'cmpl-a2');
    expect(saved.messages[3].diagnostic, 'a2 diagnostic');
    expect(saved.messages[3].toolRuns, [_a2Run]);
    c.dispose();
  });

  test(
      'mergeReplayedTranscript keeps a local message the server lacks and '
      'gives a different server message no local fields', () {
    const local = [
      ChatMessage(role: Role.user, content: 'u1'),
      ChatMessage(
          role: Role.assistant, content: 'a1', toolRuns: [_a1Run]),
    ];
    const server = [
      ChatMessage(role: Role.user, content: 'u1'),
      ChatMessage(role: Role.user, content: 'a different turn'),
    ];
    final merged = mergeReplayedTranscript(local, server);
    expect(merged, hasLength(3));
    expect(identical(merged[0], local[0]), isTrue);
    // The server has no answer to u1: the local one stays, with its card.
    expect(identical(merged[1], local[1]), isTrue);
    expect(merged[2].role, Role.user);
    expect(merged[2].content, 'a different turn');
    expect(merged[2].toolRuns, isEmpty);
  });

  test('persisted tool cards redact credentials in summary, output and error',
      () async {
    const event = ChatStreamToolEvent(
      id: 'call-secret',
      callId: 'eeee5555ffff6666',
      tool: 'run_code',
      state: 'error',
      ok: false,
      preview: '{"password": "hunter2", "api_key": "sk-abc", '
          "'client_secret': 'dict-secret-1', \"user\": \"bob\"}",
      error: 'request failed: Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.'
          'eyJzdWIiOiIxMjM0NTY3ODkwIn0.c2lnbmF0dXJlLXZhbHVl '
          'with password=hunter3',
      result: ToolRunResult(
        ok: false,
        output: 'PATH=/usr/bin\n'
            'OPENAI_API_KEY=sk-live-0123456789abcdefghij\n'
            "DB_PASSWORD='p@ss w0rd'\n"
            'GITHUB_TOKEN=ghp_abcdefghijklmnopqrstuvwxyz0123\n'
            'DATABASE_URL=postgres://app:db-url-secret@db:5432/app\n'
            'max_tokens=512\n'
            'HOME=/home/x\n',
      ),
    );
    final run = toolRunFromEvent(event);
    await ChatStore.save([
      ChatThread(
        id: 'chat-secret',
        title: 't',
        project: 'default',
        createdAt: DateTime(2026, 11, 30),
        updatedAt: DateTime(2026, 11, 30),
        messages: [
          const ChatMessage(role: Role.user, content: 'go'),
          ChatMessage(role: Role.assistant, content: 'x', toolRuns: [run]),
        ],
      ),
    ]);
    final stored = await _storedThreadJson('chat-secret');
    for (final secret in [
      'hunter2',
      'sk-abc',
      'dict-secret-1',
      'eyJhbGciOiJIUzI1NiJ9',
      'hunter3',
      'sk-live-0123456789abcdefghij',
      'p@ss',
      'w0rd',
      'ghp_abcdefghijklmnopqrstuvwxyz0123',
      'db-url-secret',
    ]) {
      expect(stored, isNot(contains(secret)), reason: secret);
    }
    // What is not a credential stays readable.
    expect(run.summary, contains('"user": "bob"'));
    expect(run.summary, contains('"password": "[redacted]"'));
    expect(run.output, contains('PATH=/usr/bin'));
    expect(run.output, contains('HOME=/home/x'));
    expect(run.output, contains('max_tokens=512'));
    expect(run.output, contains('OPENAI_API_KEY=[redacted]'));
    expect(run.error, contains('request failed'));
  });

  test(
      'remote placeholder sessions never evict a local thread with messages',
      () async {
    final local = ChatThread(
      id: 'chat-local-only',
      title: 'never synced',
      project: 'default',
      createdAt: DateTime(2026, 11, 1),
      updatedAt: DateTime(2026, 11, 1),
      messages: const [
        ChatMessage(role: Role.user, content: 'never reached the server'),
        ChatMessage(role: Role.assistant, content: 'local answer'),
      ],
    );
    expect(await ChatStore.save([local]), isTrue);
    ChatStore.resetCache();

    final backend = FakeChatBackend()
      ..serverSessions = SessionPage(sessions: [
        for (var i = 0; i < 100; i++)
          SessionSummary(
            id: 'srv-$i',
            title: 'Remote $i',
            turns: 1,
            updatedAt: DateTime.utc(2026, 11, 22, 12, 0, i),
          ),
      ]);
    final c = ChatController(backend, model: 'sonder');
    await c.loadThreads();
    await c.syncServerSessions(force: true);
    expect(c.threads, hasLength(101));
    await ChatStore.save(c.threads);

    expect(await ChatStore.backend.list(), contains('thread-chat-local-only.json'));
    ChatStore.resetCache();
    final reloaded = await ChatStore.load();
    final kept = reloaded.where((t) => t.id == 'chat-local-only').single;
    expect(kept.messages, hasLength(2));
    c.dispose();
  });

  test('approveClientTool refuses a call that is no longer awaiting approval',
      () async {
    final backend = FakeChatBackend()
      ..clientExecHandler = (callId, tool, args, risk, mode, approved) async =>
          const ClientToolExecResult(ok: true, output: 'ran ok');
    final c = ChatController(backend, model: 'sonder')
      ..clientExecEnabled = true
      ..clientPermissionMode = 'manual';
    await c.loadThreads();
    final sendFut = c.send('run script');
    backend.lastTurn.tool(ChatStreamToolEvent.fromJson({
      'id': 'cafe0042deadbeef',
      'call_id': 'cafe0042deadbeef',
      'execution_target': 'client',
      'tool': 'run_code',
      'risk': 'execute',
      'phase': 'awaiting_client_result',
      'args': {'code': 'print(1)'},
    }));
    await Future<void>.delayed(Duration.zero);

    final approveDigest = c.live.value!.toolCalls.single.clientApprovalDigest;
    expect(
        (await c.approveClientTool(
                'cafe0042deadbeef', 'run_code', approveDigest))
            .status,
        ApprovalStatus.approved);
    final again = await c.approveClientTool(
        'cafe0042deadbeef', 'run_code', approveDigest);
    expect(again.status, ApprovalStatus.failed);
    expect(backend.clientToolExecs, hasLength(1));

    backend.lastTurn.done('done');
    await sendFut;
    c.dispose();
  });
}
