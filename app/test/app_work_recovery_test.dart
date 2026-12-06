import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:sonder_runtime/app_control.dart';
import 'package:sonder_runtime/app_work_screen.dart';
import 'package:sonder_runtime/theme.dart';

import 'app_control_test.dart' as fixture;
import 'app_work_test.dart' as data;

const _workId =
    'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa';
const _attemptId =
    'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb';
const _attachDigest =
    'cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc';
const _verifyDigest =
    'dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd';

Map<String, Object?> _pendingWork({int revision = 4}) => {
      ...data.work(state: 'verification_pending', revision: revision),
      'pending': {
        'kind': 'verification_approval',
        'identity': {
          'continuation_id': 'cont-1',
          'verification_id': 'ver-1',
          'parent_session_id': 'parent:one',
          'parent_grant_revision': 1,
          'generation': 1,
          'bundle_digest': 'e' * 64,
          'command_id': 'cmd-1',
          'projection_digest': 'f' * 64,
          'projection_revision': 1,
        },
        'approval': {
          'tool': 'workspace_run',
          'surface': 'app-control',
          'call_digest': _verifyDigest,
          'call_id': _verifyDigest.substring(0, 16),
          'expires_at': 4102444800,
        },
      },
    };

Map<String, Object?> _recoveryPayload({
  required String phase,
  required String code,
  bool busy = false,
  String? approvalDigest,
  Map<String, Object?>? workRecord,
}) =>
    {
      'ok': true,
      'recovery': {
        'attempt_id': _attemptId,
        'work_id': _workId,
        'phase': phase,
        'code': code,
        'busy': busy,
        if (approvalDigest != null)
          'approval': {
            'tool': 'workspace_run',
            'surface': 'app-control',
            'call_digest': approvalDigest,
            'call_id': approvalDigest.substring(0, 16),
            'expires_at': 4102444800,
          },
        if (workRecord != null) 'work': workRecord,
      },
    };

void main() {
  testWidgets(
    'work screen drives prepare, attach, approvals, resume, and close recovery with plain wording',
    (tester) async {
      tester.view.physicalSize = const Size(1000, 1600);
      tester.view.devicePixelRatio = 1;
      addTearDown(() {
        tester.view.resetPhysicalSize();
        tester.view.resetDevicePixelRatio();
      });

      final requests = <(String, String, String)>[];
      var attachCalls = 0;
      var resumeCalls = 0;

      final client = AppControlClient(
        context: fixture.context,
        transportFactory: () => MockClient((request) async {
          final path = request.url.path;
          requests.add((request.method, path, request.body));
          if (path.endsWith('/enroll')) {
            return http.Response(jsonEncode(fixture.enrollment()), 201);
          }
          if (path.endsWith('/selection')) {
            return http.Response(
              jsonEncode({
                'ok': true,
                'selection': {
                  'selection_id': 's1',
                  'binding_id': 'b1',
                  'binding_revision': 1,
                  'epoch': 1,
                },
              }),
              200,
            );
          }
          if (request.method == 'POST' && path == '/v1/app-control/work') {
            final body = jsonDecode(request.body) as Map;
            return http.Response(
              jsonEncode({
                'ok': true,
                'work': data.work(),
                'receipt': {
                  'command_id': body['command_id'],
                  'action': 'prepare_work',
                  'result_code': 'COMMITTED',
                  'entity_id': _workId,
                  'entity_revision': 1,
                  'selection_epoch': null,
                },
              }),
              200,
            );
          }
          if (request.method == 'POST' &&
              path == '/v1/app-control/work/$_workId/execute') {
            return http.Response(
              jsonEncode({
                'ok': true,
                'work': data.work(state: 'running', revision: 2),
              }),
              202,
            );
          }
          if (request.method == 'GET' &&
              path == '/v1/app-control/work/$_workId') {
            return http.Response(
              jsonEncode({'ok': true, 'work': _pendingWork()}),
              200,
            );
          }
          if (request.method == 'POST' &&
              path == '/v1/app-control/work/$_workId/recovery') {
            final body = jsonDecode(request.body) as Map<String, dynamic>;
            expect(body.keys.toSet(), {
              'attachment_command_id',
              'completion_command_id',
            });
            return http.Response(
              jsonEncode(
                _recoveryPayload(
                  phase: 'preparing',
                  code: 'PREPARATION_ACCEPTED',
                  busy: true,
                ),
              ),
              202,
            );
          }
          if (request.method == 'GET' &&
              path == '/v1/app-control/recovery/$_attemptId') {
            return http.Response(
              jsonEncode(
                _recoveryPayload(
                  phase: 'prepared',
                  code: 'EXPLICIT_ATTACHMENT_REQUIRED',
                  workRecord: _pendingWork(),
                ),
              ),
              200,
            );
          }
          if (request.method == 'POST' &&
              path == '/v1/app-control/recovery/$_attemptId/attach') {
            expect(request.body, '{}');
            attachCalls += 1;
            if (attachCalls == 1) {
              return http.Response(
                jsonEncode(
                  _recoveryPayload(
                    phase: 'attachment_pending',
                    code: 'APPROVAL_PENDING',
                    approvalDigest: _attachDigest,
                    workRecord: _pendingWork(),
                  ),
                ),
                202,
              );
            }
            return http.Response(
              jsonEncode(
                _recoveryPayload(
                  phase: 'attached',
                  code: 'EXPLICIT_VERIFICATION_RESUME_REQUIRED',
                  workRecord: _pendingWork(),
                ),
              ),
              202,
            );
          }
          if (request.method == 'POST' &&
              path == '/v1/app-control/recovery/$_attemptId/resume') {
            expect(request.body, '{}');
            resumeCalls += 1;
            if (resumeCalls == 1) {
              return http.Response(
                jsonEncode(
                  _recoveryPayload(
                    phase: 'approval_pending',
                    code: 'APPROVAL_PENDING',
                    approvalDigest: _verifyDigest,
                    workRecord: _pendingWork(),
                  ),
                ),
                202,
              );
            }
            return http.Response(
              jsonEncode(
                _recoveryPayload(
                  phase: 'terminal',
                  code: 'RECOVERED_CERTIFIED',
                  workRecord: {
                    ...data.work(state: 'terminal', revision: 5),
                    'completion': {'phase': 'certified_after_return'},
                  },
                ),
              ),
              202,
            );
          }
          if (request.method == 'POST' &&
              path == '/v1/app-control/recovery/$_attemptId/close') {
            expect(request.body, '{}');
            return http.Response(
              jsonEncode(
                _recoveryPayload(
                  phase: 'closed',
                  code: 'LOCAL_HANDLE_CLOSED',
                ),
              ),
              202,
            );
          }
          return http.Response('{"ok":false}', 500);
        }),
      );

      await client.enroll(project: 'demo', password: 'disposable-password');
      await client.loadSelection();
      await client.prepareWork(prompt: 'Verify the workspace changes');
      await client.executeWork();
      await client.refreshWork();

      await tester.pumpWidget(
        MaterialApp(
          theme: SonderTheme.dark,
          home: AppWorkScreen(client: client),
        ),
      );
      await tester.pumpAndSettle();

      expect(
        find.textContaining('App recovery is not available in this workflow'),
        findsNothing,
      );
      expect(find.text('Prepare recovery'), findsOneWidget);

      await tester.ensureVisible(find.text('Prepare recovery'));
      await tester.tap(find.text('Prepare recovery'));
      await tester.pumpAndSettle();

      expect(find.text('Refresh recovery'), findsOneWidget);
      await tester.ensureVisible(find.text('Refresh recovery'));
      await tester.tap(find.text('Refresh recovery'));
      await tester.pumpAndSettle();

      expect(find.text('Attach recovery'), findsOneWidget);
      await tester.ensureVisible(find.text('Attach recovery'));
      await tester.tap(find.text('Attach recovery'));
      await tester.pumpAndSettle();

      expect(find.text(_attachDigest.substring(0, 16)), findsOneWidget);
      expect(find.text('Attach after approval'), findsOneWidget);

      await tester.ensureVisible(find.text('Attach after approval'));
      await tester.tap(find.text('Attach after approval'));
      await tester.pumpAndSettle();

      expect(find.text('Resume verification'), findsOneWidget);
      await tester.ensureVisible(find.text('Resume verification'));
      await tester.tap(find.text('Resume verification'));
      await tester.pumpAndSettle();

      expect(find.text(_verifyDigest.substring(0, 16)), findsWidgets);
      expect(find.text('Resume after approval'), findsOneWidget);

      await tester.ensureVisible(find.text('Resume after approval'));
      await tester.tap(find.text('Resume after approval'));
      await tester.pumpAndSettle();

      expect(find.text('Host turn recorded'), findsOneWidget);
      expect(find.text('Close recovery'), findsOneWidget);

      await tester.ensureVisible(find.text('Close recovery'));
      await tester.tap(find.text('Close recovery'));
      await tester.pumpAndSettle();

      expect(
        requests.map((r) => '${r.$1} ${r.$2}').toList(),
        containsAllInOrder([
          'POST /v1/app-control/work/$_workId/recovery',
          'GET /v1/app-control/recovery/$_attemptId',
          'POST /v1/app-control/recovery/$_attemptId/attach',
          'POST /v1/app-control/recovery/$_attemptId/attach',
          'POST /v1/app-control/recovery/$_attemptId/resume',
          'POST /v1/app-control/recovery/$_attemptId/resume',
          'POST /v1/app-control/recovery/$_attemptId/close',
        ]),
      );
      expect(tester.takeException(), isNull);
      await tester.pumpWidget(const SizedBox.shrink());
      client.dispose();
    },
  );

  testWidgets(
    'reconnected session loads existing task ID, preserves command IDs across unknown preparation, and explains busy or unavailable errors',
    (tester) async {
      tester.view.physicalSize = const Size(1000, 1600);
      tester.view.devicePixelRatio = 1;
      addTearDown(() {
        tester.view.resetPhysicalSize();
        tester.view.resetDevicePixelRatio();
      });

      final prepareBodies = <String>[];
      final refusedBodies = <String>[];
      var nextErrorCode = '';
      var nextErrorStatus = 503;
      var failTransportOnce = true;

      final client = AppControlClient(
        context: fixture.context,
        transportFactory: () => MockClient((request) async {
          final path = request.url.path;
          if (path.endsWith('/enroll')) {
            return http.Response(jsonEncode(fixture.enrollment()), 201);
          }
          if (path.endsWith('/selection')) {
            return http.Response(
              jsonEncode({
                'ok': true,
                'selection': {
                  'selection_id': 's1',
                  'binding_id': 'b1',
                  'binding_revision': 1,
                  'epoch': 1,
                },
              }),
              200,
            );
          }
          if (request.method == 'GET' &&
              path == '/v1/app-control/work/$_workId') {
            return http.Response(
              jsonEncode({'ok': true, 'work': _pendingWork()}),
              200,
            );
          }
          if (request.method == 'POST' &&
              path == '/v1/app-control/work/$_workId/recovery') {
            if (nextErrorCode.isNotEmpty) {
              final code = nextErrorCode;
              nextErrorCode = '';
              refusedBodies.add(request.body);
              return http.Response(
                jsonEncode({
                  'ok': false,
                  'error': {'code': code},
                }),
                nextErrorStatus,
              );
            }
            prepareBodies.add(request.body);
            if (failTransportOnce) {
              failTransportOnce = false;
              throw http.ClientException('connection dropped');
            }
            return http.Response(
              jsonEncode(
                _recoveryPayload(
                  phase: 'prepared',
                  code: 'EXPLICIT_ATTACHMENT_REQUIRED',
                  workRecord: _pendingWork(),
                ),
              ),
              202,
            );
          }
          return http.Response('{"ok":false}', 500);
        }),
      );

      await client.enroll(project: 'demo', password: 'disposable-password');
      await client.loadSelection();

      await tester.pumpWidget(
        MaterialApp(
          theme: SonderTheme.dark,
          home: AppWorkScreen(client: client),
        ),
      );
      await tester.pumpAndSettle();

      expect(find.text('Load existing task'), findsOneWidget);
      await tester.tap(find.text('Load existing task'));
      await tester.pumpAndSettle();
      await tester.enterText(find.byKey(const Key('load-work-id')), _workId);
      await tester.tap(find.text('Load task'));
      await tester.pumpAndSettle();

      expect(find.text('Verification needs approval'), findsOneWidget);

      nextErrorCode = 'APP_RECOVERY_BUSY';
      nextErrorStatus = 429;
      await tester.ensureVisible(find.text('Prepare recovery'));
      await tester.tap(find.text('Prepare recovery'));
      await tester.pumpAndSettle();
      expect(find.textContaining('busy'), findsOneWidget);

      nextErrorCode = 'APP_RECOVERY_UNAVAILABLE';
      nextErrorStatus = 503;
      await tester.tap(find.text('Prepare recovery'));
      await tester.pumpAndSettle();
      expect(find.textContaining('unavailable'), findsOneWidget);

      // Both refusals above were raised before dispatch, so each released
      // its command IDs and Prepare recovery was offered again.
      expect(find.text('Check same recovery'), findsNothing);
      expect(refusedBodies, hasLength(2));
      expect(refusedBodies[0], isNot(refusedBodies[1]));

      // 503 APP_CONTROL_UNAVAILABLE is the server's catch-all and can follow
      // a dispatched preparation: the command IDs stay held and only the
      // same-ID check is offered.
      nextErrorCode = 'APP_CONTROL_UNAVAILABLE';
      nextErrorStatus = 503;
      await tester.tap(find.text('Prepare recovery'));
      await tester.pumpAndSettle();
      expect(find.text('Check same recovery'), findsOneWidget);
      expect(find.text('Prepare recovery'), findsNothing);
      expect(client.workRecoveryPreparationPending, isTrue);
      expect(refusedBodies, hasLength(3));

      // Transport loss retains the exact attachment/completion command IDs.
      await tester.tap(find.text('Check same recovery'));
      await tester.pumpAndSettle();
      expect(find.text('Check same recovery'), findsOneWidget);

      await tester.tap(find.text('Check same recovery'));
      await tester.pumpAndSettle();
      expect(prepareBodies, hasLength(2));
      expect(prepareBodies[0], prepareBodies[1]);
      expect(prepareBodies[0], refusedBodies[2]);
      expect(find.text('Attach recovery'), findsOneWidget);

      expect(tester.takeException(), isNull);
      await tester.pumpWidget(const SizedBox.shrink());
      client.dispose();
    },
  );
}
