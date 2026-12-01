// Browser/JS probe: dart compile js -O2 test/agent_command_id_web.dart -o probe.js
// Runs in a browser (writes PASS into document.body) or Node (prints PASS).
import 'dart:js_interop';
import 'package:sonder_runtime/agent_command_id.dart';

@JS('globalThis.document')
external JSObject? get _document;

@JS('document.body.textContent')
external set resultText(String text);

void main() {
  final seen = <String>{};
  final pattern = RegExp(r'^ui-[0-9a-f]{32}$');
  for (var i = 0; i < 1000; i++) {
    final id = newAgentCommandId();
    if (!pattern.hasMatch(id) || !seen.add(id)) {
      throw StateError('Invalid or duplicate command identity');
    }
  }
  const message =
      'PASS: 1000 web command identities generated without errors.';
  if (_document != null) {
    resultText = message;
  }
  print(message);
}
