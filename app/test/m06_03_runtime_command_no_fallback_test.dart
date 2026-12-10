// Regression tests for M06-03: RuntimeScreen._command and SonderApi.chat must
// never silently fall back mutating remote admin commands to 127.0.0.1:11435
// or claim X-Sonder-Client-Exec: 1 on non-streaming single-shot commands.
import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:sonder_runtime/account_session.dart';
import 'package:sonder_runtime/api.dart';
import 'package:sonder_runtime/models.dart';
import 'package:sonder_runtime/runtime/runtime_screen.dart';
import 'package:sonder_runtime/settings.dart';
import 'package:sonder_runtime/theme.dart';

import 'fixtures/server_fixtures.dart';
import 'runtime_fixtures.dart';

const _cancelCmd = [ChatMessage(role: Role.user, content: '/agentcancel all')];

http.Response _localAnswer(String text) => http.Response(
      jsonEncode({
        'choices': [
          {
            'message': {'role': 'assistant', 'content': text}
          }
        ]
      }),
      200,
    );

void main() {
  test(
      'SonderApi.chat does not fall back to 127.0.0.1 on connection refused '
      'and sends X-Sonder-Client-Exec: 0 by default', () async {
    final requests = <http.BaseRequest>[];
    final api = SonderApi(
      baseUrl: 'https://pc.example',
      apiKey: 'deployment-token',
      accountSession:
          AccountSession(token: 'account-token', origin: 'https://pc.example'),
    );

    await recordClients(() async {
      await expectLater(
        api.chat(_cancelCmd),
        throwsA(isA<SonderException>()),
      );
    }, (request) async {
      requests.add(request);
      if (request.url.host == 'pc.example') {
        throw http.ClientException(
          'SocketException: Connection refused (OS Error: Connection refused, '
          'errno = 111), address = pc.example, port = 443',
        );
      }
      return _localAnswer('cancelled local agents');
    });

    expect(requests.map((r) => r.url.host).toList(), ['pc.example']);
    expect(requests.single.headers['X-Sonder-Client-Exec'], '0');
  });

  test('SonderApi.chat does not fall back to 127.0.0.1 on DNS failure',
      () async {
    final hosts = <String>[];
    final api = SonderApi(baseUrl: 'https://pc.example');

    await recordClients(() async {
      await expectLater(
        api.chat(_cancelCmd),
        throwsA(isA<SonderException>()),
      );
    }, (request) async {
      hosts.add(request.url.host);
      if (request.url.host == 'pc.example') {
        throw http.ClientException(
          "Failed host lookup: 'pc.example' (OS Error: No address associated "
          'with hostname, errno = 7)',
        );
      }
      return _localAnswer('cancelled local agents');
    });

    expect(hosts, ['pc.example']);
  });

  testWidgets(
      'RuntimeScreen console command fails loudly when remote server refuses '
      'connection instead of mutating 127.0.0.1 and reporting done',
      (tester) async {
    tester.view.physicalSize = const Size(1280, 1000);
    tester.view.devicePixelRatio = 1;
    addTearDown(() {
      tester.view.resetPhysicalSize();
      tester.view.resetDevicePixelRatio();
    });

    final requests = <http.Request>[];
    final client = MockClient((request) async {
      requests.add(request);
      if (request.url.host == 'pc.example') {
        throw http.ClientException(
          'SocketException: Connection refused (OS Error: Connection refused, '
          'errno = 111), address = pc.example, port = 443',
        );
      }
      return _localAnswer('cancelled local agents on 127.0.0.1');
    });

    await http.runWithClient(() async {
      await tester.pumpWidget(MaterialApp(
        theme: SonderTheme.dark,
        home: RuntimeScreen(
          settings: Settings(serverUrl: 'https://pc.example'),
          initialInfo: healthySystemInfo(),
          liveUpdates: false,
          dataSource: FakeRuntimeData(),
          now: runtimeNow,
          initialCategory: 'developer',
        ),
      ));
      await tester.pumpAndSettle();

      await tester.enterText(
          find.byKey(const Key('runtime-command')), '/agentcancel all');
      await tester.tap(find.byKey(const Key('runtime-command-send')));
      await tester.runAsync(() => Future<void>.delayed(Duration.zero));
      await tester.pumpAndSettle();

      final chatRequests =
          requests.where((r) => r.url.path == '/v1/chat/completions').toList();
      expect(chatRequests.map((r) => r.url.host).toList(), ['pc.example']);
      expect(chatRequests.single.headers['X-Sonder-Client-Exec'], '0');

      final entry = find.byKey(const Key('console-entry-1'));
      expect(entry, findsOneWidget);
      expect(find.descendant(of: entry, matching: find.text('error')),
          findsOneWidget);
      expect(find.descendant(of: entry, matching: find.text('done')),
          findsNothing);
      expect(find.textContaining('cancelled local agents on 127.0.0.1'),
          findsNothing);
    }, () => client);
  });
}
