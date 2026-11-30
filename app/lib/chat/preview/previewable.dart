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

  /// html and svg show their result on their own once the answer is final;
  /// js and python wait for the person to press Run (Python downloads
  /// Pyodide on first use).
  bool get autoShow => this == html || this == svg;
}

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
