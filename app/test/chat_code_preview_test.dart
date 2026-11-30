import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:sonder_runtime/chat/code_edit_store.dart';
import 'package:sonder_runtime/chat/markdown.dart';
import 'package:sonder_runtime/chat/preview/previewable.dart';
import 'package:sonder_runtime/theme.dart';

import 'goldens/golden_fonts.dart';

Widget _app(Widget child) => MaterialApp(
      debugShowCheckedModeBanner: false,
      theme: SonderTheme.dark,
      home: Scaffold(
        body: SingleChildScrollView(
          padding: const EdgeInsets.all(16),
          child: child,
        ),
      ),
    );

List<String> _recordClipboard(WidgetTester tester) {
  final copied = <String>[];
  tester.binding.defaultBinaryMessenger.setMockMethodCallHandler(
    SystemChannels.platform,
    (call) async {
      if (call.method == 'Clipboard.setData') {
        copied.add((call.arguments as Map)['text'] as String);
      }
      return null;
    },
  );
  addTearDown(() => tester.binding.defaultBinaryMessenger
      .setMockMethodCallHandler(SystemChannels.platform, null));
  return copied;
}

String _shown(WidgetTester tester) => tester
    .widget<SelectableText>(find.byKey(const Key('code-block-text')))
    .textSpan!
    .toPlainText();

Future<void> _edit(WidgetTester tester, String text) async {
  await tester.tap(find.byKey(const Key('code-block-edit')));
  await tester.pump();
  await tester.enterText(find.byKey(const Key('code-block-editor')), text);
}

Future<void> _save(WidgetTester tester) async {
  await tester.tap(find.byKey(const Key('code-block-save')));
  await tester.pumpAndSettle();
}

void main() {
  setUpAll(loadGoldenFonts);
  setUp(() => SharedPreferences.setMockInitialValues({}));

  group('previewKindOf', () {
    test('maps languages and untagged starts', () {
      final table = <(String?, String, PreviewKind?)>[
        ('html', 'x', PreviewKind.html),
        ('HTM', 'x', PreviewKind.html),
        ('xhtml', 'x', PreviewKind.html),
        ('svg', 'x', PreviewKind.svg),
        ('xml', '  <svg width="1"/>', PreviewKind.svg),
        ('xml', '<note/>', null),
        ('js', 'x', PreviewKind.js),
        ('javascript', 'x', PreviewKind.js),
        ('mjs', 'x', PreviewKind.js),
        ('py', 'x', PreviewKind.python),
        ('python', 'x', PreviewKind.python),
        ('python3', 'x', PreviewKind.python),
        (null, '<!DOCTYPE html><p>', PreviewKind.html),
        ('', '\n<html>', PreviewKind.html),
        ('', '<svg/>', PreviewKind.svg),
        ('', 'print(1)', null),
        ('cpp', '<html>', null),
        ('json', '{}', null),
      ];
      for (final (language, code, kind) in table) {
        expect(previewKindOf(language, code), kind, reason: '$language $code');
      }
    });

    test('lang strings are what the sandbox page accepts', () {
      expect(PreviewKind.values.map((k) => k.lang).toList(),
          ['html', 'svg', 'js', 'python']);
    });
  });

  group('CodeEditStore', () {
    test('key is stable, language-sensitive and prefixed', () {
      final a = CodeEditStore.keyOf('py', 'print(1)');
      expect(a, CodeEditStore.keyOf('py', 'print(1)'));
      expect(a, isNot(CodeEditStore.keyOf('js', 'print(1)')));
      expect(a, isNot(CodeEditStore.keyOf('py', 'print(2)')));
      expect(a, startsWith(CodeEditStore.prefix));
      expect(a.length, CodeEditStore.prefix.length + 16);
      // Pinned: the hash must not change between releases or platforms.
      expect(
          CodeEditStore.keyOf('', ''), 'sonder_code_edits_v1/0f0c6cddabde08f2');
    });

    test('round trip, remove, and the size cap', () async {
      const store = CodeEditStore();
      expect(await store.load('py', 'a'), isNull);
      expect(await store.save('py', 'a', 'b'), isTrue);
      expect(await store.load('py', 'a'), 'b');
      await store.remove('py', 'a');
      expect(await store.load('py', 'a'), isNull);
      expect(
          await store.save('py', 'a', 'x' * (CodeEditStore.maxEditBytes + 1)),
          isFalse);
      expect(await store.load('py', 'a'), isNull);
    });

    test('keeps at most maxEntries, dropping the oldest saves', () async {
      const store = CodeEditStore();
      for (var i = 0; i < CodeEditStore.maxEntries + 3; i++) {
        await store.save('py', 'code$i', 'edit$i');
        // Distinct save times.
        await Future<void>.delayed(const Duration(milliseconds: 2));
      }
      final prefs = await SharedPreferences.getInstance();
      expect(prefs.getKeys().where((k) => k.startsWith(CodeEditStore.prefix)),
          hasLength(CodeEditStore.maxEntries));
      expect(await store.load('py', 'code0'), isNull);
      expect(await store.load('py', 'code2'), isNull);
      expect(await store.load('py', 'code3'), 'edit3');
      expect(await store.load('py', 'code${CodeEditStore.maxEntries + 2}'),
          'edit${CodeEditStore.maxEntries + 2}');
    });
  });

  group('CodeBlockView editing', () {
    testWidgets('Edit then Save changes the code and Copy uses it',
        (tester) async {
      final copied = _recordClipboard(tester);
      await tester.pumpWidget(
          _app(const CodeBlockView(code: 'int a = 1;', language: 'cpp')));
      await tester.pumpAndSettle();
      expect(find.byKey(const Key('code-block-edited')), findsNothing);
      expect(find.byKey(const Key('code-block-revert')), findsNothing);

      await _edit(tester, 'int a = 2;');
      expect(find.byKey(const Key('code-block-text')), findsNothing);
      await _save(tester);

      expect(_shown(tester), 'int a = 2;');
      expect(find.byKey(const Key('code-block-editor')), findsNothing);
      expect(find.byKey(const Key('code-block-edited')), findsOneWidget);
      expect(find.byKey(const Key('code-block-revert')), findsOneWidget);

      await tester.tap(find.byKey(const Key('code-block-copy')));
      await tester.pump();
      expect(copied, ['int a = 2;']);
      await tester.pump(const Duration(seconds: 2));
    });

    testWidgets('Cancel keeps the shown code', (tester) async {
      await tester.pumpWidget(
          _app(const CodeBlockView(code: 'int a = 1;', language: 'cpp')));
      await tester.pumpAndSettle();
      await _edit(tester, 'something else');
      await tester.tap(find.byKey(const Key('code-block-cancel')));
      await tester.pumpAndSettle();
      expect(_shown(tester), 'int a = 1;');
      expect(find.byKey(const Key('code-block-edited')), findsNothing);
      final prefs = await SharedPreferences.getInstance();
      expect(prefs.getKeys(), isEmpty);
    });

    testWidgets('Escape cancels and Ctrl+S saves', (tester) async {
      await tester
          .pumpWidget(_app(const CodeBlockView(code: 'one', language: 'txt')));
      await tester.pumpAndSettle();
      await _edit(tester, 'two');
      await tester.sendKeyEvent(LogicalKeyboardKey.escape);
      await tester.pumpAndSettle();
      expect(_shown(tester), 'one');

      await _edit(tester, 'three');
      await tester.sendKeyDownEvent(LogicalKeyboardKey.controlLeft);
      await tester.sendKeyEvent(LogicalKeyboardKey.keyS);
      await tester.sendKeyUpEvent(LogicalKeyboardKey.controlLeft);
      await tester.pumpAndSettle();
      expect(_shown(tester), 'three');
    });

    testWidgets('Revert returns to the original and forgets the edit',
        (tester) async {
      await tester.pumpWidget(
          _app(const CodeBlockView(code: 'int a = 1;', language: 'cpp')));
      await tester.pumpAndSettle();
      await _edit(tester, 'int a = 2;');
      await _save(tester);
      await tester.tap(find.byKey(const Key('code-block-revert')));
      await tester.pumpAndSettle();
      expect(_shown(tester), 'int a = 1;');
      expect(find.byKey(const Key('code-block-edited')), findsNothing);
      expect(await const CodeEditStore().load('cpp', 'int a = 1;'), isNull);
    });

    testWidgets('an edit persists and is shown again after a reload',
        (tester) async {
      await tester.pumpWidget(
          _app(const CodeBlockView(code: 'int a = 1;', language: 'cpp')));
      await tester.pumpAndSettle();
      await _edit(tester, 'int a = 9;');
      await _save(tester);
      expect(
          await const CodeEditStore().load('cpp', 'int a = 1;'), 'int a = 9;');

      // A fresh widget tree (a reload) over the same prefs.
      await tester.pumpWidget(const SizedBox());
      await tester.pumpWidget(
          _app(const CodeBlockView(code: 'int a = 1;', language: 'cpp')));
      await tester.pumpAndSettle();
      expect(_shown(tester), 'int a = 9;');
      expect(find.byKey(const Key('code-block-edited')), findsOneWidget);
    });

    testWidgets('not editable (streaming): no Edit, no preview',
        (tester) async {
      await tester.pumpWidget(_app(const ConversationContent(
          content: '```html\n<p>hi</p>\n```', editable: false)));
      await tester.pumpAndSettle();
      expect(find.byKey(const Key('code-block-copy')), findsOneWidget);
      expect(find.byKey(const Key('code-block-edit')), findsNothing);
      expect(find.byKey(const Key('code-block-preview')), findsNothing);
    });
  });

  group('CodeBlockView preview', () {
    testWidgets('only previewable kinds, only with livePreview',
        (tester) async {
      Future<void> pumpBlock(String lang, String code,
          {required bool live}) async {
        await tester.pumpWidget(_app(CodeBlockView(
            code: code, language: lang, livePreview: live, key: UniqueKey())));
        await tester.pumpAndSettle();
      }

      await pumpBlock('cpp', 'int a;', live: true);
      expect(find.byKey(const Key('code-block-preview')), findsNothing);
      await pumpBlock('html', '<p>x</p>', live: false);
      expect(find.byKey(const Key('code-block-preview')), findsNothing);
      expect(find.byKey(const Key('code-preview-unavailable')), findsNothing);
      await pumpBlock('html', '<p>x</p>', live: true);
      expect(find.byKey(const Key('code-block-preview')), findsOneWidget);
      await pumpBlock('python', 'print(1)', live: true);
      expect(find.byKey(const Key('code-block-preview')), findsOneWidget);
    });

    testWidgets('html shows on its own; Hide, Preview and Run again work',
        (tester) async {
      await tester.pumpWidget(_app(const CodeBlockView(
          code: '<p>x</p>', language: 'html', livePreview: true)));
      await tester.pumpAndSettle();
      // On the VM the frame is the "runs in the web app" note.
      expect(find.byKey(const Key('code-preview-unavailable')), findsOneWidget);
      expect(find.text('Hide'), findsOneWidget);
      expect(find.byKey(const Key('code-block-rerun')), findsOneWidget);

      await tester.tap(find.byKey(const Key('code-block-preview')));
      await tester.pumpAndSettle();
      expect(find.byKey(const Key('code-preview-unavailable')), findsNothing);
      expect(find.text('Preview'), findsOneWidget);
      expect(find.byKey(const Key('code-block-rerun')), findsNothing);

      await tester.tap(find.byKey(const Key('code-block-preview')));
      await tester.pumpAndSettle();
      expect(find.byKey(const Key('code-preview-unavailable')), findsOneWidget);
      await tester.tap(find.byKey(const Key('code-block-rerun')));
      await tester.pumpAndSettle();
      expect(find.byKey(const Key('code-preview-unavailable')), findsOneWidget);
    });

    testWidgets('python waits for Run', (tester) async {
      await tester.pumpWidget(_app(const CodeBlockView(
          code: 'print(1)', language: 'python', livePreview: true)));
      await tester.pumpAndSettle();
      expect(find.byKey(const Key('code-preview-unavailable')), findsNothing);
      expect(find.text('Run'), findsOneWidget);
      await tester.tap(find.byKey(const Key('code-block-preview')));
      await tester.pumpAndSettle();
      expect(find.byKey(const Key('code-preview-unavailable')), findsOneWidget);
    });

    testWidgets('ConversationContent passes livePreview through',
        (tester) async {
      const md = '```svg\n<svg/>\n```';
      await tester.pumpWidget(_app(const ConversationContent(content: md)));
      await tester.pumpAndSettle();
      expect(find.byKey(const Key('code-block-preview')), findsNothing);
      expect(find.byKey(const Key('code-block-edit')), findsOneWidget);

      await tester.pumpWidget(
          _app(const ConversationContent(content: md, livePreview: true)));
      await tester.pumpAndSettle();
      expect(find.byKey(const Key('code-block-preview')), findsOneWidget);
    });

    testWidgets('a saved edit re-runs the preview with the new code',
        (tester) async {
      await tester.pumpWidget(_app(const CodeBlockView(
          code: '<p>a</p>', language: 'html', livePreview: true)));
      await tester.pumpAndSettle();
      await _edit(tester, '<p>b</p>');
      await _save(tester);
      expect(_shown(tester), '<p>b</p>');
      expect(find.byKey(const Key('code-preview-unavailable')), findsOneWidget);
    });
  });
}
