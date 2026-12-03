import 'dart:async';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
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

  /// Every launcher check: where it went and the token it carried.
  final launcherChecks = <({String url, String token})>[];

  Iterable<_Call> to(String server) => calls.where((c) => c.server == server);

  @override
  Future<LauncherStatus> launcherStatus(String launcherUrl, String token) {
    launcherChecks.add((url: launcherUrl, token: token));
    return super.launcherStatus(launcherUrl, token);
  }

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

/// Makes the clipboard hold [text] for pastes in this test.
void _clipboard(WidgetTester tester, String text) {
  tester.binding.defaultBinaryMessenger.setMockMethodCallHandler(
    SystemChannels.platform,
    (call) async => switch (call.method) {
      'Clipboard.getData' => <String, Object?>{'text': text},
      'Clipboard.hasStrings' => <String, Object?>{'value': true},
      _ => null,
    },
  );
  addTearDown(() => tester.binding.defaultBinaryMessenger
      .setMockMethodCallHandler(SystemChannels.platform, null));
}

/// Selects everything in a Settings field and pastes over it (Ctrl+V).
Future<void> _pasteOver(WidgetTester tester, String field) async {
  final finder = settingsField(field);
  await tester.ensureVisible(finder);
  await tester.tap(finder);
  await tester.pump();
  final controller = tester.widget<TextField>(finder).controller!;
  controller.selection =
      TextSelection(baseOffset: 0, extentOffset: controller.text.length);
  await tester.pump();
  await tester.sendKeyDownEvent(LogicalKeyboardKey.controlLeft);
  await tester.sendKeyEvent(LogicalKeyboardKey.keyV);
  await tester.sendKeyUpEvent(LogicalKeyboardKey.controlLeft);
  await tester.pumpAndSettle();
}

const _launcher = 'https://home.example:11436';
const _otherLauncher = 'https://other.example:11436';
const _launcherToken = 'launcher-token-0123456789abcdef';

Future<void> _pickProfile(WidgetTester tester, String name) async {
  await tester
      .tap(find.byKey(const Key('settings-connection-profile-dropdown')));
  await tester.pumpAndSettle();
  await tester.tap(find.text(name).last);
  await tester.pumpAndSettle();
}

/// Puts the caret in a Settings field and returns its controller.
Future<TextEditingController> _focusField(
    WidgetTester tester, String field) async {
  final finder = settingsField(field);
  await tester.ensureVisible(finder);
  await tester.tap(finder);
  // Past the pause after which the field records an undo step.
  await tester.pump(const Duration(seconds: 1));
  return tester.widget<TextField>(finder).controller!;
}

/// What the keyboard or an input method reports: the whole of the focused
/// field is now [text], with the caret at its end.
Future<void> _inputSays(WidgetTester tester, String text) async {
  tester.testTextInput.updateEditingValue(TextEditingValue(
      text: text, selection: TextSelection.collapsed(offset: text.length)));
  await tester.pump(const Duration(seconds: 1));
}

/// Selects everything in the focused field and types [text] over it.
Future<void> _typeOverAll(
    WidgetTester tester, TextEditingController controller, String text) async {
  controller.selection =
      TextSelection(baseOffset: 0, extentOffset: controller.text.length);
  await tester.pump(const Duration(seconds: 1));
  await _inputSays(tester, text);
}

/// Ctrl+Z in the focused field.
Future<void> _undo(WidgetTester tester) async {
  await tester.sendKeyDownEvent(LogicalKeyboardKey.controlLeft);
  await tester.sendKeyEvent(LogicalKeyboardKey.keyZ);
  await tester.sendKeyUpEvent(LogicalKeyboardKey.controlLeft);
  await tester.pumpAndSettle();
}

/// Presses "Test launcher".
Future<void> _testLauncher(WidgetTester tester) async {
  final button = find.byKey(const Key('settings-test-launcher'));
  await tester.ensureVisible(button);
  await tester.tap(button);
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

    // A key typed from scratch while another server is staged belongs to
    // that server...
    await tester.enterText(settingsField('server-url'), 'https://other.example');
    await tester.pumpAndSettle();
    await tester.enterText(settingsField('api-key'), '');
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

  testWidgets(
      'pasting the same key over the whole field releases the hold; the key '
      'still goes nowhere until Test connection', (tester) async {
    final connection = _RecordingConnection();
    _clipboard(tester, 'home-key');
    await _pump(tester, connection);
    await _pickProfile(tester, 'Laptop');
    expect(find.byKey(const Key('settings-key-held-back')), findsOneWidget);

    connection.calls.clear();
    await _pasteOver(tester, 'api-key');

    // Entered again by hand for this server: no confirmation is asked, but
    // pasting alone sends nothing.
    expect(
        tester.widget<TextField>(settingsField('api-key')).controller!.text,
        'home-key');
    expect(find.byKey(const Key('settings-key-held-back')), findsNothing);
    expect(find.byKey(const Key('settings-key-unbound')), findsOneWidget);
    expect(connection.calls.where((c) => c.key.isNotEmpty), isEmpty);

    await tapTest(tester);
    expect(
        connection
            .to(_laptop)
            .where((c) => c.what == 'models')
            .map((c) => c.key),
        ['home-key']);
    expect(find.byKey(const Key('settings-key-unbound')), findsNothing);
    await tester.pumpWidget(const SizedBox());
  });

  testWidgets(
      'typing a character and deleting it does not bind the saved key to '
      'the other server', (tester) async {
    final connection = _RecordingConnection();
    await _pump(tester, connection);
    await _pickProfile(tester, 'Laptop');
    expect(find.byKey(const Key('settings-key-held-back')), findsOneWidget);

    await tester.enterText(settingsField('api-key'), 'home-keyx');
    await tester.pumpAndSettle();
    await tester.enterText(settingsField('api-key'), 'home-key');
    await tester.pumpAndSettle();

    // The same key as before, so the same hold as before.
    expect(find.byKey(const Key('settings-key-held-back')), findsOneWidget);
    connection.calls.clear();
    await tapTest(tester);
    expect(connection.to(_laptop), isNotEmpty);
    expect(connection.calls.map((c) => c.key).toSet(), {''});
    expect(find.byKey(const Key('settings-key-held-back')), findsOneWidget);
    await tester.pumpWidget(const SizedBox());
  });

  testWidgets(
      'the saved key cleared and typed back is still the saved key: held '
      'until confirmed, while a different key typed from scratch is free',
      (tester) async {
    final connection = _RecordingConnection();
    Settings? saved;
    await _pump(tester, connection, onChanged: (s) => saved = s);
    await _pickProfile(tester, 'Laptop');
    final held = find.byKey(const Key('settings-key-held-back'));

    await tester.enterText(settingsField('api-key'), '');
    await tester.pumpAndSettle();
    expect(held, findsNothing);
    await tester.enterText(settingsField('api-key'), 'home-key');
    await tester.pumpAndSettle();
    // Text alone cannot tell typing it back from undoing the clear.
    expect(held, findsOneWidget);
    await saveSettings(tester);
    expect(saved, isNull);

    // Another key, entered from an empty field, was never bound anywhere.
    await tester.enterText(settingsField('api-key'), '');
    await tester.pumpAndSettle();
    await tester.enterText(settingsField('api-key'), 'h');
    await tester.pumpAndSettle();
    await tester.enterText(settingsField('api-key'), 'hunter-key');
    await tester.pumpAndSettle();
    expect(held, findsNothing);
    expect(find.byKey(const Key('settings-key-unbound')), findsOneWidget);
    expect(find.textContaining('is not sent to laptop.example yet'),
        findsOneWidget);
    expect(find.textContaining('Login, Register and the model picker go '),
        findsOneWidget);

    // Save is the explicit step that binds it.
    await saveSettings(tester);
    expect(saved?.serverUrl, _laptop);
    expect(saved?.apiKey, 'hunter-key');
    await tester.pumpWidget(const SizedBox());
  });

  testWidgets('Discard probes the saved server with its key', (tester) async {
    final connection = _RecordingConnection();
    await _pump(tester, connection);
    await tester.enterText(settingsField('server-url'), _laptop);
    await tester.pumpAndSettle();
    await tester.enterText(settingsField('api-key'), 'laptop-key');
    await tester.pumpAndSettle();

    connection.calls.clear();
    await tester.tap(find.byKey(const Key('settings-discard')));
    await tester.pumpAndSettle();

    expect(connection.to(_home), isNotEmpty);
    expect(connection.to(_home).map((c) => c.key).toSet(), {'home-key'});
    expect(connection.calls.where((c) => c.key == 'laptop-key'), isEmpty);
    await tester.pumpWidget(const SizedBox());
  });

  testWidgets(
      'settings changed from outside probe the new server with its own key',
      (tester) async {
    final connection = _RecordingConnection();
    final before = _settings();
    await _pump(tester, connection, settings: before);

    connection.calls.clear();
    await tester.pumpWidget(MaterialApp(
      theme: SonderTheme.dark,
      home: SettingsScreen(
        settings: before.copyWith(serverUrl: _laptop, apiKey: 'laptop-key'),
        onChanged: (_) {},
        connection: connection,
        initialCategory: SettingsCategory.connection,
      ),
    ));
    await tester.pumpAndSettle();

    expect(connection.to(_laptop), isNotEmpty);
    expect(connection.to(_laptop).map((c) => c.key).toSet(), {'laptop-key'});
    expect(connection.calls.where((c) => c.key == 'home-key'), isEmpty);
    expect(find.byKey(const Key('settings-key-held-back')), findsNothing);
    await tester.pumpWidget(const SizedBox());
  });

  testWidgets(
      'first run: a key typed before the server belongs nowhere, reaches no '
      'address typed on the way, and is bound by Test connection',
      (tester) async {
    final connection = _RecordingConnection();
    // Nothing saved: the server field holds the untouched default.
    await _pump(tester, connection, settings: Settings());
    connection.calls.clear();

    await tester.enterText(settingsField('api-key'), 'new-key');
    await tester.pumpAndSettle();
    // The address is typed after the key, and every step of it probes.
    for (final typed in [
      'https://example.co',
      'https://example.com',
      'https://example.com.a',
      'https://example.com.au',
    ]) {
      await tester.enterText(settingsField('server-url'), typed);
      await tester.pumpAndSettle();
    }

    // No server was chosen for the key, so none is named and none got it.
    expect(find.byKey(const Key('settings-key-held-back')), findsNothing);
    expect(find.textContaining('127.0.0.1:11435'), findsNothing);
    expect(find.byKey(const Key('settings-key-unbound')), findsOneWidget);
    expect(connection.to('https://example.com'), isNotEmpty);
    expect(connection.calls.where((c) => c.key.isNotEmpty), isEmpty);

    // The explicit test binds the key to the address on screen, and only it.
    await tapTest(tester);
    final withKey = connection.calls.where((c) => c.key.isNotEmpty).toList();
    expect(withKey, isNotEmpty);
    expect(withKey.map((c) => c.server).toSet(), {'https://example.com.au'});
    expect(withKey.map((c) => c.key).toSet(), {'new-key'});
    expect(find.byKey(const Key('settings-key-unbound')), findsNothing);

    // Bound now: another address has to be confirmed like any other.
    connection.calls.clear();
    await tester.enterText(settingsField('server-url'), 'https://example.com');
    await tester.pumpAndSettle();
    expect(connection.calls.where((c) => c.key.isNotEmpty), isEmpty);
    expect(find.byKey(const Key('settings-key-held-back')), findsOneWidget);
    expect(find.textContaining('was entered for https://example.com.au'),
        findsOneWidget);
    await tester.pumpWidget(const SizedBox());
  });

  testWidgets(
      'first run: Save binds a key typed before the server to the saved '
      'address', (tester) async {
    final connection = _RecordingConnection();
    Settings? saved;
    await _pump(tester, connection,
        settings: Settings(), onChanged: (s) => saved = s);

    await tester.enterText(settingsField('api-key'), 'new-key');
    await tester.pumpAndSettle();
    await tester.enterText(settingsField('server-url'), _home);
    await tester.pumpAndSettle();
    expect(connection.calls.where((c) => c.key.isNotEmpty), isEmpty);

    await saveSettings(tester);
    expect(saved?.serverUrl, _home);
    expect(saved?.apiKey, 'new-key');

    connection.calls.clear();
    await tapTest(tester);
    expect(connection.to(_home).map((c) => c.key).toSet(), {'new-key'});
    await tester.pumpWidget(const SizedBox());
  });

  testWidgets(
      'the saved launcher token is not sent to another launcher until it '
      'is confirmed there, and Save waits too', (tester) async {
    final connection = _RecordingConnection();
    Settings? saved;
    await _pump(tester, connection,
        settings: Settings(
          serverUrl: _home,
          launcherUrl: _launcher,
          launcherToken: _launcherToken,
        ),
        onChanged: (s) => saved = s);
    Future<void> testLauncher() async {
      final button = find.byKey(const Key('settings-test-launcher'));
      await tester.ensureVisible(button);
      await tester.tap(button);
      await tester.pumpAndSettle();
    }

    // The saved pair: the token goes to the launcher it was saved with.
    await testLauncher();
    expect(connection.launcherChecks, [(url: _launcher, token: _launcherToken)]);

    connection.launcherChecks.clear();
    await tester.enterText(settingsField('launcher-url'), _otherLauncher);
    await tester.pumpAndSettle();
    final held = find.byKey(const Key('settings-launcher-token-held-back'));
    expect(held, findsOneWidget);
    await testLauncher();
    // Nothing left the app, and the result says why.
    expect(connection.launcherChecks, isEmpty);
    expect(find.textContaining('nothing was sent to other.example'),
        findsOneWidget);

    await saveSettings(tester);
    expect(saved, isNull);
    final p = await SharedPreferences.getInstance();
    expect(p.containsKey('sonder_launcher_url'), isFalse);
    expect(
        find.textContaining(
            'The host launcher token was entered for $_launcher'),
        findsWidgets);

    // The same origin spelled with a trailing slash is not another launcher.
    await tester.enterText(settingsField('launcher-url'), '$_launcher/');
    await tester.pumpAndSettle();
    expect(held, findsNothing);
    await tester.enterText(settingsField('launcher-url'), _otherLauncher);
    await tester.pumpAndSettle();

    // An explicit confirmation is what lets the token travel.
    final useHere = find.byKey(const Key('settings-launcher-token-use-here'));
    await tester.ensureVisible(useHere);
    await tester.tap(useHere);
    await tester.pumpAndSettle();
    expect(held, findsNothing);
    await testLauncher();
    expect(connection.launcherChecks,
        [(url: _otherLauncher, token: _launcherToken)]);

    await saveSettings(tester);
    expect(saved?.launcherUrl, _otherLauncher);
    expect(saved?.launcherToken, _launcherToken);
    await tester.pumpWidget(const SizedBox());
  });

  testWidgets(
      'a launcher token entered again for the new launcher is sent by the '
      'explicit test', (tester) async {
    final connection = _RecordingConnection();
    await _pump(tester, connection,
        settings: Settings(
          serverUrl: _home,
          launcherUrl: _launcher,
          launcherToken: _launcherToken,
        ));
    await tester.enterText(settingsField('launcher-url'), _otherLauncher);
    await tester.pumpAndSettle();
    await tester.enterText(settingsField('launcher-token'), '');
    await tester.pumpAndSettle();
    await tester.enterText(
        settingsField('launcher-token'), 'other-token-0123456789abcdef');
    await tester.pumpAndSettle();
    expect(find.byKey(const Key('settings-launcher-token-held-back')),
        findsNothing);

    final button = find.byKey(const Key('settings-test-launcher'));
    await tester.ensureVisible(button);
    await tester.tap(button);
    await tester.pumpAndSettle();
    expect(connection.launcherChecks,
        [(url: _otherLauncher, token: 'other-token-0123456789abcdef')]);
    await tester.pumpWidget(const SizedBox());
  });

  testWidgets(
      'a login that answers after Settings closed is revoked, not dropped',
      (tester) async {
    final connection = _RecordingConnection()..loginGate = Completer<String>();
    await _pump(tester, connection, category: SettingsCategory.account);

    await tester.enterText(settingsField('username'), 'alice');
    await tester.enterText(settingsField('password'), 'password1234');
    await tester.tap(find.byKey(const Key('settings-login')));
    await tester.pump();
    expect(connection.calls.last.what, 'login');

    // The screen goes away while the sign-in is still in flight.
    await tester.pumpWidget(const SizedBox());
    connection.loginGate!.complete('tok-home');
    await tester.pumpAndSettle();

    expect(connection.revoked, ['tok-home']);
    expect(await Settings.testingCredentialStore!.read('sonder_account_session'),
        isNull);
    expect(tester.takeException(), isNull);
  });

  testWidgets(
      'a sign-in while saved preferences could not be loaded is kept for '
      'this run only, and says so', (tester) async {
    final credentials = Settings.testingCredentialStore!;
    const stored = '{"token":"tok-stored","origin":"https://home.example"}';
    await credentials.write('sonder_account_session', stored);
    addTearDown(() => credentials.delete('sonder_account_session'));
    Settings.markLoadFailed();
    addTearDown(Settings.debugResetLoadState);
    final connection = _RecordingConnection();
    Settings? latest;
    await _pump(tester, connection,
        category: SettingsCategory.account, onChanged: (s) => latest = s);

    await tester.enterText(settingsField('username'), 'alice');
    await tester.enterText(settingsField('password'), 'password1234');
    await tester.tap(find.byKey(const Key('settings-login')));
    await tester.pumpAndSettle();

    // Signed in for this run, but the session never read is not replaced.
    expect(latest?.accountSession?.token, 'tok-alice');
    expect(find.textContaining('the session was not stored'), findsOneWidget);
    expect(await credentials.read('sonder_account_session'), stored);
    await tester.pumpWidget(const SizedBox());
  });

  testWidgets(
      'a character appended to the held key does not release it: Test '
      'connection sends nothing, before or after it is deleted again',
      (tester) async {
    final connection = _RecordingConnection();
    await _pump(tester, connection);
    await _pickProfile(tester, 'Laptop');
    final held = find.byKey(const Key('settings-key-held-back'));
    expect(held, findsOneWidget);

    // One keystroke at the end of the saved key.
    connection.calls.clear();
    await tester.enterText(settingsField('api-key'), 'home-keyx');
    await tester.pumpAndSettle();
    expect(held, findsOneWidget);
    expect(find.byKey(const Key('settings-key-unbound')), findsNothing);
    await tapTest(tester);
    expect(connection.to(_laptop), isNotEmpty);
    expect(connection.calls.where((c) => c.key.isNotEmpty), isEmpty);
    expect(held, findsOneWidget);

    // Backspace: the exact saved key again, after a Test in between.
    await tester.enterText(settingsField('api-key'), 'home-key');
    await tester.pumpAndSettle();
    await tapTest(tester);
    expect(connection.calls.where((c) => c.key.isNotEmpty), isEmpty);
    expect(held, findsOneWidget);

    // Only the explicit confirmation lets the edited key travel.
    await tester.enterText(settingsField('api-key'), 'home-keyx');
    await tester.pumpAndSettle();
    await tester.ensureVisible(find.byKey(const Key('settings-key-use-here')));
    await tester.tap(find.byKey(const Key('settings-key-use-here')));
    await tester.pumpAndSettle();
    expect(held, findsNothing);
    connection.calls.clear();
    await tapTest(tester);
    expect(
        connection.to(_laptop).where((c) => c.what == 'models').map((c) => c.key),
        ['home-keyx']);
    await tester.pumpWidget(const SizedBox());
  });

  testWidgets(
      'Save refuses the saved key with a character appended beside another '
      'server', (tester) async {
    final connection = _RecordingConnection();
    Settings? saved;
    await _pump(tester, connection, onChanged: (s) => saved = s);
    await _pickProfile(tester, 'Laptop');

    await tester.enterText(settingsField('api-key'), 'home-keyx');
    await tester.pumpAndSettle();
    await saveSettings(tester);

    expect(saved, isNull);
    final p = await SharedPreferences.getInstance();
    expect(p.containsKey('sonder_server_url'), isFalse);
    expect(await Settings.testingCredentialStore!.read('sonder_api_key'),
        isNot('home-keyx'));
    expect(find.textContaining('was entered for $_home'), findsWidgets);
    await tester.pumpWidget(const SizedBox());
  });

  testWidgets(
      'replacing the whole key and undoing it leaves the saved key held',
      (tester) async {
    final connection = _RecordingConnection();
    await _pump(tester, connection);
    await _pickProfile(tester, 'Laptop');
    final field = settingsField('api-key');
    final controller = tester.widget<TextField>(field).controller!;
    await tester.ensureVisible(field);
    await tester.tap(field);
    // Past the pause after which the field records an undo step.
    await tester.pump(const Duration(seconds: 1));

    // Select all, type one character.
    controller.selection =
        TextSelection(baseOffset: 0, extentOffset: controller.text.length);
    await tester.pump(const Duration(seconds: 1));
    tester.testTextInput.updateEditingValue(const TextEditingValue(
        text: 'x', selection: TextSelection.collapsed(offset: 1)));
    await tester.pump(const Duration(seconds: 1));
    expect(controller.text, 'x');

    // Ctrl+Z brings the saved key back.
    await tester.sendKeyDownEvent(LogicalKeyboardKey.controlLeft);
    await tester.sendKeyEvent(LogicalKeyboardKey.keyZ);
    await tester.sendKeyUpEvent(LogicalKeyboardKey.controlLeft);
    await tester.pumpAndSettle();
    expect(controller.text, 'home-key');

    // It is the saved key, however the field got back to it.
    expect(find.byKey(const Key('settings-key-held-back')), findsOneWidget);
    expect(find.byKey(const Key('settings-key-unbound')), findsNothing);
    connection.calls.clear();
    await tapTest(tester);
    expect(connection.to(_laptop), isNotEmpty);
    expect(connection.calls.where((c) => c.key.isNotEmpty), isEmpty);

    // And an edit made from there is still an edit of the saved key.
    await tester.enterText(field, 'home-keyy');
    await tester.pumpAndSettle();
    await tapTest(tester);
    expect(connection.calls.where((c) => c.key.isNotEmpty), isEmpty);
    await tester.pumpWidget(const SizedBox());
  });

  testWidgets(
      'a launcher token that arrives with reloaded settings is not sent to '
      'a launcher typed before they loaded', (tester) async {
    final connection = _RecordingConnection();
    // Running on defaults (the load failed): no launcher, no token.
    final defaults = Settings(serverUrl: _home);
    await _pump(tester, connection, settings: defaults);
    await tester.enterText(settingsField('launcher-url'), _otherLauncher);
    await tester.pumpAndSettle();

    // Retry loads what is really stored.
    await tester.pumpWidget(MaterialApp(
      theme: SonderTheme.dark,
      home: SettingsScreen(
        settings: defaults.copyWith(
            launcherUrl: _launcher, launcherToken: _launcherToken),
        onChanged: (_) {},
        connection: connection,
        initialCategory: SettingsCategory.connection,
      ),
    ));
    await tester.pumpAndSettle();
    expect(
        tester
            .widget<TextField>(settingsField('launcher-token'))
            .controller!
            .text,
        _launcherToken);
    expect(
        tester.widget<TextField>(settingsField('launcher-url')).controller!.text,
        _otherLauncher);

    // The stored token belongs to the stored launcher, not the typed one.
    expect(find.byKey(const Key('settings-launcher-token-held-back')),
        findsOneWidget);
    final button = find.byKey(const Key('settings-test-launcher'));
    await tester.ensureVisible(button);
    await tester.tap(button);
    await tester.pumpAndSettle();
    expect(connection.launcherChecks, isEmpty);
    await tester.pumpWidget(const SizedBox());
  });

  testWidgets(
      'a key tested on the new server does not lend its binding to the '
      'saved key when an undo brings that back', (tester) async {
    final connection = _RecordingConnection();
    await _pump(tester, connection);
    await _pickProfile(tester, 'Laptop');
    final held = find.byKey(const Key('settings-key-held-back'));
    final unbound = find.byKey(const Key('settings-key-unbound'));
    expect(held, findsOneWidget);
    // The warning leads with the confirmation, not with retyping.
    expect(find.textContaining('choose "Use this key for laptop.example"'),
        findsOneWidget);

    // Select all, type another key: entered from scratch, bound nowhere.
    final controller = await _focusField(tester, 'api-key');
    await _typeOverAll(tester, controller, 'z');
    expect(controller.text, 'z');
    expect(held, findsNothing);
    expect(unbound, findsOneWidget);

    // The explicit test sends it, and binds it to the laptop.
    connection.calls.clear();
    await tapTest(tester);
    expect(connection.to(_laptop).map((c) => c.key).toSet(), {'z'});

    // Ctrl+Z: the saved key is back, and it still belongs to home only.
    await _focusField(tester, 'api-key');
    await _undo(tester);
    expect(controller.text, 'home-key');
    expect(held, findsOneWidget);
    expect(unbound, findsNothing);
    connection.calls.clear();
    await tapTest(tester);
    expect(connection.to(_laptop), isNotEmpty);
    expect(connection.calls.where((c) => c.key.isNotEmpty), isEmpty);
    expect(held, findsOneWidget);
    await tester.pumpWidget(const SizedBox());
  });

  testWidgets(
      'the saved key put back in one step over a key tested on the new '
      'server (no selection, as an input method does) stays held',
      (tester) async {
    final connection = _RecordingConnection();
    await _pump(tester, connection);
    await _pickProfile(tester, 'Laptop');
    final held = find.byKey(const Key('settings-key-held-back'));
    final controller = await _focusField(tester, 'api-key');
    await _typeOverAll(tester, controller, 'z');
    await tapTest(tester);

    // The whole text changes with nothing selected: not a keystroke the
    // field can tell from an edit of "z".
    await _focusField(tester, 'api-key');
    await _inputSays(tester, 'home-key');
    expect(controller.text, 'home-key');
    expect(held, findsOneWidget);
    expect(find.byKey(const Key('settings-key-unbound')), findsNothing);
    connection.calls.clear();
    await tapTest(tester);
    expect(connection.to(_laptop), isNotEmpty);
    expect(connection.calls.where((c) => c.key.isNotEmpty), isEmpty);

    // Nor does text that only contains the saved key, or most of it.
    for (final text in ['my-home-key-2', 'ome-key']) {
      await _focusField(tester, 'api-key');
      await _inputSays(tester, 'z');
      await _inputSays(tester, text);
      expect(controller.text, text);
      expect(held, findsOneWidget, reason: text);
      connection.calls.clear();
      await tapTest(tester);
      expect(connection.calls.where((c) => c.key.isNotEmpty), isEmpty,
          reason: text);
    }
    await tester.pumpWidget(const SizedBox());
  });

  testWidgets(
      'the saved key with a character added at both ends is held again '
      'after it is replaced and the replacement undone', (tester) async {
    final connection = _RecordingConnection();
    await _pump(tester, connection);
    await _pickProfile(tester, 'Laptop');
    final held = find.byKey(const Key('settings-key-held-back'));
    final controller = await _focusField(tester, 'api-key');
    await _inputSays(tester, 'xhome-key');
    await _inputSays(tester, 'xhome-keyq');
    expect(held, findsOneWidget);

    await _typeOverAll(tester, controller, 'z');
    expect(held, findsNothing);
    await _undo(tester);
    expect(controller.text, 'xhome-keyq');
    expect(held, findsOneWidget);
    expect(find.byKey(const Key('settings-key-unbound')), findsNothing);
    connection.calls.clear();
    await tapTest(tester);
    expect(connection.to(_laptop), isNotEmpty);
    expect(connection.calls.where((c) => c.key.isNotEmpty), isEmpty);
    await tester.pumpWidget(const SizedBox());
  });

  testWidgets(
      'what is left of the saved key after deleting most of it is held '
      'again after it is replaced and the replacement undone',
      (tester) async {
    final connection = _RecordingConnection();
    await _pump(tester, connection);
    await _pickProfile(tester, 'Laptop');
    final held = find.byKey(const Key('settings-key-held-back'));
    final controller = await _focusField(tester, 'api-key');
    await _inputSays(tester, 'hom');
    expect(held, findsOneWidget);

    await _typeOverAll(tester, controller, 'z');
    await _undo(tester);
    expect(controller.text, 'hom');
    expect(held, findsOneWidget);
    connection.calls.clear();
    await tapTest(tester);
    expect(connection.calls.where((c) => c.key.isNotEmpty), isEmpty);
    await tester.pumpWidget(const SizedBox());
  });

  testWidgets(
      'a new key typed into the emptied field is not held for starting '
      'like the saved one', (tester) async {
    final connection = _RecordingConnection();
    await _pump(tester, connection);
    await _pickProfile(tester, 'Laptop');
    final held = find.byKey(const Key('settings-key-held-back'));
    await _focusField(tester, 'api-key');
    // Backspace through the saved key, then type one with the same start.
    for (final text in ['home-k', 'hom', 'h', '', 'h', 'ho', 'hom', 'homer']) {
      await _inputSays(tester, text);
    }
    expect(held, findsNothing);
    expect(find.byKey(const Key('settings-key-unbound')), findsOneWidget);
    connection.calls.clear();
    await tapTest(tester);
    expect(connection.to(_laptop).map((c) => c.key).toSet(), {'homer'});
    await tester.pumpWidget(const SizedBox());
  });

  testWidgets(
      'a launcher token tested on the new launcher does not lend its '
      'binding to the saved token when an undo brings that back',
      (tester) async {
    final connection = _RecordingConnection();
    await _pump(tester, connection,
        settings: Settings(
          serverUrl: _home,
          launcherUrl: _launcher,
          launcherToken: _launcherToken,
        ));
    Future<void> testLauncher() async {
      final button = find.byKey(const Key('settings-test-launcher'));
      await tester.ensureVisible(button);
      await tester.tap(button);
      await tester.pumpAndSettle();
    }

    await tester.enterText(settingsField('launcher-url'), _otherLauncher);
    await tester.pumpAndSettle();
    final held = find.byKey(const Key('settings-launcher-token-held-back'));
    expect(held, findsOneWidget);
    expect(find.textContaining('choose "Use this token for other.example"'),
        findsOneWidget);

    // Select all, type the other launcher's token, and test it there.
    const other = 'zzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz';
    final controller = await _focusField(tester, 'launcher-token');
    await _typeOverAll(tester, controller, other);
    expect(held, findsNothing);
    await testLauncher();
    expect(connection.launcherChecks, [(url: _otherLauncher, token: other)]);

    // Ctrl+Z: the saved token is back, and still belongs to its launcher.
    await _focusField(tester, 'launcher-token');
    await _undo(tester);
    expect(controller.text, _launcherToken);
    expect(held, findsOneWidget);
    connection.launcherChecks.clear();
    await testLauncher();
    expect(connection.launcherChecks, isEmpty);

    // The same when it comes back in one step with nothing selected.
    await _focusField(tester, 'launcher-token');
    await _inputSays(tester, other);
    expect(held, findsNothing);
    await _inputSays(tester, _launcherToken);
    expect(held, findsOneWidget);
    await testLauncher();
    expect(connection.launcherChecks, isEmpty);
    await tester.pumpWidget(const SizedBox());
  });

  // -- Round 4: a secret bound elsewhere always holds the text ---------------

  /// The saved pair is home / home-key and the Laptop profile is picked.
  /// Types [other] over the whole key, tests it on the laptop (which binds
  /// it there), and brings the saved key back with Ctrl+Z.
  Future<TextEditingController> laptopKeyTestedThenUndone(
      WidgetTester tester, _RecordingConnection connection, String other,
      {ValueChanged<Settings>? onChanged}) async {
    await _pump(tester, connection, onChanged: onChanged);
    await _pickProfile(tester, 'Laptop');
    final controller = await _focusField(tester, 'api-key');
    await _typeOverAll(tester, controller, other);
    connection.calls.clear();
    await tapTest(tester);
    expect(connection.to(_laptop).map((c) => c.key).toSet(), {other});
    await _focusField(tester, 'api-key');
    await _undo(tester);
    expect(controller.text, 'home-key');
    expect(find.byKey(const Key('settings-key-held-back')), findsOneWidget);
    return controller;
  }

  /// The staged key is held back from the laptop: the warning shows, and
  /// Test connection sends no key anywhere.
  Future<void> expectKeyHeld(
      WidgetTester tester, _RecordingConnection connection) async {
    expect(find.byKey(const Key('settings-key-held-back')), findsOneWidget);
    expect(find.byKey(const Key('settings-key-unbound')), findsNothing);
    expect(find.textContaining('This API key was entered for $_home,'),
        findsOneWidget);
    connection.calls.clear();
    await tapTest(tester);
    expect(connection.to(_laptop), isNotEmpty);
    expect(connection.calls.where((c) => c.key.isNotEmpty), isEmpty);
    expect(find.byKey(const Key('settings-key-held-back')), findsOneWidget);
  }

  testWidgets(
      'scenario A: the saved key followed by a longer key bound to this '
      'server is still held to the saved server', (tester) async {
    final connection = _RecordingConnection();
    Settings? saved;
    final controller = await laptopKeyTestedThenUndone(
        tester, connection, 'laptop-key-longer',
        onChanged: (s) => saved = s);
    // The laptop key entered again without selecting the saved one first.
    await _inputSays(tester, 'home-keylaptop-key-longer');
    expect(controller.text, 'home-keylaptop-key-longer');
    await expectKeyHeld(tester, connection);

    // Save refuses it too, and names the ways out that still work.
    await saveSettings(tester);
    expect(saved, isNull);
    final p = await SharedPreferences.getInstance();
    expect(p.containsKey('sonder_server_url'), isFalse);
    expect(find.textContaining('choose "Use this key for laptop.example"'),
        findsAtLeastNWidgets(2));
    expect(find.textContaining('Re-enter'), findsNothing);

    // The explicit confirmation is what releases it, for that exact text.
    await tester.ensureVisible(find.byKey(const Key('settings-key-use-here')));
    await tester.tap(find.byKey(const Key('settings-key-use-here')));
    await tester.pumpAndSettle();
    expect(find.byKey(const Key('settings-key-held-back')), findsNothing);
    connection.calls.clear();
    await tapTest(tester);
    expect(
        connection.to(_laptop).where((c) => c.what == 'models').map((c) => c.key),
        ['home-keylaptop-key-longer']);
    await tester.pumpWidget(const SizedBox());
  });

  testWidgets(
      'the equal-length control: the saved key beside a key of the same '
      'length bound to this server is held, in either order', (tester) async {
    final connection = _RecordingConnection();
    await laptopKeyTestedThenUndone(tester, connection, 'lapt-key');
    await _inputSays(tester, 'home-keylapt-key');
    await expectKeyHeld(tester, connection);
    await _inputSays(tester, 'home-key');
    await _inputSays(tester, 'lapt-keyhome-key');
    await expectKeyHeld(tester, connection);
    await tester.pumpWidget(const SizedBox());
  });

  testWidgets(
      'scenario B: the saved key edited in place until it contains a short '
      'key bound to this server is still held to the saved server',
      (tester) async {
    final connection = _RecordingConnection();
    final controller = await laptopKeyTestedThenUndone(tester, connection, 'z');
    await _inputSays(tester, 'home-ke');
    await _inputSays(tester, 'home-kez');
    expect(controller.text, 'home-kez');
    await expectKeyHeld(tester, connection);
    await tester.pumpWidget(const SizedBox());
  });

  testWidgets(
      'the two-insert remnant: the saved key with two characters inserted '
      'is held again when Ctrl+Z brings it back into the cleared field',
      (tester) async {
    final connection = _RecordingConnection();
    await _pump(tester, connection);
    await _pickProfile(tester, 'Laptop');
    final controller = await _focusField(tester, 'api-key');
    await _inputSays(tester, 'homxe-key');
    await _inputSays(tester, 'homxe-kxey');
    expect(find.byKey(const Key('settings-key-held-back')), findsOneWidget);

    await _inputSays(tester, '');
    expect(find.byKey(const Key('settings-key-held-back')), findsNothing);
    await _undo(tester);
    expect(controller.text, 'homxe-kxey');
    await expectKeyHeld(tester, connection);
    await tester.pumpWidget(const SizedBox());
  });

  testWidgets(
      'the two-insert remnant deleted one character at a time and brought '
      'back one character at a time is held again', (tester) async {
    final connection = _RecordingConnection();
    await _pump(tester, connection);
    await _pickProfile(tester, 'Laptop');
    final controller = await _focusField(tester, 'api-key');
    await _inputSays(tester, 'homxe-key');
    await _inputSays(tester, 'homxe-kxey');
    const edited = 'homxe-kxey';
    // Backspace to nothing, then each step back (as undo walks them, or as
    // the same characters typed again: the field cannot tell the two apart).
    for (var n = edited.length - 1; n >= 0; n--) {
      await _inputSays(tester, edited.substring(0, n));
    }
    expect(find.byKey(const Key('settings-key-held-back')), findsNothing);
    for (var n = 1; n <= edited.length; n++) {
      await _inputSays(tester, edited.substring(0, n));
    }
    expect(controller.text, edited);
    await expectKeyHeld(tester, connection);
    await tester.pumpWidget(const SizedBox());
  });

  /// The saved pair is the home launcher and its token, and the other
  /// launcher's URL is staged. Types [other] over the whole token, tests it
  /// on the other launcher (which binds it there), and brings the saved
  /// token back with Ctrl+Z.
  Future<TextEditingController> otherTokenTestedThenUndone(
      WidgetTester tester, _RecordingConnection connection, String other) async {
    await _pump(tester, connection,
        settings: Settings(
          serverUrl: _home,
          launcherUrl: _launcher,
          launcherToken: _launcherToken,
        ));
    await tester.enterText(settingsField('launcher-url'), _otherLauncher);
    await tester.pumpAndSettle();
    final controller = await _focusField(tester, 'launcher-token');
    await _typeOverAll(tester, controller, other);
    await _testLauncher(tester);
    expect(connection.launcherChecks, [(url: _otherLauncher, token: other)]);
    await _focusField(tester, 'launcher-token');
    await _undo(tester);
    expect(controller.text, _launcherToken);
    expect(find.byKey(const Key('settings-launcher-token-held-back')),
        findsOneWidget);
    connection.launcherChecks.clear();
    return controller;
  }

  /// The staged token is held back from the other launcher: the warning
  /// shows, the explicit test sends nothing, and Save stores nothing.
  Future<void> expectTokenHeld(
      WidgetTester tester, _RecordingConnection connection) async {
    expect(find.byKey(const Key('settings-launcher-token-held-back')),
        findsOneWidget);
    expect(find.textContaining('This token was entered for $_launcher,'),
        findsOneWidget);
    await _testLauncher(tester);
    expect(connection.launcherChecks, isEmpty);
    expect(find.textContaining('nothing was sent to other.example'),
        findsOneWidget);
    expect(find.textContaining('Re-enter'), findsNothing);
    await saveSettings(tester);
    final p = await SharedPreferences.getInstance();
    expect(p.containsKey('sonder_launcher_url'), isFalse);
    expect(
        find.textContaining(
            'The host launcher token was entered for $_launcher'),
        findsWidgets);
    expect(find.textContaining('Re-enter'), findsNothing);
  }

  testWidgets(
      'scenario A, launcher token: the saved token followed by a longer '
      'token bound to this launcher is still held to the saved launcher',
      (tester) async {
    final connection = _RecordingConnection();
    const other = 'zzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz';
    expect(other.length, greaterThan(_launcherToken.length));
    final controller =
        await otherTokenTestedThenUndone(tester, connection, other);
    await _inputSays(tester, '$_launcherToken$other');
    expect(controller.text, '$_launcherToken$other');
    await expectTokenHeld(tester, connection);
    await tester.pumpWidget(const SizedBox());
  });

  testWidgets(
      'scenario B, launcher token: the saved token edited in place until it '
      'contains a token bound to this launcher is still held to the saved '
      'launcher', (tester) async {
    final connection = _RecordingConnection();
    const other = 'zzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz';
    final controller =
        await otherTokenTestedThenUndone(tester, connection, other);
    // More than half of the saved token stays, and the end is typed over.
    const kept = 'launcher-token-0123';
    expect(_launcherToken.startsWith(kept), isTrue);
    expect(kept.length * 2, greaterThan(_launcherToken.length));
    await _inputSays(tester, kept);
    await _inputSays(tester, '$kept$other');
    expect(controller.text, '$kept$other');
    await expectTokenHeld(tester, connection);
    await tester.pumpWidget(const SizedBox());
  });

  // -- Round 5: a paste releases a bound secret for one server only ----------

  testWidgets(
      'the saved key pasted over the whole field at its own server, and '
      'tested there, is still held when another server is picked',
      (tester) async {
    final connection = _RecordingConnection();
    _clipboard(tester, 'home-key');
    await _pump(tester, connection);
    final held = find.byKey(const Key('settings-key-held-back'));
    final unbound = find.byKey(const Key('settings-key-unbound'));

    await _pasteOver(tester, 'api-key');
    expect(held, findsNothing);
    expect(unbound, findsNothing);
    connection.calls.clear();
    await tapTest(tester);
    expect(connection.to(_home).map((c) => c.key).toSet(), {'home-key'});

    connection.calls.clear();
    await _pickProfile(tester, 'Laptop');
    expect(held, findsOneWidget);
    expect(unbound, findsNothing);
    await tapTest(tester);
    expect(connection.to(_laptop), isNotEmpty);
    expect(connection.calls.where((c) => c.key.isNotEmpty), isEmpty);
    expect(held, findsOneWidget);
    await tester.pumpWidget(const SizedBox());
  });

  testWidgets(
      'the saved key pasted over the whole field for another server is '
      'held again once the server changes, there and back', (tester) async {
    final connection = _RecordingConnection();
    _clipboard(tester, 'home-key');
    await _pump(tester, connection);
    await _pickProfile(tester, 'Laptop');
    final held = find.byKey(const Key('settings-key-held-back'));
    final unbound = find.byKey(const Key('settings-key-unbound'));
    await _pasteOver(tester, 'api-key');
    expect(held, findsNothing);
    expect(unbound, findsOneWidget);

    // A third server never saw the paste.
    connection.calls.clear();
    await tester.enterText(settingsField('server-url'), 'https://third.example');
    await tester.pumpAndSettle();
    expect(held, findsOneWidget);
    expect(unbound, findsNothing);
    await tapTest(tester);
    expect(connection.to('https://third.example'), isNotEmpty);
    expect(connection.calls.where((c) => c.key.isNotEmpty), isEmpty);

    // Back on the laptop the paste no longer speaks for it either.
    connection.calls.clear();
    await _pickProfile(tester, 'Laptop');
    expect(held, findsOneWidget);
    expect(unbound, findsNothing);
    await tapTest(tester);
    expect(connection.to(_laptop), isNotEmpty);
    expect(connection.calls.where((c) => c.key.isNotEmpty), isEmpty);
    await tester.pumpWidget(const SizedBox());
  });

  testWidgets(
      'an edit of the saved key pasted at its own server is held when '
      'Ctrl+Z brings it back beside another server', (tester) async {
    final connection = _RecordingConnection();
    _clipboard(tester, 'home-key');
    await _pump(tester, connection);
    await _pasteOver(tester, 'api-key');
    await _inputSays(tester, 'home-ke');
    await _inputSays(tester, '');
    final discard = find.byKey(const Key('settings-discard'));
    await tester.ensureVisible(discard);
    await tester.tap(discard);
    await tester.pumpAndSettle();
    await tester.pump(const Duration(seconds: 1));

    await _pickProfile(tester, 'Laptop');
    final controller = await _focusField(tester, 'api-key');
    await _undo(tester);
    await _undo(tester);
    expect(controller.text, 'home-ke');
    expect(find.byKey(const Key('settings-key-held-back')), findsOneWidget);
    expect(find.byKey(const Key('settings-key-unbound')), findsNothing);
    connection.calls.clear();
    await tapTest(tester);
    expect(connection.to(_laptop), isNotEmpty);
    expect(connection.calls.where((c) => c.key.isNotEmpty), isEmpty);
    await tester.pumpWidget(const SizedBox());
  });

  testWidgets(
      'the saved launcher token pasted over the whole field at its own '
      'launcher is still held for another launcher, tested first or not',
      (tester) async {
    final connection = _RecordingConnection();
    _clipboard(tester, _launcherToken);
    await _pump(tester, connection,
        settings: Settings(
          serverUrl: _home,
          launcherUrl: _launcher,
          launcherToken: _launcherToken,
        ));
    final held = find.byKey(const Key('settings-launcher-token-held-back'));
    Future<void> expectHeldElsewhere() async {
      connection.launcherChecks.clear();
      await tester.enterText(settingsField('launcher-url'), _otherLauncher);
      await tester.pumpAndSettle();
      expect(held, findsOneWidget);
      await _testLauncher(tester);
      expect(connection.launcherChecks, isEmpty);
      expect(find.textContaining('nothing was sent to other.example'),
          findsOneWidget);
    }

    // Pasted, and the launcher changed straight away.
    await _pasteOver(tester, 'launcher-token');
    expect(held, findsNothing);
    await expectHeldElsewhere();

    // Pasted, tested at its own launcher, and then the launcher changed.
    await tester.enterText(settingsField('launcher-url'), _launcher);
    await tester.pumpAndSettle();
    expect(held, findsNothing);
    await _pasteOver(tester, 'launcher-token');
    await _testLauncher(tester);
    expect(connection.launcherChecks, [(url: _launcher, token: _launcherToken)]);
    await expectHeldElsewhere();
    await tester.pumpWidget(const SizedBox());
  });

  testWidgets(
      'SecretBinding.originsAt is pure and leftOrigin explicitly forgets paste',
      (tester) async {
    _clipboard(tester, 'saved-secret');
    final controller = TextEditingController(text: 'saved-secret');
    addTearDown(controller.dispose);
    final binding = SecretBinding(controller, origin: _home);

    // Select all and paste over the whole field while beside _laptop.
    controller.selection =
        TextSelection(baseOffset: 0, extentOffset: controller.text.length);
    final pasting = binding.pasting(_laptop);
    controller.value = const TextEditingValue(
      text: 'saved-secret',
      selection: TextSelection.collapsed(offset: 12),
    );
    binding.edited();
    expect(await pasting, isTrue);

    // Pure query for _laptop sees the paste release.
    expect(binding.originsAt(_laptop), isEmpty);
    // Pure query for a third origin must NOT mutate or erase the paste release.
    expect(binding.originsAt('https://third.example'), {_home});
    expect(binding.originsAt(_laptop), isEmpty);

    // Explicit leftOrigin() forgets the paste release for good.
    binding.leftOrigin();
    expect(binding.originsAt(_laptop), {_home});
  });

  testWidgets(
      'editing the launcher URL clears stale launcher outcome and forgets '
      'a pasted launcher token there and back', (tester) async {
    final connection = _RecordingConnection();
    _clipboard(tester, _launcherToken);
    await _pump(tester, connection,
        settings: Settings(
          serverUrl: _home,
          launcherUrl: _launcher,
          launcherToken: _launcherToken,
        ));

    // Test launcher at saved URL so _launcherOutcome is populated.
    await _testLauncher(tester);
    expect(find.textContaining('Cannot reach host launcher'), findsOneWidget);
    // Changing the launcher URL must clear the stale launcher outcome immediately.
    await tester.enterText(settingsField('launcher-url'), _otherLauncher);
    await tester.pumpAndSettle();
    expect(find.textContaining('Cannot reach host launcher'), findsNothing);

    // Paste token while beside _otherLauncher -> released for _otherLauncher.
    final held = find.byKey(const Key('settings-launcher-token-held-back'));
    await _pasteOver(tester, 'launcher-token');
    expect(held, findsNothing);

    // Leave _otherLauncher for a third launcher, then come back to _otherLauncher:
    // _launcherUrlEdited called leftOrigin(), so the paste is forgotten for good.
    await tester.enterText(
        settingsField('launcher-url'), 'https://third-launcher.example');
    await tester.pumpAndSettle();
    expect(held, findsOneWidget);

    await tester.enterText(settingsField('launcher-url'), _otherLauncher);
    await tester.pumpAndSettle();
    expect(held, findsOneWidget);
    await tester.pumpWidget(const SizedBox());
  });
}
