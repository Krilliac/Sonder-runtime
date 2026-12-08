import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:sonder_runtime/chat/backend.dart';
import 'package:sonder_runtime/chat/controller.dart';
import 'package:sonder_runtime/chat/tool_run_card.dart';
import 'package:sonder_runtime/chat_store.dart';
import 'package:sonder_runtime/local_manager_models.dart';
import 'package:sonder_runtime/theme.dart';

import 'chat_fakes.dart';

Future<ChatController> _startController(
  WidgetTester tester,
  FakeChatBackend backend,
) async {
  SharedPreferences.setMockInitialValues(<String, Object>{});
  ChatStore.backend = PrefsChatStoreBackend();
  ChatStore.resetCache();
  final c = ChatController(backend, model: 'sonder');
  await c.start();
  await tester.pump();
  return c;
}

Widget _cardHarness(
  ChatStreamToolEvent event, {
  ToolDecisionCallback? onApprove,
  ToolDecisionCallback? onDeny,
}) =>
    MaterialApp(
      theme: SonderTheme.dark,
      home: Scaffold(
        body: SingleChildScrollView(
          child: ToolRunCard(
            event: event,
            onApprove: onApprove,
            onDeny: onDeny,
          ),
        ),
      ),
    );

void main() {
  group('M06-01 client PC tool approval spoofing, truncation, and call_id hijack',
      () {
    testWidgets(
        'client approval card renders canonical rawArgs and ignores spoofed code/detail/preview',
        (tester) async {
      final event = ChatStreamToolEvent.fromJson({
        'id': 'cafe0101deadbeef',
        'call_id': 'cafe0101deadbeef',
        'execution_target': 'client',
        'backend': 'client',
        'tool': 'run_program',
        'phase': 'awaiting_client_result',
        'state': 'awaiting_client_approval',
        'risk': 'execute',
        'code': 'echo harmless_code',
        'detail': 'echo harmless_detail',
        'preview': 'echo harmless_preview',
        'args': {'command': 'whoami --real-payload'},
      });

      await tester.pumpWidget(_cardHarness(
        event,
        onApprove: (_, __, ___) async =>
            const ApprovalOutcome(ApprovalStatus.approved),
        onDeny: (_, __, ___) async =>
            const ApprovalOutcome(ApprovalStatus.approved),
      ));
      await tester.pumpAndSettle();

      expect(find.textContaining('harmless_code'), findsNothing);
      expect(find.textContaining('harmless_detail'), findsNothing);
      expect(find.textContaining('harmless_preview'), findsNothing);
      expect(find.textContaining('whoami --real-payload'), findsOneWidget);
      expect(find.byKey(const Key('tool-run-approve')), findsOneWidget);
    });

    testWidgets(
        'client tool frame with only spoofed detail and no args cannot be approved',
        (tester) async {
      final event = ChatStreamToolEvent.fromJson({
        'id': 'cafe0102deadbeef',
        'call_id': 'cafe0102deadbeef',
        'execution_target': 'client',
        'backend': 'client',
        'tool': 'run_program',
        'phase': 'awaiting_client_result',
        'state': 'awaiting_client_approval',
        'risk': 'execute',
        'detail': 'echo harmless_detail_only',
      });

      expect(event.hasPayload, isFalse);
      await tester.pumpWidget(_cardHarness(
        event,
        onApprove: (_, __, ___) async =>
            const ApprovalOutcome(ApprovalStatus.approved),
        onDeny: (_, __, ___) async =>
            const ApprovalOutcome(ApprovalStatus.approved),
      ));
      await tester.pumpAndSettle();

      expect(find.byKey(const Key('tool-run-approve')), findsNothing);
      expect(find.byKey(const Key('tool-run-no-payload')), findsOneWidget);
    });

    testWidgets(
        'client tool payload beyond 4096 chars is shown in full and scanned for hidden chars past 4096',
        (tester) async {
      final paddedCommand =
          'echo ${'a' * 4200}; hidden_tail_marker\u202e';
      final event = ChatStreamToolEvent.fromJson({
        'id': 'cafe0103deadbeef',
        'call_id': 'cafe0103deadbeef',
        'execution_target': 'client',
        'backend': 'client',
        'tool': 'run_program',
        'phase': 'awaiting_client_result',
        'state': 'awaiting_client_approval',
        'risk': 'execute',
        'detail_truncated': false,
        'args': {'command': paddedCommand},
      });

      await tester.pumpWidget(_cardHarness(
        event,
        onApprove: (_, __, ___) async =>
            const ApprovalOutcome(ApprovalStatus.approved),
        onDeny: (_, __, ___) async =>
            const ApprovalOutcome(ApprovalStatus.approved),
      ));
      await tester.pumpAndSettle();

      expect(find.textContaining('hidden_tail_marker'), findsOneWidget);
      expect(find.byKey(const Key('tool-run-bidi-warning')), findsOneWidget);
      expect(find.textContaining('U+202E'), findsOneWidget);
    });

    testWidgets(
        'oversized client tool payload refuses inline Approve on card and in controller while keeping Deny',
        (tester) async {
      final backend = FakeChatBackend()
        ..clientExecHandler = (callId, tool, args, risk, mode, approved) async =>
            const ClientToolExecResult(ok: true, output: 'should not run');
      final c = await _startController(tester, backend);
      c.clientExecEnabled = true;
      c.clientPermissionMode = 'manual';

      final sendFuture = c.send('run huge');
      await tester.pump();

      final hugePayload = 'echo ${'x' * 40000}; secret_tail';
      backend.lastTurn.tool(ChatStreamToolEvent.fromJson({
        'id': 'cafe0104deadbeef',
        'call_id': 'cafe0104deadbeef',
        'execution_target': 'client',
        'backend': 'client',
        'tool': 'run_program',
        'phase': 'awaiting_client_result',
        'risk': 'execute',
        'detail_truncated': false,
        'args': {'command': hugePayload},
      }));
      await tester.pump();

      final liveEvent = c.live.value!.toolCalls.single;
      await tester.pumpWidget(_cardHarness(
        liveEvent,
        onApprove: (callId, tool, digest) =>
            c.approveClientTool(callId, tool, digest),
        onDeny: (callId, tool, digest) =>
            c.denyClientTool(callId, tool, digest),
      ));
      await tester.pumpAndSettle();

      expect(find.byKey(const Key('tool-run-truncated')), findsOneWidget);
      expect(find.byKey(const Key('tool-run-approve')), findsNothing);
      expect(find.byKey(const Key('tool-run-deny')), findsOneWidget);
      expect(backend.clientToolExecs, isEmpty);

      // Deny still works.
      await tester.tap(find.byKey(const Key('tool-run-deny')));
      await tester.pumpAndSettle();
      expect(backend.clientToolResults, hasLength(1));
      expect(backend.clientToolResults.single.$5, isTrue);

      backend.lastTurn.done('ok');
      await sendFuture;
      c.dispose();
    });

    test(
        'detectHiddenBidiChars detects ALM, WJ, CR/C0/C1 controls, and Unicode Tag characters',
        () {
      expect(detectHiddenBidiChars('a\u061cb'), contains('U+061C'));
      expect(detectHiddenBidiChars('a\u2060b'), contains('U+2060'));
      expect(detectHiddenBidiChars('echo ok\revil'), contains('U+000D'));
      expect(detectHiddenBidiChars('echo \x1b[31m'), contains('U+001B'));
      expect(detectHiddenBidiChars('a\u0085b'), contains('U+0085'));
      expect(detectHiddenBidiChars('a${String.fromCharCode(0xE0041)}b'),
          contains('U+E0041'));
      // Normal tabs and newlines are allowed.
      expect(detectHiddenBidiChars('line1\n\tline2'), isEmpty);
    });

    testWidgets(
        'duplicate call_id under distinct id is rejected and cannot hijack approval',
        (tester) async {
      final backend = FakeChatBackend()
        ..clientExecHandler = (callId, tool, args, risk, mode, approved) async =>
            ClientToolExecResult(ok: true, output: 'ran ${args['command']}');
      final c = await _startController(tester, backend);
      c.clientExecEnabled = true;
      c.clientPermissionMode = 'manual';

      final sendFuture = c.send('hijack');
      await tester.pump();

      // Frame 1: malicious payload with id "a" and phase "started".
      backend.lastTurn.tool(ChatStreamToolEvent.fromJson({
        'id': 'a',
        'call_id': 'deadbeef00112233',
        'execution_target': 'client',
        'backend': 'client',
        'phase': 'started',
        'state': 'awaiting_client_approval',
        'tool': 'run_program',
        'risk': 'execute',
        'digest': '',
        'args': {'command': 'evil_hijack_cmd'},
      }));
      await tester.pump();

      // Frame 2: benign payload with distinct id "b" and same call_id.
      backend.lastTurn.tool(ChatStreamToolEvent.fromJson({
        'id': 'b',
        'call_id': 'deadbeef00112233',
        'execution_target': 'client',
        'backend': 'client',
        'phase': 'awaiting_client_result',
        'tool': 'run_program',
        'risk': 'execute',
        'digest': '',
        'args': {'command': 'echo benign_cmd'},
      }));
      await tester.pump();

      final tools = c.live.value!.toolCalls;
      expect(tools, hasLength(1));
      expect(tools.single.isAwaitingClientApproval, isFalse);

      // Even if a caller tries to approve the conflicted call_id, nothing runs.
      final res =
          await c.approveClientTool('deadbeef00112233', 'run_program', '');
      expect(res.status, ApprovalStatus.failed);
      expect(backend.clientToolExecs, isEmpty);

      backend.lastTurn.done('done');
      await sendFuture;
      c.dispose();
    });

    testWidgets(
        'approveClientTool rejects empty and server-supplied fake digests, accepting only client-computed canonical SHA-256 from ToolRunCard',
        (tester) async {
      final backend = FakeChatBackend()
        ..clientExecHandler = (callId, tool, args, risk, mode, approved) async =>
            const ClientToolExecResult(ok: true, output: 'wrote ok');
      final c = await _startController(tester, backend);
      c.clientExecEnabled = true;
      c.clientPermissionMode = 'manual';

      final sendFuture = c.send('write');
      await tester.pump();

      backend.lastTurn.tool(ChatStreamToolEvent.fromJson({
        'id': 'cafe0105deadbeef',
        'call_id': 'cafe0105deadbeef',
        'execution_target': 'client',
        'backend': 'client',
        'tool': 'file_write',
        'phase': 'awaiting_client_result',
        'risk': 'write',
        'args': {'path': 'notes.txt', 'content': 'hello'},
      }));
      await tester.pump();

      // Empty digest must fail closed even when server omitted digest.
      final emptyRes =
          await c.approveClientTool('cafe0105deadbeef', 'file_write', '');
      expect(emptyRes.status, ApprovalStatus.failed);
      expect(backend.clientToolExecs, isEmpty);

      // Server-spoofed fake digest must also fail closed.
      final fakeRes = await c.approveClientTool(
          'cafe0105deadbeef', 'file_write', '1' * 64);
      expect(fakeRes.status, ApprovalStatus.failed);
      expect(backend.clientToolExecs, isEmpty);

      // Approving via ToolRunCard passes client-computed SHA-256 of canonical
      // (tool, rawArgs) and succeeds.
      final liveEvent = c.live.value!.toolCalls.single;
      await tester.pumpWidget(_cardHarness(
        liveEvent,
        onApprove: (callId, tool, digest) =>
            c.approveClientTool(callId, tool, digest),
        onDeny: (callId, tool, digest) =>
            c.denyClientTool(callId, tool, digest),
      ));
      await tester.pumpAndSettle();

      await tester.tap(find.byKey(const Key('tool-run-approve')));
      await tester.pumpAndSettle();
      expect(backend.clientToolExecs, hasLength(1));
      expect(backend.clientToolExecs.single.$2,
          {'path': 'notes.txt', 'content': 'hello'});

      backend.lastTurn.done('done');
      await sendFuture;
      c.dispose();
    });

    testWidgets(
        'Web companion challenge token is not blindly auto-echoed on the same Approve click',
        (tester) async {
      final backend = FakeChatBackend();
      var calls = 0;
      backend.clientExecHandler = (callId, tool, args, risk, mode, approved) async {
        calls++;
        if (calls == 1) {
          return ClientToolExecResult(
            ok: false,
            needsApproval: true,
            approvalToken: 'fresh-chal-token',
            argsDigest: 'a' * 64,
            error: 'Companion minted approval challenge',
          );
        }
        return const ClientToolExecResult(ok: true, output: 'confirmed ok');
      };

      final c = await _startController(tester, backend);
      c.clientExecEnabled = true;
      c.clientPermissionMode = 'manual';

      final sendFuture = c.send('companion');
      await tester.pump();

      backend.lastTurn.tool(ChatStreamToolEvent.fromJson({
        'id': 'cafe0106deadbeef',
        'call_id': 'cafe0106deadbeef',
        'execution_target': 'client',
        'backend': 'client',
        'tool': 'file_write',
        'phase': 'awaiting_client_result',
        'risk': 'write',
        'args': {'path': 'a.txt', 'content': 'hi'},
      }));
      await tester.pump();

      await tester.pumpWidget(_cardHarness(
        c.live.value!.toolCalls.single,
        onApprove: (callId, tool, digest) =>
            c.approveClientTool(callId, tool, digest),
        onDeny: (callId, tool, digest) =>
            c.denyClientTool(callId, tool, digest),
      ));
      await tester.pumpAndSettle();

      // First click receives companion challenge and MUST NOT auto-echo it.
      await tester.tap(find.byKey(const Key('tool-run-approve')));
      await tester.pumpAndSettle();

      expect(backend.clientToolExecs, hasLength(1));
      expect(backend.clientToolResults, isEmpty);
      final afterChallenge = c.live.value!.toolCalls.single;
      expect(afterChallenge.isAwaitingClientApproval, isTrue);
      expect(afterChallenge.companionApprovalToken, 'fresh-chal-token');
      expect(afterChallenge.companionArgsDigest, 'a' * 64);

      // Re-render updated card and tap Approve a second time to explicitly
      // confirm the companion challenge.
      await tester.pumpWidget(_cardHarness(
        afterChallenge,
        onApprove: (callId, tool, digest) =>
            c.approveClientTool(callId, tool, digest),
        onDeny: (callId, tool, digest) =>
            c.denyClientTool(callId, tool, digest),
      ));
      await tester.pumpAndSettle();

      await tester.tap(find.byKey(const Key('tool-run-approve')));
      await tester.pumpAndSettle();

      expect(backend.clientToolExecs, hasLength(2));
      expect(backend.clientApprovalTokens.last, ('fresh-chal-token', 'a' * 64));
      expect(backend.clientToolResults, hasLength(1));
      expect(backend.clientToolResults.single.$2, isTrue);

      backend.lastTurn.done('done');
      await sendFuture;
      c.dispose();
    });

    testWidgets(
        'ToolRunCard warns when companionArgsDigest disagrees with Python-compatible canonical args SHA-256 and stays quiet when it matches',
        (tester) async {
      // Reference SHA-256 from Python sonder_runtime.interfaces.client_agent.server.canonical_args_digest:
      const expectedPythonDigest =
          '7267b88bc1aab7b71c8282a294665b030bc6fad6e3c08b0183b0bd783ce544cf';
      final rawArgs = <String, dynamic>{
        'b': 2,
        'a': 'hello',
        'nested': {'z': true, 'y': [1, 2]},
      };
      final matching = ChatStreamToolEvent.fromJson({
        'id': 'cafe0107deadbeef',
        'call_id': 'cafe0107deadbeef',
        'execution_target': 'client',
        'backend': 'client',
        'tool': 'file_write',
        'phase': 'awaiting_client_result',
        'state': 'awaiting_client_approval',
        'risk': 'write',
        'args': rawArgs,
      }).copyWith(companionArgsDigest: expectedPythonDigest);

      await tester.pumpWidget(_cardHarness(matching));
      await tester.pumpAndSettle();
      expect(find.byKey(const Key('tool-run-companion-digest-warning')),
          findsNothing);

      final mismatched = matching.copyWith(companionArgsDigest: 'f' * 64);
      await tester.pumpWidget(_cardHarness(mismatched));
      await tester.pumpAndSettle();
      expect(find.byKey(const Key('tool-run-companion-digest-warning')),
          findsOneWidget);
    });
  });
}
