// Flutter UI batch 1: the stale managed-work banner, the offline model and
// command hints, the risk word beside its dot, the collapsed client-exec
// section and the local-startup link.
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:sonder_runtime/api.dart';
import 'package:sonder_runtime/chat/backend.dart';
import 'package:sonder_runtime/chat/composer.dart';
import 'package:sonder_runtime/chat/links.dart';
import 'package:sonder_runtime/chat_screen.dart';
import 'package:sonder_runtime/context_defaults.dart';
import 'package:sonder_runtime/runtime/runtime_screen.dart';
import 'package:sonder_runtime/safety_colors.dart';
import 'package:sonder_runtime/settings.dart';
import 'package:sonder_runtime/settings/context_size.dart' as ctx;
import 'package:sonder_runtime/theme.dart';
import 'package:sonder_runtime/ui/kit.dart';
import 'package:sonder_runtime/workspace_ui.dart';

import 'chat_fakes.dart';
import 'goldens/golden_fonts.dart';
import 'settings_connect_test.dart'
    show FakeConnection, pumpSettings, openSettingsPage;

Widget _app(Widget child) => MaterialApp(
      theme: SonderTheme.dark,
      home: Scaffold(body: SingleChildScrollView(child: child)),
    );

void main() {
  setUpAll(loadGoldenFonts);

  group('server conversation notice', () {
    testWidgets('points at managed work and no longer says it is unavailable',
        (tester) async {
      var managed = 0;
      await tester.pumpWidget(
          _app(ServerConversationNotice(onManage: () => managed++)));
      expect(find.textContaining('not available yet'), findsNothing);
      expect(find.textContaining('managed work'), findsOneWidget);
      await tester.tap(find.text('Manage selection'));
      expect(managed, 1);
    });
  });

  group('offline hints', () {
    testWidgets('models offline shows Retry and retrying clears it',
        (tester) async {
      final backend = FakeChatBackend()
        ..statusError = SonderException('Cannot reach server: refused');
      await pumpChat(tester, backend);
      await tester.pump(const Duration(seconds: 16));
      await tester.pump();
      final retry = find.byKey(const Key('composer-models-retry'));
      expect(retry, findsOneWidget);
      expect(find.byTooltip('Models offline: showing the built-in list. Retry'),
          findsOneWidget);

      backend.statusError = null;
      await tester.tap(retry);
      await tester.pump(const Duration(seconds: 1));
      await tester.pump(const Duration(seconds: 16));
      await tester.pump();
      expect(retry, findsNothing);
      await unmountChat(tester);
    });

    testWidgets('the palette says when it is the built-in fallback',
        (tester) async {
      const commands = [
        SonderCommand(name: '/help', category: 'quick', summary: 'List'),
      ];
      Widget palette(bool offline) => _app(CommandPalette(
            matches: commands,
            selected: 0,
            grouped: false,
            categories: const {},
            onPick: (_) {},
            offline: offline,
          ));
      await tester.pumpWidget(palette(true));
      expect(find.byKey(const Key('command-palette-offline')), findsOneWidget);
      expect(find.textContaining('built-in commands only'), findsOneWidget);
      await tester.pumpWidget(palette(false));
      expect(find.byKey(const Key('command-palette-offline')), findsNothing);
    });

    testWidgets('typing / offline shows the label in the chat composer',
        (tester) async {
      await pumpChat(tester, FakeChatBackend());
      await tester.enterText(find.byType(TextField).last, '/');
      await tester.pump(const Duration(milliseconds: 300));
      // The fake's catalog fetch fails, so the fallback palette is shown.
      expect(find.byKey(const Key('command-palette-offline')), findsOneWidget);
      await unmountChat(tester);
    });
  });

  group('risk dot', () {
    test('every risk band has a short word', () {
      final words = [
        for (final r in [
          'safe',
          'ask',
          'mutation',
          'execution',
          'dangerous',
          'unclassified',
          ''
        ])
          riskWord(r)
      ];
      expect(words, [
        'Safe',
        'Ask',
        'Changes',
        'Runs',
        'Dangerous',
        'Unclassified',
        'Unknown'
      ]);
      expect(words.toSet(), hasLength(words.length));
    });

    testWidgets('the palette row prints the word beside the dot',
        (tester) async {
      await tester.pumpWidget(_app(CommandPalette(
        matches: const [
          SonderCommand(name: '/rm', risk: 'dangerous', summary: 'Delete'),
          SonderCommand(name: '/ls', risk: 'safe', summary: 'List'),
        ],
        selected: 0,
        grouped: false,
        categories: const {},
        onPick: (_) {},
      )));
      expect(find.text('Dangerous'), findsOneWidget);
      expect(find.text('Safe'), findsOneWidget);
    });
  });

  group('context size constant', () {
    test('every default is the one constant', () {
      expect(contextSizeDefault, '8192');
      expect(ctx.contextSizeDefault, contextSizeDefault);
      expect(Settings().contextSize, contextSizeDefault);
      expect(const TurnRequest(history: [], model: 'm').contextSize,
          contextSizeDefault);
    });
  });

  group('client PC execution section', () {
    testWidgets('collapses to its switch while off and expands when on',
        (tester) async {
      await pumpSettings(tester,
          connection: FakeConnection(),
          settings: Settings(
              serverUrl: 'http://mypc.local:11435', clientExecEnabled: false));
      await openSettingsPage(tester, 'general');
      expect(find.byKey(const Key('settings-client-exec-section')),
          findsOneWidget);
      expect(find.byKey(const Key('settings-client-exec-enabled')),
          findsOneWidget);
      expect(find.byKey(const Key('settings-client-mode')), findsNothing);
      expect(find.byKey(const Key('settings-client-workspace')), findsNothing);

      final toggle = find.byKey(const Key('settings-client-exec-enabled'));
      await tester.ensureVisible(toggle);
      await tester.tap(toggle);
      await tester.pumpAndSettle();
      expect(find.byKey(const Key('settings-client-mode')), findsOneWidget);
      expect(
          find.byKey(const Key('settings-client-workspace')), findsOneWidget);
    });
  });

  group('local startup unavailable notice', () {
    testWidgets('links to Settings and to the docs', (tester) async {
      final opened = <Uri>[];
      final saved = externalLinkOpener;
      externalLinkOpener = (uri) async {
        opened.add(uri);
        return true;
      };
      addTearDown(() => externalLinkOpener = saved);
      WorkspaceDestination? went;
      String? section;
      await tester.pumpWidget(MaterialApp(
        theme: SonderTheme.dark,
        home: Scaffold(
          body: ShellScope(
            current: WorkspaceDestination.runtime,
            sidebarVisible: true,
            navigate: (_) {},
            openNavigation: () {},
            openSection: (d, s, {Map<String, String> params = const {}}) {
              went = d;
              section = s;
            },
            child: const LocalStartupUnavailableNotice(usesHostLauncher: false),
          ),
        ),
      ));
      await tester.tap(find.byKey(const Key('runtime-web-only-settings')));
      expect(went, WorkspaceDestination.settings);
      expect(section, 'connection');
      await tester.tap(find.byKey(const Key('runtime-web-only-docs')));
      expect(opened, [LocalStartupUnavailableNotice.docsUrl]);
    });
  });
}
