// The chat timeouts are settings (Settings > Connection > Advanced): the
// 5-minute total and the 45-second stall stay the defaults, are bounded,
// persist like the other settings and reach the chat transport.
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:sonder_runtime/api.dart';
import 'package:sonder_runtime/chat/backend.dart';
import 'package:sonder_runtime/settings.dart';
import 'package:sonder_runtime/settings/timeouts.dart';
import 'package:sonder_runtime/settings_screen.dart';
import 'package:sonder_runtime/shell/chat_session.dart';

import 'chat_fakes.dart';
import 'settings_connect_test.dart'
    show
        FakeConnection,
        openSettingsPage,
        pumpSettings,
        saveSettings,
        settingsField;

String _text(WidgetTester tester, String name) =>
    tester.widget<TextField>(settingsField(name)).controller!.text;

void main() {
  group('bounds', () {
    test('today\'s values are the defaults', () {
      expect(chatTimeoutDefaultSeconds, 300);
      expect(streamStallDefaultSeconds, 45);
      final s = Settings(serverUrl: 'http://x.test');
      expect(s.chatTimeoutSeconds, 300);
      expect(s.streamStallSeconds, 45);
      final api = SonderApi(baseUrl: 'http://x.test');
      expect(api.chatTimeout, const Duration(minutes: 5));
      expect(api.streamStallTimeout, const Duration(seconds: 45));
    });

    test('values clamp into 30 s to 30 min and 20 s to 10 min', () {
      expect(normalizeChatTimeoutSeconds(null), 300);
      expect(normalizeChatTimeoutSeconds(1), 30);
      expect(normalizeChatTimeoutSeconds(90), 90);
      expect(normalizeChatTimeoutSeconds(99999), 1800);
      expect(normalizeStreamStallSeconds(null), 45);
      expect(normalizeStreamStallSeconds(1), 20);
      expect(normalizeStreamStallSeconds(120), 120);
      expect(normalizeStreamStallSeconds(99999), 600);
      final s = Settings(
          serverUrl: 'http://x.test',
          chatTimeoutSeconds: 5,
          streamStallSeconds: 5000);
      expect(s.chatTimeoutSeconds, 30);
      expect(s.streamStallSeconds, 600);
    });

    test('typed text is checked and blank means the default', () {
      expect(chatTimeoutError(''), isNull);
      expect(chatTimeoutError('30'), isNull);
      expect(chatTimeoutError('1800'), isNull);
      expect(chatTimeoutError('29'), isNotNull);
      expect(chatTimeoutError('1801'), isNotNull);
      expect(chatTimeoutError('12s'), isNotNull);
      expect(chatTimeoutError('-5'), isNotNull);
      expect(streamStallError(''), isNull);
      expect(streamStallError('20'), isNull);
      expect(streamStallError('600'), isNull);
      expect(streamStallError('19'), isNotNull);
      expect(streamStallError('601'), isNotNull);
      expect(parseSeconds(' 45 '), 45);
      expect(parseSeconds('4.5'), isNull);
      expect(parseSeconds(null), isNull);
    });
  });

  group('persistence', () {
    test('saved values load back; defaults are not stored', () async {
      SharedPreferences.setMockInitialValues({});
      await Settings(
              serverUrl: 'http://x.test',
              chatTimeoutSeconds: 900,
              streamStallSeconds: 120)
          .save();
      final p = await SharedPreferences.getInstance();
      expect(p.getString('sonder_chat_timeout_seconds'), '900');
      expect(p.getString('sonder_stream_stall_seconds'), '120');
      final loaded = await Settings.load();
      expect(loaded.chatTimeoutSeconds, 900);
      expect(loaded.streamStallSeconds, 120);

      await loaded
          .copyWith(chatTimeoutSeconds: 300, streamStallSeconds: 45)
          .save();
      expect(p.containsKey('sonder_chat_timeout_seconds'), isFalse);
      expect(p.containsKey('sonder_stream_stall_seconds'), isFalse);
    });

    test('garbled or out-of-range stored values fall back safely', () async {
      SharedPreferences.setMockInitialValues({
        'sonder_chat_timeout_seconds': 'soon',
        'sonder_stream_stall_seconds': '1',
      });
      final loaded = await Settings.load();
      expect(loaded.chatTimeoutSeconds, 300);
      expect(loaded.streamStallSeconds, 20);
    });
  });

  group('settings screen', () {
    testWidgets(
        'Connection > Advanced shows both, edits save and reach the '
        'saved settings', (tester) async {
      SharedPreferences.setMockInitialValues({});
      Settings? saved;
      await pumpSettings(tester,
          connection: FakeConnection(),
          category: SettingsCategory.connection,
          onChanged: (s) => saved = s);
      expect(
          find.byKey(const Key('settings-advanced-section')), findsOneWidget);
      expect(_text(tester, 'chat-timeout'), '300');
      expect(_text(tester, 'stream-stall'), '45');
      expect(find.byKey(const Key('settings-save')), findsNothing);

      await tester.enterText(settingsField('chat-timeout'), '900');
      await tester.enterText(settingsField('stream-stall'), '120');
      await tester.pumpAndSettle();
      expect(find.byKey(const Key('settings-save')), findsOneWidget);
      await saveSettings(tester);
      expect(saved?.chatTimeoutSeconds, 900);
      expect(saved?.streamStallSeconds, 120);
      final p = await SharedPreferences.getInstance();
      expect(p.getString('sonder_chat_timeout_seconds'), '900');
      expect(p.getString('sonder_stream_stall_seconds'), '120');
    });

    testWidgets('an out-of-range value is refused, not silently changed',
        (tester) async {
      SharedPreferences.setMockInitialValues({});
      Settings? saved;
      await pumpSettings(tester,
          connection: FakeConnection(),
          category: SettingsCategory.connection,
          onChanged: (s) => saved = s);
      await tester.enterText(settingsField('chat-timeout'), '5');
      await tester.pumpAndSettle();
      expect(find.textContaining('from 30 to 1800'), findsWidgets);
      await tester.tap(find.byKey(const Key('settings-save')));
      await tester.pumpAndSettle();
      expect(saved, isNull);
      expect(find.textContaining('Chat timeout:'), findsOneWidget);
      final p = await SharedPreferences.getInstance();
      expect(p.containsKey('sonder_chat_timeout_seconds'), isFalse);
    });

    testWidgets('1801 is refused on save; 1800 is saved', (tester) async {
      SharedPreferences.setMockInitialValues({});
      Settings? saved;
      await pumpSettings(tester,
          connection: FakeConnection(),
          category: SettingsCategory.connection,
          onChanged: (s) => saved = s);
      expect(find.text('Wait for a reply to start'), findsWidgets);
      expect(find.textContaining('30 minutes in total, wait included'),
          findsOneWidget);
      await tester.enterText(settingsField('chat-timeout'), '1801');
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(const Key('settings-save')));
      await tester.pumpAndSettle();
      expect(saved, isNull);
      await tester.enterText(settingsField('chat-timeout'), '1800');
      await tester.pumpAndSettle();
      await saveSettings(tester);
      expect(saved?.chatTimeoutSeconds, 1800);
    });

    testWidgets('Discard restores the saved values; blank is the default',
        (tester) async {
      SharedPreferences.setMockInitialValues({});
      await pumpSettings(tester,
          connection: FakeConnection(),
          settings: Settings(
              serverUrl: 'http://mypc.local:11435',
              chatTimeoutSeconds: 600,
              streamStallSeconds: 90),
          category: SettingsCategory.connection);
      expect(_text(tester, 'chat-timeout'), '600');
      await tester.enterText(settingsField('chat-timeout'), '');
      await tester.pumpAndSettle();
      // Blank means the default (300), which differs from the saved 600.
      expect(find.byKey(const Key('settings-save')), findsOneWidget);
      await tester.tap(find.byKey(const Key('settings-discard')));
      await tester.pumpAndSettle();
      expect(_text(tester, 'chat-timeout'), '600');
      expect(_text(tester, 'stream-stall'), '90');
      expect(find.byKey(const Key('settings-save')), findsNothing);
    });

    testWidgets('the page for another category does not show them',
        (tester) async {
      await pumpSettings(tester, connection: FakeConnection());
      await openSettingsPage(tester, SettingsCategory.general);
      expect(find.byKey(const Key('settings-advanced-section')), findsNothing);
    });
  });

  group('transport', () {
    test('the chat backend and session api use the saved timeouts', () {
      final settings = Settings(
          serverUrl: 'http://x.test',
          chatTimeoutSeconds: 600,
          streamStallSeconds: 90);
      final backend = SonderApiChatBackend.fromSettings(settings);
      final api = backend.api as SonderApi;
      expect(api.chatTimeout, const Duration(seconds: 600));
      expect(api.streamStallTimeout, const Duration(seconds: 90));

      final session = ChatSession(
          settings: settings, backendFactory: (_) => FakeChatBackend());
      addTearDown(session.dispose);
      expect(session.api.chatTimeout, const Duration(seconds: 600));
      expect(session.api.streamStallTimeout, const Duration(seconds: 90));
    });

    test('a saved change reaches the same api instance for its next turn', () {
      final settings = Settings(serverUrl: 'http://x.test');
      final session = ChatSession(
          settings: settings, backendFactory: (_) => FakeChatBackend());
      addTearDown(session.dispose);
      final api = session.api;
      final generation = session.identityGeneration;
      expect(api.chatTimeout, const Duration(minutes: 5));

      session.syncSettings(
          settings.copyWith(chatTimeoutSeconds: 1200, streamStallSeconds: 30));
      expect(identical(session.api, api), isTrue,
          reason: 'replacing the api would orphan Stop for a turn in flight');
      expect(session.identityGeneration, generation);
      expect(api.chatTimeout, const Duration(seconds: 1200));
      expect(api.streamStallTimeout, const Duration(seconds: 30));
    });
  });
}
