import 'dart:async';
import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:sonder_runtime/account_session.dart';
import 'package:sonder_runtime/api.dart';
import 'package:sonder_runtime/chat/connection.dart';
import 'package:sonder_runtime/chat_screen.dart';
import 'package:sonder_runtime/chat_store.dart';
import 'package:sonder_runtime/models.dart';
import 'package:sonder_runtime/settings.dart';
import 'package:sonder_runtime/settings_screen.dart' show SettingsCategory;
import 'package:sonder_runtime/shell/app_shell.dart';
import 'package:sonder_runtime/theme.dart';
import 'package:sonder_runtime/ui/kit.dart';
import 'package:sonder_runtime/workspace_ui.dart';

import 'chat_fakes.dart';

const _desk = Size(1440, 900);
const _phone = Size(390, 844);
const _accountKey = 'sonder_account_session';
const _apiKeyKey = 'sonder_api_key';
const _server = 'http://127.0.0.1:11435';
const _host = '127.0.0.1:11435';
const _tokenA = 'tok-A-expired-0123456789';
const _tokenB = 'tok-B-fresh-9876543210';

const _either = ServerCapabilities(authMode: 'either');
const _both = ServerCapabilities(authMode: 'both');
const _keyOnly = ServerCapabilities(authMode: 'api-key');

class _MemoryCredentials implements CredentialStore {
  final values = <String, String>{};
  @override
  Future<String?> read(String key) async => values[key];
  @override
  Future<void> write(String key, String value) async {
    values[key] = value;
  }

  @override
  Future<void> delete(String key) async {
    values.remove(key);
  }
}

/// Capabilities answer only once [gate] completes (a slow server).
class _SlowCapabilities extends FakeChatBackend {
  final gate = Completer<void>();

  @override
  Future<ServerCapabilities?> fetchCapabilities() async {
    await gate.future;
    return capabilities;
  }
}

String _record(String token) => jsonEncode({'token': token, 'origin': _server});

SonderException _unauthorized() =>
    SonderException('authentication required', httpStatus: 401);

/// The app's root: owns the settings and adopts whatever the shell hands
/// back, as `main.dart` does, so a test can also sign in "from Settings".
class _Host extends StatefulWidget {
  final Settings initial;
  final FakeChatBackend backend;
  final ShellPageBuilder pages;
  final List<Settings> changes;

  const _Host({
    super.key,
    required this.initial,
    required this.backend,
    required this.pages,
    required this.changes,
  });

  @override
  State<_Host> createState() => _HostState();
}

class _HostState extends State<_Host> {
  late Settings settings = widget.initial;

  void replace(Settings next) => setState(() => settings = next);

  @override
  Widget build(BuildContext context) => MaterialApp(
        debugShowCheckedModeBanner: false,
        theme: SonderTheme.light,
        darkTheme: SonderTheme.dark,
        themeMode: ThemeMode.dark,
        home: AppShell(
          settings: settings,
          onSettingsChanged: (next) {
            widget.changes.add(next);
            replace(next);
          },
          backendFactory: (_) => widget.backend,
          pageBuilder: widget.pages,
          approvals: () async => null,
        ),
      );
}

/// Stand-in destination pages that show the section they were opened at,
/// with one button so a test can prove taps reach the page. [settings]
/// replaces the Settings stand-in.
ShellPageBuilder _pages(List<String> taps, {Widget? settings}) =>
    (context, destination, section) => switch (destination) {
          WorkspaceDestination.chat => null,
          WorkspaceDestination.settings when settings != null => settings,
          _ => Scaffold(
              appBar: AppBar(title: Text('${destination.name} page')),
              body: Column(children: [
                Text('section: ${section?.id ?? 'none'}'),
                FilledButton(
                  onPressed: () => taps.add(destination.name),
                  child: const Text('page action'),
                ),
              ]),
            ),
        };

class _Harness {
  final GlobalKey<_HostState> host;
  final List<Settings> changes;
  final List<String> taps;
  _Harness(this.host, this.changes, this.taps);

  Settings get settings => host.currentState!.settings;
}

Future<_Harness> _pump(
  WidgetTester tester,
  FakeChatBackend backend,
  _MemoryCredentials credentials, {
  Size size = _desk,
  String? token,
  String? apiKey,
  Widget? settingsPage,
}) async {
  SharedPreferences.setMockInitialValues(const <String, Object>{});
  ChatStore.backend = PrefsChatStoreBackend();
  ChatStore.resetCache();
  tester.view.physicalSize = size;
  tester.view.devicePixelRatio = 1.0;
  if (token != null) credentials.values[_accountKey] = _record(token);
  if (apiKey != null) credentials.values[_apiKeyKey] = apiKey;
  final settings = await Settings.load();
  final key = GlobalKey<_HostState>();
  final changes = <Settings>[];
  final taps = <String>[];
  await tester.pumpWidget(_Host(
    key: key,
    initial: settings,
    backend: backend,
    pages: _pages(taps, settings: settingsPage),
    changes: changes,
  ));
  await tester.pump();
  await tester.pump(const Duration(milliseconds: 50));
  return _Harness(key, changes, taps);
}

Future<void> _settle(WidgetTester tester) async {
  for (var i = 0; i < 10; i++) {
    await tester.pump(const Duration(milliseconds: 60));
  }
}

/// One idle status poll (5 s) and what follows it.
Future<void> _nextPoll(WidgetTester tester) async {
  await tester.pump(const Duration(seconds: 6));
  await _settle(tester);
}

Future<void> _toChat(WidgetTester tester) async {
  await tester.tap(find.byKey(const Key('shell-destination-chat')));
  await _settle(tester);
}

Future<void> _resume(WidgetTester tester) async {
  for (final state in const [
    AppLifecycleState.inactive,
    AppLifecycleState.hidden,
    AppLifecycleState.paused,
    AppLifecycleState.hidden,
    AppLifecycleState.inactive,
    AppLifecycleState.resumed,
  ]) {
    tester.binding.handleAppLifecycleStateChanged(state);
    await tester.pump();
  }
  await _settle(tester);
}

Finder get _onSettings => find.text('settings page');
Finder _section(String id) => find.text('section: $id');

void main() {
  late _MemoryCredentials credentials;

  setUp(() {
    credentials = _MemoryCredentials();
    Settings.testingCredentialStore = credentials;
  });
  tearDown(() => Settings.testingCredentialStore = null);

  group('ConnectionStatus.needsSignIn', () {
    test('a 401 or an unnumbered Unauthorized needs sign-in; 403 does not', () {
      expect(ConnectionStatus.fromError(_unauthorized(), _server).needsSignIn,
          isTrue);
      expect(
          ConnectionStatus.fromError(
                  SonderException('Unauthorized - check the API key.'), _server)
              .needsSignIn,
          isTrue);
      final forbidden = ConnectionStatus.fromError(
          SonderException('admin only', httpStatus: 403), _server);
      expect(forbidden.state, ConnState.unauthorized);
      expect(forbidden.needsSignIn, isFalse);
      expect(
          ConnectionStatus.fromError(
                  SonderException('boom', httpStatus: 500), _server)
              .needsSignIn,
          isFalse);
    });

    test('the status code is part of equality', () {
      final a = ConnectionStatus.fromError(_unauthorized(), _server);
      final b = ConnectionStatus.fromError(_unauthorized(), _server);
      expect(a, b);
      expect(a.hashCode, b.hashCode);
      expect(a.httpStatus, 401);
    });

    test('a real 401 or 403 from /v1/sonder/status keeps its status', () async {
      Future<Object?> statusError(http.Response response) async {
        Object? caught;
        await http.runWithClient(() async {
          try {
            await SonderApi(baseUrl: _server).systemInfo(sessionId: 'chat-1');
          } catch (error) {
            caught = error;
          }
        },
            () => MockClient((request) async {
                  expect(request.url.path, '/v1/sonder/status');
                  return response;
                }));
        return caught;
      }

      // The runtime's envelope, then a proxy's non-JSON body.
      final envelope = await statusError(http.Response(
          jsonEncode({
            'error': {
              'message': 'authentication required',
              'type': 'auth',
              'code': 'UNAUTHENTICATED',
            }
          }),
          401,
          headers: {'content-type': 'application/json'}));
      expect((envelope! as SonderException).httpStatus, 401);
      expect(ConnectionStatus.fromError(envelope, _server).needsSignIn, isTrue);

      final bare = await statusError(http.Response('nope', 401));
      expect((bare! as SonderException).httpStatus, 401);
      expect(ConnectionStatus.fromError(bare, _server).needsSignIn, isTrue);

      final forbidden = await statusError(http.Response(
          jsonEncode({
            'error': {'message': 'admin only', 'code': 'FORBIDDEN'}
          }),
          403,
          headers: {'content-type': 'application/json'}));
      expect((forbidden! as SonderException).httpStatus, 403);
      expect(
          ConnectionStatus.fromError(forbidden, _server).needsSignIn, isFalse);
    });
  });

  group('Settings.clearAccountSessionIfToken', () {
    test('removes only the session it names', () async {
      SharedPreferences.setMockInitialValues(const <String, Object>{});
      credentials.values[_accountKey] = _record(_tokenB);
      expect(await Settings.clearAccountSessionIfToken(_tokenA), isFalse);
      expect(credentials.values[_accountKey], _record(_tokenB));
      expect(await Settings.clearAccountSessionIfToken(_tokenB), isTrue);
      expect(credentials.values.containsKey(_accountKey), isFalse);
      expect(await Settings.clearAccountSessionIfToken(_tokenB), isFalse);
      credentials.values[_accountKey] = 'not json';
      expect(await Settings.clearAccountSessionIfToken(_tokenA), isTrue);
      expect(credentials.values.containsKey(_accountKey), isFalse);
    });
  });

  group('a 401 where a sign-in authorizes', () {
    testWidgets(
        'drops the session, closes every popup, opens Account once, '
        'and takes taps', (tester) async {
      final backend = FakeChatBackend()..capabilities = _either;
      final h = await _pump(tester, backend, credentials,
          token: _tokenA, apiKey: 'deploy-key');
      await _settle(tester);
      expect(h.settings.accountSession?.token, _tokenA);

      // A dialog over the app and a sheet inside Chat's own navigator.
      showDialog<void>(
        context: tester.element(find.byType(AppShell)),
        barrierDismissible: false,
        builder: (_) => const AlertDialog(title: Text('root modal')),
      );
      showDialog<void>(
        context: tester.element(find.byType(ChatScreen)),
        useRootNavigator: false,
        barrierDismissible: false,
        builder: (_) => const AlertDialog(title: Text('chat modal')),
      );
      await _settle(tester);
      expect(find.text('root modal'), findsOneWidget);
      expect(find.text('chat modal'), findsOneWidget);

      backend.statusError = _unauthorized();
      final pollsBefore = backend.statusCalls;
      await _nextPoll(tester);

      expect(find.text('root modal'), findsNothing);
      expect(find.text('chat modal'), findsNothing);
      expect(_onSettings, findsOneWidget);
      expect(_section(SettingsCategory.account), findsOneWidget);
      expect(find.text('Your sign-in ended. Sign in again to continue.'),
          findsOneWidget);
      // Forgotten everywhere: the live settings, what the root was handed,
      // and the device's credential store. The deployment key stays.
      expect(h.settings.accountSession, isNull);
      expect(h.changes.single.accountSession, isNull);
      expect(credentials.values.containsKey(_accountKey), isFalse);
      expect(h.settings.apiKey, 'deploy-key');
      // The session-less identity was polled and 401ed too: expected, so
      // no second prompt (it would have said "Sign in to use ...").
      expect(backend.statusCalls, greaterThan(pollsBefore + 1));
      expect(find.text('Sign in to use $_host.'), findsNothing);

      await tester.tap(find.text('page action'));
      await tester.pump();
      expect(h.taps, ['settings']);

      // Back in Chat, a resumed app polls again and 401s again: no bounce.
      await _toChat(tester);
      final pollsBack = backend.statusCalls;
      await _resume(tester);
      expect(backend.statusCalls, greaterThan(pollsBack));
      expect(_onSettings, findsNothing);
      expect(find.text('Sign in to use $_host.'), findsNothing);
      await unmountChat(tester);
    });

    testWidgets('a reloaded browser with no session is sent to sign in once',
        (tester) async {
      final backend = FakeChatBackend()
        ..capabilities = _either
        ..statusError = _unauthorized();
      final h = await _pump(tester, backend, credentials);
      await _settle(tester);

      expect(_section(SettingsCategory.account), findsOneWidget);
      expect(find.text('Sign in to use $_host.'), findsOneWidget);
      expect(h.changes, isEmpty);

      // Leaving Settings is allowed, and Retry's fresh 401 does not bounce.
      await _toChat(tester);
      final polls = backend.statusCalls;
      await tester.tap(find.text('Retry').first);
      await _settle(tester);
      expect(backend.statusCalls, greaterThan(polls));
      await _nextPoll(tester);
      expect(_onSettings, findsNothing);
      await unmountChat(tester);
    });

    testWidgets('a new sign-in re-arms it: its own rejection prompts again',
        (tester) async {
      final backend = FakeChatBackend()
        ..capabilities = _either
        ..statusError = _unauthorized();
      final h = await _pump(tester, backend, credentials);
      await _settle(tester);
      expect(_onSettings, findsOneWidget);
      await _toChat(tester);
      expect(_onSettings, findsNothing);

      // Signing in hands the shell a new identity; the server refuses it.
      h.host.currentState!.replace(h.settings.copyWith(
          accountSession: AccountSession(token: _tokenB, origin: _server)));
      await _settle(tester);
      expect(_onSettings, findsOneWidget);
      expect(find.text('Your sign-in ended. Sign in again to continue.'),
          findsOneWidget);
      expect(h.settings.accountSession, isNull);
      await unmountChat(tester);
    });

    testWidgets('a late 401 for the old token never touches a newer sign-in',
        (tester) async {
      final backend = _SlowCapabilities()..capabilities = _either;
      final h = await _pump(tester, backend, credentials, token: _tokenA);
      await _settle(tester);

      // A's rejection arrives; the policy read it waits on is slow.
      backend.statusError = _unauthorized();
      await _nextPoll(tester);
      expect(_onSettings, findsNothing);

      // Meanwhile the person signs in as B, which the server accepts.
      credentials.values[_accountKey] = _record(_tokenB);
      backend.statusError = null;
      h.host.currentState!.replace(h.settings.copyWith(
          accountSession: AccountSession(token: _tokenB, origin: _server)));
      await _settle(tester);
      backend.gate.complete();
      await _nextPoll(tester);

      expect(h.settings.accountSession?.token, _tokenB);
      expect(credentials.values[_accountKey], _record(_tokenB));
      expect(_onSettings, findsNothing);
      expect(find.textContaining('Sign in'), findsNothing);
      expect(find.textContaining('sign-in ended'), findsNothing);
      await unmountChat(tester);
    });

    testWidgets('already in Settings: it stays put, says why, takes taps',
        (tester) async {
      final backend = FakeChatBackend()..capabilities = _either;
      final h = await _pump(tester, backend, credentials, token: _tokenA);
      await _settle(tester);
      await tester.tap(find.byKey(const Key('shell-destination-settings')));
      await _settle(tester);
      expect(_section('none'), findsOneWidget);

      backend.statusError = _unauthorized();
      await _nextPoll(tester);
      expect(_section('none'), findsOneWidget);
      expect(find.text('Your sign-in ended. Sign in again to continue.'),
          findsOneWidget);
      expect(h.settings.accountSession, isNull);
      await tester.tap(find.text('page action'));
      await tester.pump();
      expect(h.taps, ['settings']);
      await unmountChat(tester);
    });

    testWidgets('a leave guard asking mid-navigation keeps its dialog',
        (tester) async {
      final backend = FakeChatBackend()..capabilities = _either;
      final guarded = ShellLeaveGuard(
        canLeave: () async {
          final context = tester.element(find.text('guarded settings'));
          final discard = await showDialog<bool>(
            context: context,
            builder: (context) => AlertDialog(
              title: const Text('Discard unsaved settings?'),
              actions: [
                TextButton(
                    onPressed: () => Navigator.of(context).pop(false),
                    child: const Text('Keep editing')),
              ],
            ),
          );
          return discard == true;
        },
        child: const Scaffold(body: Text('guarded settings')),
      );
      final h = await _pump(tester, backend, credentials,
          token: _tokenA, settingsPage: guarded);
      await _settle(tester);
      await tester.tap(find.byKey(const Key('shell-destination-settings')));
      await _settle(tester);
      await _toChat(tester);
      expect(find.text('Discard unsaved settings?'), findsOneWidget);

      backend.statusError = _unauthorized();
      await _nextPoll(tester);
      expect(find.text('Discard unsaved settings?'), findsOneWidget);
      expect(find.text('Your sign-in ended. Sign in again to continue.'),
          findsOneWidget);
      expect(h.settings.accountSession, isNull);

      await tester.tap(find.text('Keep editing'));
      await _settle(tester);
      expect(find.text('guarded settings'), findsOneWidget);
      await unmountChat(tester);
    });

    testWidgets('on a phone the open drawer closes over the sign-in page',
        (tester) async {
      final backend = FakeChatBackend()..capabilities = _either;
      final h = await _pump(tester, backend, credentials,
          size: _phone, token: _tokenA);
      await _settle(tester);
      await tester.tap(find.byTooltip('Open navigation').first);
      await _settle(tester);
      expect(find.byType(Drawer), findsOneWidget);

      backend.statusError = _unauthorized();
      await _nextPoll(tester);
      expect(find.byType(Drawer), findsNothing);
      expect(_section(SettingsCategory.account), findsOneWidget);
      await tester.tap(find.text('page action'));
      await tester.pump();
      expect(h.taps, ['settings']);
      await unmountChat(tester);
    });
  });

  group('a 401 where a sign-in alone cannot fix it', () {
    Future<_Harness> rejected(WidgetTester tester, ServerCapabilities? caps,
        {String? token, String? apiKey}) async {
      final backend = FakeChatBackend()..capabilities = caps;
      final h = await _pump(tester, backend, credentials,
          token: token, apiKey: apiKey);
      await _settle(tester);
      backend.statusError = _unauthorized();
      await _nextPoll(tester);
      return h;
    }

    testWidgets('both, key withheld: Connection, and the session is kept',
        (tester) async {
      final h = await rejected(tester, _both, token: _tokenA);
      expect(_section(SettingsCategory.connection), findsOneWidget);
      expect(find.text('$_host needs its API key as well as a sign-in.'),
          findsOneWidget);
      expect(h.settings.accountSession?.token, _tokenA);
      expect(h.changes, isEmpty);
      expect(credentials.values[_accountKey], _record(_tokenA));
      await unmountChat(tester);
    });

    testWidgets('both, key and session sent: either may be wrong; kept',
        (tester) async {
      final h = await rejected(tester, _both, token: _tokenA, apiKey: 'k');
      expect(_section(SettingsCategory.connection), findsOneWidget);
      expect(find.text('$_host did not accept the API key or the sign-in.'),
          findsOneWidget);
      expect(h.settings.accountSession?.token, _tokenA);
      expect(credentials.values[_accountKey], _record(_tokenA));
      await unmountChat(tester);
    });

    testWidgets('both, key sent and no session: the sign-in is missing',
        (tester) async {
      await rejected(tester, _both, apiKey: 'k');
      expect(_section(SettingsCategory.account), findsOneWidget);
      expect(find.text('$_host needs a sign-in as well as the API key.'),
          findsOneWidget);
      await unmountChat(tester);
    });

    testWidgets('key-only server with no key (a web reload): asks for one',
        (tester) async {
      await rejected(tester, _keyOnly);
      expect(_section(SettingsCategory.connection), findsOneWidget);
      expect(find.text('Enter the API key for $_host.'), findsOneWidget);
      await unmountChat(tester);
    });

    testWidgets('key-only server with a key: says the key was refused',
        (tester) async {
      await rejected(tester, _keyOnly, apiKey: 'k');
      expect(_section(SettingsCategory.connection), findsOneWidget);
      expect(find.text('$_host did not accept the API key.'), findsOneWidget);
      await unmountChat(tester);
    });

    testWidgets('policy unknown: wording fits any mode, session kept',
        (tester) async {
      final h = await rejected(tester, null, token: _tokenA);
      expect(_section(SettingsCategory.account), findsOneWidget);
      expect(find.text('$_host did not accept the API key or the sign-in.'),
          findsOneWidget);
      expect(h.settings.accountSession?.token, _tokenA);
      expect(credentials.values[_accountKey], _record(_tokenA));
      await unmountChat(tester);
    });

    testWidgets('policy unknown and nothing sent: sign in or add a key',
        (tester) async {
      await rejected(tester, null);
      expect(find.text('Sign in or add an API key to use $_host.'),
          findsOneWidget);
      await unmountChat(tester);
    });

    testWidgets('a 403 role limit keeps the session and the page',
        (tester) async {
      final backend = FakeChatBackend()..capabilities = _either;
      final h = await _pump(tester, backend, credentials, token: _tokenA);
      await _settle(tester);
      backend.statusError = SonderException('admin only', httpStatus: 403);
      await _nextPoll(tester);
      expect(_onSettings, findsNothing);
      expect(h.settings.accountSession?.token, _tokenA);
      expect(h.changes, isEmpty);
      expect(credentials.values[_accountKey], _record(_tokenA));
      await unmountChat(tester);
    });
  });
}
