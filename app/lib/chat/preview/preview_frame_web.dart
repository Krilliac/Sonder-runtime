import 'dart:js_interop';
import 'dart:ui_web' as ui_web;

import 'package:flutter/material.dart';
import 'package:web/web.dart' as web;

import '../../theme.dart';
import 'previewable.dart';

/// The page that runs the code. Relative to the app's `<base href="/app/">`;
/// the server gives it its own headers (CSP `sandbox allow-scripts`).
const _sandboxPage = 'preview/sandbox.html';

/// Frame height limits, logical pixels.
const double previewMinHeight = 120;
const double previewMaxHeight = 720;

/// Longest error text shown from the frame.
const _maxErrorChars = 200;

/// What the frame may send. Only these `type` values are read at all.
const _typeReady = 'sonder-preview-ready';
const _typeSize = 'sonder-preview-size';
const _typeError = 'sonder-preview-error';

extension type _FrameMessage(JSObject _) implements JSObject {
  external JSAny? get type;
  external JSAny? get height;
  external JSAny? get message;
}

int _nextViewId = 0;

/// Runs [code] in a sandboxed iframe (`sandbox="allow-scripts"` only, so the
/// page has an opaque origin: no cookies, storage or app token, and no
/// access to this document). One widget state = one iframe = one run; give a
/// new key to run again.
class PreviewFrame extends StatefulWidget {
  final PreviewKind kind;
  final String code;
  const PreviewFrame({super.key, required this.kind, required this.code});

  @override
  State<PreviewFrame> createState() => _PreviewFrameState();
}

class _PreviewFrameState extends State<PreviewFrame> {
  late final String _viewType = 'sonder-preview-frame-${_nextViewId++}';
  late final web.HTMLIFrameElement _frame;
  late final JSFunction _listener;
  double _height = 220;
  String? _error;
  bool _sent = false;

  @override
  void initState() {
    super.initState();
    _frame = web.HTMLIFrameElement()
      ..setAttribute('sandbox', 'allow-scripts')
      ..setAttribute('referrerpolicy', 'no-referrer')
      ..setAttribute('loading', 'lazy')
      ..setAttribute('title', 'Code preview')
      ..allow = ''
      ..src = _sandboxPage;
    _frame.style
      ..border = 'none'
      ..width = '100%'
      ..height = '100%';
    ui_web.platformViewRegistry
        .registerViewFactory(_viewType, (int _) => _frame);
    _listener = _onMessage.toJS;
    web.window.addEventListener('message', _listener);
  }

  void _onMessage(web.MessageEvent event) {
    // Only the frame this widget created: identity of its window.
    final window = _frame.contentWindow;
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
        // The frame's origin is opaque, so '*' is the only target that
        // reaches it; the payload is this block's own code.
        if (_sent) return;
        _sent = true;
        window.postMessage(
            <String, String>{
              'type': 'sonder-preview-run',
              'lang': widget.kind.lang,
              'code': widget.code,
            }.jsify(),
            '*'.toJS);
      case _typeSize:
        final value = message.height;
        if (value == null || !value.isA<JSNumber>()) return;
        final px = (value as JSNumber).toDartDouble;
        if (px.isNaN || px.isInfinite) return;
        final clamped = px.clamp(previewMinHeight, previewMaxHeight).toDouble();
        if (mounted && clamped != _height) setState(() => _height = clamped);
      case _typeError:
        final value = message.message;
        if (value == null || !value.isA<JSString>()) return;
        var text = (value as JSString)
            .toDart
            .replaceAll(RegExp(r'[\u0000-\u001f\u007f]+'), ' ')
            .trim();
        if (text.length > _maxErrorChars) {
          text = '${text.substring(0, _maxErrorChars)}…';
        }
        if (mounted) setState(() => _error = text.isEmpty ? 'Error' : text);
    }
  }

  @override
  void dispose() {
    web.window.removeEventListener('message', _listener);
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final tokens = SonderTokens.of(context);
    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      mainAxisSize: MainAxisSize.min,
      children: [
        SizedBox(
          key: const Key('code-preview-frame'),
          height: _height,
          child: HtmlElementView(viewType: _viewType),
        ),
        if (_error != null)
          Container(
            key: const Key('code-preview-error'),
            padding: const EdgeInsets.symmetric(
                horizontal: SonderSpace.lg, vertical: SonderSpace.xs),
            color: tokens.sunken,
            child: Text(_error!,
                maxLines: 2,
                overflow: TextOverflow.ellipsis,
                style: tokens.mono(12, color: tokens.danger)),
          ),
      ],
    );
  }
}
