import 'package:flutter/material.dart';

import '../../theme.dart';
import 'previewable.dart';

/// Height of the static (script-free) view; the caller may pass a taller one.
const double previewStaticHeight = 360;
const double previewStaticHeightExpanded = 720;

/// Non-web builds never execute or render model-written code: they show a
/// note. The widget keeps what it was given ([kind], [code], [scripted]) so
/// tests can check that the right code reached it.
class PreviewFrame extends StatelessWidget {
  final PreviewKind kind;
  final String code;

  /// true: the scripted sandbox page; false: the static, script-free view.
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
  Widget build(BuildContext context) {
    final tokens = SonderTokens.of(context);
    return Container(
      key: const Key('code-preview-unavailable'),
      padding: const EdgeInsets.symmetric(
          horizontal: SonderSpace.lg, vertical: SonderSpace.md),
      alignment: Alignment.centerLeft,
      child: Text('Live preview runs in the web app',
          style: Theme.of(context)
              .textTheme
              .bodySmall
              ?.copyWith(color: tokens.muted)),
    );
  }
}
