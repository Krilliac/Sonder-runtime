import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:sonder_runtime/main.dart';
import 'package:sonder_runtime/settings.dart';
import 'package:sonder_runtime/settings_screen.dart';
import 'package:sonder_runtime/shell/app_shell.dart';
import 'package:sonder_runtime/theme.dart';
import 'package:sonder_runtime/workspace_ui.dart';

import 'settings_connect_test.dart' show FakeConnection;

void _surface(WidgetTester tester, Size size) {
  tester.view.physicalSize = size;
  tester.view.devicePixelRatio = 1;
  addTearDown(() {
    tester.view.resetPhysicalSize();
    tester.view.resetDevicePixelRatio();
  });
}

void main() {
  setUp(() {
    SharedPreferences.setMockInitialValues({});
    Settings.debugResetLoadState();
  });

  test('named widths map to column widths; unknown names are the default', () {
    expect(readingWidths.keys, Settings.readingWidths);
    expect(readingWidthFor('narrow'), lessThan(conversationWidth));
    expect(readingWidthFor('default'), conversationWidth);
    expect(readingWidthFor('wide'), greaterThan(conversationWidth));
    expect(readingWidthFor('full'), double.infinity);
    expect(readingWidthFor('enormous'), conversationWidth);
    expect(readingWidthFor(null), conversationWidth);
    expect(Settings.normalizeReadingWidth('enormous'), 'default');
    expect(Settings(readingWidth: 'enormous').readingWidth, 'default');
  });

  test('the reading width survives a full save and a narrow save', () async {
    await Settings(readingWidth: 'narrow').save();
    expect((await Settings.load()).readingWidth, 'narrow');

    await Settings.saveReadingWidth('full');
    expect((await Settings.load()).readingWidth, 'full');
    expect((await Settings.load()).copyWith().readingWidth, 'full');
  });

  testWidgets('Appearance offers the widths; a pick applies and persists',
      (tester) async {
    _surface(tester, const Size(1200, 1400));
    Settings? latest;
    await tester.pumpWidget(MaterialApp(
      theme: SonderTheme.dark,
      home: SettingsScreen(
        settings: Settings(serverUrl: 'https://home.example'),
        onChanged: (s) => latest = s,
        connection: FakeConnection(),
        initialCategory: SettingsCategory.appearance,
      ),
    ));
    await tester.pumpAndSettle();

    final control = find.byKey(const Key('settings-reading-width'));
    expect(control, findsOneWidget);
    expect(tester.widget<SegmentedButton<String>>(control).selected,
        {'default'});
    for (final label in ['Narrow', 'Default', 'Wide', 'Full']) {
      expect(find.descendant(of: control, matching: find.text(label)),
          findsOneWidget);
    }

    await tester.tap(find.descendant(of: control, matching: find.text('Wide')));
    await tester.pumpAndSettle();

    // Applied at once, with no Save bar, and written on its own.
    expect(latest?.readingWidth, 'wide');
    expect(find.byKey(const Key('settings-save')), findsNothing);
    final p = await SharedPreferences.getInstance();
    expect(p.getString('sonder_reading_width'), 'wide');
    expect(tester.widget<SegmentedButton<String>>(control).selected, {'wide'});
    await tester.pumpWidget(const SizedBox());
  });

  for (final (name, width) in [
    ('narrow', 620.0),
    ('default', 760.0),
    ('wide', 960.0),
  ]) {
    testWidgets('the app lays the conversation column out at "$name"',
        (tester) async {
      _surface(tester, const Size(1800, 900));
      SharedPreferences.setMockInitialValues(<String, Object>{
        'sonder_reading_width': name,
      });
      final client = MockClient((request) async => http.Response('{}', 200));
      await http.runWithClient(() async {
        await tester
            .pumpWidget(const SonderRuntimeApp(manageLocalServer: false));
        await tester.pumpAndSettle();

        expect(ReadingWidth.of(tester.element(find.byType(AppShell))), width);
        // The chat composer is one of the columns that reads it.
        expect(
            tester.getSize(find.byKey(const Key('composer-surface'))).width,
            width);
        await tester.pumpWidget(const SizedBox());
      }, () => client);
    });
  }

  testWidgets('"full" lets the column fill the window', (tester) async {
    _surface(tester, const Size(1800, 900));
    SharedPreferences.setMockInitialValues(<String, Object>{
      'sonder_reading_width': 'full',
    });
    final client = MockClient((request) async => http.Response('{}', 200));
    await http.runWithClient(() async {
      await tester.pumpWidget(const SonderRuntimeApp(manageLocalServer: false));
      await tester.pumpAndSettle();

      expect(ReadingWidth.of(tester.element(find.byType(AppShell))),
          double.infinity);
      expect(tester.getSize(find.byKey(const Key('composer-surface'))).width,
          greaterThan(960));
      expect(tester.takeException(), isNull);
      await tester.pumpWidget(const SizedBox());
    }, () => client);
  });
}
