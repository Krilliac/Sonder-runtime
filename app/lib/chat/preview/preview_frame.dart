/// The live-preview surface: a sandboxed iframe on web, a short note
/// elsewhere. Both export the same `PreviewFrame`.
library;

export 'preview_frame_stub.dart'
    if (dart.library.js_interop) 'preview_frame_web.dart';
