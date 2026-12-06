import 'dart:convert';

import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:sonder_runtime/app_control.dart';

import 'app_control_test.dart' as fixture;
import 'app_work_test.dart' as data;

const _workId =
    'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa';
const _otherId =
    '9999999999999999999999999999999999999999999999999999999999999999';
const _attemptId =
    'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb';

Map<String, Object?> _pendingWork() => {
      ...data.work(state: 'verification_pending', revision: 4),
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
          'call_digest': 'd' * 64,
          'call_id': 'd' * 16,
          'expires_at': 4102444800,
        },
      },
    };

Map<String, Object?> _recovery({
  String phase = 'prepared',
  String code = 'EXPLICIT_ATTACHMENT_REQUIRED',
  String workId = _workId,
  String attemptId = _attemptId,
}) =>
    {
      'ok': true,
      'recovery': {
        'attempt_id': attemptId,
        'work_id': workId,
        'phase': phase,
        'code': code,
        'busy': false,
        'work': _pendingWork(),
      },
    };

/// Routes served by the fake runtime. A route handler returns the response
/// for one request; unlisted routes answer 500.
class _Server {
  Map<String, Object?> workBody = {'ok': true, 'work': _pendingWork()};
  http.Response Function(http.Request request)? recoveryPost;
  http.Response Function(http.Request request)? recoveryGet;
  http.Response Function(http.Request request)? attach;
  final List<String> prepareBodies = [];

  http.Response handle(http.Request request) {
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
    if (request.method == 'GET' && path.startsWith('/v1/app-control/work/')) {
      return http.Response(jsonEncode(workBody), 200);
    }
    if (request.method == 'POST' && path.endsWith('/recovery')) {
      prepareBodies.add(request.body);
      return recoveryPost!(request);
    }
    if (request.method == 'GET' && path.contains('/recovery/')) {
      return recoveryGet!(request);
    }
    if (request.method == 'POST' && path.endsWith('/attach')) {
      return attach!(request);
    }
    return http.Response('{"ok":false}', 500);
  }
}

Future<AppControlClient> _client(_Server server) async {
  final client = AppControlClient(
    context: fixture.context,
    transportFactory: () => MockClient((r) async => server.handle(r)),
  );
  addTearDown(client.dispose);
  await client.enroll(project: 'demo', password: 'disposable-password');
  await client.loadSelection();
  return client;
}

Matcher _failure(String code) => throwsA(
      isA<AppControlFailure>().having((e) => e.code, 'code', code),
    );

http.Response _json(Object body, [int status = 200]) =>
    http.Response(jsonEncode(body), status);

void main() {
  group('loadWork', () {
    test('rejects a malformed task id before any request', () async {
      final server = _Server();
      final client = await _client(server);
      await expectLater(client.loadWork('xyz'), _failure('INVALID_WORK_ID'));
      expect(client.work, isNull);
    });

    test('rejects a response for a different task id', () async {
      final server = _Server()
        ..workBody = {
          'ok': true,
          'work': {...data.work(), 'work_id': _otherId},
        };
      final client = await _client(server);
      await expectLater(client.loadWork(_workId), _failure('INVALID_RESPONSE'));
      expect(client.work, isNull);
    });

    test('rejects a response for a different project', () async {
      final server = _Server()
        ..workBody = {
          'ok': true,
          'work': {...data.work(), 'project': 'someone-else'},
        };
      final client = await _client(server);
      await expectLater(client.loadWork(_workId), _failure('INVALID_RESPONSE'));
      expect(client.work, isNull);
    });

    test('is refused while a task is already held', () async {
      final server = _Server();
      final client = await _client(server);
      await client.loadWork(_workId);
      expect(client.work?.id, _workId);
      await expectLater(client.loadWork(_workId), _failure('REQUEST_PENDING'));
    });

    test('is refused while a recovery preparation is pending', () async {
      final server = _Server()
        ..recoveryPost = ((_) => _json({
              'ok': false,
              'error': {'code': 'APP_CONTROL_UNAVAILABLE'},
            }, 503));
      final client = await _client(server);
      await client.loadWork(_workId);
      await expectLater(
        client.prepareWorkRecovery(),
        throwsA(isA<AppControlFailure>()),
      );
      expect(client.workRecoveryPreparationPending, isTrue);
      await expectLater(
        client.loadWork(_otherId),
        _failure('REQUEST_PENDING'),
      );
    });
  });

  group('recovery response validation', () {
    test('a preparation response naming another task is rejected as unknown',
        () async {
      final server = _Server()
        ..recoveryPost = ((_) => _json(_recovery(workId: _otherId), 202));
      final client = await _client(server);
      await client.loadWork(_workId);
      await expectLater(
        client.prepareWorkRecovery(),
        throwsA(
          isA<AppControlFailure>()
              .having((e) => e.code, 'code', 'INVALID_RESPONSE')
              .having((e) => e.unknown, 'unknown', isTrue),
        ),
      );
      expect(client.workRecovery, isNull);
      expect(client.workRecoveryPreparationPending, isTrue);
    });

    test(
        'a refresh response with another attempt id is rejected and not adopted',
        () async {
      final server = _Server()
        ..recoveryPost = ((_) => _json(_recovery(), 202))
        ..recoveryGet = ((_) => _json(_recovery(attemptId: 'c' * 64)));
      final client = await _client(server);
      await client.loadWork(_workId);
      await client.prepareWorkRecovery();
      expect(client.workRecovery?.attemptId, _attemptId);
      await expectLater(
        client.refreshWorkRecovery(),
        _failure('INVALID_RESPONSE'),
      );
      expect(client.workRecovery?.attemptId, _attemptId);
    });

    test('a refresh response naming another task is rejected', () async {
      final server = _Server()
        ..recoveryPost = ((_) => _json(_recovery(), 202))
        ..recoveryGet = ((_) => _json(_recovery(workId: _otherId)));
      final client = await _client(server);
      await client.loadWork(_workId);
      await client.prepareWorkRecovery();
      await expectLater(
        client.refreshWorkRecovery(),
        _failure('INVALID_RESPONSE'),
      );
      expect(client.workRecovery?.workId, _workId);
    });
  });

  group('recovery action state machine', () {
    test(
        'an invalid attach response latches unknown and disables attach and resume until the attempt is re-read',
        () async {
      var attachCalls = 0;
      final server = _Server()
        ..recoveryPost = ((_) => _json(_recovery(), 202))
        ..attach = (_) {
          attachCalls += 1;
          return _json(_recovery(attemptId: 'c' * 64), 202);
        };
      final client = await _client(server);
      await client.loadWork(_workId);
      await client.prepareWorkRecovery();
      expect(client.workRecoveryActionUnknown, isFalse);

      await expectLater(
        client.attachWorkRecovery(),
        _failure('INVALID_RESPONSE'),
      );
      expect(client.workRecoveryActionUnknown, isTrue);
      expect(attachCalls, 1);

      await expectLater(
        client.attachWorkRecovery(),
        _failure('WORK_RECOVERY_NOT_READY'),
      );
      await expectLater(
        client.resumeWorkRecovery(),
        _failure('WORK_RECOVERY_NOT_READY'),
      );
      expect(attachCalls, 1);
    });

    test('a definitive refusal on attach does not latch unknown', () async {
      final server = _Server()
        ..recoveryPost = ((_) => _json(_recovery(), 202))
        ..attach = ((_) => _json({
              'ok': false,
              'error': {'code': 'APP_RECOVERY_BUSY'},
            }, 429));
      final client = await _client(server);
      await client.loadWork(_workId);
      await client.prepareWorkRecovery();
      await expectLater(
        client.attachWorkRecovery(),
        throwsA(isA<AppControlFailure>()),
      );
      expect(client.workRecoveryActionUnknown, isFalse);
    });

    test(
        'an account change during preparation raises CONTEXT_CHANGED and carries no task, recovery or held preparation into the new context',
        () async {
      var token = 'account';
      final server = _Server();
      server.recoveryPost = (_) {
        token = 'other-account';
        return _json(_recovery(), 202);
      };
      final client = AppControlClient(
        context: () => fixture.context(token),
        transportFactory: () => MockClient((r) async => server.handle(r)),
      );
      addTearDown(client.dispose);
      await client.enroll(project: 'demo', password: 'disposable-password');
      await client.loadSelection();
      await client.loadWork(_workId);

      await expectLater(
        client.prepareWorkRecovery(),
        _failure('CONTEXT_CHANGED'),
      );
      expect(client.work, isNull);
      expect(client.workRecovery, isNull);
      expect(client.workRecoveryPreparationPending, isFalse);
      expect(client.workRecoveryActionUnknown, isFalse);
    });
  });
}
