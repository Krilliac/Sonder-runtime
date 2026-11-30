import 'package:flutter/material.dart';

import '../../theme.dart';
import 'previewable.dart';

/// Non-web builds never execute model-written code: they show a note.
class PreviewFrame extends StatelessWidget {
  final PreviewKind kind;
  final String code;
  const PreviewFrame({super.key, required this.kind, required this.code});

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
