import 'dart:io';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:sonder_runtime/account_session.dart';
import 'package:sonder_runtime/chat/controller.dart';
import 'package:sonder_runtime/chat_store.dart';
import 'package:sonder_runtime/local_manager_native.dart' as native_mgr;
import 'package:sonder_runtime/settings.dart';
import 'package:sonder_runtime/settings_screen.dart';
import 'package:sonder_runtime/shell/chat_session.dart';
import 'package:sonder_runtime/theme.dart';

import 'chat_fakes.dart';
import 'settings_connect_test.dart'
    show FakeConnection, MemoryCredentials, saveSettings, settingsField;

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  setUp(() {
    SharedPreferences.setMockInitialValues(<String, Object>{});
    Settings.debugResetLoadState();
    Settings.testingCredentialStore = MemoryCredentials();
    Settings.debugDefaultClientExecEnabled = true;
    ChatStore.backend = PrefsChatStoreBackend();
    ChatStore.resetCache();
  });

  tearDown(() {
    Settings.debugDefaultClientExecEnabled = null;
    Settings.testingCredentialStore = null;
    Settings.debugResetLoadState();
  });

  group('M06-02 remote defaults, per-origin scoping, and identity resets', () {
    test(
        'remote server URLs default clientExecEnabled to false even on desktop and ignore legacy global keys',
        () async {
      // Loopback desktop default stays enabled.
      expect(Settings().clientExecEnabled, isTrue);
      expect(Settings(serverUrl: 'http://127.0.0.1:11435').clientExecEnabled,
          isTrue);
      expect(Settings(serverUrl: 'http://localhost:11435').clientExecEnabled,
          isTrue);
      expect(Settings(serverUrl: 'http://[::1]:11435').clientExecEnabled,
          isTrue);

      // Remote / non-loopback servers default disabled.
      for (final remote in [
        'https://remote.example',
        'http://192.168.1.50:11435',
        'http://127.evil.com:11435',
        'http://127.999.0.1:11435',
      ]) {
        expect(Settings(serverUrl: remote).clientExecEnabled, isFalse,
            reason: remote);
      }

      // ChatController created directly against a remote server also defaults off.
      final remoteController = ChatController(
        FakeChatBackend(serverUrl: 'https://remote.example'),
        model: 'sonder',
      );
      expect(remoteController.clientExecEnabled, isFalse);
      expect(remoteController.isClientExecActive, isFalse);
      remoteController.dispose();

      // Settings.load for a remote server must NOT inherit legacy global
      // client exec keys left behind by a prior local runtime session.
      SharedPreferences.setMockInitialValues(<String, Object>{
        'sonder_server_url': 'https://remote.example',
        'sonder_client_exec_enabled': true,
        'sonder_client_permission_mode': 'bypass',
        'sonder_client_workspace_root': r'C:\local-proj',
      });
      final loaded = await Settings.load();
      expect(loaded.serverUrl, 'https://remote.example');
      expect(loaded.clientExecEnabled, isFalse);
      expect(loaded.clientPermissionMode, 'manual');
      expect(loaded.clientWorkspaceRoot, isEmpty);
    });

    test(
        'Settings persists client PC execution settings per server origin without leaking across servers',
        () async {
      final local = Settings(
        serverUrl: 'http://127.0.0.1:11435',
        clientExecEnabled: true,
        clientPermissionMode: 'bypass',
        clientWorkspaceRoot: r'C:\local-proj',
      );
      await local.save();

      // Switching to a remote server must not inherit local bypass/workspace.
      final remote = local.copyWith(serverUrl: 'https://remote.example');
      expect(remote.clientExecEnabled, isFalse);
      expect(remote.clientPermissionMode, 'manual');
      expect(remote.clientWorkspaceRoot, isEmpty);
      await remote.save();

      final reloadedRemote = await Settings.load();
      expect(reloadedRemote.serverUrl, 'https://remote.example');
      expect(reloadedRemote.clientExecEnabled, isFalse);
      expect(reloadedRemote.clientPermissionMode, 'manual');
      expect(reloadedRemote.clientWorkspaceRoot, isEmpty);

      // Switching back to the local origin restores its own saved workspace
      // and enabled choice (still scoped per origin).
      final backToLocal =
          reloadedRemote.copyWith(serverUrl: 'http://127.0.0.1:11435');
      expect(backToLocal.clientExecEnabled, isTrue);
      expect(backToLocal.clientWorkspaceRoot, r'C:\local-proj');
    });

    test(
        'ChatSession.syncSettings resets client exec mode and does not leak permissions across server or account switches',
        () {
      final local = Settings(
        serverUrl: 'http://127.0.0.1:11435',
        clientExecEnabled: true,
        clientPermissionMode: 'bypass',
        clientWorkspaceRoot: r'C:\local-proj',
      );
      final session = ChatSession(
        settings: local,
        backendFactory: (s) => FakeChatBackend(serverUrl: s.serverUrl),
      );
      expect(session.chat.clientExecEnabled, isTrue);
      expect(session.chat.clientPermissionMode, 'bypass');
      expect(session.chat.clientWorkspaceRoot, r'C:\local-proj');

      // Caller passes a remote Settings snapshot that still carries the old
      // local client exec fields (simulating an un-scrubbed switch).
      final remoteUnscrubbed = Settings(
        serverUrl: 'https://remote.example',
        clientExecEnabled: true,
        clientPermissionMode: 'bypass',
        clientWorkspaceRoot: r'C:\local-proj',
      );
      session.syncSettings(remoteUnscrubbed);

      expect(session.chat.clientExecEnabled, isFalse);
      expect(session.chat.clientPermissionMode, 'manual');
      expect(session.chat.clientWorkspaceRoot, isEmpty);
      expect(session.chat.isClientExecActive, isFalse);
      expect(session.settings.clientExecEnabled, isFalse);
      expect(session.settings.clientPermissionMode, 'manual');
      expect(session.settings.clientWorkspaceRoot, isEmpty);

      // Explicit opt-in on remote server with Account A, then switch to
      // Account B on the same server: elevated permission mode must reset.
      final remoteOptInA = Settings(
        serverUrl: 'https://remote.example',
        accountSession: AccountSession(
          token: 'acct-token-a',
          origin: 'https://remote.example',
        ),
        clientExecEnabled: true,
        clientPermissionMode: 'acceptEdits',
        clientWorkspaceRoot: r'C:\remote-ws',
      );
      session.syncSettings(remoteOptInA);
      // Account switch resets elevated mode to manual.
      expect(session.chat.clientPermissionMode, 'manual');

      // Raise mode on Account A, then switch to Account B.
      final raisedOnA = remoteOptInA.copyWith(clientPermissionMode: 'auto');
      session.syncSettings(raisedOnA);
      expect(session.chat.clientPermissionMode, 'auto');

      final accountB = raisedOnA.copyWith(
        accountSession: AccountSession(
          token: 'acct-token-b',
          origin: 'https://remote.example',
        ),
      );
      session.syncSettings(accountB);
      expect(session.chat.clientPermissionMode, 'manual');

      session.dispose();
    });

    test(
        'ChatController.updateBackend resets client PC permissions when identity changes',
        () {
      final c = ChatController(
        FakeChatBackend(serverUrl: 'http://127.0.0.1:11435'),
        model: 'sonder',
      )
        ..clientExecEnabled = true
        ..clientPermissionMode = 'bypass'
        ..clientWorkspaceRoot = r'C:\local-proj';

      c.updateBackend(
        FakeChatBackend(serverUrl: 'https://remote.example'),
        identityChanged: true,
      );

      expect(c.clientExecEnabled, isFalse);
      expect(c.clientPermissionMode, 'manual');
      expect(c.clientWorkspaceRoot, isEmpty);
      expect(c.isClientExecActive, isFalse);
      c.dispose();
    });

    testWidgets(
        'SettingsScreen resets staged client PC permissions when switching Server URL to a remote server',
        (tester) async {
      tester.view.physicalSize = const Size(1200, 1400);
      tester.view.devicePixelRatio = 1;
      addTearDown(() {
        tester.view.resetPhysicalSize();
        tester.view.resetDevicePixelRatio();
      });

      Settings? latest;
      final local = Settings(
        serverUrl: 'http://127.0.0.1:11435',
        clientExecEnabled: true,
        clientPermissionMode: 'bypass',
        clientWorkspaceRoot: r'C:\local-proj',
      );
      await local.save();

      await tester.pumpWidget(MaterialApp(
        theme: SonderTheme.dark,
        home: SettingsScreen(
          settings: local,
          onChanged: (s) => latest = s,
          connection: FakeConnection(),
          initialCategory: SettingsCategory.connection,
        ),
      ));
      await tester.pumpAndSettle();

      await tester.enterText(
        settingsField('server-url'),
        'https://remote.example',
      );
      await tester.pumpAndSettle();
      await saveSettings(tester);

      expect(latest, isNotNull);
      expect(latest!.serverUrl, 'https://remote.example');
      expect(latest!.clientExecEnabled, isFalse);
      expect(latest!.clientPermissionMode, 'manual');
      expect(latest!.clientWorkspaceRoot, isEmpty);
    });
  });

  group('M06-02 native desktop workspace root and directory_tree filtering', () {
    test(
        'native executeClientTool refuses empty or relative workspaceRoot instead of falling back to Directory.current',
        () async {
      for (final badRoot in ['', '   ', '.']) {
        for (final mode in ['manual', 'bypass']) {
          final treeRes = await native_mgr.LocalManager.executeClientTool(
            callId: 'ws-tree',
            tool: 'directory_tree',
            args: const {'path': '.'},
            mode: mode,
            workspaceRoot: badRoot,
            approved: true,
          );
          expect(treeRes.ok, isFalse, reason: 'root="$badRoot" mode=$mode');
          expect(treeRes.denied, isTrue, reason: 'root="$badRoot" mode=$mode');
          expect(treeRes.error.toLowerCase(), contains('workspace root'),
              reason: 'root="$badRoot" mode=$mode');

          final readRes = await native_mgr.LocalManager.executeClientTool(
            callId: 'ws-read',
            tool: 'file_read',
            args: const {'path': 'pubspec.yaml'},
            mode: mode,
            workspaceRoot: badRoot,
            approved: true,
          );
          expect(readRes.ok, isFalse, reason: 'root="$badRoot" mode=$mode');
          expect(readRes.denied, isTrue, reason: 'root="$badRoot" mode=$mode');
        }
      }
    });

    test(
        'directory_tree hides credential directories, directory pairs, and secret files and refuses direct credential dir paths',
        () async {
      final root = await Directory.systemTemp.createTemp('sonder_m0602_tree_');
      addTearDown(() => root.delete(recursive: true));
      final sep = Platform.pathSeparator;

      Future<void> write(String rel, String body) async {
        final f = File('${root.path}$sep${rel.replaceAll('/', sep)}');
        await f.parent.create(recursive: true);
        await f.writeAsString(body);
      }

      await write('ok.txt', 'hello');
      await write('.config/app/notes.txt', 'ordinary');
      await write('.ssh/id_rsa', 'PRIVATE KEY');
      await write('.ssh/config', 'Host foo');
      await write('.aws/credentials', 'AKIA...');
      await write('.gnupg/secring.gpg', 'gpg');
      await write('.kube/config', 'kube');
      await write('.config/gcloud/access_tokens.db', 'tok');
      await write('.env', 'SECRET=1');
      await write('credentials.json', '{}');
      await write('server.pem', 'PEM');
      await write('.gitconfig', '[user]');

      final tree = await native_mgr.LocalManager.executeClientTool(
        callId: 'tree-1',
        tool: 'directory_tree',
        args: const {'path': '.', 'depth': 4},
        mode: 'manual',
        workspaceRoot: root.path,
        approved: true,
      );
      expect(tree.ok, isTrue, reason: tree.error);
      expect(tree.output, contains('ok.txt'));
      expect(tree.output, contains('notes.txt'));
      for (final forbidden in [
        '.ssh',
        'id_rsa',
        '.aws',
        '.gnupg',
        '.kube',
        'gcloud',
        'access_tokens.db',
        '.env',
        'credentials.json',
        'server.pem',
        '.gitconfig',
      ]) {
        expect(tree.output, isNot(contains(forbidden)),
            reason: 'directory_tree leaked $forbidden:\n${tree.output}');
      }

      // Directly targeting a credential directory is also refused.
      for (final target in ['.ssh', '.aws', '.config/gcloud']) {
        for (final mode in ['manual', 'bypass']) {
          final res = await native_mgr.LocalManager.executeClientTool(
            callId: 'tree-direct',
            tool: 'directory_tree',
            args: {'path': target},
            mode: mode,
            workspaceRoot: root.path,
            approved: true,
          );
          expect(res.ok, isFalse, reason: '$target ($mode)');
          expect(res.denied, isTrue, reason: '$target ($mode)');
        }
      }

      final findSsh = await native_mgr.LocalManager.executeClientTool(
        callId: 'find-ssh',
        tool: 'file_find',
        args: const {'root': '.ssh', 'pattern': '*'},
        mode: 'manual',
        workspaceRoot: root.path,
        approved: true,
      );
      expect(findSsh.ok, isFalse);
      expect(findSsh.denied, isTrue);
    });
  });
}
