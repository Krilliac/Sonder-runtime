import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:sonder_runtime/account_session.dart';
import 'package:sonder_runtime/settings.dart';
import 'package:sonder_runtime/settings_screen.dart';
import 'package:sonder_runtime/theme.dart';
import 'package:sonder_runtime/ui/kit.dart';
import 'package:sonder_runtime/ui/status_vocab.dart';

void _surface(WidgetTester tester, Size size) {
  tester.view.physicalSize = size;
  tester.view.devicePixelRatio = 1;
  addTearDown(() {
    tester.view.resetPhysicalSize();
    tester.view.resetDevicePixelRatio();
  });
}

void main() {
  setUp(() => SharedPreferences.setMockInitialValues(
      {'sonder_server_url': 'https://host.test'}));

  testWidgets('failed account and key actions never render Done',
      (tester) async {
    _surface(tester, const Size(1200, 1400));
    var allowListOnce = false;

    final client = MockClient((r) async {
      if (r.url.path.endsWith('/api-keys/list') && allowListOnce) {
        allowListOnce = false;
        return http.Response(
          jsonEncode({
            'ok': true,
            'keys': [
              {'key_id': 'k-fail-1'}
            ],
          }),
          200,
        );
      }
      if (r.url.path.endsWith('/api-keys/list') ||
          r.url.path.endsWith('/api-keys/generate') ||
          r.url.path.endsWith('/api-keys/revoke') ||
          r.url.path.endsWith('/swarm/status')) {
        return http.Response(
          jsonEncode({
            'error': {'message': 'permission denied'}
          }),
          403,
        );
      }
      return http.Response('{"ok":true}', 200);
    });

    await http.runWithClient(() async {
      await tester.pumpWidget(MaterialApp(
        theme: SonderTheme.dark,
        home: SettingsScreen(
          settings: Settings(
            serverUrl: 'https://host.test',
            apiKey: 'dep-key',
            accountSession: AccountSession(
              token: 'token-user',
              origin: 'https://host.test',
            ),
          ),
          onChanged: (_) {},
          initialCategory: SettingsCategory.account,
        ),
      ));
      await tester.pumpAndSettle();

      // Failing List Keys call must show error outcome and never flash "Done".
      await tester.tap(find.text('List Keys'));
      await tester.pump(const Duration(milliseconds: 100));
      expect(find.text('Done'), findsNothing);
      final outcome = tester.widget<OutcomeView>(find.byType(OutcomeView));
      expect(outcome.outcome.kind, StatusKind.fail);

      // Failing Generate New Key call must never flash "Done".
      await tester.tap(find.text('Generate New Key'));
      await tester.pump(const Duration(milliseconds: 100));
      expect(find.text('Done'), findsNothing);
      expect(
        tester.widget<OutcomeView>(find.byType(OutcomeView)).outcome.kind,
        StatusKind.fail,
      );

      // Failing Refresh Swarm Status call must never flash "Done".
      final swarmButton = find.text('Refresh Swarm Status');
      await tester.ensureVisible(swarmButton);
      await tester.tap(swarmButton);
      await tester.pump(const Duration(milliseconds: 100));
      expect(find.text('Done'), findsNothing);
      // Swarm status reports under its own section, beside the API Access
      // outcome rather than in place of it.
      final swarmOutcome = find.descendant(
        of: find.byKey(const Key('settings-swarm-status-section')),
        matching: find.byType(OutcomeView),
      );
      expect(tester.widget<OutcomeView>(swarmOutcome).outcome.kind,
          StatusKind.fail);
      final apiOutcome = find.descendant(
        of: find.byKey(const Key('settings-api-access-section')),
        matching: find.byType(OutcomeView),
      );
      expect(
          tester.widget<OutcomeView>(apiOutcome).outcome.kind, StatusKind.fail);

      // Populate one key id, then fail its Revoke call and verify no "Done".
      allowListOnce = true;
      final listButton = find.text('List Keys');
      await tester.ensureVisible(listButton);
      await tester.tap(listButton);
      await tester.pumpAndSettle();

      final revokeButton = find.byKey(const Key('settings-revoke-key-k-fail-1'));
      expect(revokeButton, findsOneWidget);
      await tester.ensureVisible(revokeButton);
      await tester.tap(revokeButton);
      // Revoking asks first; the call only runs once it is confirmed. The
      // button spins while the dialog is open, so pump, not settle.
      await tester.pump(const Duration(milliseconds: 500));
      await tester
          .tap(find.byKey(const Key('settings-revoke-key-confirm-button')));
      await tester.pump(const Duration(milliseconds: 100));
      expect(find.text('Done'), findsNothing);
      await tester.pumpAndSettle();
      expect(find.text('Done'), findsNothing);
      final revokeOutcome = tester.widget<OutcomeView>(apiOutcome).outcome;
      expect(revokeOutcome.kind, StatusKind.fail);
      expect(revokeOutcome.title, 'Revoke API key');

      await tester.pumpAndSettle();
      await tester.pumpWidget(const SizedBox());
    }, () => client);
  });

  testWidgets(
      'sign-in fields expose autofill hints in an AutofillGroup and finish '
      'autofill context on login and register', (tester) async {
    _surface(tester, const Size(1200, 1400));
    final finishCalls = <bool?>[];
    tester.binding.defaultBinaryMessenger
        .setMockMethodCallHandler(SystemChannels.textInput, (call) async {
      if (call.method == 'TextInput.finishAutofillContext') {
        finishCalls.add(call.arguments as bool?);
      }
      return null;
    });
    addTearDown(() => tester.binding.defaultBinaryMessenger
        .setMockMethodCallHandler(SystemChannels.textInput, null));

    var requireBootstrapOnce = true;
    final client = MockClient((r) async {
      if (r.url.path.endsWith('/register')) {
        if (requireBootstrapOnce) {
          requireBootstrapOnce = false;
          return http.Response(
            jsonEncode({
              'error': {
                'code': 'BOOTSTRAP_REQUIRED',
                'message': 'Bootstrap secret required',
              }
            }),
            403,
          );
        }
        return http.Response(
          jsonEncode({'ok': true, 'message': 'Account registered.'}),
          200,
        );
      }
      if (r.url.path.endsWith('/login')) {
        return http.Response(
          jsonEncode({'ok': true, 'token': 'tok-autofill'}),
          200,
        );
      }
      return http.Response('{"ok":true}', 200);
    });

    await http.runWithClient(() async {
      await tester.pumpWidget(MaterialApp(
        theme: SonderTheme.dark,
        home: SettingsScreen(
          settings: Settings(serverUrl: 'https://host.test'),
          onChanged: (_) {},
          initialCategory: SettingsCategory.account,
        ),
      ));
      await tester.pumpAndSettle();

      final groupFinder = find.byType(AutofillGroup);
      expect(groupFinder, findsOneWidget);
      final usernameFinder = find.descendant(
        of: groupFinder,
        matching: find.byKey(const Key('settings-username')),
      );
      final passwordFinder = find.descendant(
        of: groupFinder,
        matching: find.byKey(const Key('settings-password')),
      );
      expect(usernameFinder, findsOneWidget);
      expect(passwordFinder, findsOneWidget);

      final usernameField = tester.widget<TextField>(usernameFinder);
      final passwordField = tester.widget<TextField>(passwordFinder);
      expect(usernameField.autofillHints, contains(AutofillHints.username));
      expect(passwordField.autofillHints, contains(AutofillHints.password));

      // Trigger bootstrap-secret field and verify it stays hint-free.
      await tester.enterText(usernameFinder, 'alice');
      await tester.enterText(passwordFinder, 'password1234');
      await tester.tap(find.byKey(const Key('settings-register')));
      await tester.pumpAndSettle();

      final bootstrapField = tester.widget<TextField>(
        find.byKey(const Key('settings-bootstrap-secret')),
      );
      expect(bootstrapField.autofillHints, isNull);
      expect(finishCalls, isEmpty);

      // Complete registration and verify finishAutofillContext(shouldSave: true).
      await tester.enterText(
        find.byKey(const Key('settings-bootstrap-secret')),
        'boot-secret',
      );
      await tester.tap(find.byKey(const Key('settings-register')));
      await tester.pumpAndSettle();
      expect(finishCalls, [true]);

      // Complete login and verify finishAutofillContext(shouldSave: true) again.
      finishCalls.clear();
      await tester.tap(find.byKey(const Key('settings-login')));
      await tester.pumpAndSettle();
      expect(finishCalls, isNotEmpty);
      expect(finishCalls, everyElement(isTrue));

      // API key field on Connection stays hint-free.
      await tester
          .tap(find.byKey(const Key('category-${SettingsCategory.connection}')));
      await tester.pumpAndSettle();
      final apiKeyField = tester.widget<TextField>(
        find.byKey(const Key('settings-api-key')),
      );
      expect(apiKeyField.autofillHints, isNull);

      await tester.pumpWidget(const SizedBox());
    }, () => client);
  });
}
