import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:sonder_runtime/api.dart';
import 'package:sonder_runtime/chat/connection.dart';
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
        'shows Needs you row with counts, Semantics labels, runtime navigation, '
        'and hides when counts clear', (tester) async {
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
      final sent = <String>[];
      await tester.pumpWidget(_wrap(ChatEmptyState(
        connection: connection,
        onQuick: sent.add,
        onRetry: () {},
        onSettings: () {},
        pendingApprovals: approvals,
        returnedWorkRuns: returned,
        onOpenRuntime: () => runtimeOpens++,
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
        find.bySemanticsLabel(RegExp('1 returned work run.*Runtime')),
        findsOneWidget,
      );

      // Tapping each button navigates to Runtime.
      await tester.tap(find.byKey(const Key('empty-needs-approvals')));
      await tester.pump();
      expect(runtimeOpens, 1);

      await tester.tap(find.byKey(const Key('empty-needs-work-runs')));
      await tester.pump();
      expect(runtimeOpens, 2);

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
}
