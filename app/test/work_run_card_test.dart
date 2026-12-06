import 'dart:async';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:sonder_runtime/api.dart';
import 'package:sonder_runtime/chat/work_run_card.dart';
import 'package:sonder_runtime/theme.dart';

const _runA = 'wr-aaaa0000111122223333444455556666';
const _runB = 'wr-bbbb0000111122223333444455556666';

void main() {
  testWidgets(
    'confirming Stop after WorkRunCard switches to a different run while the dialog is open does not cancel the new run',
    (tester) async {
      final cancelledIds = <String>[];
      final currentRun = ValueNotifier<WorkRunRef>(const WorkRunRef(_runA));
      addTearDown(currentRun.dispose);

      await tester.pumpWidget(
        MaterialApp(
          theme: SonderTheme.dark,
          home: Scaffold(
            body: ValueListenableBuilder<WorkRunRef>(
              valueListenable: currentRun,
              builder: (context, run, _) => WorkRunCard(
                run: run,
                fetch: (id) async => WorkRun(id: id, status: 'running'),
                cancel: (id) async {
                  cancelledIds.add(id);
                  return WorkRun(
                    id: id,
                    status: 'running',
                    cancelRequested: true,
                  );
                },
                onResolved: (_) {},
              ),
            ),
          ),
        ),
      );

      await tester.tap(find.byKey(const Key('work-run-stop')));
      await tester.pumpAndSettle();
      expect(find.byKey(const Key('work-run-stop-confirm')), findsOneWidget);
      expect(find.textContaining('wr-aaaa…'), findsWidgets);

      // While the confirmation dialog is open, the card switches to run B.
      currentRun.value = const WorkRunRef(_runB);
      await tester.pump();

      await tester.tap(find.byKey(const Key('work-run-stop-yes')));
      await tester.pumpAndSettle();

      // The confirmation belonged to run A; run B must NOT be cancelled.
      expect(cancelledIds, isEmpty);
      expect(find.text('Stop run…'), findsOneWidget);

      // Opening Stop now targets run B and cancels run B when confirmed.
      await tester.tap(find.byKey(const Key('work-run-stop')));
      await tester.pumpAndSettle();
      expect(find.textContaining('wr-bbbb…'), findsWidgets);
      await tester.tap(find.byKey(const Key('work-run-stop-yes')));
      await tester.pumpAndSettle();

      expect(cancelledIds, [_runB]);
      expect(find.text('Stopping…'), findsOneWidget);

      await tester.pumpWidget(const SizedBox.shrink());
    },
  );

  testWidgets(
    'in-flight cancel completion for previous run does not mark replacement run as stopping',
    (tester) async {
      final cancelCompleter = Completer<WorkRun>();
      final cancelledIds = <String>[];
      final currentRun = ValueNotifier<WorkRunRef>(const WorkRunRef(_runA));
      addTearDown(currentRun.dispose);

      await tester.pumpWidget(
        MaterialApp(
          theme: SonderTheme.dark,
          home: Scaffold(
            body: ValueListenableBuilder<WorkRunRef>(
              valueListenable: currentRun,
              builder: (context, run, _) => WorkRunCard(
                run: run,
                fetch: (id) async => WorkRun(id: id, status: 'running'),
                cancel: (id) {
                  cancelledIds.add(id);
                  return cancelCompleter.future;
                },
                onResolved: (_) {},
              ),
            ),
          ),
        ),
      );

      await tester.tap(find.byKey(const Key('work-run-stop')));
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(const Key('work-run-stop-yes')));
      await tester.pump();
      expect(cancelledIds, [_runA]);

      // Card switches to run B before run A's cancel HTTP call returns.
      currentRun.value = const WorkRunRef(_runB);
      await tester.pump();

      cancelCompleter.complete(
        const WorkRun(
          id: _runA,
          status: 'running',
          cancelRequested: true,
        ),
      );
      await tester.pump();
      await tester.pump(const Duration(milliseconds: 50));

      // Run B must remain active ("Stop run…", not "Stopping…").
      expect(find.text('Stop run…'), findsOneWidget);
      expect(find.text('Stopping…'), findsNothing);

      await tester.pumpWidget(const SizedBox.shrink());
    },
  );
}
