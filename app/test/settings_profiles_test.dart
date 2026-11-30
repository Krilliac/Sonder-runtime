import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:sonder_runtime/account_session.dart';
import 'package:sonder_runtime/settings.dart';
import 'package:sonder_runtime/settings_screen.dart';
import 'package:sonder_runtime/theme.dart';

import 'settings_connect_test.dart'
    show FakeConnection, saveSettings, settingsField;

void _surface(WidgetTester tester, Size size) {
  tester.view.physicalSize = size;
  tester.view.devicePixelRatio = 1;
  addTearDown(() {
    tester.view.resetPhysicalSize();
    tester.view.resetDevicePixelRatio();
  });
}

void main() {
  setUp(() => SharedPreferences.setMockInitialValues({}));

  testWidgets(
      'named connection profiles can be saved, persisted, switched and deleted',
      (tester) async {
    _surface(tester, const Size(1200, 1400));
    Settings? latest;

    await tester.pumpWidget(MaterialApp(
      theme: SonderTheme.dark,
      home: SettingsScreen(
        settings: Settings(serverUrl: 'https://home.example'),
        onChanged: (s) => latest = s,
        connection: FakeConnection(),
        initialCategory: SettingsCategory.connection,
      ),
    ));
    await tester.pumpAndSettle();

    // Save current server URL as "Home PC".
    final saveProfileButton = find.byKey(const Key('settings-save-profile'));
    expect(saveProfileButton, findsOneWidget);
    await tester.tap(saveProfileButton);
    await tester.pumpAndSettle();

    await tester.enterText(
      find.byKey(const Key('settings-profile-name-field')),
      'Home PC',
    );
    await tester.tap(find.byKey(const Key('settings-profile-save-confirm')));
    await tester.pumpAndSettle();

    // Change URL and save a second profile "Laptop".
    await tester.enterText(
      settingsField('server-url'),
      'https://laptop.example',
    );
    await tester.pumpAndSettle();
    await tester.tap(saveProfileButton);
    await tester.pumpAndSettle();
    await tester.enterText(
      find.byKey(const Key('settings-profile-name-field')),
      'Laptop',
    );
    await tester.tap(find.byKey(const Key('settings-profile-save-confirm')));
    await tester.pumpAndSettle();

    // Save the active server URL, then reload from SharedPreferences.
    await saveSettings(tester);
    expect(latest?.serverUrl, 'https://laptop.example');

    final reloaded = await Settings.load();
    await tester.pumpWidget(MaterialApp(
      theme: SonderTheme.dark,
      home: SettingsScreen(
        key: const ValueKey('reloaded'),
        settings: reloaded,
        onChanged: (s) => latest = s,
        connection: FakeConnection(),
        initialCategory: SettingsCategory.connection,
      ),
    ));
    await tester.pumpAndSettle();

    // Dropdown lists both saved profiles; choosing "Home PC" stages its URL.
    final dropdown =
        find.byKey(const Key('settings-connection-profile-dropdown'));
    expect(dropdown, findsOneWidget);
    await tester.tap(dropdown);
    await tester.pumpAndSettle();
    await tester.tap(find.text('Home PC').last);
    await tester.pumpAndSettle();

    expect(
      tester.widget<TextField>(settingsField('server-url')).controller!.text,
      'https://home.example',
    );
    // Switching profiles goes through the existing staged Save bar.
    expect(find.byKey(const Key('settings-save')), findsOneWidget);
    await saveSettings(tester);
    expect(latest?.serverUrl, 'https://home.example');

    // Delete the active profile ("Home PC") and verify it is removed.
    final deleteButton = find.byKey(const Key('settings-delete-profile'));
    expect(deleteButton, findsOneWidget);
    await tester.tap(deleteButton);
    await tester.pumpAndSettle();

    await tester.tap(dropdown);
    await tester.pumpAndSettle();
    expect(find.text('Home PC'), findsNothing);
    expect(find.text('Laptop'), findsWidgets);

    await tester.pumpWidget(const SizedBox());
  });

  testWidgets(
      'switching connection profiles preserves the sessionElsewhere guard',
      (tester) async {
    _surface(tester, const Size(1200, 1400));

    await tester.pumpWidget(MaterialApp(
      theme: SonderTheme.dark,
      home: SettingsScreen(
        settings: Settings(
          serverUrl: 'https://home.example',
          accountSession: AccountSession(
            token: 'tok-home',
            origin: 'https://home.example',
          ),
        ),
        onChanged: (_) {},
        connection: FakeConnection(),
        initialCategory: SettingsCategory.connection,
      ),
    ));
    await tester.pumpAndSettle();

    // Save Home PC profile, then type Laptop URL and save Laptop profile.
    await tester.tap(find.byKey(const Key('settings-save-profile')));
    await tester.pumpAndSettle();
    await tester.enterText(
      find.byKey(const Key('settings-profile-name-field')),
      'Home PC',
    );
    await tester.tap(find.byKey(const Key('settings-profile-save-confirm')));
    await tester.pumpAndSettle();

    await tester.enterText(
      settingsField('server-url'),
      'https://laptop.example',
    );
    await tester.pumpAndSettle();
    await tester.tap(find.byKey(const Key('settings-save-profile')));
    await tester.pumpAndSettle();
    await tester.enterText(
      find.byKey(const Key('settings-profile-name-field')),
      'Laptop',
    );
    await tester.tap(find.byKey(const Key('settings-profile-save-confirm')));
    await tester.pumpAndSettle();

    // Switch back to Home PC, then switch to Laptop via the profile dropdown.
    final dropdown =
        find.byKey(const Key('settings-connection-profile-dropdown'));
    await tester.tap(dropdown);
    await tester.pumpAndSettle();
    await tester.tap(find.text('Home PC').last);
    await tester.pumpAndSettle();

    await tester.tap(dropdown);
    await tester.pumpAndSettle();
    await tester.tap(find.text('Laptop').last);
    await tester.pumpAndSettle();

    // sessionElsewhere warning is visible and Save refuses to switch servers.
    expect(
      find.textContaining('Signed in to https://home.example'),
      findsOneWidget,
    );
    await tester.tap(find.byKey(const Key('settings-save')));
    await tester.pumpAndSettle();
    expect(
      find.textContaining('Sign out on the account server'),
      findsOneWidget,
    );

    await tester.pumpWidget(const SizedBox());
  });

  testWidgets('profile controls are hidden when browser pageOrigin locks server',
      (tester) async {
    _surface(tester, const Size(1200, 1400));
    Settings.debugPageOrigin = 'https://hosted.example';
    addTearDown(() => Settings.debugPageOrigin = null);

    await tester.pumpWidget(MaterialApp(
      theme: SonderTheme.dark,
      home: SettingsScreen(
        settings: Settings(serverUrl: 'https://hosted.example'),
        onChanged: (_) {},
        connection: FakeConnection(),
        initialCategory: SettingsCategory.connection,
      ),
    ));
    await tester.pumpAndSettle();

    expect(find.byKey(const Key('settings-save-profile')), findsNothing);
    expect(
      find.byKey(const Key('settings-connection-profile-dropdown')),
      findsNothing,
    );
    await tester.pumpWidget(const SizedBox());
  });
}
