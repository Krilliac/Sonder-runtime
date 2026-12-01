import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:sonder_runtime/chat/transcript.dart';
import 'package:sonder_runtime/chat_screen.dart';
import 'package:sonder_runtime/chat_store.dart';
import 'package:sonder_runtime/main.dart';
import 'package:sonder_runtime/models.dart';
import 'package:sonder_runtime/settings.dart';
import 'package:sonder_runtime/settings_screen.dart';
import 'package:sonder_runtime/shell/app_shell.dart';
import 'package:sonder_runtime/theme.dart';
import 'package:sonder_runtime/workspace_ui.dart';

import 'chat_fakes.dart' show FakeChatBackend, unmountChat;
import 'settings_connect_test.dart' show FakeConnection;

void _surface(WidgetTester tester, Size size) {
  tester.view.physicalSize = size;
  tester.view.devicePixelRatio = 1;
  addTearDown(() {
    tester.view.resetPhysicalSize();
    tester.view.resetDevicePixelRatio();
  });
}

/// A stored conversation with turns long enough to wrap on a phone.
Map<String, Object> _conversation() {
  final at = DateTime(2026, 9, 30, 12);
  const messages = [
    ChatMessage(
        role: Role.user,
        content: 'Why does the first frame after loading a level stall for '
            'most of a second on this machine but not on the laptop?'),
    ChatMessage(
        role: Role.assistant,
        content: 'The driver compiles each pipeline state the first time it '
            'is bound, and that level binds several hundred of them in its '
            'opening frame. Warm the cache while the loading screen is up.'),
  ];
  return {
    'sonder_chat_v2/thread-a.json': jsonEncode({
      'id': 'a',
      'title': 'First frame stall',
      'project': 'engine',
      'created_at': at.toIso8601String(),
      'updated_at': at.toIso8601String(),
      'messages': [for (final message in messages) message.toJson()],
    }),
    'sonder_chat_v2/migrated-v1': 'yes',
  };
}

/// The chat on a 390x844 phone at 1.5x text, under [readingWidth].
Future<void> _pumpPhoneChat(WidgetTester tester, double readingWidth) async {
  SharedPreferences.setMockInitialValues(_conversation());
  ChatStore.backend = PrefsChatStoreBackend();
  ChatStore.resetCache();
  tester.view.physicalSize = const Size(390, 844);
  tester.view.devicePixelRatio = 1;
  final settings = await Settings.load();
  await tester.pumpWidget(MaterialApp(
    debugShowCheckedModeBanner: false,
    theme: SonderTheme.dark,
    // What the app root does with the text size and reading width settings.
    builder: (context, child) => MediaQuery(
      data: MediaQuery.of(context)
          .copyWith(textScaler: const TextScaler.linear(1.5)),
      child: ReadingWidth(maxWidth: readingWidth, child: child!),
    ),
    home: ChatScreen(
      settings: settings,
      onSettingsChanged: (_) {},
      backendFactory: (_) => FakeChatBackend(),
    ),
  ));
  await tester.pump();
  await tester.pump(const Duration(milliseconds: 500));
}

void main() {
  setUp(() {
    SharedPreferences.setMockInitialValues({});
    Settings.debugResetLoadState();
  });

  // On a phone every named width is wider than the window, so a narrower
  // one stands in to show the columns really read the setting there.
  for (final (name, readingWidth) in [
    ('narrower than the phone', 300.0),
    ('narrow', readingWidthFor('narrow')),
    ('full', readingWidthFor('full')),
  ]) {
    testWidgets(
        'on a 390x844 phone at 1.5x text the transcript and status strip '
        'follow the reading width ($name) without overflowing',
        (tester) async {
      await _pumpPhoneChat(tester, readingWidth);
      const window = 390.0;

      // The transcript: every turn is as wide as the reading width allows,
      // and never wider than the window leaves it.
      final turns = find.byType(TranscriptTurn);
      // The list is lazy: tall turns may leave the second one unbuilt.
      expect(turns, findsWidgets);
      final listWidth =
          tester.getSize(find.byKey(const Key('chat-transcript'))).width;
      expect(listWidth, window);
      final room = listWidth - 2 * SonderSpace.lg;
      final column = readingWidth < room ? readingWidth : room;
      for (final turn in turns.evaluate()) {
        final rect = tester.getRect(find.byWidget(turn.widget));
        expect(rect.width, column);
        expect(rect.left, greaterThanOrEqualTo(0));
        expect(rect.right, lessThanOrEqualTo(window));
        // Centred in the window, like the composer below it.
        expect(rect.center.dx, closeTo(window / 2, 0.5));
      }

      // The status strip: its line sits inside the same column.
      final strip = tester.getRect(find.byKey(const Key('chat-status-strip')));
      expect(strip.left, 0);
      expect(strip.right, window);
      final line = tester.getRect(find.byKey(const Key('chat-status-line')));
      const stripRoom = window - 2 * SonderSpace.md;
      final stripColumn = readingWidth < stripRoom ? readingWidth : stripRoom;
      expect(line.width, lessThanOrEqualTo(stripColumn - 2 * SonderSpace.lg));
      expect(line.left,
          greaterThanOrEqualTo((window - stripColumn) / 2 + SonderSpace.lg));
      expect(line.right,
          lessThanOrEqualTo((window + stripColumn) / 2 - SonderSpace.lg));

      // Nothing overflowed (a RenderFlex overflow is reported as an error).
      expect(tester.takeException(), isNull);
      await unmountChat(tester);
    });
  }

  test('named widths map to column widths; unknown names are the default', () {
    expect(readingWidths.keys, Settings.readingWidths);
    expect(readingWidthFor('narrow'), lessThan(conversationWidth));
    expect(readingWidthFor('default'), conversationWidth);
    expect(readingWidthFor('wide'), greaterThan(conversationWidth));
    expect(readingWidthFor('full'), double.infinity);
    expect(readingWidthFor('enormous'), conversationWidth);
    expect(readingWidthFor(null), conversationWidth);
    expect(Settings.normalizeReadingWidth('enormous'), 'default');
    expect(Settings(readingWidth: 'enormous').readingWidth, 'default');
  });

  test('the reading width survives a full save and a narrow save', () async {
    await Settings(readingWidth: 'narrow').save();
    expect((await Settings.load()).readingWidth, 'narrow');

    await Settings.saveReadingWidth('full');
    expect((await Settings.load()).readingWidth, 'full');
    expect((await Settings.load()).copyWith().readingWidth, 'full');
  });

  testWidgets('Appearance offers the widths; a pick applies and persists',
      (tester) async {
    _surface(tester, const Size(1200, 1400));
    Settings? latest;
    await tester.pumpWidget(MaterialApp(
      theme: SonderTheme.dark,
      home: SettingsScreen(
        settings: Settings(serverUrl: 'https://home.example'),
        onChanged: (s) => latest = s,
        connection: FakeConnection(),
        initialCategory: SettingsCategory.appearance,
      ),
    ));
    await tester.pumpAndSettle();

    final control = find.byKey(const Key('settings-reading-width'));
    expect(control, findsOneWidget);
    expect(tester.widget<SegmentedButton<String>>(control).selected,
        {'default'});
    for (final label in ['Narrow', 'Default', 'Wide', 'Full']) {
      expect(find.descendant(of: control, matching: find.text(label)),
          findsOneWidget);
    }

    await tester.tap(find.descendant(of: control, matching: find.text('Wide')));
    await tester.pumpAndSettle();

    // Applied at once, with no Save bar, and written on its own.
    expect(latest?.readingWidth, 'wide');
    expect(find.byKey(const Key('settings-save')), findsNothing);
    final p = await SharedPreferences.getInstance();
    expect(p.getString('sonder_reading_width'), 'wide');
    expect(tester.widget<SegmentedButton<String>>(control).selected, {'wide'});
    await tester.pumpWidget(const SizedBox());
  });

  for (final (name, width) in [
    ('narrow', 620.0),
    ('default', 760.0),
    ('wide', 960.0),
  ]) {
    testWidgets('the app lays the conversation column out at "$name"',
        (tester) async {
      _surface(tester, const Size(1800, 900));
      SharedPreferences.setMockInitialValues(<String, Object>{
        'sonder_reading_width': name,
      });
      final client = MockClient((request) async => http.Response('{}', 200));
      await http.runWithClient(() async {
        await tester
            .pumpWidget(const SonderRuntimeApp(manageLocalServer: false));
        await tester.pumpAndSettle();

        expect(ReadingWidth.of(tester.element(find.byType(AppShell))), width);
        // The chat composer is one of the columns that reads it.
        expect(
            tester.getSize(find.byKey(const Key('composer-surface'))).width,
            width);
        await tester.pumpWidget(const SizedBox());
      }, () => client);
    });
  }

  testWidgets('"full" lets the column fill the window', (tester) async {
    _surface(tester, const Size(1800, 900));
    SharedPreferences.setMockInitialValues(<String, Object>{
      'sonder_reading_width': 'full',
    });
    final client = MockClient((request) async => http.Response('{}', 200));
    await http.runWithClient(() async {
      await tester.pumpWidget(const SonderRuntimeApp(manageLocalServer: false));
      await tester.pumpAndSettle();

      expect(ReadingWidth.of(tester.element(find.byType(AppShell))),
          double.infinity);
      expect(tester.getSize(find.byKey(const Key('composer-surface'))).width,
          greaterThan(960));
      expect(tester.takeException(), isNull);
      await tester.pumpWidget(const SizedBox());
    }, () => client);
  });
}
