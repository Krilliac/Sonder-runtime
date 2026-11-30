import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:sonder_runtime/main.dart';
import 'package:sonder_runtime/shell/app_shell.dart';
import 'package:sonder_runtime/shell/splash.dart';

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
}
