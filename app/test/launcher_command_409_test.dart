import 'dart:convert';

import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:sonder_runtime/api.dart';

const _api = SonderLauncherApi(
  baseUrl: 'https://host.test:11436',
  token: 'secret-token',
  clientId: 'phone-1',
);

/// Serves one dispatch response and records every request path. The ack
/// endpoint answers [ack] (or throws when [ackThrows] is set).
Future<List<String>> _run(
  Future<void> Function() body, {
  required String dispatchBody,
  int dispatchStatus = 409,
  int ackStatus = 200,
  bool ackThrows = false,
}) async {
  final paths = <String>[];
  final client = MockClient((request) async {
    paths.add('${request.method} ${request.url.path}');
    if (request.url.path == '/v1/launcher/restart') {
      return http.Response(dispatchBody, dispatchStatus);
    }
    if (request.url.path == '/v1/launcher/commands/ack') {
      if (ackThrows) throw http.ClientException('ack connection reset');
      return http.Response(jsonEncode({'ok': true}), ackStatus);
    }
    return http.Response('{}', 404);
  });
  await http.runWithClient(body, () => client);
  return paths;
}

void main() {
  for (final state in ['completed', null]) {
    test(
      'a tracked 409 with command_state ${state ?? '(empty)'} acknowledges once, then reports the HTTP error',
      () async {
        final paths = await _run(
          () async {
            await expectLater(
              _api.action('restart', commandId: 'restart-409-1'),
              throwsA(
                isA<SonderException>()
                    .having((e) => e.httpStatus, 'httpStatus', 409),
              ),
            );
          },
          dispatchBody: jsonEncode({
            'ok': false,
            'error': 'conflict',
            if (state != null) 'command_state': state,
          }),
        );
        expect(paths, [
          'POST /v1/launcher/restart',
          'POST /v1/launcher/commands/ack',
        ]);
      },
    );
  }

  test('a tracked 409 with an unparseable body still acknowledges', () async {
    final paths = await _run(
      () async {
        await expectLater(
          _api.action('restart', commandId: 'restart-409-2'),
          throwsA(isA<SonderException>()),
        );
      },
      dispatchBody: 'not json',
    );
    expect(paths, [
      'POST /v1/launcher/restart',
      'POST /v1/launcher/commands/ack',
    ]);
  });

  test(
    'a tracked 409 with command_state acknowledged throws the already-acknowledged guidance and sends no ack',
    () async {
      final paths = await _run(
        () async {
          await expectLater(
            _api.action('restart', commandId: 'restart-409-3'),
            throwsA(
              isA<SonderException>().having(
                (e) => e.message,
                'message',
                allOf(
                  contains('already completed and acknowledged'),
                  contains('Refresh Host Launcher status'),
                ),
              ),
            ),
          );
        },
        dispatchBody: jsonEncode({
          'ok': false,
          'command_state': 'acknowledged',
        }),
      );
      expect(paths, ['POST /v1/launcher/restart']);
    },
  );

  test('a tracked 409 with command_state uncertain sends no ack', () async {
    final paths = await _run(
      () async {
        await expectLater(
          _api.action('restart', commandId: 'restart-409-4'),
          throwsA(isA<SonderException>()),
        );
      },
      dispatchBody: jsonEncode({'ok': false, 'command_state': 'uncertain'}),
    );
    expect(paths, ['POST /v1/launcher/restart']);
  });

  for (final failure in ['404', 'throws', '401']) {
    test(
      'a failing ack ($failure) never changes the outcome of a completed command',
      () async {
        late LauncherStatus status;
        final paths = await _run(
          () async {
            status =
                await _api.action('restart', commandId: 'restart-ack-$failure');
          },
          dispatchBody: jsonEncode({
            'ok': true,
            'launcher': 'sonder-launcher 1.2',
            'server_running': true,
            'server_state': 'running',
            'message': 'Restarted cleanly.',
          }),
          dispatchStatus: 200,
          ackStatus: failure == '404' ? 404 : 401,
          ackThrows: failure == 'throws',
        );
        expect(status.message, 'Restarted cleanly.');
        expect(paths, [
          'POST /v1/launcher/restart',
          'POST /v1/launcher/commands/ack',
        ]);
      },
    );
  }

  test('a failing ack on a tracked 409 still surfaces the original 409',
      () async {
    final paths = await _run(
      () async {
        await expectLater(
          _api.action('restart', commandId: 'restart-409-5'),
          throwsA(
            isA<SonderException>()
                .having((e) => e.httpStatus, 'httpStatus', 409),
          ),
        );
      },
      dispatchBody: jsonEncode({'ok': false, 'command_state': 'completed'}),
      ackThrows: true,
    );
    expect(paths.last, 'POST /v1/launcher/commands/ack');
  });
}
