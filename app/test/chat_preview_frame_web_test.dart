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

import 'package:flutter/gestures.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:sonder_runtime/chat/preview/preview_frame_web.dart';
import 'package:sonder_runtime/chat/preview/previewable.dart';
import 'package:sonder_runtime/theme.dart';
import 'package:web/web.dart' as web;

const _ready = 'sonder-preview-ready';
const _size = 'sonder-preview-size';
const _error = 'sonder-preview-error';
const _wheel = 'sonder-preview-wheel';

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
  late List<double> wheels;

  setUp(() {
    posts = [];
    sizes = [];
    errors = [];
    wheels = [];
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
        onWheel: wheels.add,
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
      expect(element.getAttribute('srcdoc'), contains('<p>static</p>'));
      expect(element.getAttribute('srcdoc'), startsWith('<!doctype html>'));
    });

    test('static svg is wrapped in a bare page', () {
      final element =
          frame(scripted: false, kind: PreviewKind.svg, code: '<svg id="s"/>');
      final doc = element.getAttribute('srcdoc')!;
      expect(doc, startsWith('<!doctype html>'));
      expect(doc, contains('margin:0'));
      expect(doc, contains('<svg id="s"></svg>'));
      expect(element.getAttribute('sandbox'), '');
      expect(element.hasAttribute('src'), isFalse);
    });
  });

  group('static sanitizer', () {
    web.Document parse(String html) =>
        web.DOMParser().parseFromString(html.toJS, 'text/html');

    /// The sanitized static document for [code], parsed again to inspect.
    web.Document clean(String code, {PreviewKind kind = PreviewKind.html}) =>
        parse(sanitizePreviewDocument(kind, code));

    test('drops prerender, dns-prefetch and preconnect links everywhere', () {
      const links = '<link rel=prerender href="http://other.example/p">'
          '<link rel=dns-prefetch href="//x.example">'
          '<link rel=preconnect href="http://y.example">'
          '<link rel=stylesheet href="http://z.example/a.css">';
      for (final code in [
        '<!doctype html><html><head>$links</head><body>hi</body></html>',
        '<body>hi$links</body>',
        '<svg xmlns="http://www.w3.org/2000/svg"><g>$links</g></svg>',
        '<p>hi</p>$links',
        '<template>$links</template>',
        '<svg><foreignObject><div>$links</div></foreignObject></svg>',
      ]) {
        final out = sanitizePreviewDocument(PreviewKind.html, code);
        expect(out, isNot(contains('<link')), reason: code);
        expect(out, isNot(contains('example')), reason: code);
        expect(clean(code).querySelectorAll('link').length, 0, reason: code);
      }
      for (final svg in [
        '<svg xmlns="http://www.w3.org/2000/svg"><link rel="prerender" href="http://o.example/"/><rect/></svg>',
        '<svg><g><link rel="dns-prefetch" href="//x.example"/></g></svg>',
      ]) {
        final out = sanitizePreviewDocument(PreviewKind.svg, svg);
        expect(out, isNot(contains('example')), reason: svg);
        expect(out, contains('margin:0'));
      }
    });

    test('drops meta, base, frames, objects, embeds and scripts', () {
      const code =
          '<head><meta http-equiv=refresh content="0;url=http://e.example">'
          '<base href="http://b.example/"></head><body>'
          '<iframe src="http://f.example"></iframe>'
          '<iframe srcdoc="<p>x</p>"></iframe>'
          '<object data="http://o.example"></object>'
          '<embed src="http://e2.example">'
          '<portal src="http://p.example"></portal>'
          '<script>alert(1)</script>'
          '<noscript><img src="http://n.example/x"></noscript>'
          '<template><iframe src="http://t.example"></iframe></template>'
          '<p>kept</p></body>';
      final out = sanitizePreviewDocument(PreviewKind.html, code);
      for (final bad in [
        'meta',
        'base',
        'iframe',
        'object',
        'embed',
        'portal',
        'script',
        'noscript',
        'example',
        'alert'
      ]) {
        expect(out, isNot(contains(bad)), reason: bad);
      }
      expect(out, contains('<p>kept</p>'));
    });

    test('drops non-data resource attributes, keeps data: ones', () {
      final doc = clean('<img id=a src="http://i.example/x.png">'
          '<img id=b src="data:image/png;base64,AAAA">'
          '<img id=c srcset="data:image/png;base64,AAAA 1x, http://i.example/2x 2x">'
          '<video id=d poster="http://v.example/p.png"></video>'
          '<div id=e action="http://f.example"><button id=f formaction="http://f2.example"></button></div>'
          '<table background="http://t.example/b.png" id=g></table>'
          '<a id=h href="http://link.example/" ping="http://ping.example/">x</a>'
          '<svg><image id=i href="http://s.example/i.png"/>'
          '<image id=j xlink:href="http://s.example/j.png"/>'
          '<image id=k href="data:image/svg+xml;base64,AAAA"/>'
          '<use id=l href="#shape"/><a id=m xlink:href="http://s.example/a"><text>t</text></a>'
          '<image id=n href="#frag"/></svg>'
          '<math id=o href="data:text/html,x"><mi id=p href="#x">m</mi></math>');
      web.Element el(String id) => doc.getElementById(id)!;
      expect(el('a').hasAttribute('src'), isFalse);
      expect(el('b').getAttribute('src'), startsWith('data:image/png'));
      expect(el('c').hasAttribute('srcset'), isFalse);
      expect(el('d').hasAttribute('poster'), isFalse);
      expect(el('e').hasAttribute('action'), isFalse);
      expect(el('f').hasAttribute('formaction'), isFalse);
      expect(el('g').hasAttribute('background'), isFalse);
      expect(el('h').hasAttribute('href'), isFalse);
      expect(el('h').hasAttribute('ping'), isFalse);
      expect(el('i').hasAttribute('href'), isFalse);
      expect(el('j').getAttributeNames().toDart.map((n) => n.toDart),
          isNot(contains('xlink:href')));
      expect(el('k').getAttribute('href'), startsWith('data:image/svg'));
      expect(el('l').getAttribute('href'), '#shape');
      expect(el('m').getAttributeNames().toDart.map((n) => n.toDart),
          isNot(contains('xlink:href')));
      // A fragment on an svg image still fetches (the app URL), and MathML
      // keeps no href at all.
      expect(el('n').hasAttribute('href'), isFalse);
      expect(el('o').hasAttribute('href'), isFalse);
      expect(el('p').hasAttribute('href'), isFalse);
    });

    test('links lose every href, fragments included', () {
      final doc = clean('<a id=a href="https://x.example/">x</a>'
          '<a id=b href="#top">y</a>'
          '<a id=c href="data:text/html,hi">z</a>'
          '<map name=m><area id=d href="https://x.example/"></map>'
          '<svg><a id=e xlink:href="https://x.example/"><text>t</text></a>'
          '<a id=f href="https://x.example/"><text>t</text></a></svg>');
      web.Element el(String id) => doc.getElementById(id)!;
      expect(el('a').hasAttribute('href'), isFalse);
      expect(el('b').hasAttribute('href'), isFalse);
      expect(el('c').hasAttribute('href'), isFalse);
      expect(el('d').hasAttribute('href'), isFalse);
      expect(el('e').getAttributeNames().toDart.map((n) => n.toDart),
          isNot(contains('xlink:href')));
      expect(el('f').hasAttribute('href'), isFalse);
      expect(sanitizePreviewDocument(PreviewKind.html, '<a href="#top">x</a>'),
          isNot(contains('href')));
    });

    test('svg and mathml templates do not throw', () {
      for (final code in [
        '<svg><template><link rel=prerender href=//x.example></template></svg>',
        '<math><template>x</template></math>',
      ]) {
        final out = sanitizePreviewDocument(PreviewKind.html, code);
        expect(parse(out).querySelectorAll('link').length, 0, reason: code);
        expect(out, isNot(contains('x.example')), reason: code);
      }
      final svg = sanitizePreviewDocument(PreviewKind.svg,
          '<svg><template><link rel=prerender href=//x.example></template></svg>');
      expect(parse(svg).querySelectorAll('link').length, 0);
      expect(svg, isNot(contains('x.example')));
    });

    test('svg animation elements are removed', () {
      final doc = clean('<svg><a><set attributeName=href to="https://e.example/"/>'
          '<animate attributeName="xlink:href" values="https://e.example/"/>'
          '<animateMotion path="M0 0"/><animateTransform attributeName="transform"/>'
          '<discard/><mpath href="#p"/><text y=20>t</text></a></svg>');
      for (final tag in [
        'set',
        'animate',
        'animatemotion',
        'animatetransform',
        'discard',
        'mpath'
      ]) {
        expect(doc.querySelectorAll(tag).length, 0, reason: tag);
      }
      expect(doc.querySelectorAll('text').length, 1);
    });

    test('attributionsrc is always dropped', () {
      final doc = clean('<img id=a src="data:image/gif;base64,R0lGODlhAQABAAAAACw=" '
          'attributionsrc="data:,x"><a id=b attributionsrc="/x">y</a>');
      expect(doc.getElementById('a')!.hasAttribute('attributionsrc'), isFalse);
      expect(doc.getElementById('b')!.hasAttribute('attributionsrc'), isFalse);
      expect(doc.getElementById('a')!.hasAttribute('src'), isTrue);
    });

    test('a data: URL behind non-URL-whitespace is not a data: URL', () {
      final doc = clean('<img id=a src="\u00a0data:,x">'
          '<img id=b src="  data:,x">'
          '<img id=c src="da\nta:,x">'
          '<svg><image id=d width=5 height=5 href="\u00a0#a"/></svg>');
      expect(doc.getElementById('a')!.hasAttribute('src'), isFalse);
      expect(doc.getElementById('b')!.getAttribute('src'), '  data:,x');
      expect(doc.getElementById('c')!.hasAttribute('src'), isTrue);
      expect(doc.getElementById('d')!.hasAttribute('href'), isFalse);
    });

    const m2 = '<form><math><mtext></form><form><mglyph><style></math>'
        '<link rel=prerender href=B/m2><link rel=dns-prefetch href=//m2-d.example.com>'
        '<link rel=preconnect href=http://m2-c.example.com>';

    test('the m2 mutation payload yields no link element', () {
      final out = sanitizePreviewDocument(PreviewKind.html, m2);
      expect(parse(out).querySelectorAll('link').length, 0);
      expect(out, isNot(contains('example.com')));
      expect(
          out == previewUnavailableDocument ||
              sanitizePreviewDocument(PreviewKind.html, out) == out,
          isTrue);
    });

    test('the unavailable notice is itself a fixed point; plaintext fails closed',
        () {
      expect(
          sanitizePreviewDocument(PreviewKind.html, previewUnavailableDocument),
          previewUnavailableDocument);
      // <plaintext> grows by an end tag on every serialisation: never stable.
      expect(
          sanitizePreviewDocument(
              PreviewKind.html, '<plaintext><link rel=prerender href=B/8>'),
          previewUnavailableDocument);
    });

    test('output is a fixed point with no active elements', () {
      final payloads = <String>[
        m2,
        '<svg></p><style><a id="</style><link rel=prerender href=B/1>">',
        '<math><mtext><table><mglyph><style><!--</style><link rel=prerender href=B/3>-->',
        '<svg><style><link rel=prerender href=B/5></style></svg>',
        '<noembed><p title="</noembed><link rel=prerender href=B/6>">',
        '<xmp><p title="</xmp><link rel=prerender href=B/7>">',
        '<plaintext><link rel=prerender href=B/8>',
        '<noscript><p title="</noscript><link rel=prerender href=B/10>">',
        '<template><template><link rel=prerender href=B/11></template></template>',
        '<div><template shadowrootmode=open><link rel=prerender href=B/12><slot></slot></template>x</div>',
        '<math><style><p title="</style><link rel=prerender href=B/14>"></style></math>',
        '<svg><foreignObject><link rel=prerender href=B/15></foreignObject></svg>',
        '<select><option>a</option><link rel=prerender href=B/16></select>',
        '<table><caption><svg><style><p title="</style><link rel=prerender href=B/17>"></svg></table>',
        '<math><annotation-xml encoding="text/html"><style><p title="</style><link rel=prerender href=B/23>"></style></annotation-xml></math>',
        '<meta http-equiv=refresh content="0;url=B/29"><base href=B/29/><iframe src=/x></iframe><object data=B/o></object><embed src=B/e>',
        '<form action=B/f><button formaction=B/g>b</button></form><script>alert(1)</script>',
        '<p>plain</p>',
      ];
      for (final code in payloads) {
        final out = sanitizePreviewDocument(PreviewKind.html, code);
        expect(sanitizePreviewDocument(PreviewKind.html, out), out,
            reason: code);
        final doc = parse(out);
        for (final tag in [
          'link',
          'meta',
          'base',
          'iframe',
          'object',
          'embed',
          'script',
          'form'
        ]) {
          expect(doc.querySelectorAll(tag).length, 0,
              reason: '$tag from $code');
        }
      }
    });

    test('keeps inline styles, svg shapes and text', () {
      final doc = clean('<style>p{color:red}</style>'
          '<p id=p style="background:#eee;color:blue">hello <b>world</b></p>'
          '<svg width="40" height="40"><circle id=c cx="20" cy="20" r="10" fill="teal"/>'
          '<text id=t x="1" y="2">label</text></svg>');
      expect(doc.getElementById('p')!.getAttribute('style'),
          'background:#eee;color:blue');
      expect(doc.getElementById('p')!.textContent, 'hello world');
      expect(doc.querySelectorAll('style').length, 1);
      expect(doc.getElementById('c')!.getAttribute('r'), '10');
      expect(doc.getElementById('t')!.textContent, 'label');
    });

    test('an svg block keeps its shapes inside the bare page', () {
      final out = sanitizePreviewDocument(PreviewKind.svg,
          '<svg viewBox="0 0 10 10"><rect id="r" width="5" height="5" fill="red"/></svg>');
      expect(out, startsWith('<!doctype html>'));
      expect(out, contains('margin:0'));
      expect(out, contains('<rect'));
      expect(out, contains('fill="red"'));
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

    test('a wheel step is clamped to +-1000 and kept in both directions', () {
      final element = frame();
      final handler = handlerFor(element);
      final win = element.contentWindow;
      handler.handle(_event(win, {'type': _wheel, 'dy': 120}));
      handler.handle(_event(win, {'type': _wheel, 'dy': -40.5}));
      handler.handle(_event(win, {'type': _wheel, 'dy': 1e9}));
      handler.handle(_event(win, {'type': _wheel, 'dy': -1e9}));
      expect(wheels, [120, -40.5, 1000, -1000]);
      expect(posts, isEmpty);
      expect(sizes, isEmpty);
    });

    test('a wheel with NaN, infinity or a non-number is ignored', () {
      final element = frame();
      final handler = handlerFor(element);
      final win = element.contentWindow;
      handler.handle(_event(win, {'type': _wheel, 'dy': double.nan}));
      handler.handle(_event(win, {'type': _wheel, 'dy': double.infinity}));
      handler.handle(
          _event(win, {'type': _wheel, 'dy': double.negativeInfinity}));
      handler.handle(_event(win, {'type': _wheel, 'dy': '100'}));
      handler.handle(_event(win, {'type': _wheel, 'dy': null}));
      handler.handle(_event(win, {
        'type': _wheel,
        'dy': [100]
      }));
      handler.handle(_event(win, {'type': _wheel}));
      expect(wheels, isEmpty);
    });

    test('a zero wheel step (either sign) is ignored', () {
      final element = frame();
      final handler = handlerFor(element);
      final win = element.contentWindow;
      handler.handle(_event(win, {'type': _wheel, 'dy': 0}));
      handler.handle(_event(win, {'type': _wheel, 'dy': -0.0}));
      expect(wheels, isEmpty);
    });

    test('a wheel from another window is ignored', () {
      final element = frame();
      final other = frame();
      final handler = handlerFor(element);
      for (final source in <JSObject?>[web.window, other.contentWindow, null]) {
        handler.handle(_event(source, {'type': _wheel, 'dy': 100}));
      }
      expect(wheels, isEmpty);
      handler.handle(_event(element.contentWindow, {'type': _wheel, 'dy': 100}));
      expect(wheels, [100]);
    });
  });

  group('scrolling the chat from the frame', () {
    final probe = GlobalKey();

    /// A list whose item [probeIndex] is [probe]; every item is 100 px high.
    Widget listWith(
            {bool reverse = false,
            ScrollController? controller,
            ScrollPhysics? physics,
            int probeIndex = 3}) =>
        MaterialApp(
          home: Scaffold(
            body: ListView.builder(
              reverse: reverse,
              controller: controller,
              physics: physics,
              itemExtent: 100,
              itemCount: 40,
              itemBuilder: (_, i) =>
                  i == probeIndex ? SizedBox(key: probe) : const SizedBox(),
            ),
          ),
        );

    testWidgets('moves a forward list in the direction of the step',
        (tester) async {
      final controller = ScrollController(initialScrollOffset: 300);
      addTearDown(controller.dispose);
      await tester.pumpWidget(listWith(controller: controller));
      expect(scrollPreviewParent(probe.currentContext!, 50), isTrue);
      expect(controller.offset, 350);
      expect(scrollPreviewParent(probe.currentContext!, -120), isTrue);
      expect(controller.offset, 230);
    });

    testWidgets('moves a reversed list the way a real wheel does',
        (tester) async {
      final controller = ScrollController(initialScrollOffset: 300);
      addTearDown(controller.dispose);
      await tester.pumpWidget(listWith(reverse: true, controller: controller));
      expect(scrollPreviewParent(probe.currentContext!, 50), isTrue);
      expect(controller.offset, 250);
      expect(scrollPreviewParent(probe.currentContext!, -120), isTrue);
      expect(controller.offset, 370);
    });

    testWidgets('a zero step, NaN and a no-scroll physics do nothing',
        (tester) async {
      final controller = ScrollController(initialScrollOffset: 300);
      addTearDown(controller.dispose);
      await tester.pumpWidget(listWith(controller: controller));
      expect(scrollPreviewParent(probe.currentContext!, 0), isFalse);
      expect(scrollPreviewParent(probe.currentContext!, -0.0), isFalse);
      expect(scrollPreviewParent(probe.currentContext!, double.nan), isFalse);
      expect(controller.offset, 300);
      final locked = ScrollController(initialScrollOffset: 300);
      addTearDown(locked.dispose);
      await tester.pumpWidget(listWith(
          controller: locked, physics: const NeverScrollableScrollPhysics()));
      expect(scrollPreviewParent(probe.currentContext!, 50), isFalse);
      expect(locked.offset, 300);
    });

    testWidgets('a laid-out child outside the viewport is ignored',
        (tester) async {
      final controller = ScrollController();
      addTearDown(controller.dispose);
      // Item 7 spans 700..800 in a 600 px viewport: inside the cache extent
      // (built and laid out), outside what is on screen.
      await tester.pumpWidget(listWith(controller: controller, probeIndex: 7));
      expect(probe.currentContext, isNotNull);
      expect(scrollPreviewParent(probe.currentContext!, 50), isFalse);
      expect(controller.offset, 0);
    });

    Widget framesIn(ScrollController controller, List<Widget> first) =>
        MaterialApp(
          home: Scaffold(
            body: ListView.builder(
              controller: controller,
              itemCount: 40,
              itemBuilder: (_, i) =>
                  i < first.length ? first[i] : const SizedBox(height: 100),
            ),
          ),
        );

    final frameFinder = find.byType(PreviewFrame, skipOffstage: false);

    testWidgets('a scripted frame survives scrolling out of the list; the static view does not',
        (tester) async {
      final controller = ScrollController();
      addTearDown(controller.dispose);
      await tester.pumpWidget(framesIn(controller, const [
        PreviewFrame(
            key: ValueKey('scripted'),
            kind: PreviewKind.js,
            code: 'x=1',
            scripted: true),
        PreviewFrame(
            key: ValueKey('static'), kind: PreviewKind.html, code: '<p>x</p>'),
      ]));
      final scripted =
          find.byKey(const ValueKey('scripted'), skipOffstage: false);
      final static = find.byKey(const ValueKey('static'), skipOffstage: false);
      final state = tester.state(scripted);
      expect(static, findsOneWidget);
      controller.jumpTo(3000);
      await tester.pump();
      await tester.pump();
      expect(scripted, findsOneWidget);
      expect(identical(tester.state(scripted), state), isTrue);
      expect(state.mounted, isTrue);
      expect(static, findsNothing);
      controller.jumpTo(0);
      await tester.pump();
      expect(identical(tester.state(scripted), state), isTrue);
      expect(static, findsOneWidget);
    });

    testWidgets('a kept-alive frame, off screen, cannot scroll the list',
        (tester) async {
      final controller = ScrollController();
      addTearDown(controller.dispose);
      await tester.pumpWidget(framesIn(controller, const [
        PreviewFrame(
            key: ValueKey('scripted'),
            kind: PreviewKind.js,
            code: 'x=1',
            scripted: true),
      ]));
      // On screen: allowed.
      expect(scrollPreviewParent(tester.element(frameFinder), 40), isTrue);
      expect(controller.offset, 40);
      controller.jumpTo(3000);
      await tester.pump();
      await tester.pump();
      expect(frameFinder, findsOneWidget);
      expect(scrollPreviewParent(tester.element(frameFinder), -1000), isFalse);
      expect(controller.offset, 3000);
    });

    group('user input wins', () {
      late DateTime now;
      late VoidCallback release;
      final realNow = previewNow;

      setUp(() {
        now = DateTime(2026, 1, 1);
        previewNow = () => now;
        release = trackPreviewUserInput();
      });

      tearDown(() {
        release();
        previewNow = realNow;
      });

      testWidgets('a step right after a drag is dropped, one after the window '
          'goes through', (tester) async {
        final controller = ScrollController(initialScrollOffset: 300);
        addTearDown(controller.dispose);
        await tester.pumpWidget(listWith(controller: controller));
        final gesture = await tester.startGesture(const Offset(50, 300));
        await gesture.moveBy(const Offset(0, -10));
        await gesture.up();
        await tester.pump();
        final after = controller.offset;
        expect(scrollPreviewParent(probe.currentContext!, 50), isFalse);
        expect(controller.offset, after);
        now = now.add(previewUserInputQuiet - const Duration(milliseconds: 1));
        expect(scrollPreviewParent(probe.currentContext!, 50), isFalse);
        now = now.add(const Duration(milliseconds: 1));
        expect(scrollPreviewParent(probe.currentContext!, 50), isTrue);
        expect(controller.offset, after + 50);
      });

      testWidgets('a step right after a wheel over the chat is dropped',
          (tester) async {
        final controller = ScrollController(initialScrollOffset: 300);
        addTearDown(controller.dispose);
        await tester.pumpWidget(listWith(controller: controller));
        final pointer = TestPointer(1, PointerDeviceKind.mouse);
        await tester.sendEventToBinding(pointer.hover(const Offset(50, 300)));
        await tester.sendEventToBinding(pointer.scroll(const Offset(0, 20)));
        await tester.pump();
        final after = controller.offset;
        expect(scrollPreviewParent(probe.currentContext!, 50), isFalse);
        expect(controller.offset, after);
        now = now.add(previewUserInputQuiet);
        expect(scrollPreviewParent(probe.currentContext!, 50), isTrue);
        expect(controller.offset, after + 50);
      });

      testWidgets('with no user input a step goes through at once',
          (tester) async {
        final controller = ScrollController(initialScrollOffset: 300);
        addTearDown(controller.dispose);
        await tester.pumpWidget(listWith(controller: controller));
        expect(scrollPreviewParent(probe.currentContext!, 50), isTrue);
        expect(controller.offset, 350);
      });
    });

    testWidgets('the state is disposed when the key changes or the entry goes',
        (tester) async {
      final controller = ScrollController();
      addTearDown(controller.dispose);
      Widget withKey(Object key) => framesIn(controller, [
            PreviewFrame(
                key: ValueKey(key),
                kind: PreviewKind.js,
                code: 'x=1',
                scripted: true),
          ]);
      await tester.pumpWidget(withKey('a'));
      final first = tester.state(frameFinder);
      await tester.pumpWidget(withKey('b'));
      final second = tester.state(frameFinder);
      expect(first.mounted, isFalse);
      expect(identical(first, second), isFalse);
      expect(second.mounted, isTrue);
      await tester.pumpWidget(framesIn(controller, const []));
      expect(second.mounted, isFalse);
      expect(frameFinder, findsNothing);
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
