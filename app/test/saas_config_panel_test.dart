import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:sonder_runtime/api.dart';
import 'package:sonder_runtime/runtime/panels/saas_config_panel.dart';
import 'package:sonder_runtime/theme.dart';

void main() {
  testWidgets('loads SaaS settings and saves each group in its own request',
      (tester) async {
    final requests = <Map<String, dynamic>>[];
    var features = <String, bool>{'metering': false, 'saas_mode': true};
    var tierLimits = <String, int>{'free': 100, 'pro': 1000};
    var ttlSeconds = 86400;

    final client = MockClient((request) async {
      expect(request.method, 'POST');
      expect(request.url.path, '/v1/sonder/admin/saas');
      final body = jsonDecode(request.body) as Map<String, dynamic>;
      requests.add(body);
      if (body.containsKey('feature')) {
        expect(body.keys.toSet(), {'feature', 'enabled'});
        features = {...features, body['feature'] as String: body['enabled'] as bool};
      } else if (body.containsKey('tier')) {
        expect(body.keys.toSet(), {'tier', 'limit'});
        tierLimits = {...tierLimits, body['tier'] as String: body['limit'] as int};
      } else if (body.containsKey('api_key_ttl_seconds')) {
        expect(body.keys.toSet(), {'api_key_ttl_seconds'});
        ttlSeconds = body['api_key_ttl_seconds'] as int;
      } else {
        expect(body, isEmpty);
      }
      return http.Response(
        jsonEncode({
          'ok': true,
          'features': features,
          'tier_limits': tierLimits,
          'api_key_ttl_seconds': ttlSeconds,
        }),
        200,
      );
    });

    await http.runWithClient(() async {
      final api = SonderApi(baseUrl: 'http://127.0.0.1:11435');
      await tester.pumpWidget(MaterialApp(
        theme: SonderTheme.dark,
        home: Scaffold(body: SaasConfigPanel(api: api)),
      ));
      await tester.pumpAndSettle();

      // Initial read sent an empty body.
      expect(requests, [const <String, dynamic>{}]);
      expect(find.byKey(const Key('saas-feature-metering')), findsOneWidget);
      expect(find.byKey(const Key('saas-tier-input-free')), findsOneWidget);
      expect(find.byKey(const Key('saas-ttl-input')), findsOneWidget);

      // Toggle feature -> sends only {feature, enabled}.
      await tester.tap(find.byKey(const Key('saas-feature-metering')));
      await tester.pumpAndSettle();
      expect(requests.last, {'feature': 'metering', 'enabled': true});

      // Update tier limit -> sends only {tier, limit}.
      await tester.enterText(find.byKey(const Key('saas-tier-input-free')), '250');
      await tester.ensureVisible(find.byKey(const Key('saas-tier-save-free')));
      await tester.tap(find.byKey(const Key('saas-tier-save-free')));
      await tester.pumpAndSettle();
      expect(requests.last, {'tier': 'free', 'limit': 250});

      // Update API key TTL -> sends only {api_key_ttl_seconds}.
      await tester.enterText(find.byKey(const Key('saas-ttl-input')), '3600');
      await tester.ensureVisible(find.byKey(const Key('saas-ttl-save')));
      await tester.tap(find.byKey(const Key('saas-ttl-save')));
      await tester.pumpAndSettle();
      expect(requests.last, {'api_key_ttl_seconds': 3600});
    }, () => client);
  });

  testWidgets('saving one tier keeps unsaved edits in the other fields',
      (tester) async {
    var tierLimits = <String, int>{'free': 100, 'pro': 1000};
    final writes = <Map<String, dynamic>>[];
    // `POST /v1/sonder/admin/saas` answers every write with the whole
    // snapshot, saved values only.
    final client = MockClient((request) async {
      final body = jsonDecode(request.body) as Map<String, dynamic>;
      if (body.isNotEmpty) writes.add(body);
      if (body.containsKey('tier')) {
        tierLimits = {
          ...tierLimits,
          body['tier'] as String: body['limit'] as int,
        };
      }
      return http.Response(
        jsonEncode({
          'ok': true,
          'features': {'metering': false, 'saas_mode': true},
          'tier_limits': tierLimits,
          'api_key_ttl_seconds': 86400,
        }),
        200,
      );
    });

    await http.runWithClient(() async {
      final api = SonderApi(baseUrl: 'http://127.0.0.1:11435');
      await tester.pumpWidget(MaterialApp(
        theme: SonderTheme.dark,
        home: Scaffold(body: SaasConfigPanel(api: api)),
      ));
      await tester.pumpAndSettle();

      String field(String key) =>
          tester.widget<TextField>(find.byKey(Key(key))).controller!.text;

      // Three edits, then only one of them is saved.
      await tester.enterText(
          find.byKey(const Key('saas-tier-input-free')), '250');
      await tester.enterText(
          find.byKey(const Key('saas-tier-input-pro')), '5000');
      await tester.ensureVisible(find.byKey(const Key('saas-ttl-input')));
      await tester.enterText(find.byKey(const Key('saas-ttl-input')), '7200');
      await tester.ensureVisible(find.byKey(const Key('saas-tier-save-free')));
      await tester.tap(find.byKey(const Key('saas-tier-save-free')));
      await tester.pumpAndSettle();

      expect(writes, [
        {'tier': 'free', 'limit': 250}
      ]);
      expect(field('saas-tier-input-free'), '250');
      expect(field('saas-tier-input-pro'), '5000',
          reason: 'the unsaved pro limit must survive saving free');
      expect(field('saas-ttl-input'), '7200',
          reason: 'the unsaved lifetime must survive saving free');

      // Toggling a feature keeps them as well.
      await tester.ensureVisible(find.byKey(const Key('saas-feature-metering')));
      await tester.tap(find.byKey(const Key('saas-feature-metering')));
      await tester.pumpAndSettle();
      expect(field('saas-tier-input-pro'), '5000');
      expect(field('saas-ttl-input'), '7200');

      // Reload is the explicit way to discard edits.
      await tester.drag(find.byType(ListView), const Offset(0, 2000));
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(const Key('saas-refresh')));
      await tester.pumpAndSettle();
      expect(field('saas-tier-input-pro'), '1000');
      expect(field('saas-ttl-input'), '86400');
    }, () => client);
  });

  testWidgets('handles 403 for non-admins quietly without editable controls',
      (tester) async {
    final client = MockClient((request) async {
      return http.Response(
        jsonEncode({'ok': false, 'message': 'admin role required'}),
        403,
      );
    });

    await http.runWithClient(() async {
      final api = SonderApi(baseUrl: 'http://127.0.0.1:11435');
      await tester.pumpWidget(MaterialApp(
        theme: SonderTheme.dark,
        home: Scaffold(body: SaasConfigPanel(api: api)),
      ));
      await tester.pumpAndSettle();

      expect(find.byKey(const Key('saas-admin-only')), findsOneWidget);
      expect(find.byKey(const Key('saas-ttl-input')), findsNothing);
    }, () => client);
  });

  testWidgets('surfaces server 400 validation errors on save', (tester) async {
    final client = MockClient((request) async {
      final body = jsonDecode(request.body) as Map<String, dynamic>;
      if (body.isEmpty) {
        return http.Response(
          jsonEncode({
            'ok': true,
            'features': {'saas_mode': false},
            'tier_limits': {'free': 100},
            'api_key_ttl_seconds': 86400,
          }),
          200,
        );
      }
      return http.Response(
        jsonEncode({
          'error': {
            'message': 'api_key_ttl_seconds must be at least 60',
            'type': 'invalid_request',
          }
        }),
        400,
      );
    });

    await http.runWithClient(() async {
      final api = SonderApi(baseUrl: 'http://127.0.0.1:11435');
      await tester.pumpWidget(MaterialApp(
        theme: SonderTheme.dark,
        home: Scaffold(body: SaasConfigPanel(api: api)),
      ));
      await tester.pumpAndSettle();

      await tester.enterText(find.byKey(const Key('saas-ttl-input')), '10');
      await tester.ensureVisible(find.byKey(const Key('saas-ttl-save')));
      await tester.tap(find.byKey(const Key('saas-ttl-save')));
      await tester.pumpAndSettle();

      expect(find.textContaining('api_key_ttl_seconds must be at least 60'),
          findsOneWidget);
    }, () => client);
  });
}
