import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:sonder_runtime/api.dart';
import 'package:sonder_runtime/runtime/panels/audit_log_panel.dart';
import 'package:sonder_runtime/runtime/runtime_data.dart';
import 'package:sonder_runtime/theme.dart';

import 'runtime_fixtures.dart';

class _FakeAuditSource extends FakeRuntimeData
    implements OperationsEventsDataSource {
  final Map<String?, OperationsEventsPage> pages;
  final List<(int, String?)> requests = [];
  Object? eventsError;

  _FakeAuditSource({this.pages = const {}, this.eventsError});

  @override
  Future<OperationsEventsPage> operationsEvents({
    int limit = 50,
    String? cursor,
  }) async {
    requests.add((limit, cursor));
    if (eventsError != null) throw eventsError!;
    return pages[cursor] ?? const OperationsEventsPage();
  }
}

void main() {
  test('HttpRuntimeDataSource.operationsEvents reads cursor pages and bounds text',
      () async {
    final seen = <Uri>[];
    final longSummary = 'A' * 500;
    final client = MockClient((request) async {
      seen.add(request.url);
      return http.Response(
        jsonEncode({
          'object': 'operations_events',
          'events': [
            {
              'event_id': 'evt-1',
              'occurred_at_utc': '2026-09-25T12:40:00Z',
              'component': 'lifecycle',
              'event_code': 'DRAIN_REQUESTED',
              'severity': 'WARNING',
              'summary': 'line1\x00\x07$longSummary',
              'detail': {'reason': 'admin drain'},
              'correlation_id': 'corr-9',
            }
          ],
          'next_cursor': 'cur-2',
          'limit': 25,
        }),
        200,
      );
    });

    await http.runWithClient(() async {
      const source = HttpRuntimeDataSource(baseUrl: 'http://127.0.0.1:11435');
      final page = await source.operationsEvents(limit: 25, cursor: 'cur-1');
      expect(seen.single.path, '/v1/observability/operations-events');
      expect(seen.single.queryParameters, {'limit': '25', 'cursor': 'cur-1'});
      expect(page.nextCursor, 'cur-2');
      expect(page.events.single.eventCode, 'DRAIN_REQUESTED');
      expect(page.events.single.summary.contains('\x00'), isFalse);
      expect(page.events.single.summary.length, lessThanOrEqualTo(245));
    }, () => client);
  });

  testWidgets('AuditLogPanel loads lazily and pages with Load more',
      (tester) async {
    final source = _FakeAuditSource(
      pages: {
        null: OperationsEventsPage(
          events: [
            OperationEventRecord(
              eventId: 'e-2',
              occurredAt: runtimeNow.subtract(const Duration(minutes: 5)),
              component: 'backup',
              eventCode: 'BACKUP_COMPLETED',
              severity: 'INFO',
              summary: 'Nightly backup succeeded',
            ),
          ],
          nextCursor: 'cursor-page-2',
          limit: 50,
        ),
        'cursor-page-2': OperationsEventsPage(
          events: [
            OperationEventRecord(
              eventId: 'e-1',
              occurredAt: runtimeNow.subtract(const Duration(hours: 2)),
              component: 'auth',
              eventCode: 'API_KEY_ROTATED',
              severity: 'WARNING',
              summary: 'Key rotated by admin',
            ),
          ],
          nextCursor: null,
          limit: 50,
        ),
      },
    );

    await tester.pumpWidget(MaterialApp(
      theme: SonderTheme.dark,
      home: Scaffold(
        body: ListView(
          children: [AuditLogPanel(source: source, now: runtimeNow)],
        ),
      ),
    ));
    await tester.pumpAndSettle();

    // Lazy: no request until expanded.
    expect(source.requests, isEmpty);

    await tester.tap(find.text('Audit log'));
    await tester.pumpAndSettle();

    expect(source.requests, [(50, null)]);
    expect(find.textContaining('BACKUP_COMPLETED'), findsOneWidget);
    expect(find.byKey(const Key('audit-log-load-more')), findsOneWidget);

    await tester.ensureVisible(find.byKey(const Key('audit-log-load-more')));
    await tester.tap(find.byKey(const Key('audit-log-load-more')));
    await tester.pumpAndSettle();

    expect(source.requests, [(50, null), (50, 'cursor-page-2')]);
    expect(find.textContaining('API_KEY_ROTATED'), findsOneWidget);
    expect(find.byKey(const Key('audit-log-load-more')), findsNothing);
  });

  testWidgets('AuditLogPanel shows quiet admin-only row on 403',
      (tester) async {
    final source = _FakeAuditSource(
      eventsError: SonderException('forbidden', httpStatus: 403),
    );

    await tester.pumpWidget(MaterialApp(
      theme: SonderTheme.dark,
      home: Scaffold(
        body: ListView(
          children: [AuditLogPanel(source: source, now: runtimeNow)],
        ),
      ),
    ));
    await tester.pumpAndSettle();

    await tester.tap(find.text('Audit log'));
    await tester.pumpAndSettle();

    expect(find.byKey(const Key('audit-log-admin-only')), findsOneWidget);
    expect(find.textContaining('admin'), findsWidgets);
  });
}
