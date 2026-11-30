// The composer's control strip: model picker, context ring, keyboard and
// Send/Stop (#8, #10).
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:sonder_runtime/api.dart';
import 'package:sonder_runtime/chat/composer.dart';
import 'package:sonder_runtime/chat/model_picker.dart';
import 'package:sonder_runtime/runtime/model_routing.dart';
import 'package:sonder_runtime/theme.dart';
import 'package:sonder_runtime/ui/kit.dart' show RingMeter;
import 'package:sonder_runtime/workspace_ui.dart' show conversationWidth;

import 'chat_fakes.dart';
import 'goldens/golden_fonts.dart';
import 'runtime_fixtures.dart';

SystemInfo _context(int used, int limit) => SystemInfo.fromJson({
      'context': {'context_limit': limit, 'estimated_tokens': used},
    });

Finder get _picker => find.byKey(const Key('model-picker'));
Finder get _panel => find.byKey(const Key('model-picker-panel'));

Future<void> _settle(WidgetTester tester) async {
  await tester.pump();
  await tester.pump(const Duration(milliseconds: 500));
}

void main() {
  setUpAll(loadGoldenFonts);

  group('model picker', () {
    testWidgets('groups routes and local models, and search narrows both',
        (tester) async {
      final backend = FakeChatBackend()
        ..models = const ['sonder', 'general', 'llama3:8b', 'gemma3:12b'];
      await pumpChat(tester, backend);
      await tester.tap(_picker);
      await _settle(tester);
      expect(find.byKey(const Key('model-group-routes')), findsOneWidget);
      expect(find.byKey(const Key('model-group-local')), findsOneWidget);
      expect(find.byKey(const Key('model-group-ollama-direct')), findsNothing);

      await tester.enterText(
          find.byKey(const Key('model-picker-search')), 'LLAMA');
      await tester.pump();
      expect(find.byKey(const Key('model-option-llama3:8b')), findsOneWidget);
      expect(find.byKey(const Key('model-option-gemma3:12b')), findsNothing);
      expect(find.byKey(const Key('model-group-routes')), findsNothing);

      await tester.enterText(
          find.byKey(const Key('model-picker-search')), 'mistral');
      await tester.pump();
      expect(find.text('No model matches "mistral".'), findsOneWidget);
      await unmountChat(tester);
    });

    testWidgets('arrow keys and Enter pick; Escape closes without a change',
        (tester) async {
      final backend = FakeChatBackend()
        ..models = const ['sonder', 'general', 'llama3:8b'];
      final settings = await pumpChat(tester, backend);
      await tester.tap(_picker);
      await _settle(tester);
      await tester.sendKeyEvent(LogicalKeyboardKey.escape);
      await _settle(tester);
      expect(_panel, findsNothing);
      expect(settings.model, 'sonder');

      await tester.tap(_picker);
      await _settle(tester);
      // The highlight starts on the current model; down twice is llama.
      await tester.sendKeyEvent(LogicalKeyboardKey.arrowDown);
      await tester.sendKeyEvent(LogicalKeyboardKey.arrowDown);
      await tester.sendKeyEvent(LogicalKeyboardKey.enter);
      await _settle(tester);
      expect(_panel, findsNothing);
      expect(settings.model, 'llama3:8b');
      expect(find.descendant(of: _picker, matching: find.text('llama3:8b')),
          findsOneWidget);
      await unmountChat(tester);
    });

    testWidgets('on a phone it is a bottom sheet', (tester) async {
      final backend = FakeChatBackend()
        ..models = const ['sonder', 'general', 'llama3:8b'];
      final settings =
          await pumpChat(tester, backend, size: const Size(390, 844));
      await tester.tap(_picker);
      await _settle(tester);
      expect(find.byType(BottomSheet), findsOneWidget);
      await tester.tap(find.byKey(const Key('model-option-general')));
      await _settle(tester);
      expect(find.byType(BottomSheet), findsNothing);
      expect(settings.model, 'general');
      await unmountChat(tester);
    });

    test('the trigger names what will answer; rows keep the binding', () {
      final routing = ModelRouting(EcosystemReading.parse(ecosystemJson(
              inference: inferenceStatusJson()..['models'] = ['qwen3:14b']))
          .status);
      expect(compactModelLabel('sonder', routing), 'sonder · qwen3:14b');
      expect(routing.pickerLabel('sonder'),
          'sonder · Sonder Inference (qwen3:14b)');
      expect(compactModelLabel('llama3:8b', routing),
          'llama3:8b · Ollama (direct)');
      const plain = ModelRouting();
      expect(compactModelLabel('sonder', plain), 'sonder (local route)');
      expect(compactModelLabel('sonder', plain, dense: true), 'sonder');
      final groups =
          groupModels(const ['sonder', 'fast', 'llama3:8b'], routing);
      expect(groups.map((g) => g.kind),
          [ModelGroupKind.routes, ModelGroupKind.direct]);
    });

    test(
        'groupModels keeps all 8 tiers in Routes and separates image models '
        'for easy discovery', () {
      final json = ecosystemJson(provider: 'openai_compatible');
      final providers = json['providers'] as Map<String, dynamic>;
      providers['tier_providers'] = {
        for (final tier in ecosystemTierNames) tier: 'openai_compatible',
      };
      (providers['status'] as Map<String, dynamic>)['openai_compatible'] = {
        'provider': 'openai_compatible',
        'state': 'unknown',
        'model': 'bonsai-27b-pq2',
        'tier_models': {
          'fast': 'bonsai-9b-mtp',
          'general': 'bonsai-27b-pq2',
          'code': 'bonsai-27b-pq2',
          'draft': 'bonsai-4b-mtp',
        },
      };
      json['image_generation'] = {
        'configured': true,
        'backend': 'openai_api',
        'api_url': 'http://127.0.0.1:11440',
        'model': 'sdxl-turbo',
      };
      final routing = ModelRouting(EcosystemReading.parse(json).status);
      final groups = groupModels(const [
        'sonder',
        ...ecosystemTierNames,
        'llama3:8b',
        'sdxl-turbo',
      ], routing);

      expect(groups.map((g) => g.kind), [
        ModelGroupKind.routes,
        ModelGroupKind.image,
        ModelGroupKind.direct,
      ]);
      expect(groups[0].models, ['sonder', ...ecosystemTierNames]);
      expect(groups[1].models, ['sdxl-turbo']);
      expect(groups[2].models, ['llama3:8b']);

      expect(compactModelLabel('sonder', routing), 'sonder · bonsai-27b-pq2');
      expect(compactModelLabel('fast', routing), 'fast · bonsai-9b-mtp');
      expect(compactModelLabel('draft', routing), 'draft · bonsai-4b-mtp');
      expect(compactModelLabel('sdxl-turbo', routing), 'sdxl-turbo · Image');
      expect(compactModelLabel('sdxl-turbo', routing, dense: true),
          'sdxl-turbo');
    });
  });

  group('context ring', () {
    testWidgets('states the numbers and the percentage', (tester) async {
      final backend = FakeChatBackend()..statusInfo = _context(2100, 8192);
      await pumpChat(tester, backend, size: const Size(800, 900));
      await _settle(tester);
      final ring =
          tester.widget<Tooltip>(find.byKey(const Key('context-ring')));
      expect(ring.message, 'Context: 2,100 of 8,192 tokens used (26%)');
      expect(find.byKey(const Key('context-ring-percent')), findsNothing,
          reason: 'below 1000 px the composer is not the desktop layout');
      await unmountChat(tester);

      await pumpChat(tester, backend, size: const Size(1440, 900));
      await _settle(tester);
      expect(find.text('26%'), findsOneWidget);
      await unmountChat(tester);
    });

    testWidgets('turns danger near the limit; colour is never alone',
        (tester) async {
      final backend = FakeChatBackend()..statusInfo = _context(7700, 8192);
      await pumpChat(tester, backend, size: const Size(1440, 900));
      await _settle(tester);
      final percent =
          tester.widget<Text>(find.byKey(const Key('context-ring-percent')));
      expect(percent.data, '94%');
      expect(percent.style?.color, SonderTokens.dark.danger);
      await unmountChat(tester);
    });

    testWidgets('is absent when the server reports no context', (tester) async {
      final backend = FakeChatBackend();
      await pumpChat(tester, backend);
      await _settle(tester);
      expect(find.byKey(const Key('context-ring')), findsNothing);
      await unmountChat(tester);
    });

    test('words for the ring', () {
      expect(contextUsageText(null), isNull);
      expect(contextUsageText(_context(0, 0).context), isNull);
      expect(contextUsageText(_context(123456, 131072).context),
          'Context: 123,456 of 131,072 tokens used (94%)');
    });

    testWidgets(
        'tapping context ring opens Context sheet with breakdown and Preview compaction',
        (tester) async {
      final backend = FakeChatBackend()
        ..statusInfo = SystemInfo.fromJson({
          'context': {
            'context_limit': 8192,
            'estimated_tokens': 2100,
            'live_turns': 4,
            'max_live_turns': 12,
            'total_turns': 7,
            'status': 'healthy',
          },
        });
      await pumpChat(tester, backend, size: const Size(1440, 900));
      await _settle(tester);

      final expectedWords = contextUsageText(backend.statusInfo.context)!;
      await tester.tap(find.byKey(const Key('context-ring')));
      await _settle(tester);

      final sheet = find.byKey(const Key('context-sheet'));
      expect(sheet, findsOneWidget);
      expect(find.descendant(of: sheet, matching: find.text(expectedWords)),
          findsOneWidget);
      expect(find.descendant(of: sheet, matching: find.text('4 / 12')),
          findsOneWidget);
      expect(find.descendant(of: sheet, matching: find.text('healthy')),
          findsOneWidget);
      expect(find.text('Preview compaction'), findsOneWidget);
      expect(find.text('Compact now'), findsNothing);

      // Preview compaction submits /compact through the composer submit path.
      await tester.tap(find.byKey(const Key('context-sheet-preview-compact')));
      await _settle(tester);
      expect(sheet, findsNothing);
      expect(backend.turns, hasLength(1));
      expect(backend.lastTurn.request.history.last.content, '/compact');

      await unmountChat(tester);
    });

    testWidgets('keyboard Enter on focused context ring opens Context sheet',
        (tester) async {
      final backend = FakeChatBackend()..statusInfo = _context(2100, 8192);
      await pumpChat(tester, backend, size: const Size(1440, 900));
      await _settle(tester);

      final button = find.descendant(
        of: find.byKey(const Key('context-ring')),
        matching: find.byType(InkWell),
      );
      expect(button, findsOneWidget);
      final inner = find.descendant(
        of: button,
        matching: find.byType(Row),
      );
      Focus.of(tester.element(inner)).requestFocus();
      await tester.pump();
      expect(Focus.of(tester.element(inner)).hasPrimaryFocus, isTrue);

      await tester.sendKeyEvent(LogicalKeyboardKey.enter);
      await _settle(tester);
      expect(find.byKey(const Key('context-sheet')), findsOneWidget);

      await unmountChat(tester);
    });
  });

  group('keyboard and Send', () {
    testWidgets('Enter sends, Shift+Enter adds a line', (tester) async {
      final backend = FakeChatBackend();
      await pumpChat(tester, backend, size: const Size(1440, 900));
      await tester.tap(find.byType(TextField));
      await tester.enterText(find.byType(TextField), 'first line');
      await tester.sendKeyDownEvent(LogicalKeyboardKey.shiftLeft);
      await tester.sendKeyEvent(LogicalKeyboardKey.enter);
      await tester.sendKeyUpEvent(LogicalKeyboardKey.shiftLeft);
      await tester.pump();
      expect(tester.widget<TextField>(find.byType(TextField)).controller!.text,
          'first line\n');
      expect(backend.turns, isEmpty);
      await tester.sendKeyEvent(LogicalKeyboardKey.enter);
      await tester.pump();
      expect(backend.turns, hasLength(1));
      expect(backend.lastTurn.request.history.last.content, 'first line');
      backend.lastTurn.done('ok');
      await _settle(tester);
      await unmountChat(tester);
    });

    testWidgets('Send waits for text, then becomes Stop during a turn',
        (tester) async {
      final backend = FakeChatBackend();
      await pumpChat(tester, backend);
      IconButton send() =>
          tester.widget<IconButton>(find.byKey(const Key('composer-send')));
      expect(send().onPressed, isNull);
      expect(send().tooltip, 'Send');
      await tester.enterText(find.byType(TextField), 'hello');
      await tester.pump();
      expect(send().onPressed, isNotNull);
      await tester.tap(find.byKey(const Key('composer-send')));
      await tester.pump();
      expect(backend.turns, hasLength(1));
      expect(send().tooltip, 'Stop');
      await tester.tap(find.byKey(const Key('composer-send')));
      await tester.pump();
      expect(backend.lastTurn.cancels, 1);
      await unmountChat(tester);
    });

    testWidgets('the slash palette opens the full command browser',
        (tester) async {
      final backend = FakeChatBackend();
      await pumpChat(tester, backend);
      await tester.enterText(find.byType(TextField), '/');
      await _settle(tester);
      expect(find.byKey(const Key('command-palette')), findsOneWidget);
      await tester.tap(find.byKey(const Key('command-palette-browse')));
      await _settle(tester);
      expect(find.byKey(const Key('command-browser')), findsOneWidget);
      await unmountChat(tester);
    });
  });

  group('frame', () {
    testWidgets(
        'one rounded, lifted card in the reading column holds the field '
        'and every control', (tester) async {
      for (final mode in [ThemeMode.dark, ThemeMode.light]) {
        final backend = FakeChatBackend()
          ..mode = permissionModeFor('manual')
          ..models = const ['sonder', 'general']
          ..statusInfo = _context(2100, 8192);
        await pumpChat(tester, backend,
            size: const Size(1440, 900), themeMode: mode);
        await _settle(tester);
        final tokens =
            mode == ThemeMode.dark ? SonderTokens.dark : SonderTokens.light;
        final frame = find.byKey(const Key('composer-surface'));
        BoxDecoration decoration() =>
            tester.widget<AnimatedContainer>(frame).decoration!
                as BoxDecoration;
        expect(decoration().color, tokens.panel, reason: '$mode');
        expect(decoration().borderRadius,
            BorderRadius.circular(SonderRadius.composer));
        expect(tokens.lift, isNotEmpty);
        expect(decoration().boxShadow, tokens.lift);

        // The same centred column as the conversation above it.
        final rect = tester.getRect(frame);
        expect(rect.width, conversationWidth);
        expect(rect.center.dx, 1440 / 2);
        // The field and the whole bar are inside the frame.
        expect(rect.contains(tester.getCenter(find.byType(TextField))), isTrue);
        Rect control(String key) => tester.getRect(find.byKey(Key(key)));
        const bar = [
          'composer-actions',
          'permission-mode-chip',
          'model-picker',
          'context-ring',
          'composer-send',
        ];
        for (final key in bar) {
          expect(rect.contains(control(key).center), isTrue, reason: key);
        }
        // In reading order: more actions, mode, model, context; Send last.
        for (var i = 1; i < bar.length; i++) {
          expect(control(bar[i]).left, greaterThan(control(bar[i - 1]).left),
              reason: '${bar[i]} follows ${bar[i - 1]}');
        }
        expect(tester.getSize(find.byKey(const Key('composer-send'))),
            const Size(48, 48));

        // Its edge takes the accent while the box has focus, and only then;
        // the accent edge is 3:1 against the page (WCAG 1.4.11).
        final field = tester.widget<TextField>(find.byType(TextField));
        field.focusNode!.unfocus();
        await _settle(tester);
        expect(decoration().border, Border.all(color: tokens.hairline));
        field.focusNode!.requestFocus();
        await _settle(tester);
        expect(decoration().border, Border.all(color: tokens.accentText));
        expect(SonderContrast.ratio(tokens.accentText, tokens.canvas),
            greaterThanOrEqualTo(SonderContrast.control));
        await unmountChat(tester);
      }
    });

    testWidgets('the field grows with its text, up to eight lines',
        (tester) async {
      final backend = FakeChatBackend();
      await pumpChat(tester, backend, size: const Size(1440, 900));
      await _settle(tester);
      final field = tester.widget<TextField>(find.byType(TextField));
      expect(field.minLines, 1);
      expect(field.maxLines, 8);
      final frame = find.byKey(const Key('composer-surface'));
      final one = tester.getSize(frame).height;
      await tester.enterText(find.byType(TextField), 'a\nb\nc');
      await _settle(tester);
      final three = tester.getSize(frame).height;
      expect(three, greaterThan(one));
      await tester.enterText(
          find.byType(TextField), List.filled(30, 'line').join('\n'));
      await _settle(tester);
      // Eight 26 px lines at most; the rest scrolls inside the field.
      expect(tester.getSize(find.byType(TextField)).height,
          lessThanOrEqualTo(8 * 26 + SonderSpace.lg + SonderSpace.xs));
      expect(tester.takeException(), isNull);
      await unmountChat(tester);
    });

    testWidgets(
        'the + menu holds what the bar has no room for, and rises above '
        'its button', (tester) async {
      final backend = FakeChatBackend();
      await pumpChat(tester, backend, size: const Size(1440, 900));
      await _settle(tester);
      final button = find.byKey(const Key('composer-actions'));
      expect(find.byTooltip('More actions'), findsOneWidget);
      await tester.tap(button);
      await _settle(tester);
      const labels = {
        'commands': 'Browse commands',
        'project': 'Set project',
        'server-conversations': 'Server conversations',
      };
      for (final e in labels.entries) {
        final item = find.byKey(Key('composer-action-${e.key}'));
        expect(find.descendant(of: item, matching: find.text(e.value)),
            findsOneWidget);
        // Clear of the words being written.
        expect(tester.getRect(item).bottom,
            lessThanOrEqualTo(tester.getRect(button).top + 1),
            reason: e.key);
      }
      await tester.tap(find.byKey(const Key('composer-action-commands')));
      await _settle(tester);
      expect(find.byKey(const Key('command-browser')), findsOneWidget);
      await tester.sendKeyEvent(LogicalKeyboardKey.escape);
      await _settle(tester);
      expect(find.byKey(const Key('command-browser')), findsNothing);

      await tester.tap(button);
      await _settle(tester);
      await tester.tap(find.byKey(const Key('composer-action-project')));
      await _settle(tester);
      expect(find.text('Project name'), findsOneWidget);
      await tester.tap(find.text('Cancel'));
      await _settle(tester);
      await unmountChat(tester);
    });

    testWidgets(
        'the + menu opens on the medium step, and at once with reduced '
        'motion', (tester) async {
      addTearDown(
          tester.platformDispatcher.clearAccessibilityFeaturesTestValue);
      for (final reduce in [false, true]) {
        tester.platformDispatcher.accessibilityFeaturesTestValue =
            FakeAccessibilityFeatures(disableAnimations: reduce);
        final backend = FakeChatBackend();
        await pumpChat(tester, backend, size: const Size(1440, 900));
        await _settle(tester);
        await tester.tap(find.byKey(const Key('composer-actions')));
        await _settle(tester);
        final item = find.byKey(const Key('composer-action-commands'));
        // Material's own menu takes 300 ms to open.
        expect(ModalRoute.of(tester.element(item))!.transitionDuration,
            reduce ? Duration.zero : SonderMotion.medium,
            reason: 'reduced motion: $reduce');
        await tester.sendKeyEvent(LogicalKeyboardKey.escape);
        await _settle(tester);
        expect(item, findsNothing);
        await unmountChat(tester);
      }
    });
  });

  testWidgets('a 320 px strip keeps the mode word and does not overflow',
      (tester) async {
    final backend = FakeChatBackend()
      ..mode = permissionModeFor('acceptEdits')
      ..models = const ['sonder', 'qwen2.5-coder:7b-instruct-q4_K_M']
      ..statusInfo = _context(2100, 8192);
    await pumpChat(tester, backend, size: const Size(320, 700));
    await _settle(tester);
    expect(tester.takeException(), isNull);
    final chip = find.byKey(const Key('permission-mode-chip'));
    expect(chip, findsOneWidget);
    expect(find.byKey(const Key('context-ring')), findsNothing);
    expect(
        tester.getRect(chip).right, lessThan(tester.getRect(_picker).left + 1));
    await unmountChat(tester);
  });

  testWidgets(
      'CommandBrowser wraps full help summary below the name on narrow mobile widths',
      (tester) async {
    const summary =
        'Ask multiple model tiers in parallel and synthesize a grounded answer.';
    const usage = '/ensemble_answer <prompt> [tiers] [judge_tier]';
    const catalog = CommandCatalog(
      categories: {'chat': 'Conversation and ensemble helpers'},
      commands: [
        SonderCommand(
          name: '/ensemble_answer',
          usage: usage,
          summary: summary,
          category: 'chat',
          risk: 'safe',
        ),
      ],
    );
    tester.view.physicalSize = const Size(360, 760);
    tester.view.devicePixelRatio = 1.0;
    addTearDown(tester.view.reset);

    await tester.pumpWidget(
      MaterialApp(
        theme: SonderTheme.dark,
        home: const Scaffold(
          body: CommandBrowser(catalog: catalog, fromServer: true),
        ),
      ),
    );
    await tester.enterText(
        find.byKey(const Key('command-browser-search')), 'ens');
    await tester.pumpAndSettle();

    expect(tester.takeException(), isNull);
    final nameFinder = find.text('/ensemble_answer');
    final summaryFinder = find.text(summary);
    final usageFinder = find.text(usage);
    expect(nameFinder, findsOneWidget);
    expect(summaryFinder, findsOneWidget);
    expect(usageFinder, findsOneWidget);

    final nameRect = tester.getRect(nameFinder);
    final summaryRect = tester.getRect(summaryFinder);
    // Help text must sit below the header row and get full-row width instead of
    // being squeezed into a 20 px stub next to the category pill.
    expect(summaryRect.top, greaterThanOrEqualTo(nameRect.bottom - 1));
    expect(summaryRect.width, greaterThanOrEqualTo(220));
    expect(tester.widget<Text>(summaryFinder).softWrap, isTrue);
    expect(tester.widget<Text>(summaryFinder).overflow, isNull);
  });

  group('bounded lists are as tall as their content', () {
    testWidgets('one palette match gives a short card; many stay capped',
        (tester) async {
      final backend = _CatalogBackend(const CommandCatalog(
        commands: [
          SonderCommand(
              name: '/help',
              category: 'basic',
              summary: 'List commands',
              usage: '/help'),
          SonderCommand(
              name: '/stats',
              category: 'basic',
              summary: 'Show stats',
              usage: '/stats'),
          SonderCommand(
              name: '/status',
              category: 'basic',
              summary: 'Show status',
              usage: '/status'),
        ],
        categories: {'basic': 'Core commands'},
        popular: ['/help'],
      ));
      await pumpChat(tester, backend, size: const Size(1440, 900));
      await _settle(tester);

      await tester.enterText(find.byType(TextField), '/he');
      await _settle(tester);
      final list = find.byKey(const Key('command-palette'));
      expect(find.descendant(of: list, matching: find.byType(CommandRow)),
          findsOneWidget);
      final row = tester.getSize(
          find.descendant(of: list, matching: find.byType(CommandRow)));
      // The list hugs its one row (plus its own padding) instead of filling
      // the card's 320 px maximum.
      expect(tester.getSize(list).height,
          closeTo(row.height + 2 * SonderSpace.xs, 0.5));
      final card = tester.getSize(find.byType(CommandPalette)).height;
      expect(card, lessThan(160));

      // More matches make a taller card.
      await tester.enterText(find.byType(TextField), '/st');
      await _settle(tester);
      expect(find.descendant(of: list, matching: find.byType(CommandRow)),
          findsNWidgets(2));
      expect(tester.getSize(find.byType(CommandPalette)).height,
          greaterThan(card));
      expect(tester.takeException(), isNull);
      await unmountChat(tester);
    });

    testWidgets('a long palette is capped at its maximum height and scrolls',
        (tester) async {
      final backend = _CatalogBackend(CommandCatalog(
        commands: [
          for (var i = 0; i < 40; i++)
            SonderCommand(
                name: '/cmd$i',
                category: 'basic',
                summary: 'Command $i',
                usage: '/cmd$i'),
        ],
        categories: const {'basic': 'Core commands'},
        popular: const ['/cmd0'],
      ));
      await pumpChat(tester, backend, size: const Size(1440, 900));
      await _settle(tester);
      await tester.enterText(find.byType(TextField), '/cmd');
      await _settle(tester);
      // 320 px of card, plus the 8 px gap under it.
      expect(tester.getSize(find.byType(CommandPalette)).height,
          closeTo(320 + SonderSpace.sm, 0.5));
      // Still lazy: the last of 40 rows is not built.
      expect(find.text('/cmd39'), findsNothing);
      expect(tester.takeException(), isNull);
      await unmountChat(tester);
    });

    testWidgets('a two-model picker gives a short popover', (tester) async {
      final backend = FakeChatBackend()..models = const ['sonder', 'general'];
      await pumpChat(tester, backend, size: const Size(1440, 900));
      await _settle(tester);
      await tester.tap(_picker);
      await _settle(tester);
      final list = find.byKey(const Key('model-picker-list'));
      final rows = [
        find.byKey(const Key('model-option-sonder')),
        find.byKey(const Key('model-option-general')),
      ];
      final first = tester.getRect(rows.first);
      final last = tester.getRect(rows.last);
      final listRect = tester.getRect(list);
      // The list ends right under its last row, and the popover right
      // under the list: nothing is stretched to the 560 px maximum.
      expect(listRect.bottom, closeTo(last.bottom + SonderSpace.xs, 0.5));
      expect(tester.getRect(_panel).bottom, closeTo(listRect.bottom, 2));
      expect(tester.getSize(_panel).height,
          lessThan(4 * first.height + 120));
      expect(tester.takeException(), isNull);
      await unmountChat(tester);
    });

    testWidgets('a long model list is capped, scrolls and stays lazy',
        (tester) async {
      final backend = FakeChatBackend()
        ..models = <String>[
          'sonder',
          for (var i = 0; i < 60; i++) 'local-model-$i:7b',
        ];
      await pumpChat(tester, backend, size: const Size(1440, 900));
      await _settle(tester);
      await tester.tap(_picker);
      await _settle(tester);
      expect(tester.getSize(_panel).height, lessThanOrEqualTo(560));
      expect(tester.getSize(_panel).height, greaterThan(300));
      expect(find.byKey(const Key('model-option-local-model-59:7b')),
          findsNothing);
      expect(tester.takeException(), isNull);
      await unmountChat(tester);
    });

    testWidgets('the command browser is as tall as its results',
        (tester) async {
      const catalog = CommandCatalog(
        categories: {'chat': 'Conversation helpers'},
        commands: [
          SonderCommand(
            name: '/ensemble_answer',
            usage: '/ensemble_answer <prompt>',
            summary: 'Ask several tiers.',
            category: 'chat',
            risk: 'safe',
          ),
        ],
      );
      tester.view.physicalSize = const Size(1200, 900);
      tester.view.devicePixelRatio = 1.0;
      addTearDown(tester.view.reset);
      await tester.pumpWidget(
        MaterialApp(
          theme: SonderTheme.dark,
          home: const Scaffold(
            body: CommandBrowser(catalog: catalog, fromServer: true),
          ),
        ),
      );
      await tester.pumpAndSettle();
      // One category row, not a list stretched to the dialog's 620 px.
      final categories = find.byKey(const Key('command-browser-categories'));
      expect(
          tester.getSize(categories).height,
          closeTo(
              tester
                  .getSize(find.byKey(const Key('command-category-chat')))
                  .height,
              0.5));

      await tester.enterText(
          find.byKey(const Key('command-browser-search')), 'ens');
      await tester.pumpAndSettle();
      final commands = find.byKey(const Key('command-browser-commands'));
      expect(
          tester.getSize(commands).height,
          closeTo(tester.getSize(find.byType(CommandRow)).height, 0.5));
      expect(tester.takeException(), isNull);
    });
  });

  testWidgets(
      'Preview compaction is disabled, with the reason, while a reply streams',
      (tester) async {
    final backend = FakeChatBackend()..statusInfo = _context(2100, 8192);
    await pumpChat(tester, backend, size: const Size(1440, 900));
    await _settle(tester);

    await tester.enterText(find.byType(TextField), 'a long question');
    await tester.testTextInput.receiveAction(TextInputAction.send);
    await tester.pump();
    expect(backend.turns, hasLength(1));

    await tester.tap(find.byKey(const Key('context-ring')));
    await _settle(tester);
    final sheet = find.byKey(const Key('context-sheet'));
    final button = find.byKey(const Key('context-sheet-preview-compact'));
    final reason = find.byKey(const Key('context-sheet-preview-blocked'));
    expect(sheet, findsOneWidget);
    expect(tester.widget<ButtonStyleButton>(button).enabled, isFalse);
    expect(reason, findsOneWidget);
    expect(find.text('Available when the reply finishes.'), findsOneWidget);

    // Activating it neither closes the sheet nor sends anything.
    await tester.tap(button, warnIfMissed: false);
    await _settle(tester);
    expect(sheet, findsOneWidget);
    expect(backend.turns, hasLength(1));

    // The reply ends while the sheet is still open: the button comes back.
    backend.lastTurn.done('the answer');
    await _settle(tester);
    expect(tester.widget<ButtonStyleButton>(button).enabled, isTrue);
    expect(reason, findsNothing);

    await tester.tap(button);
    await _settle(tester);
    expect(sheet, findsNothing);
    expect(backend.turns, hasLength(2));
    expect(backend.lastTurn.request.history.last.content, '/compact');
    backend.lastTurn.done('compacted');
    await _settle(tester);
    await unmountChat(tester);
  });

  testWidgets('the context ring is a 48 dp target on a phone', (tester) async {
    final backend = FakeChatBackend()..statusInfo = _context(2100, 8192);
    await pumpChat(tester, backend, size: const Size(390, 844));
    await _settle(tester);
    final target = tester.getSize(find.descendant(
      of: find.byKey(const Key('context-ring')),
      matching: find.byType(InkWell),
    ));
    expect(target.width, greaterThanOrEqualTo(48));
    expect(target.height, greaterThanOrEqualTo(48));
    // The ring itself keeps its size.
    expect(
        tester.getSize(find.descendant(
            of: find.byKey(const Key('context-ring')),
            matching: find.byType(RingMeter))),
        const Size.square(18));
    expect(tester.takeException(), isNull);
    await unmountChat(tester);
  });
}

class _CatalogBackend extends FakeChatBackend {
  final CommandCatalog catalog;
  _CatalogBackend(this.catalog);

  @override
  Future<CommandCatalog> fetchCommands() async => catalog;
}
