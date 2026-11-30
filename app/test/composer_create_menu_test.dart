import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:sonder_runtime/api.dart';
import 'package:sonder_runtime/chat/composer.dart';
import 'package:sonder_runtime/chat_screen.dart';

import 'chat_fakes.dart';

class _CatalogBackend extends FakeChatBackend {
  final CommandCatalog catalog;
  _CatalogBackend(this.catalog);

  @override
  Future<CommandCatalog> fetchCommands() async => catalog;
}

const _fullCreativeCatalog = CommandCatalog(
  commands: [
    SonderCommand(
      name: '/help',
      category: 'basic',
      summary: 'List commands',
      native: true,
      usage: '/help',
    ),
    SonderCommand(
      name: '/img',
      category: 'creative',
      summary: 'Generate an image',
      native: true,
      usage: '/img <prompt>',
    ),
    SonderCommand(
      name: '/gif',
      category: 'creative',
      summary: 'Generate an animated GIF',
      native: true,
      usage: '/gif <prompt>',
    ),
    SonderCommand(
      name: '/3d',
      category: 'creative',
      summary: 'Generate a 3D model',
      native: true,
      usage: '/3d <prompt>',
    ),
    SonderCommand(
      name: '/asset',
      category: 'creative',
      summary: 'Generate an office or media asset pack',
      native: true,
      usage: '/asset <brief>',
    ),
  ],
  categories: {
    'basic': 'Core commands',
    'creative': 'Artifacts, assets, images, and games',
  },
  popular: ['/help'],
);

const _noCreativeCatalog = CommandCatalog(
  commands: [
    SonderCommand(
      name: '/help',
      category: 'basic',
      summary: 'List commands',
      native: true,
      usage: '/help',
    ),
    SonderCommand(
      name: '/stats',
      category: 'basic',
      summary: 'Show stats',
      native: true,
      usage: '/stats',
    ),
  ],
  categories: {'basic': 'Core commands'},
  popular: ['/help'],
);

Finder get _composer => find.descendant(
    of: find.byType(ChatScreen), matching: find.byType(TextField));

TextEditingController _composerController(WidgetTester tester) =>
    tester.widget<TextField>(_composer).controller!;

Future<void> _openPlusMenu(WidgetTester tester) async {
  await tester.tap(find.byKey(const Key('composer-actions')));
  await tester.pumpAndSettle();
}

void main() {
  testWidgets(
      'Create group shows Image, GIF, 3D model, More assets and inserts slash prefixes without sending',
      (tester) async {
    final backend = _CatalogBackend(_fullCreativeCatalog);
    await pumpChat(tester, backend);
    await tester.pumpAndSettle();

    // Verify all Create entries appear under the Create group header.
    final semantics = tester.ensureSemantics();
    await _openPlusMenu(tester);
    expect(find.text('Create'), findsOneWidget);
    // The header is a heading, not a disabled menu item.
    expect(tester.getSemantics(find.text('Create')),
        isSemantics(label: 'Create', isHeader: true));
    expect(
        find.ancestor(
            of: find.text('Create'),
            matching: find.byWidgetPredicate((w) => w is PopupMenuItem)),
        findsNothing);
    semantics.dispose();
    for (final id in ['image', 'gif', '3d', 'more-assets']) {
      expect(
          tester
              .widget<PopupMenuItem<ComposerAction>>(
                  find.byKey(Key('composer-action-create-$id')))
              .enabled,
          isTrue,
          reason: id);
    }
    expect(find.text('Needs a connected runtime'), findsNothing);
    expect(find.byKey(const Key('composer-action-create-image')), findsOneWidget);
    expect(find.byKey(const Key('composer-action-create-gif')), findsOneWidget);
    expect(find.byKey(const Key('composer-action-create-3d')), findsOneWidget);
    expect(find.byKey(const Key('composer-action-create-more-assets')),
        findsOneWidget);

    // Image inserts '/img ', focuses composer, and never sends.
    await tester.tap(find.byKey(const Key('composer-action-create-image')));
    await tester.pumpAndSettle();
    expect(_composerController(tester).text, '/img ');
    expect(backend.turns, isEmpty);
    expect(
      FocusManager.instance.primaryFocus?.context
          ?.findAncestorWidgetOfExactType<TextField>(),
      isNotNull,
    );

    // GIF inserts '/gif '.
    await _openPlusMenu(tester);
    await tester.tap(find.byKey(const Key('composer-action-create-gif')));
    await tester.pumpAndSettle();
    expect(_composerController(tester).text, '/gif ');
    expect(backend.turns, isEmpty);

    // 3D model inserts '/3d '.
    await _openPlusMenu(tester);
    await tester.tap(find.byKey(const Key('composer-action-create-3d')));
    await tester.pumpAndSettle();
    expect(_composerController(tester).text, '/3d ');
    expect(backend.turns, isEmpty);

    // More assets opens CommandBrowser on the creative category.
    await _openPlusMenu(tester);
    await tester
        .tap(find.byKey(const Key('composer-action-create-more-assets')));
    await tester.pumpAndSettle();
    final browser = find.byKey(const Key('command-browser'));
    expect(browser, findsOneWidget);
    expect(find.byKey(const Key('command-browser-commands')), findsOneWidget);
    expect(find.byKey(const Key('command-browser-categories')), findsNothing);
    expect(find.descendant(of: browser, matching: find.text('/asset')),
        findsOneWidget);
    expect(find.descendant(of: browser, matching: find.text('/help')),
        findsNothing);

    await unmountChat(tester);
  });

  testWidgets('hides Create entries when catalog does not expose generation commands',
      (tester) async {
    final backend = _CatalogBackend(_noCreativeCatalog);
    await pumpChat(tester, backend);
    await tester.pumpAndSettle();

    await _openPlusMenu(tester);
    expect(find.byKey(const Key('composer-action-commands')), findsOneWidget);
    expect(find.text('Create'), findsNothing);
    expect(find.byKey(const Key('composer-action-create-image')), findsNothing);
    expect(find.byKey(const Key('composer-action-create-gif')), findsNothing);
    expect(find.byKey(const Key('composer-action-create-3d')), findsNothing);
    expect(find.byKey(const Key('composer-action-create-more-assets')),
        findsNothing);

    await unmountChat(tester);
  });

  testWidgets('shows only the Create entries present in a partial catalog',
      (tester) async {
    final backend = _CatalogBackend(const CommandCatalog(
      commands: [
        SonderCommand(
          name: '/img',
          category: 'basic',
          summary: 'Generate an image',
          native: true,
          usage: '/img <prompt>',
        ),
      ],
      categories: {'basic': 'Core commands'},
      popular: [],
    ));
    await pumpChat(tester, backend);
    await tester.pumpAndSettle();

    await _openPlusMenu(tester);
    expect(find.text('Create'), findsOneWidget);
    expect(find.byKey(const Key('composer-action-create-image')), findsOneWidget);
    expect(find.byKey(const Key('composer-action-create-gif')), findsNothing);
    expect(find.byKey(const Key('composer-action-create-3d')), findsNothing);
    expect(find.byKey(const Key('composer-action-create-more-assets')),
        findsNothing);

    await unmountChat(tester);
  });

  testWidgets(
      'without the server catalog the Create entries are disabled and say why',
      (tester) async {
    // The stock fake has no command catalog, like an unreachable or older
    // server: the app is on its built-in fallback list.
    final backend = FakeChatBackend();
    await pumpChat(tester, backend);
    await tester.pumpAndSettle();

    await _openPlusMenu(tester);
    expect(find.text('Create'), findsOneWidget);
    for (final id in ['image', 'gif', '3d', 'more-assets']) {
      final item = find.byKey(Key('composer-action-create-$id'));
      expect(item, findsOneWidget, reason: id);
      expect(tester.widget<PopupMenuItem<ComposerAction>>(item).enabled,
          isFalse,
          reason: id);
      expect(
          find.descendant(
              of: item, matching: find.text('Needs a connected runtime')),
          findsOneWidget,
          reason: id);
    }
    // The ordinary entries are unaffected.
    expect(
        tester
            .widget<PopupMenuItem<ComposerAction>>(
                find.byKey(const Key('composer-action-commands')))
            .enabled,
        isTrue);

    // Tapping a disabled entry inserts nothing and opens nothing.
    await tester.tap(find.byKey(const Key('composer-action-create-image')),
        warnIfMissed: false);
    await tester.pumpAndSettle();
    expect(_composerController(tester).text, isEmpty);
    await tester.tap(
        find.byKey(const Key('composer-action-create-more-assets')),
        warnIfMissed: false);
    await tester.pumpAndSettle();
    expect(find.byKey(const Key('command-browser')), findsNothing);
    expect(backend.turns, isEmpty);
    expect(tester.takeException(), isNull);

    await unmountChat(tester);
  });
}
