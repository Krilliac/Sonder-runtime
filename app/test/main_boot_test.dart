import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:sonder_runtime/main.dart';
import 'package:sonder_runtime/settings.dart';
import 'package:sonder_runtime/shell/app_shell.dart';
import 'package:sonder_runtime/shell/splash.dart';
import 'package:sonder_runtime/theme.dart';

const _prefsChannel = MethodChannel('plugins.flutter.io/shared_preferences');

void main() {
  setUp(Settings.debugResetLoadState);
  tearDown(Settings.debugResetLoadState);

  testWidgets(
      'startup recovers visibly with defaults and retry when SharedPreferences throws',
      (tester) async {
    TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger
        .setMockMethodCallHandler(_prefsChannel, (call) async {
      throw PlatformException(
        code: 'storage_error',
        message: 'preferences storage unavailable',
      );
    });
    addTearDown(() {
      TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger
          .setMockMethodCallHandler(_prefsChannel, null);
    });

    final client = MockClient((request) async => http.Response('{}', 200));
    await http.runWithClient(() async {
      await tester.pumpWidget(const SonderRuntimeApp(manageLocalServer: false));
      await tester.pumpAndSettle();

      expect(find.byType(ShellSplash), findsNothing);
      expect(find.byType(AppShell), findsOneWidget);
      expect(
        find.byKey(const Key('preferences-load-error-banner')),
        findsOneWidget,
      );
      expect(find.textContaining('defaults'), findsOneWidget);

      // The defaults on screen are never written over the real preferences:
      // full saves are blocked, and the notice that explains it cannot be
      // dismissed while they are.
      expect(Settings.loadFailed, isTrue);
      // The notice does not claim more than is true: appearance choices
      // are still written one by one.
      expect(find.textContaining('nothing is saved'), findsNothing);
      expect(find.textContaining("your other settings aren't saved until they load"),
          findsOneWidget);
      expect(find.byKey(const Key('preferences-load-reset')), findsOneWidget);
      expect(find.byKey(const Key('preferences-load-dismiss')), findsNothing);
      final blocked = await tester.runAsync(
          () => (Settings.defaults()..reasoningEffort = 'high').save());
      expect(blocked!.blocked, isTrue);

      // Restore working preferences and retry loading.
      SharedPreferences.setMockInitialValues(<String, Object>{
        'sonder_theme_mode': 'dark',
        'sonder_server_url': 'https://home.example',
      });
      await tester.tap(find.byKey(const Key('preferences-load-retry')));
      await tester.pumpAndSettle();

      expect(
        find.byKey(const Key('preferences-load-error-banner')),
        findsNothing,
      );
      // The blocked save left what was stored alone, and saves work again.
      expect(Settings.loadFailed, isFalse);
      final prefs = await SharedPreferences.getInstance();
      expect(prefs.getString('sonder_server_url'), 'https://home.example');
      expect(prefs.containsKey('sonder_reasoning_effort'), isFalse);
      final app = tester.widget<MaterialApp>(find.byType(MaterialApp));
      expect(app.themeMode, ThemeMode.dark);
      await tester.pumpWidget(const SizedBox());
    }, () => client);
  });

  testWidgets(
      'startup recovers visibly when stored preference types are corrupt',
      (tester) async {
    SharedPreferences.setMockInitialValues(<String, Object>{
      'sonder_server_url': 12345,
    });

    final client = MockClient((request) async => http.Response('{}', 200));
    await http.runWithClient(() async {
      await tester.pumpWidget(const SonderRuntimeApp(manageLocalServer: false));
      await tester.pumpAndSettle();

      expect(find.byType(ShellSplash), findsNothing);
      expect(find.byType(AppShell), findsOneWidget);
      expect(
        find.byKey(const Key('preferences-load-error-banner')),
        findsOneWidget,
      );
      // It names the damaged value, says Retry cannot fix it, and offers
      // Reset settings instead of a Retry that would change nothing.
      expect(find.textContaining('Server URL'), findsOneWidget);
      expect(find.textContaining('Retrying will not fix'), findsOneWidget);
      expect(find.byKey(const Key('preferences-load-retry')), findsNothing);
      expect(find.byKey(const Key('preferences-load-reset')), findsOneWidget);
      // Only that one key fell back: saves are not blocked.
      expect(Settings.loadFailed, isFalse);

      // Dismissing hides the banner while keeping the app usable.
      await tester.tap(find.byKey(const Key('preferences-load-dismiss')));
      await tester.pumpAndSettle();
      expect(
        find.byKey(const Key('preferences-load-error-banner')),
        findsNothing,
      );
      expect(find.byType(AppShell), findsOneWidget);
      await tester.pumpWidget(const SizedBox());
    }, () => client);
  });

  testWidgets(
      'Reset settings asks first, then clears only the damaged value',
      (tester) async {
    SharedPreferences.setMockInitialValues(<String, Object>{
      'sonder_model': 12345,
      'sonder_theme_mode': 'dark',
      'sonder_launcher_url': 'https://home.example:11436',
    });

    final client = MockClient((request) async => http.Response('{}', 200));
    await http.runWithClient(() async {
      await tester.pumpWidget(const SonderRuntimeApp(manageLocalServer: false));
      await tester.pumpAndSettle();
      expect(find.textContaining('(Model)'), findsOneWidget);
      final prefs = await SharedPreferences.getInstance();

      // Cancel changes nothing.
      await tester.tap(find.byKey(const Key('preferences-load-reset')));
      await tester.pumpAndSettle();
      expect(find.byKey(const Key('preferences-reset-dialog')), findsOneWidget);
      expect(find.textContaining('Every other setting'), findsOneWidget);
      await tester.tap(find.text('Cancel'));
      await tester.pumpAndSettle();
      expect(prefs.containsKey('sonder_model'), isTrue);
      expect(
        find.byKey(const Key('preferences-load-error-banner')),
        findsOneWidget,
      );

      // Confirm removes the damaged key and nothing else.
      await tester.tap(find.byKey(const Key('preferences-load-reset')));
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(const Key('preferences-reset-confirm')));
      await tester.pumpAndSettle();
      expect(
        find.byKey(const Key('preferences-load-error-banner')),
        findsNothing,
      );
      expect(prefs.containsKey('sonder_model'), isFalse);
      expect(prefs.getString('sonder_theme_mode'), 'dark');
      expect(
          prefs.getString('sonder_launcher_url'), 'https://home.example:11436');
      expect(Settings.unreadableKeys, isEmpty);
      await tester.pumpWidget(const SizedBox());
    }, () => client);
  });

  testWidgets('normal startup boots cleanly without a recovery banner',
      (tester) async {
    SharedPreferences.setMockInitialValues(<String, Object>{});

    final client = MockClient((request) async => http.Response('{}', 200));
    await http.runWithClient(() async {
      await tester.pumpWidget(const SonderRuntimeApp(manageLocalServer: false));
      await tester.pumpAndSettle();

      expect(find.byType(ShellSplash), findsNothing);
      expect(find.byType(AppShell), findsOneWidget);
      expect(
        find.byKey(const Key('preferences-load-error-banner')),
        findsNothing,
      );
      await tester.pumpWidget(const SizedBox());
    }, () => client);
  });

  testWidgets(
      'startup applies persisted textScale, highContrast and reduceMotion '
      'to MediaQuery and theme tokens', (tester) async {
    SharedPreferences.setMockInitialValues(<String, Object>{
      'sonder_theme_mode': 'dark',
      'sonder_text_scale': 1.3,
      'sonder_high_contrast': 'on',
      'sonder_reduce_motion': 'on',
    });

    final client = MockClient((request) async => http.Response('{}', 200));
    await http.runWithClient(() async {
      await tester.pumpWidget(const SonderRuntimeApp(manageLocalServer: false));
      await tester.pumpAndSettle();

      final shellContext = tester.element(find.byType(AppShell));
      final media = MediaQuery.of(shellContext);
      expect(media.textScaler.scale(10.0), closeTo(13.0, 0.01));
      expect(media.disableAnimations, isTrue);
      expect(media.highContrast, isTrue);
      expect(SonderMotion.of(shellContext, SonderMotion.slow), Duration.zero);
      expect(
        SonderTokens.of(shellContext).text,
        SonderTokens.darkHighContrast.text,
      );
      expect(
        SonderTokens.of(shellContext).hairline,
        SonderTokens.darkHighContrast.hairline,
      );
      await tester.pumpWidget(const SizedBox());
    }, () => client);
  });

  test('high-contrast token sets meet WCAG contrast across surfaces', () {
    for (final tokens in [
      SonderTokens.darkHighContrast,
      SonderTokens.lightHighContrast,
    ]) {
      final surfaces = [
        tokens.canvas,
        tokens.sunken,
        tokens.panel,
        tokens.raised,
        tokens.bubble,
      ];
      final texts = [
        tokens.text,
        tokens.text2,
        tokens.muted,
        tokens.accentText,
        tokens.ok,
        tokens.info,
        tokens.warn,
        tokens.danger,
        tokens.auto,
        tokens.mutation,
        tokens.execution,
      ];
      for (final fg in texts) {
        for (final bg in surfaces) {
          expect(
            SonderContrast.ratio(fg, bg),
            greaterThanOrEqualTo(SonderContrast.text),
          );
        }
      }
      for (final bg in surfaces) {
        expect(
          SonderContrast.ratio(tokens.hairlineStrong, bg),
          greaterThanOrEqualTo(SonderContrast.control),
        );
      }
    }
  });
}
