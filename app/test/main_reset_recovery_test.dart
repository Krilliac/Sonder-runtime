import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:sonder_runtime/main.dart';
import 'package:sonder_runtime/settings.dart';

const _prefsChannel = MethodChannel('plugins.flutter.io/shared_preferences');

// Both tests start from a preference store that cannot be reached, which
// only the untouched platform channel gives: SharedPreferences
// .setMockInitialValues swaps the store for an in-memory one for the rest
// of the file. So the test that restores the store runs last, and each
// test first checks that the load really failed.
void main() {
  setUp(Settings.debugResetLoadState);
  tearDown(Settings.debugResetLoadState);

  testWidgets(
      'Reset settings says what it erases and keeps, and a reset that '
      'cannot write reports what was and was not removed', (tester) async {
    TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger
        .setMockMethodCallHandler(_prefsChannel, (call) async {
      throw PlatformException(code: 'storage_error');
    });
    addTearDown(() {
      TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger
          .setMockMethodCallHandler(_prefsChannel, null);
    });

    final client = MockClient((request) async => http.Response('{}', 200));
    await http.runWithClient(() async {
      await tester.pumpWidget(const SonderRuntimeApp(manageLocalServer: false));
      await tester.pumpAndSettle();
      expect(Settings.loadFailed, isTrue);

      await tester.tap(find.byKey(const Key('preferences-load-reset')));
      await tester.pumpAndSettle();
      final dialog = find.byKey(const Key('preferences-reset-dialog'));
      Finder says(String text) =>
          find.descendant(of: dialog, matching: find.textContaining(text));
      // Exactly what goes, and what stays.
      expect(says('erases everything'), findsNothing);
      expect(says("the app's saved settings on this device"), findsOneWidget);
      expect(
          says('the API key, host launcher token, client companion token '
              'and account session'),
          findsOneWidget);
      expect(says('Your chats are kept'), findsOneWidget);

      // The store still cannot be written.
      await tester.tap(find.byKey(const Key('preferences-reset-confirm')));
      await tester.pumpAndSettle();
      final banner = find.byKey(const Key('preferences-load-error-banner'));
      Finder notice(String text) =>
          find.descendant(of: banner, matching: find.textContaining(text));
      expect(notice('Nothing was erased'), findsNothing);
      expect(
          notice('No credential is known to be removed (API key, Host '
              'launcher token, Client companion token, Account session may '
              'still be stored) and no setting was erased.'),
          findsOneWidget);
      // Still blocked, and both ways out are still offered.
      expect(Settings.loadFailed, isTrue);
      expect(find.byKey(const Key('preferences-load-retry')), findsOneWidget);
      expect(find.byKey(const Key('preferences-load-reset')), findsOneWidget);
      await tester.pumpWidget(const SizedBox());
    }, () => client);
  });

  testWidgets(
      'Reset settings erases nothing when the stored settings load after '
      'all', (tester) async {
    TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger
        .setMockMethodCallHandler(_prefsChannel, (call) async {
      throw PlatformException(code: 'storage_error');
    });
    addTearDown(() {
      TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger
          .setMockMethodCallHandler(_prefsChannel, null);
    });
    final credentials = Settings.testingCredentialStore!;
    addTearDown(() => credentials.delete('sonder_api_key'));

    final client = MockClient((request) async => http.Response('{}', 200));
    await http.runWithClient(() async {
      await tester.pumpWidget(const SonderRuntimeApp(manageLocalServer: false));
      await tester.pumpAndSettle();
      expect(Settings.loadFailed, isTrue);

      // The failure was passing: the store answers again before the reset.
      SharedPreferences.setMockInitialValues(<String, Object>{
        'sonder_theme_mode': 'dark',
        'sonder_server_url': 'https://home.example',
      });
      await credentials.write('sonder_api_key', 'home-key');

      await tester.tap(find.byKey(const Key('preferences-load-reset')));
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(const Key('preferences-reset-confirm')));
      await tester.pumpAndSettle();

      // Loaded, not erased: one line says so, and everything is still
      // there.
      final banner = find.byKey(const Key('preferences-load-error-banner'));
      expect(
          find.descendant(
              of: banner,
              matching: find.textContaining('Nothing was erased: your saved '
                  'settings loaded this time')),
          findsOneWidget);
      expect(find.byKey(const Key('preferences-load-reset')), findsNothing);
      expect(find.byKey(const Key('preferences-load-retry')), findsNothing);
      expect(Settings.loadFailed, isFalse);
      await tester.tap(find.byKey(const Key('preferences-load-dismiss')));
      await tester.pumpAndSettle();
      expect(banner, findsNothing);
      final prefs = await SharedPreferences.getInstance();
      expect(prefs.getString('sonder_server_url'), 'https://home.example');
      expect(prefs.getString('sonder_theme_mode'), 'dark');
      expect(await credentials.read('sonder_api_key'), 'home-key');
      final app = tester.widget<MaterialApp>(find.byType(MaterialApp));
      expect(app.themeMode, ThemeMode.dark);
      await tester.pumpWidget(const SizedBox());
    }, () => client);
  });
}
