/// Top-k sampling as Settings edits it: Auto (null, the model/backend
/// default) or an integer from 1 to 200, with a slider.
library;

import 'package:flutter/material.dart';

import '../theme.dart';

const topKMin = 1;
const topKMax = 200;

/// Slider steps: one per integer from 1 to 200.
const topKDivisions = topKMax - topKMin;

/// Where the slider starts when Auto is turned off.
const topKStart = 40;

/// [value] clamped to 1..200; null (Auto) stays null.
int? normalizeTopK(int? value) {
  if (value == null) return null;
  return value.clamp(topKMin, topKMax);
}

/// The stored text as a top-k; missing or garbled text is Auto (null).
/// Only whole numbers parse; "40.5" is garbled.
int? parseTopK(String? text) {
  if (text == null) return null;
  return normalizeTopK(int.tryParse(text.trim()));
}

/// "40", or "auto".
String topKLabel(int? value) => value == null ? 'auto' : '$value';

/// The slider half of the top-k control. With [value] null (Auto) the
/// slider is disabled and the label says "auto".
class TopKSlider extends StatelessWidget {
  final int? value;
  final ValueChanged<int> onChanged;

  const TopKSlider({
    super.key,
    required this.value,
    required this.onChanged,
  });

  @override
  Widget build(BuildContext context) {
    final colors = SonderTokens.of(context);
    final current = value;
    return Row(children: [
      Expanded(
        child: Semantics(
          container: true,
          label: 'Top-k',
          child: Slider(
            key: const Key('settings-top-k-slider'),
            value: (current ?? topKStart).toDouble(),
            min: topKMin.toDouble(),
            max: topKMax.toDouble(),
            divisions: topKDivisions,
            semanticFormatterCallback: (v) => topKLabel(v.round()),
            onChanged: current == null
                ? null
                : (v) => onChanged(normalizeTopK(v.round())!),
          ),
        ),
      ),
      SizedBox(
        width: 48,
        child: Text(
          topKLabel(current),
          key: const Key('settings-top-k-value'),
          textAlign: TextAlign.end,
          style: colors.mono(11,
              color: current == null ? colors.muted : colors.accentText,
              weight: FontWeight.w400),
        ),
      ),
    ]);
  }
}
