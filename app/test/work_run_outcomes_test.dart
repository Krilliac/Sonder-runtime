// A routed work run can finish as `delegated` (its fleet/Autopilot child took
// over) or `busy` (the host had no capacity to start it), not only `returned`
// or an error.  The client used to map both to `unknown`, so a hand-off
// rendered as "ended with an unknown outcome" with the error styling.
import 'package:flutter_test/flutter_test.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:sonder_runtime/api.dart';
import 'package:sonder_runtime/chat/controller.dart';
import 'package:sonder_runtime/chat_store.dart';
import 'package:sonder_runtime/models.dart';
import 'package:sonder_runtime/runtime/work_runs_panel.dart';
import 'package:sonder_runtime/ui/status_vocab.dart';

import 'chat_fakes.dart';

const _runId = 'wr-fbf1b10652354ee4bb42f56a91db2f4d';
const _ack = 'I will work on: spawn agents. Mode: autopilot.';

Future<(ChatController, int)> _routedTurn(WidgetTester tester) async {
  SharedPreferences.setMockInitialValues(<String, Object>{});
  ChatStore.backend = PrefsChatStoreBackend();
  ChatStore.resetCache();
  final backend = FakeChatBackend()
    ..autoReply = _ack
    ..autoMetadata = const ChatResponseMetadata(
      workRunId: _runId,
      workStatus: 'running',
      acknowledgement: _ack,
    );
  final c = ChatController(backend, model: 'sonder');
  await c.start();
  await tester.pump();
  await c.send('spawn agents');
  await tester.pump();
  final entry = c.entries.lastWhere((e) => e.message.role == Role.assistant);
  return (c, entry.id);
}

void main() {
  test('busy and delegated statuses survive parsing', () {
    for (final status in ['busy', 'delegated']) {
      expect(WorkRun.fromJson({'id': _runId, 'status': status}).status, status);
    }
    expect(
        WorkRun.fromJson({'id': _runId, 'status': 'bogus'}).status, 'unknown');
  });

  test('delegated runs with output report hasAnswer; busy runs do not', () {
    expect(
      const WorkRun(
        id: _runId,
        status: 'delegated',
        output: 'autopilot started',
      ).hasAnswer,
      isTrue,
    );
    expect(
      const WorkRun(id: _runId, status: 'delegated').hasAnswer,
      isFalse,
    );
    expect(
      const WorkRun(
        id: _runId,
        status: 'busy',
        output: 'autopilot not started: capacity reached',
      ).hasAnswer,
      isFalse,
    );
  });

  test('the runs panel names busy and delegated runs', () {
    const delegated = WorkRun(id: _runId, status: 'delegated');
    const busy = WorkRun(id: _runId, status: 'busy');
    expect(workRunStatus(delegated), StatusKind.ok);
    expect(workRunWord(delegated), 'handed off');
    expect(workRunStatus(busy), StatusKind.warn);
    expect(workRunWord(busy), 'busy');
  });

  testWidgets('a delegated run settles as an answer, not an error',
      (tester) async {
    final (c, entryId) = await _routedTurn(tester);
    await c.resolveWorkRun(
      entryId,
      const WorkRun(
        id: _runId,
        status: 'delegated',
        finalSummary: 'Autopilot delegated. Result: run ap-1 is planning.',
        output: 'autopilot started\nrun ap-1',
      ),
    );
    final message = c.entries.firstWhere((e) => e.id == entryId).message;
    expect(message.error, isFalse);
    expect(message.content, startsWith(_ack));
    expect(message.content, contains('autopilot started'));
    expect(message.content, isNot(contains('unknown outcome')));
    c.dispose();
  });

  testWidgets('a busy run says the host was busy', (tester) async {
    final (c, entryId) = await _routedTurn(tester);
    await c.resolveWorkRun(
      entryId,
      const WorkRun(
        id: _runId,
        status: 'busy',
        output: 'autopilot not started: capacity reached',
      ),
    );
    final message = c.entries.firstWhere((e) => e.id == entryId).message;
    expect(message.error, isTrue);
    expect(
        message.content,
        startsWith(
            'Work run $_runId did not start because the host was busy.'));
    expect(message.content, isNot(contains('unknown outcome')));
    c.dispose();
  });
}
