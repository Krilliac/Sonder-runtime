import 'package:flutter/material.dart';

import 'theme.dart';
import 'ui/status_vocab.dart';

/// Shared safety vocabulary for command and autonomy surfaces.
///
/// These helpers deliberately return a neutral theme outline for values the
/// server has not published. Unknown policy must never inherit the meaning of
/// a known safe or permissive value. Every colour here is paired with a
/// label or a glyph by its callers, so meaning is never carried by colour
/// alone.
Color riskColor(ColorScheme scheme, String risk) {
  final tokens = scheme.brightness == Brightness.dark
      ? SonderTokens.dark
      : SonderTokens.light;
  switch (risk) {
    case 'safe':
      return tokens.ok;
    case 'ask':
      return tokens.warn;
    case 'mutation':
      return tokens.mutation;
    case 'execution':
      return tokens.execution;
    case 'dangerous':
      return tokens.danger;
    case 'unclassified':
      return tokens.muted;
    default:
      return scheme.outline;
  }
}

/// One word for a command risk band, to sit beside its colour dot so the
/// meaning never rests on colour alone. [riskLabel] is the long form.
String riskWord(String risk) {
  switch (risk) {
    case 'safe':
      return 'Safe';
    case 'ask':
      return 'Ask';
    case 'mutation':
      return 'Changes';
    case 'execution':
      return 'Runs';
    case 'dangerous':
      return 'Dangerous';
    case 'unclassified':
      return 'Unclassified';
    default:
      return 'Unknown';
  }
}

/// Human wording for a command risk band, suitable for tooltips and semantics.
String riskLabel(String risk) {
  switch (risk) {
    case 'safe':
      return 'Safe — read only';
    case 'ask':
      return 'Acts beyond a read — prompts depend on the mode';
    case 'mutation':
      return 'Changes files or state';
    case 'execution':
      return 'Runs a program on the host';
    case 'dangerous':
      return 'Dangerous — destructive';
    case 'unclassified':
      return 'Unclassified — refused until policy is defined';
    default:
      return 'Risk not published';
  }
}

/// The tone of an autonomy mode: the dot or word beside its label, never a
/// fill behind white text. It follows the REPL's `mode_roles` through
/// [modeStyle] (lib/ui/status_vocab.dart): plan muted, manual text,
/// acceptEdits warn, auto warn (drawn strong by callers that show the word;
/// see [permissionModeIsStrong]). Unknown modes remain neutral rather than
/// borrowing another meaning.
Color permissionModeColor(ColorScheme scheme, String mode) {
  final tokens = scheme.brightness == Brightness.dark
      ? SonderTokens.dark
      : SonderTokens.light;
  if (modeRank(mode) < 0) return scheme.outline;
  return modeStyle(mode).color(tokens);
}

/// Whether the mode word is drawn in the strong weight (auto).
bool permissionModeIsStrong(String mode) => modeStyle(mode).strong;

/// A glyph per autonomy mode so meaning is never carried by color alone.
IconData permissionModeIcon(String mode) {
  switch (mode) {
    case 'plan':
      return Icons.visibility_outlined;
    case 'manual':
      return Icons.pan_tool_outlined;
    case 'acceptEdits':
      return Icons.edit_outlined;
    case 'auto':
      return Icons.fast_forward_outlined;
    case 'bypass':
      return Icons.gpp_maybe_outlined;
    default:
      return Icons.help_outline;
  }
}
