import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:sonder_runtime/chat_screen.dart';
import 'package:sonder_runtime/models.dart';
import 'package:sonder_runtime/shell/shortcuts.dart';
import 'package:sonder_runtime/workspace_ui.dart';

import 'chat_fakes.dart';

Future<void> _settle(WidgetTester tester) async {
  for (var i = 0; i < 8; i++) {
    await tester.pump(const Duration(milliseconds: 60));
  }
}

Future<void> _keys(WidgetTester tester, List<LogicalKeyboardKey> held,
    LogicalKeyboardKey key) async {
  for (final k in held) {
    await tester.sendKeyDownEvent(k);
  }
  await tester.sendKeyEvent(key);
  for (final k in held.reversed) {
    await tester.sendKeyUpEvent(k);
  }
  await _settle(tester);
}

Finder get _composer => find.descendant(
    of: find.byType(ChatScreen), matching: find.byType(TextField));

TextEditingController _composerController(WidgetTester tester) =>
    tester.widget<TextField>(_composer).controller!;

Map<String, Object> _seededThread(List<ChatMessage> messages) {
  final now = DateTime(2026, 9, 30, 15);
  return {
    'sonder_chat_v2/thread-a.json': jsonEncode({
      'id': 'a',
      'title': 'Shortcut thread',
      'project': 'engine',
      'created_at': now.toIso8601String(),
      'updated_at': now.toIso8601String(),
      'messages': [for (final m in messages) m.toJson()],
    }),
    'sonder_chat_v2/migrated-v1': 'yes',
  };
}

void main() {
  group('composer history recall (Up/Down)', () {
    testWidgets(
        'Up recalls previous prompts when empty and Down steps forward to empty',
        (tester) async {
      final backend = FakeChatBackend()..autoReply = 'done';
      await pumpChat(
        tester,
        backend,
        prefs: _seededThread(const [
          ChatMessage(role: Role.user, content: 'first prompt'),
          ChatMessage(role: Role.assistant, content: 'first reply'),
          ChatMessage(role: Role.user, content: 'second prompt'),
          ChatMessage(role: Role.assistant, content: 'second reply'),
        ]),
      );
      await _settle(tester);

      await tester.tap(_composer);
      await tester.pump();
      expect(_composerController(tester).text, isEmpty);

      // Up recalls the most recent user prompt.
      await tester.sendKeyEvent(LogicalKeyboardKey.arrowUp);
      await tester.pump();
      expect(_composerController(tester).text, 'second prompt');

      // Second Up steps to the earlier user prompt.
      await tester.sendKeyEvent(LogicalKeyboardKey.arrowUp);
      await tester.pump();
      expect(_composerController(tester).text, 'first prompt');

      // Down steps forward again, then clears back to empty.
      await tester.sendKeyEvent(LogicalKeyboardKey.arrowDown);
      await tester.pump();
      expect(_composerController(tester).text, 'second prompt');

      await tester.sendKeyEvent(LogicalKeyboardKey.arrowDown);
      await tester.pump();
      expect(_composerController(tester).text, isEmpty);

      await unmountChat(tester);
    });

    testWidgets(
        'Up does not steal caret movement when composer already has typed text',
        (tester) async {
      final backend = FakeChatBackend();
      await pumpChat(
        tester,
        backend,
        prefs: _seededThread(const [
          ChatMessage(role: Role.user, content: 'earlier prompt'),
          ChatMessage(role: Role.assistant, content: 'reply'),
        ]),
      );
      await _settle(tester);

      await tester.tap(_composer);
      await tester.enterText(_composer, 'line one\nline two');
      await tester.pump();

      await tester.sendKeyEvent(LogicalKeyboardKey.arrowUp);
      await tester.pump();
      expect(_composerController(tester).text, 'line one\nline two');

      await unmountChat(tester);
    });

    testWidgets('editing a recalled prompt leaves history mode', (tester) async {
      final backend = FakeChatBackend();
      await pumpChat(
        tester,
        backend,
        prefs: _seededThread(const [
          ChatMessage(role: Role.user, content: 'first prompt'),
          ChatMessage(role: Role.assistant, content: 'first reply'),
          ChatMessage(role: Role.user, content: 'second prompt'),
          ChatMessage(role: Role.assistant, content: 'second reply'),
        ]),
      );
      await _settle(tester);

      await tester.tap(_composer);
      await tester.pump();
      await tester.sendKeyEvent(LogicalKeyboardKey.arrowUp);
      await tester.pump();
      expect(_composerController(tester).text, 'second prompt');

      // User edits the recalled prompt.
      await tester.enterText(_composer, 'second prompt edited');
      await tester.pump();

      // Up now leaves the edited draft untouched.
      await tester.sendKeyEvent(LogicalKeyboardKey.arrowUp);
      await tester.pump();
      expect(_composerController(tester).text, 'second prompt edited');

      await unmountChat(tester);
    });
  });

  group('recalled multi-line prompts', () {
    testWidgets(
        'Up moves the caret inside a recalled multi-line prompt and recalls '
        'again only from its first line', (tester) async {
      final backend = FakeChatBackend();
      await pumpChat(
        tester,
        backend,
        prefs: _seededThread(const [
          ChatMessage(role: Role.user, content: 'first prompt'),
          ChatMessage(role: Role.assistant, content: 'first reply'),
          ChatMessage(role: Role.user, content: 'line one\nline two'),
          ChatMessage(role: Role.assistant, content: 'second reply'),
        ]),
      );
      await _settle(tester);
      await tester.tap(_composer);
      await tester.pump();

      await tester.sendKeyEvent(LogicalKeyboardKey.arrowUp);
      await tester.pump();
      final input = _composerController(tester);
      expect(input.text, 'line one\nline two');
      expect(input.selection.baseOffset, input.text.length);

      // The caret is on the last line: Up is the field's own, not history.
      await tester.sendKeyEvent(LogicalKeyboardKey.arrowUp);
      await tester.pump();
      expect(input.text, 'line one\nline two');
      // Down on the first line is the field's own too.
      input.selection = const TextSelection.collapsed(offset: 3);
      await tester.pump();
      await tester.sendKeyEvent(LogicalKeyboardKey.arrowDown);
      await tester.pump();
      expect(input.text, 'line one\nline two');

      // From the first line, Up steps to the older prompt.
      input.selection = const TextSelection.collapsed(offset: 3);
      await tester.pump();
      await tester.sendKeyEvent(LogicalKeyboardKey.arrowUp);
      await tester.pump();
      expect(input.text, 'first prompt');

      // Down steps forward again (caret at the end, on the last line),
      // then clears.
      await tester.sendKeyEvent(LogicalKeyboardKey.arrowDown);
      await tester.pump();
      expect(input.text, 'line one\nline two');
      await tester.sendKeyEvent(LogicalKeyboardKey.arrowDown);
      await tester.pump();
      expect(input.text, isEmpty);

      await unmountChat(tester);
    });
  });

  group('input method composing', () {
    testWidgets('Esc does not stop the reply while an IME is composing',
        (tester) async {
      final backend = FakeChatBackend();
      await pumpChat(tester, backend);
      await _settle(tester);

      await tester.tap(_composer);
      await tester.enterText(_composer, 'long running prompt');
      await tester.sendKeyEvent(LogicalKeyboardKey.enter);
      await tester.pump();
      expect(backend.turns, hasLength(1));

      final input = _composerController(tester);
      input.value = const TextEditingValue(
        text: 'nihon',
        selection: TextSelection.collapsed(offset: 5),
        composing: TextRange(start: 0, end: 5),
      );
      await tester.pump();
      await tester.sendKeyEvent(LogicalKeyboardKey.escape);
      await tester.pump();
      expect(backend.lastTurn.cancels, 0);
      expect(input.text, 'nihon');

      // Composition committed: Esc is Stop again.
      input.value = const TextEditingValue(
        text: 'nihon',
        selection: TextSelection.collapsed(offset: 5),
      );
      await tester.pump();
      await tester.sendKeyEvent(LogicalKeyboardKey.escape);
      await tester.pump();
      expect(backend.lastTurn.cancels, 1);
      await unmountChat(tester);
    });

    testWidgets('Up and Down do not step history while an IME is composing',
        (tester) async {
      final backend = FakeChatBackend();
      await pumpChat(
        tester,
        backend,
        prefs: _seededThread(const [
          ChatMessage(role: Role.user, content: 'first prompt'),
          ChatMessage(role: Role.assistant, content: 'first reply'),
          ChatMessage(role: Role.user, content: 'second prompt'),
          ChatMessage(role: Role.assistant, content: 'second reply'),
        ]),
      );
      await _settle(tester);
      await tester.tap(_composer);
      await tester.pump();
      await tester.sendKeyEvent(LogicalKeyboardKey.arrowUp);
      await tester.pump();
      final input = _composerController(tester);
      expect(input.text, 'second prompt');

      // Same text, now with a live composing range over its last word.
      const composing = TextEditingValue(
        text: 'second prompt',
        selection: TextSelection.collapsed(offset: 13),
        composing: TextRange(start: 7, end: 13),
      );
      input.value = composing;
      await tester.pump();
      await tester.sendKeyEvent(LogicalKeyboardKey.arrowUp);
      await tester.pump();
      expect(input.text, 'second prompt');
      // The field's own Up moved the caret, which ends a composition in
      // this test harness; start one again for Down.
      input.value = composing;
      await tester.pump();
      await tester.sendKeyEvent(LogicalKeyboardKey.arrowDown);
      await tester.pump();
      expect(input.text, 'second prompt');

      // Without the composing range the same key steps back.
      input.value = const TextEditingValue(
        text: 'second prompt',
        selection: TextSelection.collapsed(offset: 13),
      );
      await tester.pump();
      await tester.sendKeyEvent(LogicalKeyboardKey.arrowUp);
      await tester.pump();
      expect(input.text, 'first prompt');
      await unmountChat(tester);
    });
  });

  group('Escape cancels streaming turn', () {
    testWidgets('Esc cancels an in-flight turn when palette is closed',
        (tester) async {
      final backend = FakeChatBackend();
      await pumpChat(tester, backend);
      await _settle(tester);

      await tester.tap(_composer);
      await tester.enterText(_composer, 'long running prompt');
      await tester.sendKeyEvent(LogicalKeyboardKey.enter);
      await tester.pump();

      expect(backend.turns, hasLength(1));
      expect(backend.lastTurn.cancels, 0);

      await tester.sendKeyEvent(LogicalKeyboardKey.escape);
      await tester.pump();

      expect(backend.lastTurn.cancels, 1);
      await unmountChat(tester);
    });
  });

  group('shell shortcuts: focus composer and copy last answer', () {
    test('shellShortcuts defines FocusComposerIntent and CopyLastAnswerIntent '
        'without using Ctrl+Shift+C', () {
      final map = shellShortcuts(TargetPlatform.windows);
      expect(map.values.whereType<FocusComposerIntent>(), hasLength(1));
      expect(map.values.whereType<CopyLastAnswerIntent>(), hasLength(1));
      final hasCtrlShiftC = map.keys.any((a) =>
          a is SingleActivator &&
          a.trigger == LogicalKeyboardKey.keyC &&
          a.control &&
          a.shift);
      expect(hasCtrlShiftC, isFalse,
          reason: 'Ctrl+Shift+C opens DevTools in Chrome');
    });

    testWidgets('Ctrl+Shift+L returns to Chat and focuses the composer',
        (tester) async {
      await pumpShell(
        tester,
        FakeChatBackend(),
        pageBuilder: (context, destination, section) =>
            destination == WorkspaceDestination.chat
                ? null
                : Scaffold(body: Text('${destination.name} page')),
      );
      await _settle(tester);

      // Navigate away to Settings so Chat is offstage and composer unfocused.
      await _keys(
          tester, [LogicalKeyboardKey.controlLeft], LogicalKeyboardKey.digit4);
      expect(find.text('settings page'), findsOneWidget);

      await _keys(
        tester,
        [LogicalKeyboardKey.controlLeft, LogicalKeyboardKey.shiftLeft],
        LogicalKeyboardKey.keyL,
      );
      expect(find.byType(ChatScreen), findsOneWidget);
      expect(
        FocusManager.instance.primaryFocus?.context
            ?.findAncestorWidgetOfExactType<TextField>(),
        isNotNull,
      );
      await unmountChat(tester);
    });

    testWidgets(
        'Ctrl+Shift+Y copies the last completed assistant answer and shows a snackbar',
        (tester) async {
      String? copied;
      tester.binding.defaultBinaryMessenger.setMockMethodCallHandler(
        SystemChannels.platform,
        (call) async {
          if (call.method == 'Clipboard.setData') {
            copied = (call.arguments as Map)['text'] as String?;
          }
          return null;
        },
      );
      addTearDown(() => tester.binding.defaultBinaryMessenger
          .setMockMethodCallHandler(SystemChannels.platform, null));

      await pumpShell(
        tester,
        FakeChatBackend(),
        prefs: _seededThread(const [
          ChatMessage(role: Role.user, content: 'q1'),
          ChatMessage(role: Role.assistant, content: 'older answer'),
          ChatMessage(role: Role.user, content: 'q2'),
          ChatMessage(role: Role.assistant, content: 'latest answer'),
        ]),
      );
      await _settle(tester);

      await _keys(
        tester,
        [LogicalKeyboardKey.controlLeft, LogicalKeyboardKey.shiftLeft],
        LogicalKeyboardKey.keyY,
      );

      expect(copied, 'latest answer');
      expect(find.byType(SnackBar), findsOneWidget);
      expect(find.textContaining('copied', findRichText: true), findsOneWidget);
      await unmountChat(tester);
    });

    testWidgets('a refused clipboard says so instead of claiming a copy',
        (tester) async {
      tester.binding.defaultBinaryMessenger.setMockMethodCallHandler(
        SystemChannels.platform,
        (call) async {
          if (call.method == 'Clipboard.setData') {
            throw PlatformException(code: 'denied', message: 'no clipboard');
          }
          return null;
        },
      );
      addTearDown(() => tester.binding.defaultBinaryMessenger
          .setMockMethodCallHandler(SystemChannels.platform, null));

      await pumpShell(
        tester,
        FakeChatBackend(),
        prefs: _seededThread(const [
          ChatMessage(role: Role.user, content: 'q1'),
          ChatMessage(role: Role.assistant, content: 'the answer'),
        ]),
      );
      await _settle(tester);

      await _keys(
        tester,
        [LogicalKeyboardKey.controlLeft, LogicalKeyboardKey.shiftLeft],
        LogicalKeyboardKey.keyY,
      );

      expect(tester.takeException(), isNull);
      expect(find.textContaining("Couldn't copy", findRichText: true),
          findsOneWidget);
      expect(find.textContaining('copied', findRichText: true), findsNothing);
      await unmountChat(tester);
    });

    testWidgets('shortcut guide lists the new composer and turn shortcuts',
        (tester) async {
      await pumpShell(tester, FakeChatBackend());
      await _settle(tester);

      await _keys(
          tester, [LogicalKeyboardKey.controlLeft], LogicalKeyboardKey.slash);
      final guide = find.byKey(const Key('shortcut-guide'));
      expect(guide, findsOneWidget);
      for (final action in [
        'Focus composer',
        'Copy last answer',
        'Previous or next prompt',
        'Stop reply',
      ]) {
        expect(
          find.descendant(of: guide, matching: find.text(action)),
          findsOneWidget,
          reason: action,
        );
      }
      await unmountChat(tester);
    });
  });
}
