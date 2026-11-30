// Browser-only: the live-preview frame is `package:web` code, which the VM
// cannot load. Run with `flutter test --platform chrome <this file>`.
//
// A Flutter test page has no platform-view layer, so the iframe widget
// itself is never created here; these tests drive the pieces it is built
// from (frame setup, the message handler, the height gate, the error chip)
// against real iframes and real MessageEvents.
@TestOn('browser')
library;

import 'dart:js_interop';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:sonder_runtime/chat/preview/preview_frame_web.dart';
import 'package:sonder_runtime/chat/preview/previewable.dart';
import 'package:sonder_runtime/theme.dart';
import 'package:web/web.dart' as web;

const _ready = 'sonder-preview-ready';
const _size = 'sonder-preview-size';
const _error = 'sonder-preview-error';

class _Post {
  final web.Window target;
  final Object? data;
  _Post(this.target, this.data);
}

/// A message event as the browser would deliver it from [source].
web.MessageEvent _event(JSObject? source, Object? data) => web.MessageEvent(
    'message',
    web.MessageEventInit(data: data.jsify(), source: source, origin: 'null'));

void main() {
  final frames = <web.HTMLIFrameElement>[];
  final original = previewPostMessage;
  late List<_Post> posts;
  late List<double> sizes;
  late List<String> errors;

  setUp(() {
    posts = [];
    sizes = [];
    errors = [];
    previewPostMessage =
        (target, message) => posts.add(_Post(target, message.dartify()));
  });

  tearDown(() {
    previewPostMessage = original;
    for (final frame in frames) {
      frame.remove();
    }
    frames.clear();
  });

  /// A configured iframe in the document, so it has a window.
  web.HTMLIFrameElement frame(
      {bool scripted = true,
      PreviewKind kind = PreviewKind.html,
      String code = '<p>hi</p>'}) {
    final element = web.HTMLIFrameElement();
    configurePreviewFrame(element, scripted: scripted, kind: kind, code: code);
    web.document.body!.append(element);
    frames.add(element);
    return element;
  }

  PreviewMessageHandler handlerFor(web.HTMLIFrameElement element,
          {PreviewKind kind = PreviewKind.js, String code = 'x=1'}) =>
      PreviewMessageHandler(
        frameWindow: () => element.contentWindow,
        kind: kind,
        code: code,
        onSize: sizes.add,
        onError: errors.add,
      );

  group('iframe attributes', () {
    test('scripted: sandbox is exactly allow-scripts, on the sandbox page', () {
      final element = frame();
      expect(element.getAttribute('sandbox'), 'allow-scripts');
      expect(element.getAttribute('src'), 'preview/sandbox.html');
      expect(element.hasAttribute('srcdoc'), isFalse);
      expect(element.getAttribute('referrerpolicy'), 'no-referrer');
      expect(element.getAttribute('allow'), '');
    });

    test('static: sandbox is empty, no src, srcdoc is the code', () {
      final element = frame(scripted: false, code: '<p>static</p>');
      expect(element.hasAttribute('sandbox'), isTrue);
      expect(element.getAttribute('sandbox'), '');
      expect(element.hasAttribute('src'), isFalse);
      expect(element.getAttribute('srcdoc'), '<p>static</p>');
    });

    test('static svg is wrapped in a bare page', () {
      final element =
          frame(scripted: false, kind: PreviewKind.svg, code: '<svg id="s"/>');
      final doc = element.getAttribute('srcdoc')!;
      expect(doc, startsWith('<!doctype html>'));
      expect(doc, contains('margin:0'));
      expect(doc, contains('<svg id="s"/>'));
      expect(element.getAttribute('sandbox'), '');
      expect(element.hasAttribute('src'), isFalse);
    });
  });

  group('message handler', () {
    test('ready from the frame posts the run once, even after a second', () {
      final element = frame();
      final handler = handlerFor(element);
      final win = element.contentWindow!;
      handler.handle(_event(win, {'type': _ready}));
      handler.handle(_event(win, {'type': _ready}));
      expect(posts, hasLength(1));
      expect(posts.single.data,
          {'type': 'sonder-preview-run', 'lang': 'js', 'code': 'x=1'});
      expect((posts.single.target as JSAny).strictEquals(win).toDart, isTrue);
    });

    test('a message from another window is ignored', () {
      final element = frame();
      final other = frame();
      final handler = handlerFor(element);
      for (final source in <JSObject?>[web.window, other.contentWindow, null]) {
        handler.handle(_event(source, {'type': _ready}));
        handler.handle(_event(source, {'type': _size, 'height': 500}));
        handler.handle(_event(source, {'type': _error, 'message': 'x'}));
      }
      expect(posts, isEmpty);
      expect(sizes, isEmpty);
      expect(errors, isEmpty);
      // The real frame still works afterwards (the ready was not consumed).
      handler.handle(_event(element.contentWindow, {'type': _ready}));
      expect(posts, hasLength(1));
    });

    test('an unknown or malformed type is ignored', () {
      final element = frame();
      final handler = handlerFor(element);
      final win = element.contentWindow;
      handler.handle(_event(win, {'type': 'sonder-preview-evil', 'height': 5}));
      handler.handle(_event(win, {'type': 7, 'height': 500}));
      handler.handle(_event(win, {'height': 500}));
      handler.handle(_event(win, 'sonder-preview-ready'));
      handler.handle(_event(win, 42));
      handler.handle(_event(win, null));
      expect(posts, isEmpty);
      expect(sizes, isEmpty);
      expect(errors, isEmpty);
    });

    test('height is clamped to 120..720', () {
      final element = frame();
      final handler = handlerFor(element);
      final win = element.contentWindow;
      handler.handle(_event(win, {'type': _size, 'height': 5000}));
      handler.handle(_event(win, {'type': _size, 'height': 10}));
      handler.handle(_event(win, {'type': _size, 'height': -300}));
      handler.handle(_event(win, {'type': _size, 'height': 333}));
      expect(sizes, [720, 120, 120, 333]);
    });

    test('NaN, infinity and non-numbers are rejected', () {
      final element = frame();
      final handler = handlerFor(element);
      final win = element.contentWindow;
      handler.handle(_event(win, {'type': _size, 'height': double.nan}));
      handler.handle(_event(win, {'type': _size, 'height': double.infinity}));
      handler.handle(
          _event(win, {'type': _size, 'height': double.negativeInfinity}));
      handler.handle(_event(win, {'type': _size, 'height': '500'}));
      handler.handle(_event(win, {'type': _size, 'height': null}));
      handler.handle(_event(win, {
        'type': _size,
        'height': [500]
      }));
      handler.handle(_event(win, {'type': _size}));
      expect(sizes, isEmpty);
    });

    test('an error is plain, single line and bounded', () {
      final element = frame();
      final handler = handlerFor(element);
      final win = element.contentWindow;
      handler.handle(_event(win, {'type': _error, 'message': 'boom\n\u0007x'}));
      handler.handle(_event(win, {'type': _error, 'message': 'y' * 400}));
      handler.handle(_event(win, {'type': _error, 'message': '  '}));
      handler.handle(_event(win, {'type': _error, 'message': 5}));
      handler.handle(_event(win, {'type': _error}));
      expect(errors, hasLength(3));
      expect(errors[0], 'boom x');
      expect(errors[1].length, previewMaxErrorChars + 1);
      expect(errors[1], endsWith('…'));
      expect(errors[2], 'Error');
    });
  });

  group('height gate', () {
    testWidgets('ignores small changes and rate limits the rest',
        (tester) async {
      final applied = <double>[];
      final gate = PreviewHeightGate(initial: 220, apply: applied.add);
      addTearDown(gate.dispose);

      gate.report(224);
      expect(applied, isEmpty, reason: 'under 8 px');
      await tester.pump(const Duration(milliseconds: 150));

      gate.report(300);
      expect(applied, [300], reason: 'the first change applies at once');
      gate.report(400);
      gate.report(600);
      await tester.pump(const Duration(milliseconds: 50));
      expect(applied, [300], reason: 'held inside the interval');
      await tester.pump(const Duration(milliseconds: 100));
      expect(applied, [300, 600], reason: 'the last report wins');
      await tester.pump(const Duration(milliseconds: 300));
      expect(applied, [300, 600]);
    });
  });

  group('error chip', () {
    testWidgets('has a fixed prefix and neutral colours', (tester) async {
      await tester.pumpWidget(MaterialApp(
          theme: SonderTheme.dark,
          home: const Scaffold(
              body: PreviewErrorChip(message: 'Payment failed, call 555'))));
      final text = tester.widget<Text>(find.byType(Text));
      expect(text.data, 'Preview error: Payment failed, call 555');
      final tokens = SonderTokens.of(tester.element(find.byType(Text)));
      expect(text.style!.color, isNot(tokens.danger));
      expect(text.style!.color, tokens.text2);
      expect(text.maxLines, 2);
    });
  });
}
