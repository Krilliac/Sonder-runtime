/// Which fenced code blocks the chat can run live, and the language name the
/// sandbox page expects for each.
library;

/// What a previewable block is rendered as. [lang] is the exact string sent
/// to the sandbox page in `sonder-preview-run`.
enum PreviewKind {
  html('html'),
  svg('svg'),
  js('js'),
  python('python');

  final String lang;
  const PreviewKind(this.lang);

  /// html and svg have a static view (no scripts run; the code is sanitized
  /// first, since link hints can still fetch from a sandbox="" frame; links
  /// are inert) that needs no click. Running scripts, for every kind, takes a click on
  /// Run; js and python have no static view.
  bool get hasStaticView => this == html || this == svg;
}

final _scriptMarkers =
    RegExp(r'<script|\bon\w+\s*=|javascript:', caseSensitive: false);

/// Whether [code] contains anything a script run would execute (a script
/// element, an event-handler attribute, a `javascript:` URL), so the static
/// view looks different from the running one.
bool codeHasScripts(String code) => _scriptMarkers.hasMatch(code);

/// The preview kind of a block, or null when it has none.
PreviewKind? previewKindOf(String? language, String code) {
  final lang = (language ?? '').trim().toLowerCase();
  final head = code.trimLeft().toLowerCase();
  switch (lang) {
    case 'html':
    case 'htm':
    case 'xhtml':
      return PreviewKind.html;
    case 'svg':
      return PreviewKind.svg;
    case 'xml':
      return head.startsWith('<svg') ? PreviewKind.svg : null;
    case 'js':
    case 'javascript':
    case 'mjs':
      return PreviewKind.js;
    case 'py':
    case 'python':
    case 'python3':
      return PreviewKind.python;
    case '':
      if (head.startsWith('<!doctype html') || head.startsWith('<html')) {
        return PreviewKind.html;
      }
      if (head.startsWith('<svg')) return PreviewKind.svg;
      return null;
    default:
      return null;
  }
}
