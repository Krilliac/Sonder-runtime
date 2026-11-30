import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:sonder_runtime/main.dart';
import 'package:sonder_runtime/shell/app_shell.dart';
import 'package:sonder_runtime/shell/splash.dart';
import 'package:sonder_runtime/theme.dart';

const _prefsChannel = MethodChannel('plugins.flutter.io/shared_preferences');

void main() {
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

      // Restore working preferences and retry loading.
      SharedPreferences.setMockInitialValues(<String, Object>{
        'sonder_theme_mode': 'dark',
      });
      await tester.tap(find.byKey(const Key('preferences-load-retry')));
      await tester.pumpAndSettle();

      expect(
        find.byKey(const Key('preferences-load-error-banner')),
        findsNothing,
      );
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
