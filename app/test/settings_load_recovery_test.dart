import 'dart:convert';

import 'package:flutter_test/flutter_test.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:sonder_runtime/account_session.dart';
import 'package:sonder_runtime/api/transport.dart' show CleartextKeyPolicy;
import 'package:sonder_runtime/settings.dart';

/// What a real install holds: the values a careless full save would lose.
Map<String, Object> _stored() => <String, Object>{
      'sonder_server_url': 'https://home.example',
      'sonder_connection_profiles': jsonEncode([
        {'name': 'Home PC', 'url': 'https://home.example'},
        {'name': 'Laptop', 'url': 'https://laptop.example'},
      ]),
      'sonder_cleartext_key_hosts': <String>['pc.local:11435'],
      'sonder_launcher_url': 'https://home.example:11436',
      'sonder_theme_mode': 'light',
      'sonder_reading_width': 'wide',
    };

/// A keyring whose delete fails for one key.
class _FailingDelete implements CredentialStore {
  _FailingDelete({required this.failOn});

  final String failOn;
  final values = <String, String>{};

  @override
  Future<String?> read(String key) async => values[key];

  @override
  Future<void> write(String key, String value) async => values[key] = value;

  @override
  Future<void> delete(String key) async {
    if (key == failOn) throw StateError('keyring down');
    values.remove(key);
  }
}

void main() {
  setUp(Settings.debugResetLoadState);
  tearDown(() {
    Settings.debugResetLoadState();
    CleartextKeyPolicy.allowOnly(const <String>[]);
  });

  test('one corrupt key falls back alone; a later full save keeps the rest',
      () async {
    SharedPreferences.setMockInitialValues({
      ..._stored(),
      // A string preference holding a number: reading it throws.
      'sonder_model': 12345,
    });

    final settings = await Settings.load();

    expect(Settings.loadFailed, isFalse);
    expect(Settings.unreadableKeys, ['sonder_model']);
    expect(Settings.unreadableLabels, ['Model']);
    expect(settings.model, Settings.defaultModel);
    expect(settings.serverUrl, 'https://home.example');
    expect(settings.connectionProfiles.map((p) => p.name),
        ['Home PC', 'Laptop']);
    expect(settings.cleartextKeyHosts, ['pc.local:11435']);
    expect(settings.launcherUrl, 'https://home.example:11436');
    expect(settings.themeMode, 'light');
    expect(settings.readingWidth, 'wide');

    // What Chat does when the effort menu changes: a full save.
    settings.reasoningEffort = 'high';
    final result = await settings.save();
    expect(result.blocked, isFalse);

    final p = await SharedPreferences.getInstance();
    expect(p.getString('sonder_reasoning_effort'), 'high');
    expect(p.getString('sonder_server_url'), 'https://home.example');
    expect(
      (jsonDecode(p.getString('sonder_connection_profiles')!) as List)
          .map((e) => (e as Map)['url']),
      ['https://home.example', 'https://laptop.example'],
    );
    expect(p.getStringList('sonder_cleartext_key_hosts'), ['pc.local:11435']);
    expect(p.getString('sonder_launcher_url'), 'https://home.example:11436');
    expect(p.getString('sonder_theme_mode'), 'light');
    expect(p.getString('sonder_reading_width'), 'wide');
  });

  test('every kind of stored value is read on its own', () async {
    SharedPreferences.setMockInitialValues({
      ..._stored(),
      'sonder_server_url': 7,
      'sonder_connection_profiles': '{"not":"a list"}',
      'sonder_cleartext_key_hosts': 'pc.local:11435',
      'sonder_allow_hosted': 'yes',
      'sonder_text_scale': 'big',
      'sonder_theme_mode': 3,
    });

    final settings = await Settings.load();

    expect(Settings.unreadableKeys.toSet(), {
      'sonder_server_url',
      'sonder_connection_profiles',
      'sonder_cleartext_key_hosts',
      'sonder_allow_hosted',
      'sonder_text_scale',
      'sonder_theme_mode',
    });
    expect(settings.serverUrl, Settings.defaultServerUrl);
    expect(settings.connectionProfiles, isEmpty);
    expect(settings.cleartextKeyHosts, isEmpty);
    expect(settings.allowHosted, isFalse);
    expect(settings.textScale, Settings.defaultTextScale);
    expect(settings.themeMode, Settings.defaultThemeMode);
    // The readable ones are untouched by their neighbours.
    expect(settings.launcherUrl, 'https://home.example:11436');
    expect(settings.readingWidth, 'wide');
    // A server setting is among them: no local server on a guess.
    expect(Settings.localServerSettingsUnreadable, isTrue);
  });

  test('resetUnreadable removes only the damaged values', () async {
    SharedPreferences.setMockInitialValues({
      ..._stored(),
      'sonder_model': 12345,
    });
    await Settings.load();

    await Settings.resetUnreadable();

    final p = await SharedPreferences.getInstance();
    expect(p.containsKey('sonder_model'), isFalse);
    expect(p.getString('sonder_server_url'), 'https://home.example');
    expect(Settings.unreadableKeys, isEmpty);
    await Settings.load();
    expect(Settings.unreadableKeys, isEmpty);
  });

  test('after a failed load a full save writes nothing', () async {
    SharedPreferences.setMockInitialValues(_stored());
    // What main.dart does when Settings.load() throws.
    Settings.markLoadFailed();
    final defaults = Settings.defaults()..reasoningEffort = 'high';

    final result = await defaults.save();

    expect(result.blocked, isTrue);
    expect(result.warning, Settings.saveBlockedMessage);
    final p = await SharedPreferences.getInstance();
    expect(p.getString('sonder_server_url'), 'https://home.example');
    expect(p.containsKey('sonder_reasoning_effort'), isFalse);
    expect(p.getStringList('sonder_cleartext_key_hosts'), ['pc.local:11435']);
    expect(p.getString('sonder_connection_profiles'), contains('Laptop'));

    // The profile list in memory is empty, so it must not be written either.
    await expectLater(
      Settings.saveConnectionProfiles(const [
        ConnectionProfile(name: 'New', url: 'https://new.example'),
      ]),
      throwsStateError,
    );
    expect(p.getString('sonder_connection_profiles'), contains('Laptop'));

    // A load that succeeds lifts the block.
    final loaded = await Settings.load();
    expect(Settings.loadFailed, isFalse);
    loaded.reasoningEffort = 'low';
    expect((await loaded.save()).blocked, isFalse);
    expect(p.getString('sonder_reasoning_effort'), 'low');
    expect(p.getString('sonder_server_url'), 'https://home.example');
  });

  test(
      'a damaged value is left as stored by a later full save, until a '
      'value is chosen for it', () async {
    // One stray character after an otherwise good profile list.
    const damaged = '[{"name":"Home PC","url":"https://home.example"}]x';
    SharedPreferences.setMockInitialValues({
      ..._stored(),
      'sonder_connection_profiles': damaged,
      'sonder_model': 12345,
    });

    final settings = await Settings.load();
    expect(Settings.unreadableKeys.toSet(),
        {'sonder_connection_profiles', 'sonder_model'});
    expect(settings.connectionProfiles, isEmpty);

    // What Chat does when the effort menu changes: a silent full save.
    settings.reasoningEffort = 'high';
    expect((await settings.save()).blocked, isFalse);

    final p = await SharedPreferences.getInstance();
    expect(p.getString('sonder_reasoning_effort'), 'high');
    // Neither damaged value was replaced by its default.
    expect(p.getString('sonder_connection_profiles'), damaged);
    expect(p.get('sonder_model'), 12345);
    expect(Settings.unreadableKeys.toSet(),
        {'sonder_connection_profiles', 'sonder_model'});

    // Choosing a model is a decision about that key: it is written, and no
    // longer reported. The profile list is still left alone.
    settings.model = 'sonder-large';
    await settings.save();
    expect(p.getString('sonder_model'), 'sonder-large');
    expect(p.getString('sonder_connection_profiles'), damaged);
    expect(Settings.unreadableKeys, ['sonder_connection_profiles']);

    // Saving a profile is a decision about the list.
    await Settings.saveConnectionProfiles(const [
      ConnectionProfile(name: 'New', url: 'https://new.example'),
    ]);
    expect(p.getString('sonder_connection_profiles'), contains('new.example'));
    expect(Settings.unreadableKeys, isEmpty);
    // Nothing is left for a later reset to delete.
    await Settings.resetUnreadable();
    expect(p.getString('sonder_model'), 'sonder-large');
    expect(p.getString('sonder_connection_profiles'), contains('new.example'));
  });

  test('an appearance choice replaces a damaged value and stops the report',
      () async {
    SharedPreferences.setMockInitialValues({
      ..._stored(),
      'sonder_theme_mode': 3,
      'sonder_text_scale': 'big',
    });
    await Settings.load();
    expect(Settings.unreadableKeys.toSet(),
        {'sonder_theme_mode', 'sonder_text_scale'});

    await Settings.saveThemeMode('dark');

    final p = await SharedPreferences.getInstance();
    expect(p.getString('sonder_theme_mode'), 'dark');
    expect(Settings.unreadableKeys, ['sonder_text_scale']);
    // The other damaged value is still as stored.
    expect(p.get('sonder_text_scale'), 'big');
  });

  test(
      'after a failed load the appearance savers still write, and stored '
      'credentials are neither replaced nor deleted', () async {
    SharedPreferences.setMockInitialValues(_stored());
    final credentials = Settings.testingCredentialStore!;
    const storedSession =
        '{"token":"tok-stored","origin":"https://home.example"}';
    final secrets = {
      'sonder_api_key': 'home-key',
      'sonder_launcher_token': 'launcher-token',
      'sonder_client_agent_token': 'companion-token',
      'sonder_account_session': storedSession,
    };
    for (final entry in secrets.entries) {
      await credentials.write(entry.key, entry.value);
    }
    addTearDown(() async {
      for (final key in secrets.keys) {
        await credentials.delete(key);
      }
    });
    Settings.markLoadFailed();

    // One explicit choice each, nothing else touched.
    await Settings.saveThemeMode('dark');
    await Settings.saveTextScale(1.2);
    await Settings.saveReadingWidth('narrow');
    await Settings.saveReduceMotion('on');
    await Settings.saveHighContrast('on');
    final p = await SharedPreferences.getInstance();
    expect(p.getString('sonder_theme_mode'), 'dark');
    expect(p.getDouble('sonder_text_scale'), 1.2);
    expect(p.getString('sonder_reading_width'), 'narrow');
    expect(p.getString('sonder_reduce_motion'), 'on');
    expect(p.getString('sonder_high_contrast'), 'on');
    expect(p.getString('sonder_server_url'), 'https://home.example');
    expect(Settings.loadFailed, isTrue);

    // A sign-in during this run is not written over the stored session.
    final result = await Settings.storeAccountSession(
      AccountSession(token: 'tok-new', origin: 'https://home.example'),
      serverUrl: 'https://home.example',
    );
    expect(result.blocked, isTrue);
    expect(await credentials.read('sonder_account_session'), storedSession);

    // Nor does removing a credential reach the ones never loaded.
    await Settings.clearAccountSession();
    await Settings.clearApiKey();
    await Settings.clearLauncherToken();
    await Settings.clearClientAgentToken();
    for (final entry in secrets.entries) {
      expect(await credentials.read(entry.key), entry.value);
    }

    // Once a load succeeds both work again.
    await Settings.load();
    expect(
      (await Settings.storeAccountSession(
        AccountSession(token: 'tok-new', origin: 'https://home.example'),
        serverUrl: 'https://home.example',
      ))
          .blocked,
      isFalse,
    );
    expect(await credentials.read('sonder_account_session'),
        contains('tok-new'));
    await Settings.clearApiKey();
    expect(await credentials.read('sonder_api_key'), isNull);
  });

  test(
      'resetStored that fails partway says which credentials were and were '
      'not removed, and erases no setting', () async {
    SharedPreferences.setMockInitialValues(_stored());
    final credentials = _FailingDelete(failOn: 'sonder_client_agent_token')
      ..values.addAll({
        'sonder_api_key': 'home-key',
        'sonder_launcher_token': 'launcher-token',
        'sonder_client_agent_token': 'companion-token',
        'sonder_account_session': '{}',
      });
    Settings.markLoadFailed();

    SettingsResetException? failure;
    try {
      await Settings.resetStored(credentialStore: credentials);
    } on SettingsResetException catch (error) {
      failure = error;
    }

    expect(failure, isNotNull);
    expect(failure!.removedCredentials, ['API key', 'Host launcher token']);
    expect(failure.keptCredentials,
        ['Client companion token', 'Account session']);
    // The report matches what is really left.
    expect(credentials.values.keys.toSet(),
        {'sonder_client_agent_token', 'sonder_account_session'});
    expect(failure.message, contains('Removed: API key, Host launcher token.'));
    expect(
        failure.message,
        contains(
            'May still be stored: Client companion token, Account session.'));
    expect(failure.message, isNot(contains('untouched')));
    expect(failure.message, isNot(contains('Nothing was erased')));
    final p = await SharedPreferences.getInstance();
    expect(p.getString('sonder_server_url'), 'https://home.example');
    expect(Settings.loadFailed, isTrue);
  });

  test('top-k and the chat timeouts load, save and reset like the rest',
      () async {
    SharedPreferences.setMockInitialValues({
      ..._stored(),
      // Numbers where text is stored: reading them throws.
      'sonder_top_k': 40,
      'sonder_chat_timeout_seconds': 600,
      'sonder_stream_stall_seconds': '90',
    });

    final settings = await Settings.load();

    expect(Settings.loadFailed, isFalse);
    expect(Settings.unreadableKeys.toSet(),
        {'sonder_top_k', 'sonder_chat_timeout_seconds'});
    expect(Settings.unreadableLabels,
        unorderedEquals(['Top-k', 'Wait for a reply to start']));
    expect(settings.topK, isNull);
    expect(settings.chatTimeoutSeconds, 300);
    expect(settings.streamStallSeconds, 90);

    // A save that chose nothing for them leaves the damaged values alone.
    settings.reasoningEffort = 'high';
    await settings.save();
    final p = await SharedPreferences.getInstance();
    expect(p.get('sonder_top_k'), 40);
    expect(p.get('sonder_chat_timeout_seconds'), 600);
    expect(p.getString('sonder_stream_stall_seconds'), '90');

    // A value chosen on purpose replaces the damaged one.
    settings.topK = 25;
    await settings.save();
    expect(p.getString('sonder_top_k'), '25');
    expect(p.get('sonder_chat_timeout_seconds'), 600);
    expect(Settings.unreadableKeys, ['sonder_chat_timeout_seconds']);

    await Settings.resetStored();
    expect(p.getKeys().where((k) => k.startsWith('sonder_')), isEmpty);
  });

  test('resetStored erases settings and credentials and lifts the block',
      () async {
    SharedPreferences.setMockInitialValues(_stored());
    final credentials = Settings.testingCredentialStore!;
    await credentials.write('sonder_api_key', 'home-key');
    addTearDown(() => credentials.delete('sonder_api_key'));
    Settings.markLoadFailed();

    await Settings.resetStored();

    expect(Settings.loadFailed, isFalse);
    final p = await SharedPreferences.getInstance();
    expect(p.getKeys().where((k) => k.startsWith('sonder_')), isEmpty);
    expect(await credentials.read('sonder_api_key'), isNull);
    final fresh = await Settings.load();
    expect(fresh.serverUrl, Settings.defaultServerUrl);
    expect(fresh.apiKey, isEmpty);
  });
}
