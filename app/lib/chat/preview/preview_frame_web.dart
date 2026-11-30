import 'dart:async';
import 'dart:js_interop';

import 'package:flutter/material.dart';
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

extension type _FrameMessage(JSObject _) implements JSObject {
  external JSAny? get type;
  external JSAny? get height;
  external JSAny? get message;
}

/// Sends [message] to the preview frame's [target] window. The frame's origin
/// is opaque, so `'*'` is the only target origin that reaches it; the payload
/// is only the block's own code. Replaceable so tests can record what is
/// sent (a sandboxed frame cannot be listened on from outside).
void Function(web.Window target, JSAny? message) previewPostMessage =
    (target, message) => target.postMessage(message, '*'.toJS);

/// The static view's document. An svg is wrapped in a bare page.
String previewStaticDocument(PreviewKind kind, String code) =>
    kind == PreviewKind.svg
        ? '<!doctype html><html><head><meta charset="utf-8">'
            '<style>html,body{margin:0}</style></head><body>$code</body></html>'
        : code;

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
      ..setAttribute('srcdoc', previewStaticDocument(kind, code));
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
/// stripped of control characters.
class PreviewMessageHandler {
  final web.Window? Function() frameWindow;
  final PreviewKind kind;
  final String code;
  final void Function(double height) onSize;
  final void Function(String message) onError;
  bool _sent = false;

  PreviewMessageHandler(
      {required this.frameWindow,
      required this.kind,
      required this.code,
      required this.onSize,
      required this.onError});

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

class _PreviewFrameState extends State<PreviewFrame> {
  web.HTMLIFrameElement? _frame;
  JSFunction? _listener;
  late final PreviewHeightGate _gate = PreviewHeightGate(
      initial: 220,
      apply: (height) {
        if (mounted) setState(() => _height = height);
      });
  double _height = 220;
  String? _error;

  @override
  void initState() {
    super.initState();
    if (widget.scripted) {
      final handler = PreviewMessageHandler(
        frameWindow: () => _frame?.contentWindow,
        kind: widget.kind,
        code: widget.code,
        onSize: _gate.report,
        onError: (text) {
          if (mounted) setState(() => _error = text);
        },
      );
      _listener = handler.handle.toJS;
      web.window.addEventListener('message', _listener!);
    }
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
    final listener = _listener;
    if (listener != null) web.window.removeEventListener('message', listener);
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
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
