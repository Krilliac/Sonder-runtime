import 'dart:async';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:sonder_runtime/account_session.dart';
import 'package:sonder_runtime/api.dart';
import 'package:sonder_runtime/models.dart';
import 'package:sonder_runtime/settings.dart';
import 'package:sonder_runtime/settings_screen.dart';
import 'package:sonder_runtime/theme.dart';

import 'settings_connect_test.dart'
    show FakeConnection, openSettingsPage, saveSettings, settingsField, tapTest;

const _home = 'https://home.example';
const _laptop = 'https://laptop.example';

/// One request Settings made: which call, to which server, with which key
/// and account.
typedef _Call = ({String what, String server, String key, AccountSession? account});

/// Records the API key every request carries.
class _RecordingConnection extends FakeConnection {
  final calls = <_Call>[];

  /// When set, `login` waits for it and answers with its value.
  Completer<String>? loginGate;
  final revoked = <String>[];

  Iterable<_Call> to(String server) => calls.where((c) => c.server == server);

  @override
  Future<ServerCapabilities?> capabilities(
      String serverUrl, String apiKey, AccountSession? account) async {
    calls.add(
        (what: 'capabilities', server: serverUrl, key: apiKey, account: account));
    return null;
  }

  @override
  Future<WhoamiInfo?> whoami(
      String serverUrl, String apiKey, AccountSession? account) async {
    calls.add((what: 'whoami', server: serverUrl, key: apiKey, account: account));
    return null;
  }

  @override
  Future<ModelCatalog> testServer(
      String serverUrl, String apiKey, AccountSession? account) {
    calls.add((what: 'models', server: serverUrl, key: apiKey, account: account));
    return super.testServer(serverUrl, apiKey, account);
  }

  @override
  Future<String> login(String serverUrl, String apiKey, String username,
      String password) async {
    calls.add((what: 'login', server: serverUrl, key: apiKey, account: null));
    final gate = loginGate;
    if (gate != null) return gate.future;
    return 'tok-$username';
  }

  @override
  Future<void> logout(String apiKey, AccountSession account) async {
    revoked.add(account.token);
  }
}

Settings _settings({AccountSession? account}) => Settings(
      serverUrl: _home,
      apiKey: 'home-key',
      accountSession: account,
      connectionProfiles: const [
        ConnectionProfile(name: 'Home PC', url: _home),
        ConnectionProfile(name: 'Laptop', url: _laptop),
      ],
    );

Future<void> _pump(
  WidgetTester tester,
  _RecordingConnection connection, {
  Settings? settings,
  String category = SettingsCategory.connection,
  ValueChanged<Settings>? onChanged,
}) async {
  tester.view.physicalSize = const Size(1200, 1800);
  tester.view.devicePixelRatio = 1;
  addTearDown(() {
    tester.view.resetPhysicalSize();
    tester.view.resetDevicePixelRatio();
  });
  await tester.pumpWidget(MaterialApp(
    theme: SonderTheme.dark,
    home: SettingsScreen(
      settings: settings ?? _settings(),
      onChanged: onChanged ?? (_) {},
      connection: connection,
      initialCategory: category,
    ),
  ));
  await tester.pumpAndSettle();
}

Future<void> _pickProfile(WidgetTester tester, String name) async {
  await tester
      .tap(find.byKey(const Key('settings-connection-profile-dropdown')));
  await tester.pumpAndSettle();
  await tester.tap(find.text(name).last);
  await tester.pumpAndSettle();
}

void main() {
  setUp(() {
    SharedPreferences.setMockInitialValues({});
    Settings.debugResetLoadState();
  });

  testWidgets(
      'a profile switch probes the other server without the API key, and '
      'Save waits until the key is confirmed there', (tester) async {
    final connection = _RecordingConnection();
    Settings? saved;
    await _pump(tester, connection, onChanged: (s) => saved = s);

    // The saved pair: the key goes to the server it was saved with.
    expect(connection.to(_home), isNotEmpty);
    expect(connection.to(_home).map((c) => c.key).toSet(), {'home-key'});

    connection.calls.clear();
    await _pickProfile(tester, 'Laptop');
    await tapTest(tester);

    // Capabilities and the connection test reached the laptop, and none of
    // them carried the home key. With no key there is no whoami at all.
    final toLaptop = connection.to(_laptop).toList();
    expect(toLaptop.map((c) => c.what).toSet(), {'capabilities', 'models'});
    expect(toLaptop.map((c) => c.key).toSet(), {''});
    expect(connection.calls.where((c) => c.key == 'home-key'), isEmpty);
    expect(find.byKey(const Key('settings-key-held-back')), findsOneWidget);

    // Save refuses to store the laptop URL beside the home key.
    await saveSettings(tester);
    expect(saved, isNull);
    final p = await SharedPreferences.getInstance();
    expect(p.containsKey('sonder_server_url'), isFalse);
    expect(find.textContaining('was entered for $_home'), findsWidgets);

    // An explicit confirmation is what lets the key travel.
    connection.calls.clear();
    await tester.ensureVisible(find.byKey(const Key('settings-key-use-here')));
    await tester.tap(find.byKey(const Key('settings-key-use-here')));
    await tester.pumpAndSettle();
    expect(find.byKey(const Key('settings-key-held-back')), findsNothing);
    expect(connection.to(_laptop).map((c) => c.key).toSet(), {'home-key'});

    await saveSettings(tester);
    expect(saved?.serverUrl, _laptop);
    expect(saved?.apiKey, 'home-key');
    await tester.pumpWidget(const SizedBox());
  });

  testWidgets(
      'a typed server edit holds the key back until it is typed for that '
      'server; switching back restores the saved pair', (tester) async {
    final connection = _RecordingConnection();
    await _pump(tester, connection);
    connection.calls.clear();

    await tester.enterText(settingsField('server-url'), 'https://other.example');
    await tester.pumpAndSettle();
    await tapTest(tester);
    expect(connection.to('https://other.example'), isNotEmpty);
    expect(connection.calls.map((c) => c.key).toSet(), {''});

    // Back on the saved server with the saved key: sent again, no prompt.
    connection.calls.clear();
    await tester.enterText(settingsField('server-url'), _home);
    await tester.pumpAndSettle();
    expect(connection.to(_home).map((c) => c.key).toSet(), {'home-key'});
    expect(find.byKey(const Key('settings-key-held-back')), findsNothing);

    // A trailing slash is the same origin, not another server.
    connection.calls.clear();
    await tester.enterText(settingsField('server-url'), '$_home/');
    await tester.pumpAndSettle();
    expect(connection.calls.map((c) => c.key).toSet(), {'home-key'});

    // A key typed while another server is staged belongs to that server...
    await tester.enterText(settingsField('server-url'), 'https://other.example');
    await tester.pumpAndSettle();
    await tester.enterText(settingsField('api-key'), 'other-key');
    await tester.pumpAndSettle();
    expect(find.byKey(const Key('settings-key-held-back')), findsNothing);
    connection.calls.clear();
    await tapTest(tester);
    expect(connection.to('https://other.example').map((c) => c.key).toSet(),
        {'other-key'});

    // ...and is not sent to the home server in turn.
    connection.calls.clear();
    await tester.enterText(settingsField('server-url'), _home);
    await tester.pumpAndSettle();
    expect(connection.to(_home), isNotEmpty);
    expect(connection.calls.map((c) => c.key).toSet(), {''});
    expect(find.byKey(const Key('settings-key-held-back')), findsOneWidget);

    // Clear key settles it the other way.
    await tester.ensureVisible(find.byKey(const Key('settings-key-clear')));
    await tester.tap(find.byKey(const Key('settings-key-clear')));
    await tester.pumpAndSettle();
    expect(find.byKey(const Key('settings-key-held-back')), findsNothing);
    expect(
        tester.widget<TextField>(settingsField('api-key')).controller!.text,
        isEmpty);
    await tester.pumpWidget(const SizedBox());
  });

  testWidgets('the copy says profiles hold a name and URL, not the API key',
      (tester) async {
    await _pump(tester, _RecordingConnection());

    expect(find.textContaining('the API key is not saved per profile'),
        findsOneWidget);
    expect(find.textContaining('stay tied to each server'), findsNothing);

    await tester.tap(find.byKey(const Key('settings-save-profile')));
    await tester.pumpAndSettle();
    expect(find.textContaining("the API key isn't saved per profile"),
        findsOneWidget);
    expect(find.textContaining('stay tied to each server'), findsNothing);
    await tester.pumpWidget(const SizedBox());
  });

  testWidgets(
      'a login that answers after the server changed is not adopted, and '
      'the stale outcome is cleared', (tester) async {
    final connection = _RecordingConnection()..loginGate = Completer<String>();
    await _pump(tester, connection, category: SettingsCategory.account);

    await tester.enterText(settingsField('username'), 'alice');
    await tester.enterText(settingsField('password'), 'password1234');
    await tester.tap(find.byKey(const Key('settings-login')));
    await tester.pump();
    expect(connection.calls.last.what, 'login');
    expect(connection.calls.last.server, _home);

    // The server changes while the sign-in is still in flight.
    await openSettingsPage(tester, SettingsCategory.connection);
    await tester.enterText(settingsField('server-url'), _laptop);
    await tester.pump();
    connection.loginGate!.complete('tok-home');
    await tester.pumpAndSettle();

    await openSettingsPage(tester, SettingsCategory.account);
    // Still signed out: the home session did not land under the laptop.
    expect(find.byKey(const Key('settings-login')), findsOneWidget);
    expect(find.byKey(const Key('settings-sign-out')), findsNothing);
    expect(find.textContaining('was not kept'), findsOneWidget);
    expect(connection.revoked, ['tok-home']);
    expect(await Settings.testingCredentialStore!.read('sonder_account_session'),
        isNull);

    // Editing the server again drops that message: it was about the old one.
    await openSettingsPage(tester, SettingsCategory.connection);
    await tester.enterText(settingsField('server-url'), 'https://third.example');
    await tester.pumpAndSettle();
    await openSettingsPage(tester, SettingsCategory.account);
    expect(find.textContaining('was not kept'), findsNothing);
    await tester.pumpWidget(const SizedBox());
  });

  testWidgets('an identity change from outside re-probes who is signed in',
      (tester) async {
    final connection = _RecordingConnection();
    final session = AccountSession(token: 'tok-a', origin: _home);
    final before = _settings(account: session);
    await _pump(tester, connection,
        settings: before, category: SettingsCategory.account);
    expect(connection.calls.where((c) => c.what == 'whoami').last.account?.token,
        'tok-a');

    // Signed out elsewhere in the app: the shell hands new settings down.
    connection.calls.clear();
    await tester.pumpWidget(MaterialApp(
      theme: SonderTheme.dark,
      home: SettingsScreen(
        settings: before.copyWith(withoutAccountSession: true),
        onChanged: (_) {},
        connection: connection,
        initialCategory: SettingsCategory.account,
      ),
    ));
    await tester.pumpAndSettle();

    final probes = connection.calls.where((c) => c.what == 'capabilities');
    expect(probes, isNotEmpty);
    expect(probes.last.account, isNull);
    expect(connection.calls.where((c) => c.account != null), isEmpty);
    await tester.pumpWidget(const SizedBox());
  });

  testWidgets(
      'secrets opt out of autofill; the sign-in password offers saved and '
      'new passwords', (tester) async {
    final connection = _RecordingConnection();
    await _pump(tester, connection);

    TextField field(String name) =>
        tester.widget<TextField>(settingsField(name));

    // null (not an empty list) is what switches autofill off for a field.
    expect(field('api-key').autofillHints, isNull);
    expect(field('launcher-token').autofillHints, isNull);

    await openSettingsPage(tester, SettingsCategory.account);
    expect(field('username').autofillHints, [AutofillHints.username]);
    expect(field('password').autofillHints,
        [AutofillHints.password, AutofillHints.newPassword]);

    // Registering as the first admin reveals the bootstrap secret field.
    await tester.enterText(settingsField('username'), 'alice');
    await tester.enterText(settingsField('password'), 'password1234');
    await tester.tap(find.byKey(const Key('settings-register')));
    await tester.pumpAndSettle();
    expect(field('bootstrap-secret').autofillHints, isNull);
    await tester.pumpWidget(const SizedBox());
  });
}
