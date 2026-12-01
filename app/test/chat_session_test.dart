import 'package:flutter_test/flutter_test.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:sonder_runtime/account_session.dart';
import 'package:sonder_runtime/chat/backend.dart';
import 'package:sonder_runtime/settings.dart';
import 'package:sonder_runtime/shell/chat_session.dart';

import 'chat_fakes.dart';

void main() {
  setUp(() {
    SharedPreferences.setMockInitialValues(<String, Object>{});
    Settings.testingCredentialStore = null;
  });

  test('syncSettings preserves production ChatBackend when identity is unchanged',
      () {
    final initial = Settings(
      serverUrl: 'http://127.0.0.1:11435',
      apiKey: 'test-key-1',
      model: 'sonder',
      temperature: 0.7,
    );
    final session = ChatSession(settings: initial);
    final originalApi = session.api;
    final originalBackend = session.chat.backend;
    expect(originalBackend, isA<SonderApiChatBackend>());
    expect(session.identityGeneration, 0);

    // Edit non-identity settings (model pill, temperature, effort, persona).
    final edited = initial.copyWith(
      model: 'code',
      temperature: 0.2,
      reasoningEffort: 'high',
      persona: 'concise',
      executionMode: 'ensemble',
      contextSize: '16384',
    );
    session.syncSettings(edited);

    expect(identical(session.api, originalApi), isTrue);
    expect(identical(session.chat.backend, originalBackend), isTrue);
    expect(session.identityGeneration, 0);
    expect(session.chat.model, 'code');
    expect(session.chat.temperature, 0.2);
    expect(session.chat.reasoningEffort, 'high');
    expect(session.chat.persona, 'concise');
    expect(session.chat.executionMode, 'ensemble');
    expect(session.chat.contextSize, '16384');

    session.dispose();
  });

  test('syncSettings only rebuilds backendFactory when identity changes', () {
    var factoryCalls = 0;
    final initial = Settings(
      serverUrl: 'http://127.0.0.1:11435',
      apiKey: 'test-key-1',
      model: 'sonder',
    );
    final session = ChatSession(
      settings: initial,
      backendFactory: (s) {
        factoryCalls++;
        return FakeChatBackend(serverUrl: s.serverUrl);
      },
    );
    expect(factoryCalls, 1);
    final originalApi = session.api;
    final originalBackend = session.chat.backend;

    session.syncSettings(initial.copyWith(model: 'fast', temperature: 0.4));
    expect(factoryCalls, 1);
    expect(identical(session.api, originalApi), isTrue);
    expect(identical(session.chat.backend, originalBackend), isTrue);
    expect(session.identityGeneration, 0);

    final changedServer =
        initial.copyWith(serverUrl: 'http://127.0.0.1:11436');
    session.syncSettings(changedServer);
    expect(factoryCalls, 2);
    expect(identical(session.api, originalApi), isFalse);
    expect(identical(session.chat.backend, originalBackend), isFalse);
    expect(session.identityGeneration, 1);

    final backendAfterServer = session.chat.backend;
    final changedKey = changedServer.copyWith(apiKey: 'test-key-2');
    session.syncSettings(changedKey);
    expect(factoryCalls, 3);
    expect(identical(session.chat.backend, backendAfterServer), isFalse);
    expect(session.identityGeneration, 2);

    final backendAfterKey = session.chat.backend;
    final changedAccount = changedKey.copyWith(
      accountSession: AccountSession(
        token: 'acct-tok-1',
        origin: 'http://127.0.0.1:11436',
      ),
    );
    session.syncSettings(changedAccount);
    expect(factoryCalls, 4);
    expect(identical(session.chat.backend, backendAfterKey), isFalse);
    expect(session.identityGeneration, 3);

    session.dispose();
  });
}
