import 'dart:collection';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:sonder_runtime/api.dart';
import 'package:sonder_runtime/chat/backend.dart';
import 'package:sonder_runtime/chat/controller.dart';
import 'package:sonder_runtime/chat/transcript.dart';
import 'package:sonder_runtime/models.dart';
import 'package:sonder_runtime/theme.dart';

class _CountingEntryList extends ListBase<ChatEntry> {
  final List<ChatEntry> _inner;
  int reads = 0;

  _CountingEntryList(this._inner);

  @override
  int get length => _inner.length;

  @override
  set length(int value) => _inner.length = value;

  @override
  ChatEntry operator [](int index) {
    reads++;
    return _inner[index];
  }

  @override
  void operator []=(int index, ChatEntry value) {
    _inner[index] = value;
  }
}

TranscriptActions _stubActions() => TranscriptActions(
      onStop: () {},
      onFeedback: (_) {},
      onRetry: (_) {},
      onChangeMode: () {},
      onApprove: (_, __, ___, ____) async =>
          const ApprovalOutcome(ApprovalStatus.unsupported),
      fetchWorkRun: (id) async => WorkRun(id: id, status: 'returned'),
      cancelWorkRun: (id) async => WorkRun(id: id, status: 'cancelled'),
      listWorkRuns: () async => const [],
      onWorkRunResolved: (_, __) {},
    );

void main() {
  testWidgets(
      'Transcript.findChildIndexCallback uses O(1) id lookup and invalidates on update',
      (tester) async {
    final scroll = ScrollController();
    final live = ValueNotifier<LiveTurn?>(null);
    addTearDown(() {
      scroll.dispose();
      live.dispose();
    });

    final initialEntries = _CountingEntryList([
      for (var i = 1; i <= 200; i++)
        ChatEntry(i, ChatMessage(role: Role.user, content: 'msg $i')),
    ]);
    var currentEntries = initialEntries;
    Widget? header = const SizedBox(height: 16);
    late StateSetter rebuild;

    await tester.pumpWidget(
      MaterialApp(
        theme: SonderTheme.dark,
        home: Scaffold(
          body: StatefulBuilder(
            builder: (context, setState) {
              rebuild = setState;
              return Transcript(
                entries: currentEntries,
                scroll: scroll,
                live: live,
                actions: _stubActions(),
                header: header,
              );
            },
          ),
        ),
      ),
    );
    await tester.pump();

    SliverChildBuilderDelegate delegateOf() {
      final listView =
          tester.widget<ListView>(find.byKey(const Key('chat-transcript')));
      return listView.childrenDelegate as SliverChildBuilderDelegate;
    }

    final findIndex = delegateOf().findChildIndexCallback!;
    initialEntries.reads = 0;
    for (var id = 1; id <= 200; id++) {
      expect(findIndex(ValueKey<int>(id)), id);
    }
    expect(findIndex(const ValueKey<int>(999)), isNull);
    expect(findIndex(const ValueKey<String>('other')), isNull);
    // Building the map once touches each entry once (<= 200 reads), never O(n^2).
    expect(initialEntries.reads, lessThanOrEqualTo(200));

    // Reorder entries and drop the header: cache must invalidate in didUpdateWidget.
    final reorderedEntries = _CountingEntryList([
      for (var i = 200; i >= 1; i--)
        ChatEntry(i, ChatMessage(role: Role.user, content: 'msg $i')),
    ]);
    rebuild(() {
      currentEntries = reorderedEntries;
      header = null;
    });
    await tester.pump();

    final findReordered = delegateOf().findChildIndexCallback!;
    reorderedEntries.reads = 0;
    for (var id = 1; id <= 200; id++) {
      expect(findReordered(ValueKey<int>(id)), 200 - id);
    }
    expect(reorderedEntries.reads, lessThanOrEqualTo(200));
  });
}
