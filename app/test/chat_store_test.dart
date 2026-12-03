import 'dart:convert';
import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:sonder_runtime/chat/store_files_io.dart';
import 'package:sonder_runtime/chat_store.dart';
import 'package:sonder_runtime/models.dart';

ChatThread _thread(String id, List<ChatMessage> messages, {int minute = 0}) =>
    ChatThread(
      id: id,
      title: id,
      project: 'default',
      createdAt: DateTime(2026, 9, 25, 12, minute),
      updatedAt: DateTime(2026, 9, 25, 12, minute),
      messages: messages,
    );

ChatMessage _user(String text) => ChatMessage(role: Role.user, content: text);

class _MemoryChatBackend implements ChatStoreBackend {
  final Map<String, String> files = <String, String>{};
  final Set<String> unreadable = <String>{};
  final Set<String> failWrites = <String>{};
  bool failRename = false;

  @override
  Future<List<String>> list() async => files.keys.toList();

  @override
  Future<String?> read(String name) async {
    if (unreadable.contains(name)) {
      throw const FileSystemException('permission denied');
    }
    return files[name];
  }

  @override
  Future<void> write(String name, String data) async {
    if (failWrites.contains(name)) {
      throw const FileSystemException('write failed');
    }
    files[name] = data;
  }

  @override
  Future<void> delete(String name) async {
    files.remove(name);
  }

  @override
  Future<void> rename(String from, String to) async {
    if (failRename) throw const FileSystemException('storage full');
    final value = files.remove(from);
    if (value != null) files[to] = value;
  }
}

class _RejectingPrefs implements SharedPreferences {
  final Map<String, Object> data = <String, Object>{};
  bool rejectSetString = false;
  bool rejectRemove = false;

  @override
  Set<String> getKeys() => data.keys.toSet();

  @override
  Object? get(String key) => data[key];

  @override
  String? getString(String key) {
    final value = data[key];
    return value is String ? value : null;
  }

  @override
  Future<bool> setString(String key, String value) async {
    if (rejectSetString) return false;
    data[key] = value;
    return true;
  }

  @override
  Future<bool> remove(String key) async {
    if (rejectRemove) return false;
    data.remove(key);
    return true;
  }

  @override
  dynamic noSuchMethod(Invocation invocation) => super.noSuchMethod(invocation);
}

class _CountingThread extends ChatThread {
  final List<String> encodeLog;

  _CountingThread(
    this.encodeLog, {
    required super.id,
    required super.title,
    required super.project,
    required super.createdAt,
    required super.updatedAt,
    required super.messages,
    super.unseenWorkRuns,
  });

  @override
  ChatThread copyWith({
    String? title,
    String? project,
    DateTime? updatedAt,
    List<ChatMessage>? messages,
    List<String>? unseenWorkRuns,
  }) {
    return _CountingThread(
      encodeLog,
      id: id,
      title: title ?? this.title,
      project: project ?? this.project,
      createdAt: createdAt,
      updatedAt: updatedAt ?? this.updatedAt,
      messages: messages ?? this.messages,
      unseenWorkRuns: unseenWorkRuns ?? this.unseenWorkRuns,
    );
  }

  @override
  Map<String, Object> toJson() {
    // Count full encodes only: the save-skip check converts a message-less
    // copy to compare thread-level fields, which encodes no messages.
    if (messages.isNotEmpty) encodeLog.add(id);
    return super.toJson();
  }
}

/// A thread with one more persisted field than [ChatThread] knows today,
/// standing in for a field a later change adds (e.g. `unseenWorkRuns`).
class _ExtraFieldThread extends ChatThread {
  final int extra;

  const _ExtraFieldThread(
    this.extra, {
    required super.id,
    required super.title,
    required super.project,
    required super.createdAt,
    required super.updatedAt,
    required super.messages,
    super.unseenWorkRuns,
  });

  @override
  ChatThread copyWith({
    String? title,
    String? project,
    DateTime? updatedAt,
    List<ChatMessage>? messages,
    List<String>? unseenWorkRuns,
  }) =>
      _ExtraFieldThread(
        extra,
        id: id,
        title: title ?? this.title,
        project: project ?? this.project,
        createdAt: createdAt,
        updatedAt: updatedAt ?? this.updatedAt,
        messages: messages ?? this.messages,
        unseenWorkRuns: unseenWorkRuns ?? this.unseenWorkRuns,
      );

  @override
  Map<String, Object> toJson() => {...super.toJson(), 'extra': extra};
}

/// A message with one more persisted field than [ChatMessage] knows today.
class _ExtraFieldMessage extends ChatMessage {
  final int extra;

  const _ExtraFieldMessage(this.extra, {required super.content})
      : super(role: Role.assistant);

  @override
  Map<String, Object> toJson() => {...super.toJson(), 'extra': extra};
}

void main() {
  setUp(() {
    SharedPreferences.setMockInitialValues(<String, Object>{});
    ChatStore.backend = PrefsChatStoreBackend();
    ChatStore.resetCache();
  });

  test('threads round-trip, one blob per thread', () async {
    await ChatStore.save([
      _thread('chat-a', [_user('one')], minute: 1),
      _thread('chat-b', [_user('two')], minute: 2),
    ]);
    final names = await ChatStore.backend.list();
    expect(names, containsAll(['thread-chat-a.json', 'thread-chat-b.json']));
    final loaded = await ChatStore.load();
    expect(loaded.map((t) => t.id), ['chat-b', 'chat-a']);
    expect(loaded.last.messages.single.content, 'one');
  });

  test(
      'a corrupt thread is set aside, never overwritten, and costs only itself',
      () async {
    await ChatStore.save([
      _thread('chat-a', [_user('keep me')], minute: 1),
      _thread('chat-b', [_user('fine')], minute: 2),
    ]);
    await ChatStore.backend
        .write('thread-chat-a.json', '{"id": "chat-a", "mess');
    // An older .corrupt copy must survive too.
    await ChatStore.backend.write('thread-chat-a.json.corrupt', 'older backup');

    final loaded = await ChatStore.load();
    expect(loaded.map((t) => t.id), ['chat-b']);
    final names = await ChatStore.backend.list();
    expect(names, contains('thread-chat-a.json.corrupt'));
    expect(names, contains('thread-chat-a.json.corrupt-1'));
    expect(await ChatStore.backend.read('thread-chat-a.json.corrupt'),
        'older backup');
    expect(await ChatStore.backend.read('thread-chat-a.json.corrupt-1'),
        '{"id": "chat-a", "mess');

    // A later save (the app continuing normally) never touches the backups.
    await ChatStore.save([
      _thread('chat-b', [_user('fine'), _user('more')], minute: 3),
    ]);
    expect(await ChatStore.backend.read('thread-chat-a.json.corrupt-1'),
        '{"id": "chat-a", "mess');
  });

  test('everything corrupt still yields one fresh thread', () async {
    await ChatStore.backend.write('thread-x.json', '[not json');
    final loaded = await ChatStore.load();
    expect(loaded, hasLength(1));
    expect(loaded.single.messages, isEmpty);
    expect(await ChatStore.backend.list(), contains('thread-x.json.corrupt'));
  });

  test('v1 history migrates once', () async {
    final v1 = jsonEncode([
      _thread('chat-old', [_user('from v1')], minute: 5).toJson(),
    ]);
    SharedPreferences.setMockInitialValues({ChatStore.legacyKey: v1});
    final first = await ChatStore.load();
    expect(first.single.id, 'chat-old');
    final prefs = await SharedPreferences.getInstance();
    expect(prefs.getString(ChatStore.legacyKey), isNull);

    // A v1 key that reappears (an old build running once more) is ignored.
    await prefs.setString(ChatStore.legacyKey, jsonEncode([]));
    final second = await ChatStore.load();
    expect(second.single.id, 'chat-old');
  });

  test('an unreadable v1 blob is kept aside, not lost', () async {
    SharedPreferences.setMockInitialValues({ChatStore.legacyKey: '[{"broken'});
    final loaded = await ChatStore.load();
    expect(loaded, hasLength(1));
    final prefs = await SharedPreferences.getInstance();
    expect(prefs.getString('${ChatStore.legacyKey}.corrupt'), '[{"broken');
  });

  test(
      'an unreadable v1 blob whose backup write fails is kept, unmarked, '
      'and retried next start', () async {
    final backend = _MemoryChatBackend();
    ChatStore.backend = backend;
    final prefs = _RejectingPrefs()
      ..data[ChatStore.legacyKey] = '[{"broken'
      ..rejectSetString = true;
    ChatStore.legacyPrefs = () async => prefs;

    final loaded = await ChatStore.load();
    expect(loaded, hasLength(1));
    // The only copy survives; no marker, so the next start retries.
    expect(prefs.data[ChatStore.legacyKey], '[{"broken');
    expect(prefs.data.containsKey('${ChatStore.legacyKey}.corrupt'), isFalse);
    expect(backend.files.containsKey('migrated-v1'), isFalse);
    expect(ChatStore.persistFailed.value, isTrue);

    // A later successful save must not complete the migration either.
    prefs.rejectSetString = false;
    expect(
        await ChatStore.save([
          _thread('chat-new', [_user('hi')], minute: 1)
        ]),
        isTrue);
    expect(prefs.data[ChatStore.legacyKey], '[{"broken');
    expect(backend.files.containsKey('migrated-v1'), isFalse);

    // Next start: the backup now succeeds, then the legacy key goes.
    await ChatStore.load();
    expect(prefs.data['${ChatStore.legacyKey}.corrupt'], '[{"broken');
    expect(prefs.data.containsKey(ChatStore.legacyKey), isFalse);
    expect(backend.files.containsKey('migrated-v1'), isTrue);
  });

  test('threads are capped at 500 messages and 2 MB', () async {
    final many = [for (var i = 0; i < 620; i++) _user('m$i')];
    final capped = ChatStore.capThread(_thread('c', many));
    expect(capped.messages, hasLength(ChatStore.maxMessages));
    expect(capped.messages.first.content, 'm120');
    expect(capped.messages.last.content, 'm619');

    final big = 'x' * 20000;
    final heavy = [for (var i = 0; i < 200; i++) _user('$i $big')];
    final byBytes = ChatStore.capThread(_thread('h', heavy));
    final size = utf8.encode(jsonEncode(byBytes.toJson())).length;
    expect(size, lessThanOrEqualTo(ChatStore.maxThreadBytes));
    expect(byBytes.messages.last.content, startsWith('199 '));
    expect(byBytes.messages.length, lessThan(200));
  });

  test('pending rows are never stored', () async {
    await ChatStore.save([
      _thread('chat-p', [
        _user('q'),
        const ChatMessage(role: Role.assistant, content: '', pending: true),
      ]),
    ]);
    final loaded = await ChatStore.load();
    expect(loaded.single.messages, hasLength(1));
  });

  test('session rotation counters persist', () async {
    await ChatStore.saveSessions({'chat-a': 2});
    expect(await ChatStore.loadSessions(), {'chat-a': 2});
  });

  test('directory backend: one file per thread, corrupt file renamed',
      () async {
    final dir = await Directory.systemTemp.createTemp('sonder_chat_store');
    addTearDown(() => dir.delete(recursive: true));
    ChatStore.backend = DirectoryChatStoreBackend(dir);
    ChatStore.resetCache();
    await ChatStore.save([
      _thread('chat-f', [_user('file')])
    ]);
    final file = File('${dir.path}/chats/thread-chat-f.json');
    expect(file.existsSync(), isTrue);
    file.writeAsStringSync('{oops');
    final loaded = await ChatStore.load();
    expect(loaded.single.id, isNot('chat-f'));
    expect(File('${dir.path}/chats/thread-chat-f.json.corrupt').existsSync(),
        isTrue);
  });

  test('a stored /login password is removed on load and never saved again',
      () async {
    // What an app version before the composer intercept could have stored.
    final legacy = _thread('t1', [
      _user('/login bob hunter2'),
      const ChatMessage(role: Role.assistant, content: 'Login failed.'),
      _user('/REGISTER alice s3cret words'),
      _user('/login carol'),
    ]);
    await ChatStore.backend
        .write('thread-t1.json', jsonEncode(legacy.toJson()));

    final loaded = await ChatStore.load();
    final text = loaded.single.messages.map((m) => m.content).join('\n');
    expect(text, isNot(contains('hunter2')));
    expect(text, isNot(contains('s3cret')));
    expect(text, contains('/login bob [password removed]'));
    expect(text, contains('/login carol'));

    await ChatStore.save(loaded);
    expect(await ChatStore.backend.read('thread-t1.json'),
        isNot(contains('hunter2')));
  });

  test('isAccountSecretLine', () {
    expect(isAccountSecretLine('/login bob pw'), isTrue);
    expect(isAccountSecretLine('  /Admin_Login x y'), isTrue);
    expect(isAccountSecretLine('/loginfoo'), isFalse);
    expect(isAccountSecretLine('how do I /login?'), isFalse);
  });

  test(
      'unreadable thread that cannot be quarantined is never overwritten by a later save of the same id',
      () async {
    final backend = _MemoryChatBackend()..failRename = true;
    ChatStore.backend = backend;
    backend.files['thread-locked.json'] = 'original unreadable bytes';
    backend.unreadable.add('thread-locked.json');
    backend.files['thread-broken.json'] = '{"id": "broken", "mess';
    backend.files['thread-good.json'] =
        jsonEncode(_thread('good', [_user('ok')], minute: 1).toJson());

    final loaded = await ChatStore.load();
    expect(loaded.map((t) => t.id), ['good']);

    final ok = await ChatStore.save([
      _thread('locked', [_user('replacement')], minute: 2),
      _thread('broken', [_user('replacement2')], minute: 3),
      _thread('good', [_user('updated')], minute: 4),
    ]);
    expect(ok, isFalse);
    expect(ChatStore.persistFailed.value, isTrue);
    expect(backend.files['thread-locked.json'], 'original unreadable bytes');
    expect(backend.files['thread-broken.json'], '{"id": "broken", "mess');
    expect(backend.files['thread-good.json'], contains('updated'));
  });

  test('PrefsChatStoreBackend surfaces rejected setString and remove calls',
      () async {
    final prefs = _RejectingPrefs();
    final backend = PrefsChatStoreBackend(getPrefs: () async => prefs);
    ChatStore.backend = backend;

    prefs.rejectSetString = true;
    await expectLater(
      backend.write('thread-a.json', '{}'),
      throwsA(isA<StateError>()),
    );
    final ok = await ChatStore.save([
      _thread('a', [_user('hello')], minute: 1),
    ]);
    expect(ok, isFalse);
    expect(ChatStore.persistFailed.value, isTrue);

    // Seed a valid key, then reject setString during rename: source must stay.
    prefs.rejectSetString = false;
    await backend.write('thread-b.json', 'original');
    prefs.rejectSetString = true;
    await expectLater(
      backend.rename('thread-b.json', 'thread-b.json.corrupt'),
      throwsA(isA<StateError>()),
    );
    expect(
      prefs.data['${PrefsChatStoreBackend.prefix}thread-b.json'],
      'original',
    );
    expect(
      prefs.data.containsKey(
          '${PrefsChatStoreBackend.prefix}thread-b.json.corrupt'),
      isFalse,
    );

    // Reject remove during delete and rename.
    prefs.rejectSetString = false;
    prefs.rejectRemove = true;
    await expectLater(
      backend.delete('thread-b.json'),
      throwsA(isA<StateError>()),
    );
    await expectLater(
      backend.rename('thread-b.json', 'thread-b.json.corrupt'),
      throwsA(isA<StateError>()),
    );
  });

  test('save encodes each thread once and skips unchanged threads', () async {
    final log = <String>[];
    final t1 = _CountingThread(
      log,
      id: 'chat-1',
      title: 'one',
      project: 'default',
      createdAt: DateTime(2026, 9, 25, 12, 1),
      updatedAt: DateTime(2026, 9, 25, 12, 1),
      messages: [_user('alpha')],
    );
    final t2 = _CountingThread(
      log,
      id: 'chat-2',
      title: 'two',
      project: 'default',
      createdAt: DateTime(2026, 9, 25, 12, 2),
      updatedAt: DateTime(2026, 9, 25, 12, 2),
      messages: [_user('beta')],
    );

    expect(await ChatStore.save([t1, t2]), isTrue);
    // Each thread must be encoded at most once (no capThread + _saveNow double encode).
    expect(log.where((id) => id == 'chat-1'), hasLength(1));
    expect(log.where((id) => id == 'chat-2'), hasLength(1));

    // Re-saving with only chat-2 modified must not re-encode unchanged chat-1.
    log.clear();
    final t2Updated = t2.copyWith(
      updatedAt: DateTime(2026, 9, 25, 12, 3),
      messages: [_user('beta'), _user('gamma')],
    );
    expect(await ChatStore.save([t1, t2Updated]), isTrue);
    expect(log, ['chat-2']);

    // Editing a message without changing updatedAt or message count must still save.
    log.clear();
    final t1EditedSameTimestamp = t1.copyWith(
      messages: [_user('alpha-edited')],
    );
    expect(await ChatStore.save([t1EditedSameTimestamp, t2Updated]), isTrue);
    expect(log, ['chat-1']);
    final loaded = await ChatStore.load();
    final reloadedT1 = loaded.firstWhere((t) => t.id == 'chat-1');
    expect(reloadedT1.messages.single.content, 'alpha-edited');
  });

  test(
      'a change only to a persisted field the save-skip cache was not told '
      'about is still written', () async {
    final backend = _MemoryChatBackend();
    ChatStore.backend = backend;
    final messages = [_user('q'), const _ExtraFieldMessage(1, content: 'a')];
    _ExtraFieldThread thread(int threadExtra, List<ChatMessage> ms) =>
        _ExtraFieldThread(
          threadExtra,
          id: 'chat-x',
          title: 'x',
          project: 'default',
          createdAt: DateTime(2026, 9, 25, 12),
          updatedAt: DateTime(2026, 9, 25, 12),
          messages: ms,
        );

    expect(await ChatStore.save([thread(1, messages)]), isTrue);
    expect(backend.files['thread-chat-x.json'], contains('"extra":1}'));

    // Thread-level field only (same message list instance).
    expect(await ChatStore.save([thread(2, messages)]), isTrue);
    final threadJson = jsonDecode(backend.files['thread-chat-x.json']!)
        as Map<String, dynamic>;
    expect(threadJson['extra'], 2);

    // Message-level field only.
    expect(
        await ChatStore.save([
          thread(2, [messages[0], const _ExtraFieldMessage(7, content: 'a')])
        ]),
        isTrue);
    final msgJson = jsonDecode(backend.files['thread-chat-x.json']!)
        as Map<String, dynamic>;
    expect((msgJson['messages'] as List).last['extra'], 7);
  });

  test('large thread encodes off-isolate and round-trips within cap', () async {
    final big = 'a' * 20000;
    final heavy = _thread(
      'chat-heavy',
      [for (var i = 0; i < 150; i++) _user('$i $big')],
      minute: 10,
    );
    expect(await ChatStore.save([heavy]), isTrue);
    final raw = await ChatStore.backend.read('thread-chat-heavy.json');
    expect(raw, isNotNull);
    expect(utf8.encode(raw!).length, lessThanOrEqualTo(ChatStore.maxThreadBytes));
    final loaded = await ChatStore.load();
    expect(loaded.single.id, 'chat-heavy');
    expect(loaded.single.messages.last.content, startsWith('149 '));
  });

  test(
      'tool runs round-trip through ChatStore and pending approvals reload as expired',
      () async {
    const completedRun = ChatToolRun(
      id: 'run-1',
      callId: 'aaaa1111bbbb2222',
      name: 'run_code',
      state: 'done',
      digest:
          '1111111111111111111111111111111111111111111111111111111111111111',
      summary: 'print(1)',
      language: 'python',
      backend: 'isolated',
      ok: true,
      output: '1',
    );
    const pendingRun = ChatToolRun(
      id: 'run-2',
      callId: 'cccc3333dddd4444',
      name: 'write_file',
      state: 'awaiting_client_approval',
      digest:
          '2222222222222222222222222222222222222222222222222222222222222222',
      summary: 'path=notes.txt',
      backend: 'client',
      executionTarget: 'client',
      risk: 'high',
    );
    const msg = ChatMessage(
      role: Role.assistant,
      content: 'Done.',
      toolRuns: [completedRun, pendingRun],
    );
    expect(msg.toWire().containsKey('tool_runs'), isFalse);

    await ChatStore.save([
      _thread('chat-tools', [_user('go'), msg], minute: 5),
    ]);
    ChatStore.resetCache();
    final loaded = await ChatStore.load();
    final reloadedRuns = loaded.single.messages.last.toolRuns;
    expect(reloadedRuns, hasLength(2));
    expect(reloadedRuns[0], completedRun);
    expect(reloadedRuns[1].id, 'run-2');
    expect(reloadedRuns[1].name, 'write_file');
    expect(reloadedRuns[1].state, 'expired');
    expect(reloadedRuns[1].error, ChatToolRun.expiredApprovalMessage);

    // Legacy messages without tool_runs still parse cleanly.
    final legacyMessage = ChatMessage.fromJson(const {
      'role': 'assistant',
      'content': 'older message',
    });
    expect(legacyMessage.toolRuns, isEmpty);
  });

  test('corrupt or unreadable sessions.json is quarantined and surfaced',
      () async {
    final backend = _MemoryChatBackend();
    ChatStore.backend = backend;
    backend.files['sessions.json'] = '{broken';

    final loaded = await ChatStore.loadSessions();
    expect(loaded, isEmpty);
    expect(backend.files['sessions.json.corrupt'], '{broken');
    expect(backend.files.containsKey('sessions.json'), isFalse);
    expect(ChatStore.persistFailed.value, isTrue);

    // Non-object JSON is also quarantined without overwriting the first backup.
    backend.files['sessions.json'] = '[1, 2, 3]';
    final loaded2 = await ChatStore.loadSessions();
    expect(loaded2, isEmpty);
    expect(backend.files['sessions.json.corrupt-1'], '[1, 2, 3]');

    // When quarantine rename fails, sessions.json is protected from overwrites.
    backend.failRename = true;
    backend.files['sessions.json'] = 'locked-bytes';
    backend.unreadable.add('sessions.json');
    await ChatStore.loadSessions();
    await expectLater(
      ChatStore.saveSessions({'chat-a': 1}),
      throwsA(isA<StateError>()),
    );
    expect(backend.files['sessions.json'], 'locked-bytes');
  });
}
