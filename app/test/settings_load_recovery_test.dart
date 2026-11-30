import 'dart:convert';

import 'package:flutter_test/flutter_test.dart';
import 'package:shared_preferences/shared_preferences.dart';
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
