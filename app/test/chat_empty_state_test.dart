import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:sonder_runtime/api.dart';
import 'package:sonder_runtime/chat/connection.dart';
import 'package:sonder_runtime/chat/controller.dart';
import 'package:sonder_runtime/chat_store.dart';
import 'package:sonder_runtime/models.dart';
import 'package:sonder_runtime/chat/empty_state.dart';
import 'package:sonder_runtime/theme.dart';
import 'package:sonder_runtime/workspace_ui.dart';

import 'chat_fakes.dart';

Widget _wrap(Widget child) => MaterialApp(
      theme: SonderTheme.dark,
      home: Scaffold(body: child),
    );

void main() {
  group('ChatEmptyState', () {
    testWidgets(
        'hides Needs you row when counts are null or 0, and starter chips still send',
        (tester) async {
      final connection = ValueNotifier<ConnectionStatus>(
        const ConnectionStatus(ConnState.connected, '127.0.0.1:11435'),
      );
      final approvals = ValueNotifier<int?>(null);
      final returned = ValueNotifier<int?>(0);
      addTearDown(connection.dispose);
      addTearDown(approvals.dispose);
      addTearDown(returned.dispose);

      final sent = <String>[];
      await tester.pumpWidget(_wrap(ChatEmptyState(
        connection: connection,
        onQuick: sent.add,
        onRetry: () {},
        onSettings: () {},
        pendingApprovals: approvals,
        returnedWorkRuns: returned,
        onOpenRuntime: () {},
      )));
      await tester.pump();

      expect(find.byKey(const Key('empty-needs-you')), findsNothing);
      expect(find.text('Needs you'), findsNothing);

      // Starter chips remain and still send their prompt text.
      for (final s in chatSuggestions) {
        expect(find.byKey(Key('suggestion-${s.text}')), findsOneWidget);
      }
      await tester.tap(find.byKey(Key('suggestion-${chatSuggestions.last.text}')));
      await tester.pump();
      expect(sent, ['/stats']);
    });

    testWidgets(
        'shows Needs you row with counts, Semantics labels, its two '
        'destinations, and hides when counts clear', (tester) async {
      final handle = tester.ensureSemantics();

      final connection = ValueNotifier<ConnectionStatus>(
        const ConnectionStatus(ConnState.connected, '127.0.0.1:11435'),
      );
      final approvals = ValueNotifier<int?>(2);
      final returned = ValueNotifier<int?>(1);
      addTearDown(connection.dispose);
      addTearDown(approvals.dispose);
      addTearDown(returned.dispose);

      var runtimeOpens = 0;
      var threadOpens = 0;
      final sent = <String>[];
      await tester.pumpWidget(_wrap(ChatEmptyState(
        connection: connection,
        onQuick: sent.add,
        onRetry: () {},
        onSettings: () {},
        pendingApprovals: approvals,
        returnedWorkRuns: returned,
        onOpenRuntime: () => runtimeOpens++,
        onOpenReturnedWork: () => threadOpens++,
      )));
      await tester.pump();

      expect(find.byKey(const Key('empty-needs-you')), findsOneWidget);
      expect(find.text('Needs you'), findsOneWidget);
      expect(find.text('2 approvals waiting'), findsOneWidget);
      expect(find.text('1 returned work run'), findsOneWidget);

      // Needs you sits above the starter chips.
      final needsY = tester.getTopLeft(find.byKey(const Key('empty-needs-you'))).dy;
      final chipY = tester
          .getTopLeft(find.byKey(Key('suggestion-${chatSuggestions.first.text}')))
          .dy;
      expect(needsY, lessThan(chipY));

      // Semantics labels exist on both actionable buttons.
      expect(
        find.bySemanticsLabel(RegExp('2 approvals waiting.*Runtime')),
        findsOneWidget,
      );
      expect(
        find.bySemanticsLabel(RegExp('1 returned work run.*conversation')),
        findsOneWidget,
      );

      // Approvals are reviewed in Runtime; a returned run opens the
      // conversation that holds its answer.
      await tester.tap(find.byKey(const Key('empty-needs-approvals')));
      await tester.pump();
      expect(runtimeOpens, 1);
      expect(threadOpens, 0);

      await tester.tap(find.byKey(const Key('empty-needs-work-runs')));
      await tester.pump();
      expect(runtimeOpens, 1);
      expect(threadOpens, 1);

      // Starter chips still send.
      await tester.tap(find.byKey(Key('suggestion-${chatSuggestions.first.text}')));
      await tester.pump();
      expect(sent, [chatSuggestions.first.text]);

      // Clearing counts hides the row again.
      approvals.value = 0;
      returned.value = null;
      await tester.pump();
      expect(find.byKey(const Key('empty-needs-you')), findsNothing);
      handle.dispose();
    });

    testWidgets(
        'AppShell reuses ApprovalsWatch.waiting without a second poll and navigates to Runtime',
        (tester) async {
      var reads = 0;
      await pumpShell(
        tester,
        FakeChatBackend(),
        approvals: () async {
          reads++;
          return ApprovalsSnapshot.fromJson(const {
            'pending': [
              {'call_id': '3f9a12c0', 'tool': 'write_file', 'digest': 'd'},
            ],
          });
        },
        pageBuilder: (context, destination, section) =>
            destination == WorkspaceDestination.runtime
                ? const Scaffold(body: Text('Runtime page'))
                : null,
      );
      for (var i = 0; i < 8; i++) {
        await tester.pump(const Duration(milliseconds: 60));
      }

      // Single poll shared between sidebar badge and empty state.
      expect(reads, 1);
      expect(find.byKey(const Key('empty-needs-you')), findsOneWidget);
      expect(find.text('1 approval waiting'), findsOneWidget);

      await tester.tap(find.byKey(const Key('empty-needs-approvals')));
      for (var i = 0; i < 8; i++) {
        await tester.pump(const Duration(milliseconds: 60));
      }
      expect(find.text('Runtime page'), findsOneWidget);
      await unmountChat(tester);
    });
  });

  group('unseen returned work runs', () {
    const returned =
        ChatResponseMetadata(workRunId: 'wr-1', workStatus: 'returned');

    Future<ChatController> start(
        WidgetTester tester, FakeChatBackend backend) async {
      SharedPreferences.setMockInitialValues(<String, Object>{});
      ChatStore.backend = PrefsChatStoreBackend();
      ChatStore.resetCache();
      final c = ChatController(backend, model: 'sonder');
      await c.start();
      await tester.pump();
      return c;
    }

    testWidgets(
        'a run that returns behind the open thread waits unseen until its '
        'thread is opened, and both states are saved', (tester) async {
      final backend = FakeChatBackend();
      final c = await start(tester, backend);
      final asked = c.currentThread;
      final sent = c.send('do the long thing');
      await tester.pump();
      expect(c.unseenWorkRunCount, 0);

      // The person moves on; the answer lands in the thread left behind.
      c.newChat();
      await tester.pump();
      backend.lastTurn.done('Here is the result.', metadata: returned);
      await sent;
      await tester.pump();
      expect(c.unseenWorkRunCount, 1);
      expect(c.unseenWorkThread?.id, asked.id);
      expect(await storedChatText(), contains('"unseen_work_runs":["wr-1"]'));

      // Opening it is the acknowledgement, and it sticks.
      c.switchThread(c.unseenWorkThread!);
      await tester.pump();
      expect(c.entries.last.message.content, 'Here is the result.');
      expect(c.unseenWorkRunCount, 0);
      expect(c.unseenWorkThread, isNull);
      c.newChat();
      await tester.pump();
      expect(c.unseenWorkRunCount, 0);
      await tester.pump(const Duration(milliseconds: 50));
      expect(await storedChatText(), isNot(contains('unseen_work_runs')));
      // The run itself is still recorded as returned.
      expect(await storedChatText(), contains('"work_status":"returned"'));
      c.dispose();
    });

    testWidgets('a run that returns in the open thread is already seen',
        (tester) async {
      final backend = FakeChatBackend();
      final c = await start(tester, backend);
      final sent = c.send('do the long thing');
      await tester.pump();
      backend.lastTurn.done('Here is the result.', metadata: returned);
      await sent;
      await tester.pump();
      expect(c.unseenWorkRunCount, 0);
      c.newChat();
      await tester.pump();
      expect(c.unseenWorkRunCount, 0);
      expect(await storedChatText(), isNot(contains('unseen_work_runs')));
      c.dispose();
    });

    Map<String, Object> threads() {
      Map<String, Object> thread(String id, String title, DateTime at,
              {List<ChatMessage> messages = const [],
              List<String> unseen = const []}) =>
          {
            'id': id,
            'title': title,
            'project': 'engine',
            'created_at': at.toIso8601String(),
            'updated_at': at.toIso8601String(),
            'messages': [for (final m in messages) m.toJson()],
            if (unseen.isNotEmpty) 'unseen_work_runs': unseen,
          };
      return {
        // Newest, and empty: it opens first, on the empty state.
        'sonder_chat_v2/thread-n.json': jsonEncode(
            thread('n', 'New chat', DateTime(2026, 10, 3))),
        'sonder_chat_v2/thread-b.json': jsonEncode(thread(
            'b', 'Fresh run', DateTime(2026, 10, 2),
            messages: const [
              ChatMessage(role: Role.user, content: 'run the audit'),
              ChatMessage(
                  role: Role.assistant,
                  content: 'Audit finished: nine findings.',
                  responseMetadata: ChatResponseMetadata(
                      workRunId: 'wr-9', workStatus: 'returned')),
            ],
            unseen: const ['wr-9'])),
        // An old run, read long ago: returned for ever, but not unseen.
        'sonder_chat_v2/thread-a.json': jsonEncode(thread(
            'a', 'Old run', DateTime(2026, 10, 1),
            messages: const [
              ChatMessage(role: Role.user, content: 'old task'),
              ChatMessage(
                  role: Role.assistant,
                  content: 'Old answer.',
                  responseMetadata: ChatResponseMetadata(
                      workRunId: 'wr-1', workStatus: 'returned')),
            ])),
        'sonder_chat_v2/migrated-v1': 'yes',
      };
    }

    testWidgets(
        'the chat screen counts only unseen runs, opens the thread with the '
        'answer, and does not count it again', (tester) async {
      await pumpChat(tester, FakeChatBackend(), prefs: threads());
      for (var i = 0; i < 8; i++) {
        await tester.pump(const Duration(milliseconds: 60));
      }

      // Two threads hold a returned run; only one is unseen.
      expect(find.byKey(const Key('empty-needs-you')), findsOneWidget);
      expect(find.text('1 returned work run'), findsOneWidget);

      await tester.tap(find.byKey(const Key('empty-needs-work-runs')));
      for (var i = 0; i < 8; i++) {
        await tester.pump(const Duration(milliseconds: 60));
      }
      expect(find.byKey(const Key('chat-empty-state')), findsNothing);
      expect(
          find.textContaining('Audit finished: nine findings.',
              findRichText: true),
          findsOneWidget);
      expect(await storedChatText(), isNot(contains('unseen_work_runs')));
      await unmountChat(tester);
    });

    testWidgets('old returned runs alone show no Needs you row',
        (tester) async {
      final prefs = threads()..remove('sonder_chat_v2/thread-b.json');
      await pumpChat(tester, FakeChatBackend(), prefs: prefs);
      for (var i = 0; i < 8; i++) {
        await tester.pump(const Duration(milliseconds: 60));
      }
      expect(find.byKey(const Key('chat-empty-state')), findsOneWidget);
      expect(find.byKey(const Key('empty-needs-you')), findsNothing);
      await unmountChat(tester);
    });
  });
}
