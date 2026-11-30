import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:sonder_runtime/api.dart';
import 'package:sonder_runtime/chat/connection.dart';
import 'package:sonder_runtime/models.dart';
import 'package:sonder_runtime/settings.dart';
import 'package:sonder_runtime/settings_screen.dart' show SettingsCategory;
import 'package:sonder_runtime/shell/app_shell.dart';
import 'package:sonder_runtime/workspace_ui.dart';

import 'chat_fakes.dart';

const _desk = Size(1440, 900);
const _phone = Size(390, 844);
const _accountKey = 'sonder_account_session';
const _server = 'http://127.0.0.1:11435';

class _MemoryCredentials implements CredentialStore {
  final values = <String, String>{};
  @override
  Future<String?> read(String key) async => values[key];
  @override
  Future<void> write(String key, String value) async {
    values[key] = value;
  }

  @override
  Future<void> delete(String key) async {
    values.remove(key);
  }
}

/// Stand-in destination pages that show which section they were opened at,
/// with one button so a test can prove taps reach the page.
ShellPageBuilder _pages(List<String> taps) =>
    (context, destination, section) => switch (destination) {
          WorkspaceDestination.chat => null,
          _ => Scaffold(
              appBar: AppBar(title: Text('${destination.name} page')),
              body: Column(children: [
                Text('section: ${section?.id ?? 'none'}'),
                FilledButton(
                  onPressed: () => taps.add(destination.name),
                  child: const Text('page action'),
                ),
              ]),
            ),
        };

SonderException _unauthorized() =>
    SonderException('authentication required', httpStatus: 401);

Future<void> _settle(WidgetTester tester) async {
  for (var i = 0; i < 10; i++) {
    await tester.pump(const Duration(milliseconds: 60));
  }
}

/// Pump the shell already signed in: the account session is in the
/// credential store the way a native build keeps it.
Future<(Settings, List<Settings>)> _pumpSignedIn(
  WidgetTester tester,
  FakeChatBackend backend,
  _MemoryCredentials credentials, {
  Size size = _desk,
  List<String>? taps,
}) async {
  credentials.values[_accountKey] =
      jsonEncode({'token': 'tok-expired-0123456789', 'origin': _server});
  final changes = <Settings>[];
  final settings = await pumpShell(tester, backend,
      size: size,
      pageBuilder: _pages(taps ?? <String>[]),
      onSettingsChanged: changes.add);
  return (settings, changes);
}

void main() {
  late _MemoryCredentials credentials;

  setUp(() {
    credentials = _MemoryCredentials();
    Settings.testingCredentialStore = credentials;
  });
  tearDown(() => Settings.testingCredentialStore = null);

  group('ConnectionStatus.needsSignIn', () {
    test('a 401 or an unnumbered Unauthorized needs sign-in; 403 does not', () {
      expect(ConnectionStatus.fromError(_unauthorized(), _server).needsSignIn,
          isTrue);
      expect(
          ConnectionStatus.fromError(
                  SonderException('Unauthorized - check the API key.'), _server)
              .needsSignIn,
          isTrue);
      final forbidden = ConnectionStatus.fromError(
          SonderException('admin only', httpStatus: 403), _server);
      expect(forbidden.state, ConnState.unauthorized);
      expect(forbidden.needsSignIn, isFalse);
      expect(
          ConnectionStatus.fromError(
                  SonderException('boom', httpStatus: 500), _server)
              .needsSignIn,
          isFalse);
    });

    test('the status code is part of equality', () {
      final a = ConnectionStatus.fromError(_unauthorized(), _server);
      final b = ConnectionStatus.fromError(_unauthorized(), _server);
      expect(a, b);
      expect(a.hashCode, b.hashCode);
      expect(a.httpStatus, 401);
    });
  });

  group('a 401 from the signed-in server', () {
    testWidgets(
        'clears the session, closes dialogs and opens Account sign-in, '
        'which takes taps', (tester) async {
      final backend = FakeChatBackend();
      final taps = <String>[];
      final (settings, changes) =
          await _pumpSignedIn(tester, backend, credentials, taps: taps);
      await _settle(tester);
      expect(settings.accountSession, isNotNull);
      expect(find.text('section: none'), findsNothing);

      // Something modal is open when the session dies.
      final shellContext = tester.element(find.byType(AppShell));
      showDialog<void>(
        context: shellContext,
        barrierDismissible: false,
        builder: (_) => const AlertDialog(title: Text('modal in the way')),
      );
      await _settle(tester);
      expect(find.text('modal in the way'), findsOneWidget);

      backend.statusError = _unauthorized();
      await tester.pump(const Duration(seconds: 6));
      await _settle(tester);

      expect(find.text('modal in the way'), findsNothing);
      expect(find.text('settings page'), findsOneWidget);
      expect(find.text('section: ${SettingsCategory.account}'), findsOneWidget);
      expect(find.text('Your sign-in ended. Sign in again to continue.'),
          findsOneWidget);
      // Forgotten everywhere: the shared settings, what the parent was
      // handed, and the device's credential store.
      expect(settings.accountSession, isNull);
      expect(changes, isNotEmpty);
      expect(changes.last.accountSession, isNull);
      expect(credentials.values.containsKey(_accountKey), isFalse);
      // The deployment key is a device setting, not the session: untouched.
      expect(changes.last.apiKey, settings.apiKey);

      // Nothing blocks input on the sign-in page.
      await tester.tap(find.text('page action'));
      await tester.pump();
      expect(taps, ['settings']);
      await unmountChat(tester);
    });

    testWidgets('a reloaded browser with no session is sent to sign in once',
        (tester) async {
      final backend = FakeChatBackend()..statusError = _unauthorized();
      final changes = <Settings>[];
      await pumpShell(tester, backend,
          size: _desk,
          pageBuilder: _pages(<String>[]),
          onSettingsChanged: changes.add);
      await _settle(tester);

      expect(find.text('settings page'), findsOneWidget);
      expect(find.text('section: ${SettingsCategory.account}'), findsOneWidget);
      expect(find.text('Sign in to use 127.0.0.1:11435.'), findsOneWidget);
      // No session to drop, so no settings change.
      expect(changes, isEmpty);

      // Going back to Chat is allowed: the person is never pinned to
      // Settings, and further 401s do not bounce them back.
      await tester.tap(find.byKey(const Key('shell-destination-chat')));
      await _settle(tester);
      await tester.pump(const Duration(seconds: 12));
      await _settle(tester);
      expect(find.text('settings page'), findsNothing);
      await unmountChat(tester);
    });

    testWidgets('signing in again re-arms it for the next rejection',
        (tester) async {
      final backend = FakeChatBackend()..statusError = _unauthorized();
      await pumpShell(tester, backend,
          size: _desk, pageBuilder: _pages(<String>[]));
      await _settle(tester);
      expect(find.text('settings page'), findsOneWidget);
      await tester.tap(find.byKey(const Key('shell-destination-chat')));
      await _settle(tester);

      // The server accepts again (a sign-in), then rejects again.
      backend.statusError = null;
      await tester.tap(find.text('Retry').first);
      await _settle(tester);
      backend.statusError = _unauthorized();
      await tester.pump(const Duration(seconds: 6));
      await _settle(tester);
      expect(find.text('settings page'), findsOneWidget);
      await unmountChat(tester);
    });

    testWidgets('a key-only server opens Connection instead of Account',
        (tester) async {
      final backend = FakeChatBackend()
        ..capabilities = const ServerCapabilities(authMode: 'api-key');
      await pumpShell(tester, backend,
          size: _desk, pageBuilder: _pages(<String>[]));
      await _settle(tester);
      backend.statusError = _unauthorized();
      await tester.pump(const Duration(seconds: 6));
      await _settle(tester);
      expect(
          find.text('section: ${SettingsCategory.connection}'), findsOneWidget);
      expect(find.text('127.0.0.1:11435 did not accept the API key.'),
          findsOneWidget);
      await unmountChat(tester);
    });

    testWidgets('a 403 role limit keeps the session and the page',
        (tester) async {
      final backend = FakeChatBackend();
      final (settings, changes) =
          await _pumpSignedIn(tester, backend, credentials);
      await _settle(tester);
      backend.statusError = SonderException('admin only', httpStatus: 403);
      await tester.pump(const Duration(seconds: 6));
      await _settle(tester);
      expect(find.text('settings page'), findsNothing);
      expect(settings.accountSession, isNotNull);
      expect(changes, isEmpty);
      expect(credentials.values.containsKey(_accountKey), isTrue);
      await unmountChat(tester);
    });

    testWidgets('on a phone the open drawer closes over the sign-in page',
        (tester) async {
      final backend = FakeChatBackend();
      final taps = <String>[];
      await _pumpSignedIn(tester, backend, credentials,
          size: _phone, taps: taps);
      await _settle(tester);
      await tester.tap(find.byTooltip('Open navigation').first);
      await _settle(tester);
      expect(find.byType(Drawer), findsOneWidget);

      backend.statusError = _unauthorized();
      await tester.pump(const Duration(seconds: 6));
      await _settle(tester);
      expect(find.byType(Drawer), findsNothing);
      expect(find.text('section: ${SettingsCategory.account}'), findsOneWidget);
      await tester.tap(find.text('page action'));
      await tester.pump();
      expect(taps, ['settings']);
      await unmountChat(tester);
    });
  });
}
