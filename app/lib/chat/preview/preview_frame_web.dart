import 'dart:async';
import 'dart:js_interop';

import 'package:flutter/gestures.dart';
import 'package:flutter/material.dart';
import 'package:flutter/rendering.dart';
import 'package:web/web.dart' as web;

import '../../theme.dart';
import 'previewable.dart';

/// The page that runs scripts. Relative to the app's `<base href="/app/">`;
/// the server gives it its own headers (CSP `sandbox allow-scripts`).
const _sandboxPage = 'preview/sandbox.html';

/// Scripted frame height limits, logical pixels.
const double previewMinHeight = 120;
const double previewMaxHeight = 720;

/// Height of the static (script-free) view; the caller may pass a taller one.
const double previewStaticHeight = 360;
const double previewStaticHeightExpanded = 720;

/// Size changes smaller than this are ignored, and at most one size update
/// is applied per interval: a page that resizes itself in a loop cannot
/// make the app relayout without end.
const double previewSizeHysteresis = 8;
const previewSizeInterval = Duration(milliseconds: 100);

/// Longest error text taken from the frame.
const previewMaxErrorChars = 200;

/// What the frame may send. Only these `type` values are read at all.
const _typeReady = 'sonder-preview-ready';
const _typeSize = 'sonder-preview-size';
const _typeError = 'sonder-preview-error';
const _typeWheel = 'sonder-preview-wheel';

/// Largest scroll step taken from one wheel message, logical pixels.
const double previewMaxWheelDelta = 1000;

extension type _FrameMessage(JSObject _) implements JSObject {
  external JSAny? get type;
  external JSAny? get height;
  external JSAny? get message;
  external JSAny? get dy;
}

/// Sends [message] to the preview frame's [target] window. The frame's origin
/// is opaque, so `'*'` is the only target origin that reaches it; the payload
/// is only the block's own code. Replaceable so tests can record what is
/// sent (a sandboxed frame cannot be listened on from outside).
@visibleForTesting
void Function(web.Window target, JSAny? message) previewPostMessage =
    (target, message) => target.postMessage(message, '*'.toJS);

/// Elements dropped wherever they are (SVG, foreignObject and template
/// contents included). Most can start a request or navigation with no script
/// and no click, or run script: `link` is the important one, since prerender,
/// dns-prefetch and preconnect hints reach the network even under the app's
/// CSP. `form`, `mglyph` and `malignmark` are the known drivers of the
/// namespace-confusion mutations (mXSS) that make text in one parse into live
/// elements in the next; none of them is useful in a static view. The
/// fixed-point check in [sanitizePreviewDocument] is the real defence; this
/// list only makes the known drivers vanish.
const _removedElements = <String>{
  'link',
  'meta',
  'base',
  'iframe',
  'frame',
  'frameset',
  'object',
  'embed',
  'portal',
  'script',
  'noscript',
  'form',
  'mglyph',
  'malignmark',
  // SVG animation: can rewrite an `a`'s href or fetch an image on its own.
  'set',
  'animate',
  'animatecolor',
  'animatemotion',
  'animatetransform',
  'discard',
  'mpath',
};

/// Attributes that name a resource. Dropped unless the value is a `data:`
/// URI (or, for `href`/`xlink:href` on an SVG element other than `image` and
/// `feImage`, a `#fragment`, which `use`, gradients and patterns resolve in
/// the document). `href`/`xlink:href` outside SVG (MathML included) are
/// always dropped. `srcset` is always dropped: one `data:` candidate can be
/// followed by network ones; `attributionsrc` is always dropped too. On `a`
/// and `area` `href`/`xlink:href` are always dropped (fragments included: in
/// an `about:srcdoc` frame `#x` resolves against the app's URL, so a click
/// would navigate the frame to the app): a click inside the static frame
/// would otherwise bypass the chat's link confirmation.
const _urlAttributes = <String>{
  'src',
  'srcset',
  'poster',
  'data',
  'ping',
  'background',
  'action',
  'formaction',
  'href',
  'xlink:href',
  'attributionsrc',
};

/// Attributes dropped whatever their value.
const _alwaysDropped = <String>{'srcset', 'attributionsrc'};

const _svgNamespace = 'http://www.w3.org/2000/svg';

/// SVG elements for which a `#fragment` href is still a fetch: in an
/// `about:srcdoc` frame it resolves against the app's URL, and these load
/// that URL as an image.
const _fetchesFragment = <String>{'image', 'feimage'};

/// What the URL parser strips from both ends of a value (U+0000..U+0020),
/// and the tab and newlines it removes anywhere. Dart's `trim()` also strips
/// other Unicode whitespace (nbsp), which the URL parser does not, so it must
/// not be used to decide what a URL starts with.
final _urlEdgeSpace = RegExp(r'^[\u0000-\u0020]+|[\u0000-\u0020]+$');
final _urlInnerSpace = RegExp(r'[\t\n\r]');

/// What the static view shows when [sanitizePreviewDocument] cannot reach a
/// stable result: a constant, inert page. Written the way the browser
/// serialises it, so it is itself a fixed point of the sanitizer.
const previewUnavailableDocument =
    '<!doctype html><html><head></head><body>'
    '<p style="font:13px sans-serif;color:#555">'
    'Preview not shown for this code. Press Run to run it in the sandbox.'
    '</p></body></html>';

/// Most parse, clean, serialise passes before giving up.
const _maxSanitizePasses = 4;

/// Anything with `querySelectorAll`: a document or a fragment.
extension type _Queryable(JSObject _) implements JSObject {
  external web.NodeList querySelectorAll(String selectors);
}

void _cleanTree(_Queryable root) {
  final all = root.querySelectorAll('*');
  final elements = <web.Element>[
    for (var i = 0; i < all.length; i++)
      if (all.item(i) != null) all.item(i) as web.Element
  ];
  for (final element in elements) {
    final name = element.localName.toLowerCase();
    if (_removedElements.contains(name)) {
      element.remove();
      continue;
    }
    // Only HTML templates have `content`; SVG and MathML ones do not.
    if (name == 'template' &&
        element.namespaceURI == 'http://www.w3.org/1999/xhtml') {
      _cleanTree(_Queryable((element as web.HTMLTemplateElement).content));
    }
    final isLink = name == 'a' || name == 'area';
    final isSvg = element.namespaceURI == _svgNamespace;
    for (final attribute in element.getAttributeNames().toDart) {
      final key = attribute.toDart.toLowerCase();
      if (!_urlAttributes.contains(key)) continue;
      final isHref = key == 'href' || key == 'xlink:href';
      if (_alwaysDropped.contains(key) ||
          (isHref && (isLink || !isSvg))) {
        element.removeAttribute(attribute.toDart);
        continue;
      }
      final value = (element.getAttribute(attribute.toDart) ?? '')
          .replaceAll(_urlEdgeSpace, '')
          .replaceAll(_urlInnerSpace, '')
          .toLowerCase();
      final fragmentOnly = isHref &&
          value.startsWith('#') &&
          !_fetchesFragment.contains(name);
      if (fragmentOnly || value.startsWith('data:')) continue;
      element.removeAttribute(attribute.toDart);
    }
  }
}

/// One parse, clean, serialise pass over [html].
String _cleanOnce(String html) {
  final doc = web.DOMParser().parseFromString(html.toJS, 'text/html');
  _cleanTree(_Queryable(doc));
  final root = doc.documentElement;
  if (root == null) return '<!doctype html>';
  return '<!doctype html>${(root.outerHTML as JSString).toDart}';
}

/// The static view's document: [code] parsed by the browser's inert HTML
/// parser (no script runs, nothing loads), cleaned of everything that could
/// make a request on its own (see [_removedElements] and [_urlAttributes]),
/// and serialised again. An svg is wrapped in a bare page first. No regex
/// involved: the parser decides what is an element.
///
/// One pass is not enough: serialising and re-parsing can turn text into
/// elements (mutation XSS; for example `<link>` text inside a `<style>` that
/// the first parse saw, and the iframe's own parse then makes live). So the
/// pass repeats on its own output until two consecutive serialisations are
/// identical, which means a fresh parse of the result, cleaned, gives back
/// exactly the result. At most 4 passes; if the text is still changing, or
/// anything throws, the result is [previewUnavailableDocument] (fail closed).
String sanitizePreviewDocument(PreviewKind kind, String code) {
  final wrapped = kind == PreviewKind.svg
      ? '<!doctype html><html><head><style>html,body{margin:0}</style></head>'
          '<body>$code</body></html>'
      : code;
  try {
    var current = _cleanOnce(wrapped);
    for (var pass = 1; pass < _maxSanitizePasses; pass++) {
      final next = _cleanOnce(current);
      if (next == current) return current;
      current = next;
    }
  } catch (_) {
    return previewUnavailableDocument;
  }
  return previewUnavailableDocument;
}

/// Sets up [frame] for [code].
///
/// Static ([scripted] false): `sandbox=""` (no scripts, no automatic
/// features, so no meta refresh), no `src`, the code as `srcdoc`.
/// Scripted: `sandbox="allow-scripts"` and nothing else (never
/// allow-same-origin, allow-top-navigation, allow-popups or allow-forms),
/// `src` the sandbox page.
void configurePreviewFrame(web.HTMLIFrameElement frame,
    {required bool scripted, required PreviewKind kind, required String code}) {
  if (scripted) {
    frame
      ..setAttribute('sandbox', 'allow-scripts')
      ..setAttribute('referrerpolicy', 'no-referrer')
      ..setAttribute('title', 'Code run')
      ..allow = ''
      ..src = _sandboxPage;
  } else {
    frame
      ..setAttribute('sandbox', '')
      ..setAttribute('referrerpolicy', 'no-referrer')
      ..setAttribute('title', 'Code preview')
      ..allow = ''
      ..setAttribute('srcdoc', sanitizePreviewDocument(kind, code));
  }
  frame.style
    ..border = 'none'
    ..width = '100%'
    ..height = '100%'
    ..background = 'white';
}

/// Reads the messages the scripted frame sends, and nothing else.
///
/// A message counts only when its `source` is exactly the frame's window
/// ([frameWindow]) and its data is an object with a known string `type`.
/// The run message is sent once, however often the frame says ready.
/// Heights are clamped to the preview limits and NaN, infinity and
/// non-numbers are dropped; error text is cut to [previewMaxErrorChars] and
/// stripped of control characters. A wheel step (`dy`, positive = down) the
/// frame could not use itself is clamped to +-[previewMaxWheelDelta], and NaN,
/// infinity and non-numbers are dropped.
class PreviewMessageHandler {
  final web.Window? Function() frameWindow;
  final PreviewKind kind;
  final String code;
  final void Function(double height) onSize;
  final void Function(String message) onError;
  final void Function(double dy) onWheel;
  bool _sent = false;

  PreviewMessageHandler(
      {required this.frameWindow,
      required this.kind,
      required this.code,
      required this.onSize,
      required this.onError,
      this.onWheel = _ignoreWheel});

  static void _ignoreWheel(double dy) {}

  void handle(web.MessageEvent event) {
    final window = frameWindow();
    final source = event.source;
    if (window == null || source == null) return;
    if (!(source as JSAny).strictEquals(window).toDart) return;
    final data = event.data;
    if (data == null || !data.isA<JSObject>()) return;
    final message = _FrameMessage(data as JSObject);
    final type = message.type;
    if (type == null || !type.isA<JSString>()) return;
    switch ((type as JSString).toDart) {
      case _typeReady:
        if (_sent) return;
        _sent = true;
        previewPostMessage(
            window,
            <String, String>{
              'type': 'sonder-preview-run',
              'lang': kind.lang,
              'code': code,
            }.jsify());
      case _typeSize:
        final value = message.height;
        if (value == null || !value.isA<JSNumber>()) return;
        final px = (value as JSNumber).toDartDouble;
        if (px.isNaN || px.isInfinite) return;
        onSize(px.clamp(previewMinHeight, previewMaxHeight).toDouble());
      case _typeError:
        final value = message.message;
        if (value == null || !value.isA<JSString>()) return;
        var text = (value as JSString)
            .toDart
            .replaceAll(RegExp(r'[\u0000-\u001f\u007f]+'), ' ')
            .trim();
        if (text.length > previewMaxErrorChars) {
          text = '${text.substring(0, previewMaxErrorChars)}…';
        }
        onError(text.isEmpty ? 'Error' : text);
      case _typeWheel:
        final value = message.dy;
        if (value == null || !value.isA<JSNumber>()) return;
        final dy = (value as JSNumber).toDartDouble;
        if (dy.isNaN || dy.isInfinite || dy == 0) return;
        onWheel(
            dy.clamp(-previewMaxWheelDelta, previewMaxWheelDelta).toDouble());
    }
  }
}

/// Turns the frame's stream of size reports into height changes: a change
/// under [previewSizeHysteresis] is ignored, the first one applies at once,
/// and later ones wait for [previewSizeInterval] (the last report wins).
class PreviewHeightGate {
  final void Function(double height) apply;
  double _height;
  double _pending;
  Timer? _timer;

  PreviewHeightGate({required double initial, required this.apply})
      : _height = initial,
        _pending = initial;

  double get height => _height;

  void report(double height) {
    _pending = height;
    if (_timer == null) _step();
  }

  void _step() {
    if ((_pending - _height).abs() >= previewSizeHysteresis) {
      _height = _pending;
      apply(_height);
    }
    _timer = Timer(previewSizeInterval, () {
      _timer = null;
      if ((_pending - _height).abs() >= previewSizeHysteresis) _step();
    });
  }

  void dispose() {
    _timer?.cancel();
    _timer = null;
  }
}

/// The chip under a failed run. The text comes from the page, so it carries
/// a fixed prefix and neutral colours and cannot pass for an app alert.
class PreviewErrorChip extends StatelessWidget {
  final String message;
  const PreviewErrorChip({super.key, required this.message});

  @override
  Widget build(BuildContext context) {
    final tokens = SonderTokens.of(context);
    return Container(
      key: const Key('code-preview-error'),
      padding: const EdgeInsets.symmetric(
          horizontal: SonderSpace.lg, vertical: SonderSpace.xs),
      color: tokens.sunken,
      child: Text('Preview error: $message',
          maxLines: 2,
          overflow: TextOverflow.ellipsis,
          style: tokens.mono(12, color: tokens.text2)),
    );
  }
}

/// Shows [code] either as the **static view** ([scripted] false: an iframe
/// with `sandbox=""` and `srcdoc`: no scripts, no automatic features, no
/// listener, and the app's CSP blocks every fetch) or as the **scripted
/// run** ([scripted] true: `sandbox="allow-scripts"` on the sandbox page,
/// opaque origin: no cookies, storage or app token, and no access to this
/// document). One widget state = one iframe = one run; give a new key to run
/// again.
class PreviewFrame extends StatefulWidget {
  final PreviewKind kind;
  final String code;
  final bool scripted;

  /// Height of the static view.
  final double staticHeight;

  const PreviewFrame(
      {super.key,
      required this.kind,
      required this.code,
      this.scripted = false,
      this.staticHeight = previewStaticHeight});

  @override
  State<PreviewFrame> createState() => _PreviewFrameState();
}

/// Now, for the quiet window after user input. Replaceable so tests can use a
/// fake clock.
@visibleForTesting
DateTime Function() previewNow = DateTime.now;

/// How long forwarded steps are dropped after Flutter last saw the user's own
/// pointer activity (down, move, wheel).
const previewUserInputQuiet = Duration(milliseconds: 400);

DateTime? _lastUserInput;
int _userInputTrackers = 0;

void _noteUserPointer(PointerEvent event) {
  _lastUserInput = previewNow();
}

/// Starts noting the time of every pointer event Flutter dispatches (taps,
/// drags, hover moves and wheel signals anywhere in the app), and returns the
/// function that stops it. A frame under the pointer gets no events in
/// Flutter, so only the user's own input on the rest of the chat counts. While
/// any is tracked, [scrollPreviewParent] ignores steps for
/// [previewUserInputQuiet] after the last event: the user's own wheel, drag or
/// "Latest" animation wins over a page that keeps posting steps.
@visibleForTesting
VoidCallback trackPreviewUserInput() {
  if (_userInputTrackers++ == 0) {
    GestureBinding.instance.pointerRouter.addGlobalRoute(_noteUserPointer);
  }
  var released = false;
  return () {
    if (released) return;
    released = true;
    if (--_userInputTrackers == 0) {
      GestureBinding.instance.pointerRouter
          .removeGlobalRoute(_noteUserPointer);
      _lastUserInput = null;
    }
  };
}

/// Scrolls the nearest vertical [Scrollable] above [frameContext] (the chat
/// in the main transcript, or the agent and work-run lists) by [dy] pixels
/// (positive = down) when the scripted frame has hit the end of its own
/// scroll: the wheel over an iframe never reaches Flutter, so without this the
/// chat stops scrolling while the pointer is over a tall frame. Returns
/// whether it scrolled.
///
/// Only a frame that is really on screen may do this: a hidden run that is
/// kept alive must not be able to hold the chat in place (each
/// `pointerScroll` stops the user's own scroll or animation). So the frame's
/// box must be laid out, must not be a kept-alive (off-stage) child of its
/// list, and must overlap the scrollable's viewport. A zero step is ignored,
/// and the scrollable's physics must accept user scrolling, as for a real
/// wheel, and the user must not have used the chat's own pointer input in the
/// last [previewUserInputQuiet]. `pointerScroll` clamps to the extents and sends the scroll
/// notifications, so the transcript's "Latest" logic sees an upward scroll.
@visibleForTesting
bool scrollPreviewParent(BuildContext frameContext, double dy) {
  if (dy == 0 || dy.isNaN) return false;
  final last = _lastUserInput;
  if (last != null && previewNow().difference(last) < previewUserInputQuiet) {
    return false;
  }
  final scrollable = Scrollable.maybeOf(frameContext, axis: Axis.vertical);
  final position = scrollable?.position;
  if (scrollable == null || position == null || !position.hasPixels) {
    return false;
  }
  if (!position.physics.shouldAcceptUserOffset(position)) return false;
  final box = frameContext.findRenderObject();
  final viewport = scrollable.context.findRenderObject();
  if (box is! RenderBox || !box.attached || !box.hasSize) return false;
  if (viewport is! RenderBox || !viewport.attached || !viewport.hasSize) {
    return false;
  }
  for (RenderObject? node = box; node != null; node = node.parent) {
    final data = node.parentData;
    if (data is SliverMultiBoxAdaptorParentData && data.keptAlive) {
      return false;
    }
  }
  final frameRect = box.localToGlobal(Offset.zero) & box.size;
  final viewRect = viewport.localToGlobal(Offset.zero) & viewport.size;
  if (!frameRect.overlaps(viewRect)) return false;
  position.pointerScroll(
      axisDirectionIsReversed(position.axisDirection) ? -dy : dy);
  return true;
}

class _PreviewFrameState extends State<PreviewFrame>
    with AutomaticKeepAliveClientMixin {
  web.HTMLIFrameElement? _frame;
  JSFunction? _listener;
  VoidCallback? _releaseInput;
  late final PreviewHeightGate _gate = PreviewHeightGate(
      initial: 220,
      apply: (height) {
        if (mounted) setState(() => _height = height);
      });
  double _height = 220;
  String? _error;

  /// A scripted run stays alive while it scrolls out of a lazy list. Without
  /// this the list disposes the whole item once it leaves the cache extent;
  /// the run state (`_scripted`, in the code block's state in the same item)
  /// is lost, so scrolling back showed the static view and the run was gone
  /// (for Python, the downloaded runtime and the output with it). The
  /// keep-alive request reaches the list's own `AutomaticKeepAlive` around the
  /// item. The static view is cheap to rebuild and is not kept.
  @override
  bool get wantKeepAlive => widget.scripted;

  @override
  void initState() {
    super.initState();
    if (widget.scripted) {
      _releaseInput = trackPreviewUserInput();
      final handler = PreviewMessageHandler(
        frameWindow: () => _frame?.contentWindow,
        kind: widget.kind,
        code: widget.code,
        onSize: _gate.report,
        onError: (text) {
          if (mounted) setState(() => _error = text);
        },
        onWheel: _scrollParent,
      );
      _listener = handler.handle.toJS;
      web.window.addEventListener('message', _listener!);
    }
  }

  void _scrollParent(double dy) {
    if (!mounted) return;
    scrollPreviewParent(context, dy);
  }

  void _onFrameCreated(Object element) {
    final frame = element as web.HTMLIFrameElement;
    configurePreviewFrame(frame,
        scripted: widget.scripted, kind: widget.kind, code: widget.code);
    _frame = frame;
  }

  @override
  void dispose() {
    _gate.dispose();
    _releaseInput?.call();
    final listener = _listener;
    if (listener != null) web.window.removeEventListener('message', listener);
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    super.build(context);
    final height = widget.scripted ? _height : widget.staticHeight;
    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      mainAxisSize: MainAxisSize.min,
      children: [
        SizedBox(
          key: const Key('code-preview-frame'),
          height: height,
          child: HtmlElementView.fromTagName(
              tagName: 'iframe', onElementCreated: _onFrameCreated),
        ),
        if (_error != null) PreviewErrorChip(message: _error!),
      ],
    );
  }
}
