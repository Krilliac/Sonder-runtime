import 'dart:math';

final RegExp _sha256Hex = RegExp(r'^[0-9a-f]{64}$');
final Random _protocolRandom = Random.secure();

String newProtocolClientId() {
  final bytes = List<int>.generate(16, (_) => _protocolRandom.nextInt(256));
  final hex = bytes.map((b) => b.toRadixString(16).padLeft(2, '0')).join();
  return 'flutter-$hex';
}

bool _isSha256(String value) => _sha256Hex.hasMatch(value);

class ClientStreamAdvertisement {
  final String streamId;
  final List<String> eventTypes;

  const ClientStreamAdvertisement({
    required this.streamId,
    this.eventTypes = const [],
  });

  factory ClientStreamAdvertisement.fromJson(Map<String, dynamic> json) {
    final streamId = json['stream_id']?.toString().trim() ?? '';
    if (streamId.isEmpty) {
      throw const FormatException('stream_id is required');
    }
    final rawTypes = json['event_types'];
    final types = rawTypes is List
        ? rawTypes
            .map((e) => e?.toString().trim() ?? '')
            .where((e) => e.isNotEmpty)
            .toList(growable: false)
        : const <String>[];
    return ClientStreamAdvertisement(streamId: streamId, eventTypes: types);
  }
}

class ClientSchemaEnvelope {
  final String schema;
  final String schemaVersion;
  final String sourceCatalogDigest;
  final String digest;
  final Map<String, dynamic> client;
  final Map<String, dynamic> sdk;
  final Map<String, dynamic> stream;
  final List<ClientStreamAdvertisement> streams;

  const ClientSchemaEnvelope({
    required this.schema,
    required this.schemaVersion,
    required this.sourceCatalogDigest,
    required this.digest,
    this.client = const {},
    this.sdk = const {},
    this.stream = const {},
    this.streams = const [],
  });

  static ClientSchemaEnvelope? tryFromJson(Map<String, dynamic> json) {
    if (json.isEmpty) return null;
    if (json['type'] != 'client_schema' || json['version'] != 1) {
      throw const FormatException('unsupported client schema envelope');
    }
    final rawSchema = json['schema'];
    if (rawSchema is! Map) {
      throw const FormatException('schema object is required');
    }
    final inner = Map<String, dynamic>.from(rawSchema);
    final schemaName = inner['schema']?.toString().trim() ?? '';
    final schemaVersion = inner['schema_version']?.toString().trim() ?? '';
    final sourceDigest =
        inner['source_catalog_digest']?.toString().trim().toLowerCase() ?? '';
    final digest = inner['digest']?.toString().trim().toLowerCase() ?? '';
    if (schemaName.isEmpty ||
        schemaVersion.isEmpty ||
        !_isSha256(sourceDigest) ||
        !_isSha256(digest)) {
      throw const FormatException('invalid client schema fields');
    }
    final rawStreams = json['streams'];
    final streams = rawStreams is List
        ? rawStreams
            .whereType<Map>()
            .map(
              (s) => ClientStreamAdvertisement.fromJson(
                Map<String, dynamic>.from(s),
              ),
            )
            .toList(growable: false)
        : const <ClientStreamAdvertisement>[];
    return ClientSchemaEnvelope(
      schema: schemaName,
      schemaVersion: schemaVersion,
      sourceCatalogDigest: sourceDigest,
      digest: digest,
      client: inner['client'] is Map
          ? Map<String, dynamic>.from(inner['client'] as Map)
          : const {},
      sdk: inner['sdk'] is Map
          ? Map<String, dynamic>.from(inner['sdk'] as Map)
          : const {},
      stream: inner['stream'] is Map
          ? Map<String, dynamic>.from(inner['stream'] as Map)
          : const {},
      streams: streams,
    );
  }
}

class ClientStreamCursor {
  final String streamId;
  final int watermark;

  const ClientStreamCursor({
    required this.streamId,
    required this.watermark,
  });

  Map<String, Object?> toJson() => {
        'stream_id': streamId,
        'watermark': watermark,
      };
}

class ClientReconnectRequest {
  final String clientId;
  final String? schemaDigest;
  final List<ClientStreamCursor> cursors;
  final int batchLimit;

  const ClientReconnectRequest({
    required this.clientId,
    this.schemaDigest,
    this.cursors = const [],
    this.batchLimit = 256,
  });

  Map<String, Object?> toJson() => {
        'type': 'reconnect',
        'version': 1,
        'client_id': clientId,
        'schema_digest': schemaDigest,
        'batch_limit': batchLimit,
        'cursors': [for (final c in cursors) c.toJson()],
      };
}

class ClientSchemaFreshness {
  final String state;
  final String expectedDigest;
  final String? advertisedDigest;
  final String reason;

  const ClientSchemaFreshness({
    required this.state,
    required this.expectedDigest,
    this.advertisedDigest,
    this.reason = '',
  });

  bool get isCurrent => state == 'current';

  factory ClientSchemaFreshness.fromJson(Map<String, dynamic> json) {
    final state = json['state']?.toString().trim() ?? '';
    final expected =
        json['expected_digest']?.toString().trim().toLowerCase() ?? '';
    if (state.isEmpty || !_isSha256(expected)) {
      throw const FormatException('invalid reconnect freshness');
    }
    final rawAdvertised = json['advertised_digest'];
    return ClientSchemaFreshness(
      state: state,
      expectedDigest: expected,
      advertisedDigest: rawAdvertised?.toString(),
      reason: json['reason']?.toString() ?? '',
    );
  }
}

class ClientProtocolSnapshot {
  final String streamId;
  final int watermark;
  final Map<String, dynamic> state;

  const ClientProtocolSnapshot({
    required this.streamId,
    required this.watermark,
    this.state = const {},
  });

  factory ClientProtocolSnapshot.fromJson(Map<String, dynamic> json) {
    final streamId = json['stream_id']?.toString().trim() ?? '';
    final watermark = json['watermark'];
    if (streamId.isEmpty || watermark is! int || watermark < 0) {
      throw const FormatException('invalid protocol snapshot');
    }
    return ClientProtocolSnapshot(
      streamId: streamId,
      watermark: watermark,
      state: json['state'] is Map
          ? Map<String, dynamic>.from(json['state'] as Map)
          : const {},
    );
  }
}

class ClientProtocolEvent {
  final String eventId;
  final String eventType;
  final String kind;
  final String streamId;
  final int sequence;
  final Map<String, dynamic> payload;

  const ClientProtocolEvent({
    required this.eventId,
    required this.eventType,
    required this.kind,
    required this.streamId,
    required this.sequence,
    this.payload = const {},
  });

  factory ClientProtocolEvent.fromJson(Map<String, dynamic> json) {
    final eventId = json['event_id']?.toString() ?? '';
    final eventType = json['event_type']?.toString() ?? '';
    final streamId = json['stream_id']?.toString() ?? '';
    final sequence = json['sequence'];
    if (eventType.isEmpty ||
        streamId.isEmpty ||
        sequence is! int ||
        sequence < 0) {
      throw const FormatException('invalid protocol event');
    }
    return ClientProtocolEvent(
      eventId: eventId,
      eventType: eventType,
      kind: json['kind']?.toString() ?? 'event',
      streamId: streamId,
      sequence: sequence,
      payload: json['payload'] is Map
          ? Map<String, dynamic>.from(json['payload'] as Map)
          : const {},
    );
  }
}

class ClientResumeBatch {
  final List<ClientProtocolEvent> events;
  final bool hasMore;
  final int nextWatermark;
  final ClientProtocolSnapshot? snapshot;

  const ClientResumeBatch({
    this.events = const [],
    this.hasMore = false,
    required this.nextWatermark,
    this.snapshot,
  });

  static ClientResumeBatch? tryFromJson(Object? raw) {
    if (raw is! Map || raw.isEmpty) return null;
    final json = Map<String, dynamic>.from(raw);
    final nextWatermark = json['next_watermark'];
    if (nextWatermark is! int || nextWatermark < 0) {
      throw const FormatException('invalid next_watermark');
    }
    final rawEvents = json['events'];
    final events = rawEvents is List
        ? rawEvents
            .whereType<Map>()
            .map(
              (e) => ClientProtocolEvent.fromJson(
                Map<String, dynamic>.from(e),
              ),
            )
            .toList(growable: false)
        : const <ClientProtocolEvent>[];
    final rawSnapshot = json['snapshot'];
    return ClientResumeBatch(
      events: events,
      hasMore: json['has_more'] == true,
      nextWatermark: nextWatermark,
      snapshot: rawSnapshot is Map
          ? ClientProtocolSnapshot.fromJson(
              Map<String, dynamic>.from(rawSnapshot),
            )
          : null,
    );
  }
}

class ClientStreamResumeResult {
  final String streamId;
  final String disposition;
  final String reason;
  final ClientResumeBatch? batch;

  const ClientStreamResumeResult({
    required this.streamId,
    required this.disposition,
    this.reason = '',
    this.batch,
  });

  factory ClientStreamResumeResult.fromJson(Map<String, dynamic> json) {
    final streamId = json['stream_id']?.toString().trim() ?? '';
    final disposition = json['disposition']?.toString().trim() ?? '';
    if (streamId.isEmpty || disposition.isEmpty) {
      throw const FormatException('invalid stream resume result');
    }
    return ClientStreamResumeResult(
      streamId: streamId,
      disposition: disposition,
      reason: json['reason']?.toString() ?? '',
      batch: ClientResumeBatch.tryFromJson(json['batch']),
    );
  }
}

class ClientReconnectResponse {
  final ClientSchemaFreshness freshness;
  final List<ClientStreamResumeResult> results;

  const ClientReconnectResponse({
    required this.freshness,
    this.results = const [],
  });

  factory ClientReconnectResponse.fromJson(Map<String, dynamic> json) {
    if (json['type'] != 'reconnect_response' || json['version'] != 1) {
      throw const FormatException('unsupported reconnect response');
    }
    final rawFreshness = json['freshness'];
    final rawResults = json['results'];
    if (rawFreshness is! Map || rawResults is! List) {
      throw const FormatException('invalid reconnect response body');
    }
    return ClientReconnectResponse(
      freshness: ClientSchemaFreshness.fromJson(
        Map<String, dynamic>.from(rawFreshness),
      ),
      results: rawResults
          .whereType<Map>()
          .map(
            (r) => ClientStreamResumeResult.fromJson(
              Map<String, dynamic>.from(r),
            ),
          )
          .toList(growable: false),
    );
  }
}
