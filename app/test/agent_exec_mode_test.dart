// Agent execution mode sits in the exec-mode pickers behind a confirm, and
// only for a sign-in the server would accept it from (developer or admin,
// the `host_tools` feature).
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:sonder_runtime/models.dart';
import 'package:sonder_runtime/settings.dart';
import 'package:sonder_runtime/settings/execution_mode_choice.dart';
import 'package:sonder_runtime/settings_screen.dart';
import 'package:sonder_runtime/shell/chat_session.dart';
import 'package:sonder_runtime/theme.dart';

import 'chat_fakes.dart';
import 'settings_connect_test.dart' show FakeConnection, pumpSettings;

const _confirm = Key('agent-mode-confirm');
const _cancel = Key('agent-mode-confirm-cancel');
const _accept = Key('agent-mode-confirm-accept');

Future<void> _openDialog(WidgetTester tester) async {
  await tester.tap(find.byKey(const Key('composer-actions')));
  await tester.pumpAndSettle();
  await tester.tap(find.byKey(const Key('composer-action-execution-mode')));
  await tester.pumpAndSettle();
}

Future<void> _submit(WidgetTester tester, String text) async {
  await tester.enterText(find.byType(TextField), text);
  await tester.testTextInput.receiveAction(TextInputAction.send);
  await tester.pump();
  await tester.pump(const Duration(milliseconds: 300));
}

void main() {
  group('one rule for "agent allowed"', () {
    const denied = AllowedFeatures(hostTools: false, hostAdmin: false);
    test('the most specific answer wins; unknown means yes', () {
      expect(agentModeAllowedFor(), isTrue);
      expect(agentModeAllowedFor(statusFeatures: denied), isFalse);
      expect(
          agentModeAllowedFor(statusFeatures: const AllowedFeatures()), isTrue);
      // Capabilities with no role and not public say nothing yet.
      expect(
          agentModeAllowedFor(
              capabilities: const ServerCapabilities(allowedFeatures: denied),
              statusFeatures: const AllowedFeatures()),
          isTrue);
      expect(
          agentModeAllowedFor(
              capabilities: const ServerCapabilities(
                  role: 'user', allowedFeatures: denied)),
          isFalse);
      // A publicly hosted server is authoritative before any role is known.
      expect(
          agentModeAllowedFor(
              capabilities: const ServerCapabilities(
                  publicHosting: true, allowedFeatures: denied),
              statusFeatures: const AllowedFeatures()),
          isFalse);
      expect(
          agentModeAllowedFor(
              whoami: const WhoamiInfo(allowedFeatures: denied),
              capabilities: const ServerCapabilities(
                  role: 'admin', allowedFeatures: AllowedFeatures())),
          isFalse);
      expect(
          agentModeAllowedFor(
              whoami: const WhoamiInfo(),
              capabilities: const ServerCapabilities(
                  role: 'user', allowedFeatures: denied)),
          isTrue);
    });
  });

  group('a saved agent mode does not outlive its permission', () {
    test('losing host_tools drops Agent to Auto and persists it', () async {
      SharedPreferences.setMockInitialValues({});
      final settings =
          Settings(serverUrl: 'http://x.test', executionMode: 'agent');
      final backend = FakeChatBackend();
      final session =
          ChatSession(settings: settings, backendFactory: (_) => backend);
      addTearDown(session.dispose);
      expect(session.chat.executionMode, 'agent');

      backend.whoami = const WhoamiInfo(
          role: 'user',
          allowedFeatures: AllowedFeatures(hostTools: false, hostAdmin: false));
      await session.chat.refreshWhoami();
      expect(session.chat.agentModeAllowed, isFalse);
      expect(session.chat.executionMode, isNull);
      expect(settings.executionMode, isNull);
      await pumpEventQueue();
      final p = await SharedPreferences.getInstance();
      expect(p.getString('sonder_execution_mode'), isNull);
    });

    test('an allowed sign-in keeps Agent', () async {
      SharedPreferences.setMockInitialValues({});
      final settings =
          Settings(serverUrl: 'http://x.test', executionMode: 'agent');
      final backend = FakeChatBackend()
        ..whoami = const WhoamiInfo(role: 'admin');
      final session =
          ChatSession(settings: settings, backendFactory: (_) => backend);
      addTearDown(session.dispose);
      await session.chat.refreshWhoami();
      expect(session.chat.executionMode, 'agent');
      expect(settings.executionMode, 'agent');
    });

    test('a different sign-in never inherits Agent', () async {
      SharedPreferences.setMockInitialValues({});
      final settings = Settings(
          serverUrl: 'http://x.test', apiKey: 'a', executionMode: 'agent');
      final session = ChatSession(
          settings: settings, backendFactory: (_) => FakeChatBackend());
      addTearDown(session.dispose);
      expect(session.chat.executionMode, 'agent');

      session.syncSettings(settings.copyWith(apiKey: 'b'));
      expect(session.chat.executionMode, isNull);
      expect(session.settings.executionMode, isNull);
    });

    test('an unchanged identity keeps Agent through a settings sync', () {
      SharedPreferences.setMockInitialValues({});
      final settings =
          Settings(serverUrl: 'http://x.test', executionMode: 'agent');
      final session = ChatSession(
          settings: settings, backendFactory: (_) => FakeChatBackend());
      addTearDown(session.dispose);
      session.syncSettings(settings.copyWith(temperature: 0.5));
      expect(session.chat.executionMode, 'agent');
    });
  });

  group('choices', () {
    test('agent is recognized, labelled and only listed when allowed', () {
      expect(normalizeExecutionMode('agent'), 'agent');
      expect(normalizeExecutionMode(' AGENT '), 'agent');
      expect(parseExecutionModeInput('agent'), (true, 'agent'));
      expect(executionModeShortLabel('agent'), 'Agent');
      expect(executionModeLabel('agent'), 'agent');
      expect(executionModeDescription('agent'), contains('change files'));
      expect(
          executionModeOptionsFor(agentAllowed: false), executionModeOptions);
      expect(executionModeOptionsFor(agentAllowed: true),
          [...executionModeOptions, 'agent']);
      expect(executionModeOptions, isNot(contains('agent')));
    });
  });

  group('chat', () {
    testWidgets(
        'the dialog lists Agent; Cancel leaves the mode alone, '
        'Confirm sets it and the next turn carries it', (tester) async {
      final backend = FakeChatBackend()..autoReply = 'ok';
      final settings = await pumpChat(tester, backend);

      await _openDialog(tester);
      expect(
          find.byKey(const Key('execution-mode-dialog-agent')), findsOneWidget);
      await tester.tap(find.byKey(const Key('execution-mode-dialog-agent')));
      await tester.pumpAndSettle();
      expect(find.byKey(_confirm), findsOneWidget);
      expect(
          find.textContaining('change files and run commands'), findsOneWidget);

      // Cancel: nothing changes, nothing is announced.
      await tester.tap(find.byKey(_cancel));
      await tester.pumpAndSettle();
      expect(find.byKey(_confirm), findsNothing);
      expect(settings.executionMode, isNull);
      expect(find.textContaining('Execution mode set to'), findsNothing);
      expect(find.byKey(const Key('composer-execution-mode-picker')),
          findsNothing);

      // Confirm: set.
      await _openDialog(tester);
      await tester.tap(find.byKey(const Key('execution-mode-dialog-agent')));
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(_accept));
      await tester.pumpAndSettle();
      expect(settings.executionMode, 'agent');
      expect(find.text('Exec: Agent'), findsOneWidget);

      await _submit(tester, 'fix the build');
      expect(backend.lastTurn.request.executionMode, 'agent');
      await unmountChat(tester);
    });

    testWidgets('the composer pill asks too, and going back to Auto does not',
        (tester) async {
      final backend = FakeChatBackend()..autoReply = 'ok';
      final settings = await pumpChat(tester, backend);
      await _openDialog(tester);
      await tester.tap(find.byKey(const Key('execution-mode-dialog-ensemble')));
      await tester.pumpAndSettle();
      expect(settings.executionMode, 'ensemble');
      // Let the "Execution mode set" toast go; it floats over the pill.
      await tester.pump(const Duration(seconds: 6));
      await tester.pumpAndSettle();

      await tester.tap(find.byKey(const Key('composer-execution-mode-picker')));
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(const Key('execution-mode-option-agent')));
      await tester.pumpAndSettle();
      expect(find.byKey(_confirm), findsOneWidget);
      await tester.tap(find.byKey(_cancel));
      await tester.pumpAndSettle();
      expect(settings.executionMode, 'ensemble');

      await tester.tap(find.byKey(const Key('composer-execution-mode-picker')));
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(const Key('execution-mode-option-agent')));
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(_accept));
      await tester.pumpAndSettle();
      expect(settings.executionMode, 'agent');

      await tester.tap(find.byKey(const Key('composer-execution-mode-picker')));
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(const Key('execution-mode-option-auto')));
      await tester.pumpAndSettle();
      expect(find.byKey(_confirm), findsNothing);
      expect(settings.executionMode, isNull);
      await unmountChat(tester);
    });

    testWidgets('/exec_mode agent asks, and Cancel keeps the mode',
        (tester) async {
      final backend = FakeChatBackend()..autoReply = 'ok';
      final settings = await pumpChat(tester, backend);
      await _submit(tester, '/exec_mode agent');
      expect(find.byKey(_confirm), findsOneWidget);
      await tester.tap(find.byKey(_cancel));
      await tester.pumpAndSettle();
      expect(settings.executionMode, isNull);
      expect(backend.turns, isEmpty);

      await _submit(tester, '/exec_mode agent');
      await tester.tap(find.byKey(_accept));
      await tester.pumpAndSettle();
      expect(settings.executionMode, 'agent');
      expect(backend.turns, isEmpty);
      await unmountChat(tester);
    });

    testWidgets(
        'a sign-in without developer authority neither sees nor can '
        'type its way to Agent', (tester) async {
      final backend = FakeChatBackend()
        ..autoReply = 'ok'
        ..whoami = const WhoamiInfo(
          role: 'user',
          publicHosting: true,
          allowedFeatures: AllowedFeatures(hostTools: false, hostAdmin: false),
        );
      final settings = await pumpChat(tester, backend);
      await tester.pump(const Duration(milliseconds: 200));

      await _openDialog(tester);
      expect(find.byKey(const Key('execution-mode-dialog-fanout')),
          findsOneWidget);
      expect(
          find.byKey(const Key('execution-mode-dialog-agent')), findsNothing);
      await tester.tapAt(const Offset(5, 5));
      await tester.pumpAndSettle();

      await _submit(tester, '/exec_mode agent');
      expect(find.byKey(_confirm), findsNothing);
      expect(find.textContaining('needs a developer or administrator'),
          findsOneWidget);
      expect(settings.executionMode, isNull);
      await unmountChat(tester);
    });
  });

  group('settings', () {
    testWidgets(
        'the Agent chip asks first; Cancel stages nothing, Confirm '
        'stages it', (tester) async {
      await pumpSettings(tester,
          connection: FakeConnection(), category: SettingsCategory.general);
      final chip = find.byKey(const Key('settings-execution-mode-agent'));
      await tester.ensureVisible(chip);
      await tester.tap(chip);
      await tester.pumpAndSettle();
      expect(find.byKey(_confirm), findsOneWidget);
      await tester.tap(find.byKey(_cancel));
      await tester.pumpAndSettle();
      expect(find.byKey(const Key('settings-save')), findsNothing);
      expect(
          tester
              .widget<ChoiceChip>(
                  find.byKey(const Key('settings-execution-mode-auto')))
              .selected,
          isTrue);

      await tester.tap(chip);
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(_accept));
      await tester.pumpAndSettle();
      expect(find.byKey(const Key('settings-save')), findsOneWidget);
      expect(tester.widget<ChoiceChip>(chip).selected, isTrue);
    });

    testWidgets('the selector hides Agent unless allowed', (tester) async {
      Widget selector(bool allowed) => MaterialApp(
            theme: SonderTheme.dark,
            home: Scaffold(
              body: ExecutionModeSelector(
                value: null,
                onChanged: (_) {},
                agentAllowed: allowed,
              ),
            ),
          );
      await tester.pumpWidget(selector(false));
      expect(
          find.byKey(const Key('settings-execution-mode-agent')), findsNothing);
      await tester.pumpWidget(selector(true));
      expect(find.byKey(const Key('settings-execution-mode-agent')),
          findsOneWidget);
    });
  });
}
