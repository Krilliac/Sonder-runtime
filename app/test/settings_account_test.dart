import 'dart:convert';

import 'package:flutter/material.dart';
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
      expect(
        tester.widget<OutcomeView>(find.byType(OutcomeView)).outcome.kind,
        StatusKind.fail,
      );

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
      await tester.pump(const Duration(milliseconds: 100));
      expect(find.text('Done'), findsNothing);
      expect(
        tester.widget<OutcomeView>(find.byType(OutcomeView)).outcome.kind,
        StatusKind.fail,
      );

      await tester.pumpAndSettle();
      await tester.pumpWidget(const SizedBox());
    }, () => client);
  });
}
