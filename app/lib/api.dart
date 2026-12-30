import 'dart:async';
import 'dart:convert';
import 'dart:math';

import 'package:flutter/foundation.dart' show kIsWeb;
import 'package:http/http.dart' as http;

import 'context_defaults.dart';
import 'account_session.dart';
import 'agent_lanes.dart';
import 'background_work.dart';
import 'api/approvals.dart';
import 'api/chat.dart';
import 'api/client_protocol.dart';
import 'api/port.dart';
import 'api/sessions.dart';
import 'api/stream.dart';
import 'api/transport.dart';
import 'api/work_runs.dart';
import 'models.dart';
import 'runtime/ecosystem.dart';
import 'runtime/model_catalog.dart';
import 'settings/execution_mode_choice.dart' show normalizeExecutionMode;
import 'settings/timeouts.dart'
    show chatTimeoutDefaultSeconds, streamStallDefaultSeconds;

// The API layer is split by domain under lib/api/; this file stays the
// barrel so every `import 'api.dart'` keeps working.
export 'api/approvals.dart';
export 'api/chat.dart';
export 'api/client_protocol.dart';
export 'api/port.dart';
export 'api/sessions.dart';
export 'api/stream.dart';
export 'api/transport.dart'
    show
        SonderException,
        CancelToken,
        SonderEndpoint,
        CleartextKeyPolicy,
        describeServerError,
        localOpenRefusalCodes,
        responseException,
        isPreRequestConnectFailure,
        newIdempotencyKey;
export 'api/tools_inventory.dart';
export 'api/work_runs.dart';
export 'runtime/ecosystem.dart';
export 'runtime/model_catalog.dart';

/// Return the catalog spelling of a saved model selector when it still exists.
///
/// Ollama tags and Sonder's exact-model resolver are case-insensitive, while
/// preferences survive across catalog refreshes. Keeping the server-advertised
/// spelling avoids silently falling back to the first route solely because a
/// user originally typed a different case.
String resolveCatalogModel(Iterable<String> models, String selected) {
  final available = models.toList(growable: false);
  final normalized = selected.trim().toLowerCase();
  if (normalized.isNotEmpty) {
    for (final model in available) {
      if (model.trim().toLowerCase() == normalized) return model;
    }
  }
  return available.isEmpty ? selected : available.first;
}

class LauncherOperation {
  static const terminalPhases = {
    'succeeded',
    'failed',
    'cancelled',
    'interrupted',
  };

  final String id;
  final String action;
  final String phase;
  final String message;
  final String lastError;

  const LauncherOperation({
    required this.id,
    required this.action,
    required this.phase,
    this.message = '',
    this.lastError = '',
  });

  factory LauncherOperation.fromJson(Map<String, dynamic> json) =>
      LauncherOperation(
        id: json['id']?.toString() ?? '',
        action: json['action']?.toString() ?? '',
        phase: json['phase']?.toString().trim().toLowerCase() ?? '',
        message: json['message']?.toString() ?? '',
        lastError: json['last_error']?.toString() ?? '',
      );

  bool get isTerminal => terminalPhases.contains(phase);
  bool get succeeded => phase == 'succeeded';

  String get displayMessage {
    if (lastError.isNotEmpty) return lastError;
    if (message.isNotEmpty) return message;
    if (action.isEmpty || phase.isEmpty) return 'Host operation is pending.';
    return 'Host $action is $phase.';
  }
}

class LauncherStatus {
  final bool ok;
  final String launcher;
  final bool serverRunning;
  final String serverState;
  final String serverHost;
  final int serverPort;
  final String lastAction;
  final String lastError;
  final String message;
  final LauncherOperation? operation;
  final LauncherOperation? activeOperation;

  const LauncherStatus({
    required this.ok,
    required this.launcher,
    required this.serverRunning,
    required this.serverState,
    required this.serverHost,
    required this.serverPort,
    required this.lastAction,
    required this.lastError,
    this.message = '',
    this.operation,
    this.activeOperation,
  });

  factory LauncherStatus.fromJson(Map<String, dynamic> json) {
    final operationJson = json['operation'];
    final activeOperationJson = json['active_operation'];
    LauncherOperation? operation;
    if (operationJson is Map) {
      operation = LauncherOperation.fromJson(
        Map<String, dynamic>.from(operationJson),
      );
    } else if ((json['operation_id']?.toString() ?? '').isNotEmpty) {
      // Tolerate early async-launcher builds that returned only top-level
      // operation fields while still requiring a concrete operation id.
      operation = LauncherOperation(
        id: json['operation_id'].toString(),
        action: json['operation_action']?.toString() ??
            json['last_action']?.toString() ??
            '',
        phase: json['operation_phase']?.toString().trim().toLowerCase() ?? '',
        message: json['operation_message']?.toString() ??
            json['message']?.toString() ??
            '',
        lastError: json['operation_error']?.toString() ??
            json['last_error']?.toString() ??
            '',
      );
    }
    LauncherOperation? activeOperation;
    if (activeOperationJson is Map) {
      activeOperation = LauncherOperation.fromJson(
        Map<String, dynamic>.from(activeOperationJson),
      );
    }
    final serverRunning = json['server_running'] == true;
    return LauncherStatus(
      ok: json['ok'] == true,
      launcher: json['launcher']?.toString() ?? '',
      serverRunning: serverRunning,
      serverState: json['server_state']?.toString() ??
          (serverRunning ? 'healthy' : 'stopped'),
      serverHost: json['server_host']?.toString() ?? '',
      serverPort: _asInt(json['server_port']),
      lastAction: json['last_action']?.toString() ?? '',
      lastError: json['last_error']?.toString() ?? '',
      message: json['message']?.toString() ?? '',
      operation: operation,
      activeOperation: activeOperation,
    );
  }

  LauncherOperation? get currentOperation => operation ?? activeOperation;
}

class SonderLauncherApi {
  static const _actions = {'start', 'stop', 'restart'};
  static const _maxLauncherResponseBytes = 256 * 1024;
  static final Random _secureRandom = Random.secure();
  static final RegExp _commandIdentifierPattern =
      RegExp(r'^[A-Za-z0-9][A-Za-z0-9._:-]*$');

  final String baseUrl;
  final String token;
  final String clientId;

  const SonderLauncherApi({
    required this.baseUrl,
    required this.token,
    this.clientId = '',
  });

  static String newClientId() => 'app-${_newIdempotencyKey()}';
  static String newCommandId() => 'cmd-${_newIdempotencyKey()}';

  static void _validateCommandIdentity(String clientId, String commandId) {
    if (clientId.isEmpty ||
        clientId.length > 64 ||
        !_commandIdentifierPattern.hasMatch(clientId) ||
        commandId.isEmpty ||
        commandId.length > 128 ||
        !_commandIdentifierPattern.hasMatch(commandId)) {
      throw SonderException('Invalid host launcher command identity.');
    }
  }

  Uri _uri(String path) {
    final base = baseUrl.trim().replaceAll(RegExp(r'/+$'), '');
    return Uri.parse('$base$path');
  }

  Map<String, String> _headers() => {
        'Accept': 'application/json',
        if (token.trim().isNotEmpty) 'Authorization': 'Bearer ${token.trim()}',
      };

  static String _newIdempotencyKey() {
    final bytes = List<int>.generate(16, (_) => _secureRandom.nextInt(256));
    bytes[6] = (bytes[6] & 0x0f) | 0x40;
    bytes[8] = (bytes[8] & 0x3f) | 0x80;
    final hex = bytes.map((byte) => byte.toRadixString(16).padLeft(2, '0'));
    final value = hex.join();
    return '${value.substring(0, 8)}-${value.substring(8, 12)}-'
        '${value.substring(12, 16)}-${value.substring(16, 20)}-'
        '${value.substring(20)}';
  }

  LauncherStatus _decode(http.Response response) {
    if (response.statusCode >= 300 && response.statusCode < 400) {
      throw SonderException(
        'Host launcher returned an unexpected redirect (HTTP ${response.statusCode}).',
        httpStatus: response.statusCode,
      );
    }
    if (response.statusCode == 401) {
      throw SonderException(
        'Host launcher authentication failed.',
        httpStatus: 401,
      );
    }
    Map<String, dynamic>? parsedBody;
    try {
      final decoded = jsonDecode(utf8.decode(response.bodyBytes));
      if (decoded is Map<String, dynamic>) parsedBody = decoded;
    } catch (_) {
      parsedBody = null;
    }
    final commandState = parsedBody?['command_state']?.toString() ?? '';
    if (commandState == 'uncertain') {
      throw SonderException(
        'The host launcher could not confirm whether that command started. '
        'Refresh Host Launcher status before sending another command.',
        httpStatus: response.statusCode,
      );
    }
    if (commandState == 'acknowledged') {
      throw SonderException(
        'That host launcher command was already completed and acknowledged. '
        'Refresh Host Launcher status before sending another command.',
        httpStatus: response.statusCode,
      );
    }
    // An in-flight duplicate of a tracked command: the launcher publishes
    // `pending` (HTTP 202, ok=false) and has not produced a result yet.
    if (commandState == 'pending') {
      throw SonderException(
        'That host launcher command is already in progress. '
        'Refresh Host Launcher status before retrying.',
        httpStatus: response.statusCode,
      );
    }
    if (response.statusCode < 200 || response.statusCode >= 300) {
      // responseException reads only string fields, so an envelope never
      // renders as a Dart map.
      throw responseException(
        response,
        'Host launcher returned HTTP ${response.statusCode}.',
      );
    }
    if (parsedBody == null) {
      throw SonderException('Could not parse host launcher response.');
    }
    return LauncherStatus.fromJson(parsedBody);
  }

  Future<LauncherStatus> status() async {
    if (baseUrl.trim().isEmpty) {
      throw SonderException('Host launcher URL is not configured.');
    }
    try {
      final response = await requestGet(
        _uri('/v1/launcher/status'),
        headers: _headers(),
        timeout: const Duration(seconds: 8),
        maxBodyBytes: _maxLauncherResponseBytes,
      );
      return _decode(response);
    } on ResponseTooLargeException {
      throw SonderException('Host launcher response was too large.');
    } catch (error) {
      if (error is SonderException) rethrow;
      throw SonderException.transport(error, baseUrl);
    }
  }

  Future<Map<String, dynamic>> acknowledgeCommand({
    String? clientId,
    required String commandId,
  }) async {
    if (baseUrl.trim().isEmpty) {
      throw SonderException('Host launcher URL is not configured.');
    }
    final resolvedClient = (clientId ?? this.clientId).trim();
    final resolvedCommand = commandId.trim();
    _validateCommandIdentity(resolvedClient, resolvedCommand);
    try {
      final response = await sendRequest(
        'POST',
        _uri('/v1/launcher/commands/ack'),
        headers: {
          ..._headers(),
          'Content-Type': 'application/json',
          'X-Sonder-Client-Id': resolvedClient,
          'X-Sonder-Command-Id': resolvedCommand,
        },
        body: '{}',
        timeout: const Duration(seconds: 8),
        maxBodyBytes: _maxLauncherResponseBytes,
      );
      if (response.statusCode >= 300 && response.statusCode < 400) {
        throw SonderException(
          'Host launcher returned an unexpected redirect (HTTP ${response.statusCode}).',
          httpStatus: response.statusCode,
        );
      }
      if (response.statusCode == 401) {
        throw SonderException(
          'Host launcher authentication failed.',
          httpStatus: 401,
        );
      }
      if (response.statusCode < 200 || response.statusCode >= 300) {
        throw responseException(
          response,
          'Host launcher returned HTTP ${response.statusCode}.',
        );
      }
      final decoded = jsonDecode(utf8.decode(response.bodyBytes));
      if (decoded is! Map<String, dynamic> || decoded['ok'] != true) {
        throw SonderException(
          'Could not parse host launcher acknowledgement response.',
        );
      }
      return decoded;
    } on ResponseTooLargeException {
      throw SonderException('Host launcher response was too large.');
    } catch (error) {
      if (error is SonderException) rethrow;
      throw SonderException.transport(error, baseUrl);
    }
  }

  Future<void> _acknowledgeBestEffort(String clientId, String commandId) async {
    try {
      await acknowledgeCommand(clientId: clientId, commandId: commandId);
    } catch (_) {
      // Older launchers without /v1/launcher/commands/ack or transient ack
      // errors must not fail an already-completed launcher command.
    }
  }

  Future<LauncherStatus> action(
    String action, {
    String contextSize = contextSizeDefault,
    String? idempotencyKey,
    String? clientId,
    String? commandId,
    Duration maxWait = const Duration(minutes: 30),
    Duration pollInterval = const Duration(seconds: 1),
    void Function(LauncherStatus status)? onProgress,
    bool Function()? isCancelled,
  }) async {
    if (!_actions.contains(action)) {
      throw SonderException('Unsupported host launcher action.');
    }
    if (baseUrl.trim().isEmpty) {
      throw SonderException('Host launcher URL is not configured.');
    }
    final effectiveClientId = (clientId ?? this.clientId).trim();
    final explicitCommandId = commandId?.trim() ?? '';
    if (idempotencyKey != null && explicitCommandId.isNotEmpty) {
      throw SonderException(
        'Tracked host launcher commands cannot also set an idempotency key.',
      );
    }
    if (effectiveClientId.isEmpty && explicitCommandId.isNotEmpty) {
      throw SonderException(
        'Host launcher command tracking requires a client ID.',
      );
    }
    final tracked = idempotencyKey == null && effectiveClientId.isNotEmpty;
    String requestKey = '';
    String trackedCommandId = '';
    if (tracked) {
      trackedCommandId =
          explicitCommandId.isNotEmpty ? explicitCommandId : newCommandId();
      _validateCommandIdentity(effectiveClientId, trackedCommandId);
    } else {
      requestKey = (idempotencyKey ?? _newIdempotencyKey()).trim();
      if (!RegExp(r'^[A-Za-z0-9._:-]{8,128}$').hasMatch(requestKey)) {
        throw SonderException('Invalid host launcher idempotency key.');
      }
    }
    try {
      final response = await sendRequest(
        'POST',
        _uri('/v1/launcher/$action'),
        headers: {
          ..._headers(),
          'Content-Type': 'application/json',
          if (tracked) ...{
            'X-Sonder-Client-Id': effectiveClientId,
            'X-Sonder-Command-Id': trackedCommandId,
          } else
            'Idempotency-Key': requestKey,
        },
        body: jsonEncode({'context_size': contextSize}),
        timeout: const Duration(seconds: 8),
        maxBodyBytes: _maxLauncherResponseBytes,
      );
      if (tracked && response.statusCode == 409) {
        String conflictCommandState = '';
        try {
          final raw = jsonDecode(utf8.decode(response.bodyBytes));
          if (raw is Map) {
            conflictCommandState = raw['command_state']?.toString() ?? '';
          }
        } catch (_) {}
        if (conflictCommandState.isEmpty ||
            conflictCommandState == 'completed') {
          await _acknowledgeBestEffort(effectiveClientId, trackedCommandId);
        }
      }
      final accepted = _decode(response);
      if (tracked) {
        await _acknowledgeBestEffort(effectiveClientId, trackedCommandId);
      }
      if (response.statusCode != 202) return accepted;

      final operation = accepted.operation;
      if (operation == null || operation.id.isEmpty) {
        throw SonderException(
          'Host launcher accepted the request without an operation ID.',
        );
      }
      onProgress?.call(accepted);
      return await waitForOperation(
        operation.id,
        maxWait: maxWait,
        pollInterval: pollInterval,
        onProgress: onProgress,
        isCancelled: isCancelled,
      );
    } on ResponseTooLargeException {
      throw SonderException('Host launcher response was too large.');
    } catch (error) {
      if (error is SonderException) rethrow;
      if (error is TimeoutException) {
        throw SonderException(
          'Host launcher did not acknowledge the action in time. It may have '
          'accepted it; refresh Host Launcher status before retrying.',
        );
      }
      throw SonderException.transport(error, baseUrl);
    }
  }

  Future<LauncherStatus> waitForOperation(
    String operationId, {
    Duration maxWait = const Duration(minutes: 30),
    Duration pollInterval = const Duration(seconds: 1),
    void Function(LauncherStatus status)? onProgress,
    bool Function()? isCancelled,
  }) async {
    if (baseUrl.trim().isEmpty) {
      throw SonderException('Host launcher URL is not configured.');
    }
    if (operationId.trim().isEmpty) {
      throw SonderException('Host launcher operation ID is missing.');
    }
    final stopwatch = Stopwatch()..start();
    final boundedWait = maxWait.isNegative ? Duration.zero : maxWait;
    final boundedInterval =
        pollInterval.isNegative ? Duration.zero : pollInterval;
    String lastPollError = '';
    while (true) {
      if (isCancelled?.call() == true) {
        throw SonderException(
          'Stopped waiting for the host operation. It may still be running; '
          'refresh Host Launcher status before starting another action.',
        );
      }
      if (stopwatch.elapsed >= boundedWait) {
        final detail =
            lastPollError.isEmpty ? '' : ' Last status error: $lastPollError.';
        throw SonderException(
          'Timed out waiting for host operation $operationId. It may still be '
          'running; refresh Host Launcher status before retrying.$detail',
        );
      }
      if (boundedInterval > Duration.zero) {
        final remaining = boundedWait - stopwatch.elapsed;
        await Future<void>.delayed(
          boundedInterval < remaining ? boundedInterval : remaining,
        );
      }
      if (isCancelled?.call() == true) continue;
      if (stopwatch.elapsed >= boundedWait) continue;

      http.Response response;
      try {
        final remaining = boundedWait - stopwatch.elapsed;
        final requestTimeout = remaining < const Duration(seconds: 8)
            ? remaining
            : const Duration(seconds: 8);
        response = await requestGet(
          _uri(
            '/v1/launcher/operations/'
            '${Uri.encodeComponent(operationId)}',
          ),
          headers: _headers(),
          timeout: requestTimeout,
          maxBodyBytes: _maxLauncherResponseBytes,
        );
      } on ResponseTooLargeException {
        throw SonderException('Host launcher response was too large.');
      } catch (error) {
        if (error is SonderException) rethrow;
        final detail = SonderException.transport(error, baseUrl).message;
        lastPollError =
            detail.length > 240 ? '${detail.substring(0, 240)}…' : detail;
        continue;
      }
      if (response.statusCode >= 500) {
        lastPollError = 'HTTP ${response.statusCode}';
        continue;
      }
      final status = _decode(response);
      lastPollError = '';
      final operation = status.operation;
      if (operation == null || operation.id != operationId) {
        throw SonderException(
          'Host launcher returned a mismatched operation status.',
        );
      }
      onProgress?.call(status);
      if (!operation.isTerminal) continue;
      if (operation.succeeded && status.ok) return status;
      throw SonderException(operation.displayMessage);
    }
  }
}

/// One declared argument of a slash command, as published by the server's
/// unified command catalog (`command_catalog.py`).
class CommandParam {
  final String name;
  final String type;
  final bool required;

  /// Server-supplied default. Left as a raw JSON value because a default can
  /// legitimately be a string, number, bool or null, and rendering it is the
  /// only thing the app does with it.
  final Object? defaultValue;

  const CommandParam({
    required this.name,
    this.type = '',
    this.required = false,
    this.defaultValue,
  });

  factory CommandParam.fromJson(Map<String, dynamic> json) => CommandParam(
        name: json['name']?.toString() ?? '',
        type: json['type']?.toString() ?? '',
        required: json['required'] == true,
        defaultValue: json['default'],
      );

  /// `title: str` / `[project: str = default]` — compact enough for a palette
  /// row while still saying whether the caller has to supply it.
  String get label {
    final typed = type.isEmpty ? name : '$name: $type';
    if (required) return typed;
    final shown = defaultValue == null ? typed : '$typed = $defaultValue';
    return '[$shown]';
  }
}

/// A single slash command in the server's command catalog.
///
/// The Python side (`command_catalog.py`) is the one source of truth for the
/// ~265 commands; this is its wire shape. Anything the server omits degrades
/// to an empty string rather than throwing, so an older server that publishes
/// a partial record still yields a usable palette row.
class SonderCommand {
  final String name;
  final List<String> aliases;
  final String tool;
  final String category;

  /// safe | ask | mutation | execution | dangerous — the class the server's
  /// gate decides on, so it is a key of [PermissionMode.matrix] and the two
  /// can be read together. This list has been wrong before: `execution` was
  /// missing here and from the server's published vocabulary, so process
  /// launchers shipped as `safe`. Free-form on the wire; the UI treats
  /// anything it does not recognise as unlabelled rather than guessing.
  final String risk;
  final String summary;

  /// True when the command is handled by the serve layer itself rather than
  /// by dispatching to a registered tool.
  final bool native;
  final String usage;
  final List<CommandParam> params;

  const SonderCommand({
    required this.name,
    this.aliases = const [],
    this.tool = '',
    this.category = '',
    this.risk = '',
    this.summary = '',
    this.native = false,
    this.usage = '',
    this.params = const [],
  });

  factory SonderCommand.fromJson(Map<String, dynamic> json) {
    final rawAliases = json['aliases'];
    final rawParams = json['params'];
    return SonderCommand(
      name: json['name']?.toString() ?? '',
      aliases: rawAliases is List
          ? rawAliases
              .map((a) => a?.toString() ?? '')
              .where((a) => a.isNotEmpty)
              .toList(growable: false)
          : const [],
      tool: json['tool']?.toString() ?? '',
      category: json['category']?.toString() ?? '',
      risk: json['risk']?.toString().trim().toLowerCase() ?? '',
      summary: json['summary']?.toString() ?? '',
      native: json['native'] == true,
      usage: json['usage']?.toString() ?? '',
      params: rawParams is List
          ? rawParams
              .whereType<Map>()
              .map((p) => CommandParam.fromJson(Map<String, dynamic>.from(p)))
              .toList(growable: false)
          : const [],
    );
  }

  /// The token a user actually types. Fallback entries embed an example
  /// payload in the name (`/asset office-suite DOCX report, …`), so rows show
  /// the leading token and insertion keeps the whole string.
  String get displayName => name.split(' ').first;

  /// The usage line, synthesised from [params] when the server did not send
  /// one, so a row always tells the user what arguments it takes.
  String get usageLine {
    if (usage.trim().isNotEmpty) return usage.trim();
    if (params.isEmpty) return displayName;
    return '$displayName ${params.map((p) => p.label).join(' ')}';
  }

  /// Does this command answer to [query] (a lowercased "/foo" prefix)?
  /// Aliases count, so `/plan` still finds `/task_plan`.
  bool matchesPrefix(String query) {
    if (name.toLowerCase().startsWith(query)) return true;
    for (final alias in aliases) {
      if (alias.toLowerCase().startsWith(query)) return true;
    }
    return false;
  }

  /// Looser second pass: substring anywhere in the name, an alias, the
  /// summary or the category. [needle] is lowercased and has no leading slash.
  bool matchesLoose(String needle) {
    if (needle.isEmpty) return true;
    if (name.toLowerCase().contains(needle)) return true;
    if (summary.toLowerCase().contains(needle)) return true;
    if (category.toLowerCase().contains(needle)) return true;
    if (tool.toLowerCase().contains(needle)) return true;
    if (usageLine.toLowerCase().contains(needle)) return true;
    if (params.any(
      (param) =>
          param.name.toLowerCase().contains(needle) ||
          param.type.toLowerCase().contains(needle),
    )) {
      return true;
    }
    for (final alias in aliases) {
      if (alias.toLowerCase().contains(needle)) return true;
    }
    return false;
  }
}

/// The whole published command surface: every command, the category blurbs,
/// and the short "popular" list shown the moment a user types "/".
class CommandCatalog {
  final List<SonderCommand> commands;
  final Map<String, String> categories;
  final List<String> popular;

  const CommandCatalog({
    this.commands = const [],
    this.categories = const {},
    this.popular = const [],
  });

  static const empty = CommandCatalog();

  factory CommandCatalog.fromJson(Map<String, dynamic> json) {
    final rawCommands = json['commands'];
    final rawCategories = json['categories'];
    final rawPopular = json['popular'];
    return CommandCatalog(
      commands: rawCommands is List
          ? rawCommands
              .whereType<Map>()
              .map(
                (c) => SonderCommand.fromJson(Map<String, dynamic>.from(c)),
              )
              .where((c) => c.name.isNotEmpty)
              .toList(growable: false)
          : const [],
      categories: rawCategories is Map
          ? <String, String>{
              for (final entry in rawCategories.entries)
                entry.key.toString(): entry.value?.toString() ?? '',
            }
          : const {},
      popular: rawPopular is List
          ? rawPopular
              .map((p) => p?.toString() ?? '')
              .where((p) => p.isNotEmpty)
              .toList(growable: false)
          : const [],
    );
  }

  bool get isEmpty => commands.isEmpty;

  /// Commands named by [popular], in the server's order, skipping any name the
  /// catalog does not actually define. Falls back to the head of the full list
  /// so typing "/" is never answered with a blank panel.
  List<SonderCommand> get popularCommands {
    final index = <String, SonderCommand>{
      for (final c in commands) c.name.toLowerCase(): c,
    };
    final picked = <SonderCommand>[];
    for (final name in popular) {
      final hit = index[name.toLowerCase()];
      if (hit != null) picked.add(hit);
    }
    if (picked.isNotEmpty) return picked;
    return commands.take(12).toList(growable: false);
  }

  /// Category key -> its commands, ordered by the category blurb map when the
  /// server supplied one so the browser matches the server's own grouping.
  Map<String, List<SonderCommand>> get byCategory {
    final grouped = <String, List<SonderCommand>>{};
    for (final command in commands) {
      final key = command.category.isEmpty ? 'other' : command.category;
      grouped.putIfAbsent(key, () => <SonderCommand>[]).add(command);
    }
    if (categories.isEmpty) return grouped;
    final ordered = <String, List<SonderCommand>>{};
    for (final key in categories.keys) {
      final hit = grouped.remove(key);
      if (hit != null) ordered[key] = hit;
    }
    ordered.addAll(grouped);
    return ordered;
  }
}

/// One selectable autonomy mode, as published by the server's mode table
/// (`permission_modes.py`: MODES / MODE_LABELS / MODE_BLURBS).
class PermissionModeOption {
  final String name;
  final String label;
  final String blurb;

  const PermissionModeOption({
    required this.name,
    this.label = '',
    this.blurb = '',
  });

  factory PermissionModeOption.fromJson(Map<String, dynamic> json) =>
      PermissionModeOption(
        name: json['name']?.toString().trim() ?? '',
        label: json['label']?.toString() ?? '',
        blurb: json['blurb']?.toString() ?? '',
      );

  /// What a row actually renders. Falls back to the wire name so a record that
  /// omitted the label still names its mode instead of showing a blank row.
  String get displayLabel => label.trim().isEmpty ? name : label.trim();
}

/// The agent's autonomy mode, plus the privilege axis that is deliberately
/// *not* one of the modes.
///
/// `permission_modes.py` keeps the two apart on purpose: the mode says how
/// often Sonder stops to ask, [elevated] says what it may touch at all, and no
/// mode grants elevation. The UI mirrors that split — [elevated] is rendered
/// as its own badge and never folded into [displayLabel], because a merged
/// "auto +admin" label reads as a fifth mode.
///
/// Every field degrades to a default rather than throwing, so a partial record
/// from an older server still parses. [isUsable] is the one thing callers must
/// check: a record with no mode name is not a mode, and a blank or guessed
/// chip is worse than no chip at all.
class PermissionMode {
  static const bypass = 'bypass';

  final String mode;
  final String label;
  final String blurb;
  final bool elevated;
  final String elevationReason;
  final bool canBypass;
  final List<PermissionModeOption> modes;

  /// risk class -> allow | ask | deny, as the server resolved it for [mode].
  final Map<String, String> matrix;

  const PermissionMode({
    required this.mode,
    this.label = '',
    this.blurb = '',
    this.elevated = false,
    this.elevationReason = '',
    this.canBypass = false,
    this.modes = const [],
    this.matrix = const {},
  });

  factory PermissionMode.fromJson(Map<String, dynamic> json) {
    final rawModes = json['modes'];
    return PermissionMode(
      mode: json['mode']?.toString().trim() ?? '',
      label: json['label']?.toString() ?? '',
      blurb: json['blurb']?.toString() ?? '',
      // Only an explicit true elevates. Anything else — absent, null, a string
      // — is read as "not elevated", because guessing this axis upward is the
      // one mistake with real consequences.
      elevated: json['elevated'] == true,
      elevationReason: json['elevationReason']?.toString() ??
          json['elevation_reason']?.toString() ??
          '',
      canBypass: json['can_bypass'] == true || json['canBypass'] == true,
      modes: rawModes is List
          ? rawModes
              .whereType<Map>()
              .map(
                (m) => PermissionModeOption.fromJson(
                  Map<String, dynamic>.from(m),
                ),
              )
              .where((m) => m.name.isNotEmpty)
              .toList(growable: false)
          : const [],
      matrix: _stringMap(json['matrix']),
    );
  }

  /// False when the server did not actually name a mode. Callers hide the
  /// indicator instead of rendering an empty one.
  bool get isUsable => mode.isNotEmpty;

  String get displayLabel => label.trim().isEmpty ? mode : label.trim();

  /// The modes a picker should offer. A record that shipped no list still
  /// offers the active mode, so the picker is never an empty sheet.
  List<PermissionModeOption> get options => modes.isNotEmpty
      ? modes
      : [PermissionModeOption(name: mode, label: label, blurb: blurb)];
}

/// Thin client for a hosted Sonder Runtime instance (sonder_serve.py).
///
/// The server speaks the OpenAI chat-completions dialect:
///   GET  <base>/v1/models
///   POST <base>/v1/chat/completions   { model, messages[], stream }
/// with an optional `Authorization: Bearer <key>` header when the host
/// enabled auth. This mirrors sonder_client.py, but for a GUI.
class SonderApi implements SonderApiPort {
  Future<Map<String, dynamic>> _agentRequest(
    String path, {
    Map<String, String>? query,
    Map<String, dynamic>? body,
  }) async {
    final uri = _uri('/v1/agent-lanes$path').replace(queryParameters: query);
    final response = await (body == null
        ? requestGet(uri,
            headers: _headers(), timeout: const Duration(seconds: 35))
        : requestPost(uri,
            headers: _headers(),
            body: jsonEncode(body),
            timeout: const Duration(seconds: 35)));
    if (response.statusCode < 200 || response.statusCode >= 300) {
      throw responseException(
        response,
        'Could not load agent conversations (HTTP ${response.statusCode}).',
      );
    }
    final decoded = jsonDecode(utf8.decode(response.bodyBytes));
    if (decoded is! Map<String, dynamic>) {
      throw SonderException('Invalid agent conversation response.');
    }
    return decoded;
  }

  Future<AgentLanePage> agentLanes({
    int cursor = 0,
    String? parentSessionId,
  }) async =>
      AgentLanePage.fromJson(
        await _agentRequest(
          '',
          query: {
            'cursor': '$cursor',
            'limit': '50',
            'order': 'newest',
            if (parentSessionId != null) 'parent_session_id': parentSessionId,
          },
        ),
      );
  Future<BackgroundWork> backgroundWork({String project = ''}) async {
    final uri = _uri('/v1/background-work').replace(
      queryParameters: {
        if (project.isNotEmpty) 'project': project,
        'limit': '100',
      },
    );
    final response = await requestGet(
      uri,
      headers: _headers(),
      timeout: const Duration(seconds: 20),
    );
    if (response.statusCode < 200 || response.statusCode >= 300) {
      throw responseException(response, 'Could not load background work.');
    }
    return BackgroundWork.fromJson(
      jsonDecode(utf8.decode(response.bodyBytes)) as Map<String, dynamic>,
    );
  }

  /// Removes finished, quiescent agent conversations owned by the caller.
  /// Active/running lanes are never touched.
  Future<int> clearFinishedAgentLanes({List<String>? laneIds}) async {
    final decoded = await _agentRequest(
      '/clear',
      body: {
        if (laneIds != null) 'lane_ids': laneIds,
      },
    );
    final raw = decoded['cleared_lanes'];
    return raw is num ? raw.toInt() : int.tryParse('$raw') ?? 0;
  }

  /// Removes terminal background work (finished/failed/cancelled autopilot runs
  /// and, for admins, finished fleets). Running work is never touched.
  Future<({int autopilot, int fleets})> clearFinishedBackgroundWork(
      {String project = ''}) async {
    final uri = _uri('/v1/background-work/clear');
    final response = await requestPost(
      uri,
      headers: _headers(),
      body: jsonEncode({
        if (project.isNotEmpty) 'project': project,
      }),
      timeout: const Duration(seconds: 20),
    );
    if (response.statusCode < 200 || response.statusCode >= 300) {
      throw responseException(
          response, 'Could not clear finished background work.');
    }
    final decoded = jsonDecode(utf8.decode(response.bodyBytes));
    if (decoded is! Map<String, dynamic>) {
      throw SonderException('Invalid background work response.');
    }
    int count(Object? v) => v is num ? v.toInt() : int.tryParse('$v') ?? 0;
    return (
      autopilot: count(decoded['cleared_autopilot']),
      fleets: count(decoded['cleared_fleets']),
    );
  }

  /// Lists the API keys of the signed-in session's account. The account comes
  /// only from the session token (`X-Sonder-Account-Token`), never from the
  /// request body. An assigned API key cannot use this route: the server
  /// refuses it, and the bearer here must be the deployment key.
  Future<Map<String, dynamic>> listApiKeys() => _appControlPost(
      '/v1/app-control/api-keys/list', 'Could not list API keys.');

  /// Generates a new API key for the signed-in session's account. The reply
  /// carries the key once (`key`) with its `key_id`; the server keeps only a
  /// hash.
  Future<Map<String, dynamic>> generateApiKey() => _appControlPost(
      '/v1/app-control/api-keys/generate', 'Could not generate an API key.');

  /// Revokes the one API key named by [keyId] (its `key_id`, never the key).
  /// There is no revoke-all call: an empty [keyId] is refused here.
  Future<Map<String, dynamic>> revokeApiKey(String keyId) async {
    final id = keyId.trim();
    if (id.isEmpty) {
      throw SonderException('Choose which API key to revoke.');
    }
    return _appControlPost(
      '/v1/app-control/api-keys/revoke',
      'Could not revoke the API key.',
      body: <String, Object?>{'key_id': id},
    );
  }

  /// Operator view of the swarm; needs an admin session. An API key assigned
  /// to an account has no admin authority.
  Future<Map<String, dynamic>> getSwarmStatus() => _appControlPost(
      '/v1/app-control/swarm/status', 'Could not load swarm status.');

  /// POSTs an app-control route and returns its JSON object. A non-2xx status,
  /// a body that is not a JSON object, or `ok: false` is a [SonderException],
  /// never a result.
  Future<Map<String, dynamic>> _appControlPost(
    String path,
    String failure, {
    Map<String, Object?> body = const <String, Object?>{},
  }) async {
    final response = await requestPost(
      _uri(path),
      headers: _headers(),
      body: jsonEncode(body),
      timeout: const Duration(seconds: 20),
    );
    if (response.statusCode < 200 || response.statusCode >= 300) {
      throw responseException(response, failure);
    }
    final Object? decoded;
    try {
      decoded = jsonDecode(utf8.decode(response.bodyBytes));
    } on FormatException {
      throw SonderException(failure, httpStatus: response.statusCode);
    }
    if (decoded is! Map<String, dynamic> || decoded['ok'] == false) {
      throw SonderException(failure, httpStatus: response.statusCode);
    }
    return decoded;
  }

  /// Requests cancellation through the existing permission-gated chat
  /// commands.  The aggregate endpoint is read-only; cancellation must keep
  /// the command's owner and approval policy rather than inventing a second
  /// HTTP mutation surface.
  Future<void> cancelBackground(
    String kind,
    String id, {
    String project = '',
  }) async {
    final normalizedKind = kind.trim().toLowerCase();
    final normalizedId = id.trim();
    if (!RegExp(r'^[A-Za-z0-9_-]{1,160}$').hasMatch(normalizedId) ||
        const {'all', 'latest'}.contains(normalizedId.toLowerCase()) ||
        !const {'fleet', 'autopilot'}.contains(normalizedKind)) {
      throw ArgumentError('Background work kind and id are required.');
    }
    final command = normalizedKind == 'fleet'
        ? '/agentcancel $normalizedId'
        : '/autopilot cancel $normalizedId';
    // Never fall back to the local server: a cancel must reach the server that
    // owns the work, and a fallback reply carries a warning prefix that would
    // defeat the refusal check below.
    final token = CancelToken();
    _activeTurns.add(token);
    final ChatReply reply;
    try {
      reply = await _chatOnce(
        [ChatMessage(role: Role.user, content: command)],
        model: 'sonder',
        contextSize: contextSizeDefault,
        sessionId: '',
        project: project,
        allowApproximateLocation: false,
        cancel: token,
        allowFallback: false,
      );
    } finally {
      _activeTurns.remove(token);
    }
    if (reply.refusal != null ||
        RegExp(
          r'^\s*(?:refused|error|could not|usage:)',
          caseSensitive: false,
        ).hasMatch(reply.text)) {
      throw SonderException(
        reply.refusal?.reason.isNotEmpty == true
            ? reply.refusal!.reason
            : 'The server did not accept the cancellation request.',
      );
    }
  }

  Future<AgentSnapshot> agentInspect(
    String id, {
    int cursor = 0,
    bool wait = false,
  }) async =>
      AgentSnapshot.fromJson(
        await _agentRequest(
          '/${Uri.encodeComponent(id)}${wait ? '/wait' : ''}',
          query: {
            'cursor': '$cursor',
            'limit': '100',
            if (wait) 'timeout_seconds': '25',
          },
        ),
      );
  Future<AgentReceipt> agentCommand(
    String id,
    String action, {
    required String commandId,
    String? content,
  }) async {
    if (!const {'messages', 'interrupt', 'resume', 'cancel', 'archive'}
        .contains(action)) {
      throw ArgumentError.value(action);
    }
    return AgentReceipt.fromJson(
      await _agentRequest(
        '/${Uri.encodeComponent(id)}/$action',
        body: {
          'command_id': commandId,
          if (content != null) 'content': content,
        },
      ),
    );
  }

  /// `POST /v1/agent-lanes/delegate`: the route behind chat's `/delegate`.
  /// Starts one agent on [task]. With no [project] the server makes a private
  /// creation folder, which only an owner or administrator may do (403
  /// otherwise). [commandId] makes a retry the same request.
  Future<AgentReceipt> agentDelegate(
    String task, {
    required String commandId,
    String project = '',
  }) async =>
      AgentReceipt.fromJson(
        await _agentRequest(
          '/delegate',
          body: {
            'task': task,
            'command_id': commandId,
            if (project.trim().isNotEmpty) 'project': project.trim(),
          },
        ),
      );

  Future<AgentReportPage> agentReports(
    String parentSessionId, {
    int cursor = 0,
  }) async =>
      AgentReportPage.fromJson(
        await _agentRequest(
          '/reports',
          query: {
            'parent_session_id': parentSessionId,
            'cursor': '$cursor',
            'limit': '50',
          },
        ),
      );
  Future<AgentReceipt> agentAcknowledge(
    String id, {
    required String commandId,
  }) async =>
      AgentReceipt.fromJson(
        await _agentRequest(
          '/reports/${Uri.encodeComponent(id)}/ack',
          body: {'command_id': commandId},
        ),
      );

  @override
  final String baseUrl; // e.g. https://sonder.example.com
  final AccountSession? accountSession;
  final String apiKey; // empty when the server has auth disabled
  final String localFallbackUrl;

  /// Upper bound on a non-streamed turn and on time-to-headers for a streamed
  /// one. A streamed turn's overall length is `ChatStreamRequest.maxDuration`
  /// (30 minutes), not this. On expiry the request's client is closed. Mutable so a
  /// saved Settings change applies to the next turn without replacing the
  /// instance (which would orphan Stop for a turn in flight).
  Duration chatTimeout;

  /// A streamed turn with no bytes (keep-alives included) for this long is
  /// abandoned. The server sends a keep-alive every ~15 s. Mutable like
  /// [chatTimeout].
  Duration streamStallTimeout;

  /// Tokens of the [chatDetailed]/[chatStream] turns in flight on this
  /// instance, for [cancelChat]. Passive calls ([chat], [recordFeedback])
  /// never register here.
  final Set<CancelToken> _activeTurns = {};

  SonderApi({
    required this.baseUrl,
    this.apiKey = '',
    this.accountSession,
    // A page served from another origin must not fire requests at 127.0.0.1.
    this.localFallbackUrl = kIsWeb ? '' : 'http://127.0.0.1:11435',
    this.chatTimeout = const Duration(seconds: chatTimeoutDefaultSeconds),
    this.streamStallTimeout =
        const Duration(seconds: streamStallDefaultSeconds),
  });

  /// Cancel every [chatDetailed]/[chatStream] turn in flight on this
  /// instance. Prefer passing a [CancelToken] to the call and cancelling
  /// that: it stops exactly one request.
  @override
  void cancelChat() {
    for (final token in List.of(_activeTurns)) {
      token.cancel();
    }
  }

  static final RegExp _relativeLocationIntent = RegExp(
    r'\b(near me|nearby|my area|around me|where am i|my location|locate me)\b',
    caseSensitive: false,
  );
  static final RegExp _weatherIntent = RegExp(
    r'\b(weather|forecast|temperature|rain(?:ing)?|snow(?:ing)?|humidity|wind chill)\b',
    caseSensitive: false,
  );
  static final RegExp _postalCode = RegExp(r'(?<!\d)\d{5}(?:-\d{4})?(?!\d)');
  static final RegExp _weatherLocationSuffix = RegExp(
    r'\b(?:in|for|near|around)\s+(.+)$',
    caseSensitive: false,
  );
  static final RegExp _weatherLocationPrefix = RegExp(
    r'^\s*(.{2,80}?)\s+(?:weather|forecast|temperature)\b',
    caseSensitive: false,
  );
  static final RegExp _webCapability = RegExp(
    r'\b(internet|web|online|browser|tools?)\b',
    caseSensitive: false,
  );

  bool _promptNeedsApproximateLocation(String prompt) {
    if (_relativeLocationIntent.hasMatch(prompt)) return true;
    if (!_weatherIntent.hasMatch(prompt)) return false;
    if (_postalCode.hasMatch(prompt)) return false;

    final suffix = _weatherLocationSuffix.firstMatch(prompt)?.group(1)?.trim();
    if (suffix != null && suffix.isNotEmpty) {
      final normalized = suffix.toLowerCase();
      const relativePlaces = <String>{
        'here',
        'home',
        'me',
        'my area',
        'my city',
        'my location',
        'near me',
        'around me',
        'current location',
      };
      if (!relativePlaces.contains(normalized)) return false;
    }

    final prefix = _weatherLocationPrefix.firstMatch(prompt)?.group(1)?.trim();
    if (prefix != null && prefix.isNotEmpty) {
      final normalized = prefix.toLowerCase();
      if (!RegExp(r'\b(what|how|tell|show|check|current)\b')
          .hasMatch(normalized)) {
        return false;
      }
    }
    return true;
  }

  bool _needsApproximateLocation(List<ChatMessage> messages) {
    final userMessages = messages
        .where((message) => message.role == Role.user && !message.pending)
        .map((message) => message.content)
        .toList();
    if (userMessages.isEmpty) return false;
    final current = userMessages.last;
    if (_promptNeedsApproximateLocation(current)) return true;
    return _webCapability.hasMatch(current) &&
        userMessages
            .take(userMessages.length - 1)
            .toList()
            .reversed
            .take(4)
            .any(_promptNeedsApproximateLocation);
  }

  Future<Map<String, dynamic>?> _discoverApproximateLocation() async {
    const fields =
        'success,message,country,country_code,region,region_code,city,'
        'timezone';
    try {
      final response = await requestGet(
          Uri.parse('https://ipwho.is/?fields=$fields'),
          timeout: const Duration(seconds: 10));
      if (response.statusCode != 200) return null;
      final decoded = jsonDecode(utf8.decode(response.bodyBytes));
      if (decoded is! Map<String, dynamic> || decoded['success'] == false) {
        return null;
      }
      const allowed = <String>{
        'success',
        'country',
        'country_code',
        'region',
        'region_code',
        'city',
        'timezone',
      };
      final minimized = <String, dynamic>{};
      for (final entry in decoded.entries) {
        if (!allowed.contains(entry.key)) continue;
        var value = entry.value;
        if (entry.key == 'timezone' && value is Map) {
          value = value['id'] ?? value['name'];
        }
        if (value is String || value is bool) {
          minimized[entry.key] = value;
        }
      }
      return minimized;
    } catch (_) {
      return null;
    }
  }

  /// Where this client sends requests, with its credentials.
  @override
  SonderEndpoint get endpoint => SonderEndpoint(
        baseUrl: baseUrl,
        apiKey: apiKey,
        accountSession: accountSession,
      );

  /// Routed work runs (`/v1/work-runs`).
  @override
  WorkRunsApi get workRuns => WorkRunsApi(endpoint);

  /// HTTP approvals (`/v1/approvals`, server S2; tolerates a 404).
  @override
  ApprovalsApi get approvals => ApprovalsApi(endpoint);

  /// Durable server sessions (`/v1/sessions/<id>/replay|export`).
  @override
  SessionsApi get sessions => SessionsApi(endpoint);

  Uri _uri(String path, [String? rootUrl]) => endpoint.uri(path, rootUrl);

  Map<String, String> _headers([String? keyOverride]) =>
      endpoint.headers(keyOverride);

  bool get _canFallback {
    final primary = baseUrl.trim().replaceAll(RegExp(r'/+$'), '');
    final local = localFallbackUrl.trim().replaceAll(RegExp(r'/+$'), '');
    return local.isNotEmpty && primary != local;
  }

  String _fallbackWarning(String operation, Object error) {
    return 'Warning: hosted server ${baseUrl.trim()} was unreachable during $operation ($error). '
        'Fell back to local server ${localFallbackUrl.trim()}.';
  }

  /// The readable error for a non-2xx [response].
  SonderException _failure(
    http.Response response, {
    String? fallback,
    String action = 'do this',
  }) =>
      describeServerError(
        responseException(
          response,
          fallback ?? httpStatusFallback(response.statusCode),
        ),
        endpoint.serverUri,
        action: action,
      );

  /// GET [path] bounded by [timeout]; transport failures become a readable
  /// "Cannot reach server" error bound to this host (never the fallback).
  Future<http.Response> _get(Uri uri, Duration timeout,
      {int? maxBodyBytes}) async {
    try {
      return await requestGet(uri,
          headers: _headers(), timeout: timeout, maxBodyBytes: maxBodyBytes);
    } on ResponseTooLargeException {
      // The server answered; it is not unreachable.
      rethrow;
    } catch (e) {
      // A silent local retry made connection tests authenticate a different
      // machine, turning bad URLs and API keys into false green results.
      throw SonderException('Cannot reach server: $e',
          cause: e, code: SonderException.unreachableCode, retryable: true);
    }
  }

  /// Verify connectivity + auth. Returns the list of model ids the server
  /// advertises (typically just ["sonder"]). Throws [SonderException]
  /// on any failure so the UI can show a precise reason.
  @override
  Future<List<String>> listModels() async => (await modelCatalog()).ids;

  /// `GET /v1/models`: the ids and each row's routing field (any key may
  /// read it, unlike [ecosystemStatus]).
  @override
  Future<ModelCatalog> modelCatalog() async {
    final resp = await _get(_uri('/v1/models'), const Duration(seconds: 15));
    if (resp.statusCode != 200) {
      throw _failure(
        resp,
        fallback:
            resp.statusCode == 401 ? 'Unauthorized — check the API key.' : null,
      );
    }
    try {
      return ModelCatalog.fromJson(
          jsonDecode(resp.body) as Map<String, dynamic>);
    } catch (_) {
      throw SonderException('Unexpected response from server.');
    }
  }

  @override
  Future<SystemInfo> systemInfo({String? sessionId, String? project}) async {
    // Status must stay bound to the configured host; otherwise polling can
    // silently replace a remote machine's diagnostics with this laptop's.
    final query = <String, String>{};
    final sess = sessionId?.trim() ?? '';
    final proj = project?.trim() ?? '';
    if (sess.isNotEmpty) query['session'] = sess;
    if (proj.isNotEmpty) query['project'] = proj;
    final baseUri = _uri('/v1/sonder/status');
    final uri =
        query.isEmpty ? baseUri : baseUri.replace(queryParameters: query);
    final resp = await _get(
      uri,
      const Duration(seconds: 20),
    );
    if (resp.statusCode != 200) {
      throw _failure(
        resp,
        fallback:
            resp.statusCode == 401 ? 'Unauthorized - check the API key.' : null,
      );
    }
    try {
      return SystemInfo.fromJson(decodeJsonObject(resp, 'system status'));
    } catch (_) {
      throw SonderException('Could not parse system status.');
    }
  }

  /// Server capabilities & public-hosting policy (`GET /v1/sonder/capabilities`).
  ///
  /// Works both unauthenticated and authenticated. Returns null on 404 for
  /// older runtimes that do not publish this endpoint.
  @override
  Future<ServerCapabilities?> fetchCapabilities() async {
    final resp = await _get(
        _uri('/v1/sonder/capabilities'), const Duration(seconds: 10));
    if (resp.statusCode == 404) return null;
    if (resp.statusCode != 200) {
      throw _failure(resp, action: 'read server capabilities');
    }
    try {
      return ServerCapabilities.fromJson(
          decodeJsonObject(resp, 'server capabilities'));
    } catch (_) {
      throw SonderException('Could not parse server capabilities.');
    }
  }

  /// Authenticated caller identity, role, and allowed features (`GET /v1/sonder/whoami`).
  ///
  /// Returns null on 404 for older runtimes.
  @override
  Future<WhoamiInfo?> fetchWhoami() async {
    final resp =
        await _get(_uri('/v1/sonder/whoami'), const Duration(seconds: 10));
    if (resp.statusCode == 404) return null;
    if (resp.statusCode != 200) {
      throw _failure(resp,
          fallback: resp.statusCode == 401
              ? 'Unauthorized - check the API key or sign in.'
              : null,
          action: 'read caller identity');
    }
    try {
      return WhoamiInfo.fromJson(decodeJsonObject(resp, 'caller identity'));
    } catch (_) {
      throw SonderException('Could not parse caller identity.');
    }
  }

  /// Submit the result of a client-executed tool call (`POST /v1/client-tools/<call_id>/result`).
  @override
  Future<void> submitClientToolResult(
    String callId, {
    required bool ok,
    String output = '',
    String error = '',
    bool denied = false,
    String session = '',
  }) async {
    final cid = callId.trim().toLowerCase();
    if (!RegExp(r'^[0-9a-f]{8,64}$').hasMatch(cid)) {
      throw ArgumentError.value(
          callId, 'callId', 'invalid client tool call id');
    }
    final cleanSession = session.trim();
    final boundedOutput =
        output.length <= 65536 ? output : output.substring(0, 65536);
    final boundedError =
        error.length <= 4096 ? error : error.substring(0, 4096);
    late http.Response resp;
    try {
      resp = await requestPost(
        _uri('/v1/client-tools/$cid/result'),
        headers: {
          ..._headers(),
          if (cleanSession.isNotEmpty) 'X-Sonder-Session': cleanSession,
        },
        body: jsonEncode({
          'ok': denied ? false : ok,
          'output': boundedOutput,
          'error': boundedError,
          'denied': denied,
          if (cleanSession.isNotEmpty) 'session': cleanSession,
        }),
        timeout: const Duration(seconds: 20),
      );
    } catch (e) {
      throw SonderException('Cannot reach server to submit tool result: $e',
          cause: e, code: SonderException.unreachableCode, retryable: true);
    }
    if (resp.statusCode != 200) {
      throw _failure(resp, action: 'submit client tool result');
    }
  }

  /// The message a 401/403 on an admin-only read shows.
  static const adminRequiredMessage =
      'Administrator authorization is required.';

  /// Upper bound on an ecosystem status body; the real one is a few KiB.
  /// Enforced while reading: a larger body is not buffered.
  static const _ecosystemBodyLimit = 256 * 1024;

  /// Sonder Inference and Observatory status (`GET /v1/sonder/ecosystem`,
  /// `sonder.runtime.ecosystem/1`), bound to the configured host.
  ///
  /// Admin-only on the server: 401/403 throw [adminRequiredMessage]. A 404
  /// (an older runtime, or neither live export nor provider status
  /// available) is [EcosystemReading.unsupportedRuntime], not an error. A
  /// payload with another schema is an unsupported-schema reading.
  @override
  Future<EcosystemReading> ecosystemStatus() async {
    final http.Response resp;
    try {
      resp = await _get(
          _uri('/v1/sonder/ecosystem'), const Duration(seconds: 15),
          maxBodyBytes: _ecosystemBodyLimit);
    } on ResponseTooLargeException {
      throw SonderException('Ecosystem status exceeds the response limit.');
    }
    if (resp.statusCode == 401 || resp.statusCode == 403) {
      throw responseException(resp, adminRequiredMessage)
          .copyWith(message: adminRequiredMessage);
    }
    if (resp.statusCode == 404) {
      return const EcosystemReading.unsupportedRuntime();
    }
    if (resp.statusCode != 200) {
      throw _failure(resp, action: 'read ecosystem status');
    }
    return EcosystemReading.parse(decodeJsonObject(resp, 'ecosystem status'));
  }

  Future<OllamaPoolPage> ollamaPoolAdminStatus({
    bool refresh = false,
    String cursor = '',
    int pageSize = 32,
  }) async {
    final response = await requestPost(
      _uri('/v1/sonder/ollama-pool'),
      headers: _headers(),
      body: jsonEncode(
          {'refresh': refresh, 'cursor': cursor, 'page_size': pageSize}),
      timeout: const Duration(seconds: 60),
    );
    if (response.statusCode == 401 || response.statusCode == 403) {
      throw responseException(
        response,
        'Administrator authorization is required.',
      ).copyWith(message: 'Administrator authorization is required.');
    }
    if (response.statusCode != 200) {
      throw _failure(
        response,
        fallback: 'Worker page unavailable. Inspect the first page again.',
      );
    }
    if (response.bodyBytes.length > 65536) {
      throw SonderException('Worker page exceeds the response limit.');
    }
    return OllamaPoolPage.fromJson(
        jsonDecode(utf8.decode(response.bodyBytes)) as Map<String, dynamic>);
  }

  /// Durable update state for the Runtime page (SPEC-4 section 14).
  ///
  /// Admin-only on the server; a non-admin key gets 403 and the UI simply
  /// hides the update section rather than treating it as an error.
  Future<UpdateStatus?> fetchUpdateStatus() async {
    final resp = await _get(
        _uri('/v1/admin/updates/status'), const Duration(seconds: 15));
    if (resp.statusCode == 403 || resp.statusCode == 404) {
      // Not authorized for update control, or the route is unavailable on
      // this build: no update section, not a failure.
      return null;
    }
    if (resp.statusCode != 200) {
      throw _failure(
        resp,
        fallback:
            resp.statusCode == 401 ? 'Unauthorized - check the API key.' : null,
      );
    }
    try {
      return UpdateStatus.fromJson(decodeJsonObject(resp, 'update status'));
    } catch (_) {
      throw SonderException('Could not parse update status.');
    }
  }

  /// Admin-only extension registry projection. Unauthorized/older servers
  /// hide this optional runtime section rather than failing the whole refresh.
  Future<ExtensionRegistryStatus?> fetchExtensionRegistry() async {
    final resp =
        await _get(_uri('/v1/extensions'), const Duration(seconds: 15));
    if (resp.statusCode == 403 || resp.statusCode == 404) return null;
    if (resp.statusCode != 200) {
      throw _failure(
        resp,
        fallback:
            resp.statusCode == 401 ? 'Unauthorized - check the API key.' : null,
      );
    }
    try {
      final raw = decodeJsonObject(resp, 'extension registry status');
      final persistence = raw['persistence']?.toString() ?? 'unknown';
      final records = ((raw['records'] as List<dynamic>?) ?? const [])
          .whereType<Map<String, dynamic>>()
          .map(ScopedExtensionRecord.fromJson)
          .toList(growable: false);
      return ExtensionRegistryStatus(
        persistence: persistence,
        records: records,
      );
    } catch (_) {
      throw SonderException('Could not parse extension registry status.');
    }
  }

  /// Requests a graceful admin drain (`POST /v1/admin/drain`), idempotent via
  /// `Idempotency-Key`. Administrator-only on the server.
  Future<DrainReceipt> drain({String? idempotencyKey}) async {
    final http.Response resp;
    try {
      resp = await requestPost(
        _uri('/v1/admin/drain'),
        headers: {
          ..._headers(),
          'Idempotency-Key': idempotencyKey ?? newIdempotencyKey('drain'),
        },
        body: '{}',
        timeout: const Duration(seconds: 15),
      );
    } catch (e) {
      throw SonderException('Cannot reach server: $e',
          cause: e, code: SonderException.unreachableCode, retryable: true);
    }
    if (resp.statusCode == 401) {
      throw _failure(resp, fallback: 'Unauthorized - check the API key.');
    }
    if (resp.statusCode == 403) {
      throw responseException(resp, adminRequiredMessage)
          .copyWith(message: adminRequiredMessage);
    }
    if (resp.statusCode != 200 && resp.statusCode != 202) {
      throw _failure(resp, action: 'drain the server');
    }
    return DrainReceipt.fromJson(decodeJsonObject(resp, 'admin drain'));
  }

  /// Reads the lifecycle health probe (`GET /health`).
  Future<ServerHealth> health() async {
    final resp = await _get(_uri('/health'), const Duration(seconds: 5));
    if (resp.statusCode == 401 || resp.statusCode == 403) {
      throw responseException(resp, adminRequiredMessage)
          .copyWith(message: adminRequiredMessage);
    }
    if (resp.statusCode != 200) {
      throw _failure(resp, action: 'read server health');
    }
    return ServerHealth.fromJson(decodeJsonObject(resp, 'server health'));
  }

  /// Reads or writes one SaaS admin setting (`POST /v1/sonder/admin/saas`).
  ///
  /// The route accepts an empty body to read, or exactly one setting group per
  /// write (`feature`+`enabled`, `tier`+`limit`, or `api_key_ttl_seconds`).
  Future<SaasConfig> _saasAdminRequest(Map<String, dynamic> body) async {
    final http.Response resp;
    try {
      resp = await requestPost(
        _uri('/v1/sonder/admin/saas'),
        headers: _headers(),
        body: jsonEncode(body),
        timeout: const Duration(seconds: 15),
      );
    } catch (e) {
      throw SonderException('Cannot reach server: $e',
          cause: e, code: SonderException.unreachableCode, retryable: true);
    }
    if (resp.statusCode == 401) {
      throw _failure(resp, fallback: 'Unauthorized - check the API key.');
    }
    if (resp.statusCode == 403) {
      throw responseException(resp, adminRequiredMessage)
          .copyWith(message: adminRequiredMessage);
    }
    if (resp.statusCode != 200) {
      throw _failure(resp, action: 'update SaaS settings');
    }
    return SaasConfig.fromJson(decodeJsonObject(resp, 'SaaS settings'));
  }

  Future<SaasConfig> fetchSaasConfig() => _saasAdminRequest(const {});

  Future<SaasConfig> setSaasFeature(String feature, bool enabled) =>
      _saasAdminRequest({'feature': feature, 'enabled': enabled});

  Future<SaasConfig> setSaasTierLimit(String tier, int limit) =>
      _saasAdminRequest({'tier': tier, 'limit': limit});

  Future<SaasConfig> setSaasApiKeyTtl(int seconds) =>
      _saasAdminRequest({'api_key_ttl_seconds': seconds});

  /// The server's whole published command surface (GET /v1/commands).
  ///
  /// Fetched once and cached by the caller: the catalog is a few hundred
  /// entries, so filtering it client-side per keystroke costs nothing and a
  /// request per keystroke would cost a round trip.
  @override
  Future<CommandCatalog> fetchCommands() async {
    final resp = await _get(_uri('/v1/commands'), const Duration(seconds: 15));
    if (resp.statusCode != 200) {
      throw _failure(
        resp,
        fallback:
            resp.statusCode == 401 ? 'Unauthorized - check the API key.' : null,
      );
    }
    try {
      return CommandCatalog.fromJson(
          decodeJsonObject(resp, 'the command catalog'));
    } catch (_) {
      throw SonderException('Could not parse the command catalog.');
    }
  }

  /// Server-side completion for [q] (GET /v1/commands/complete).
  ///
  /// The palette filters the cached catalog instead of calling this on every
  /// keypress; this exists as the parity/fallback path — it is what to use
  /// when the catalog could not be cached, or to check the client filter
  /// against the server's own ranking.
  Future<List<SonderCommand>> completeCommands(
    String q, {
    int limit = 20,
  }) async {
    final uri = _uri('/v1/commands/complete')
        .replace(queryParameters: {'q': q, 'limit': '$limit'});
    final resp = await _get(uri, const Duration(seconds: 10));
    if (resp.statusCode != 200) {
      throw _failure(
        resp,
        fallback:
            resp.statusCode == 401 ? 'Unauthorized - check the API key.' : null,
      );
    }
    try {
      final obj = decodeJsonObject(resp, 'command completions');
      final matches = obj['matches'];
      if (matches is! List) return const [];
      return matches
          .whereType<Map>()
          .map((c) => SonderCommand.fromJson(Map<String, dynamic>.from(c)))
          .where((c) => c.name.isNotEmpty)
          .toList(growable: false);
    } catch (_) {
      throw SonderException('Could not parse command completions.');
    }
  }

  /// Rendered help for one command or topic (GET /v1/commands/help).
  Future<String> commandHelp(String topic) async {
    final uri =
        _uri('/v1/commands/help').replace(queryParameters: {'topic': topic});
    final resp = await _get(uri, const Duration(seconds: 15));
    if (resp.statusCode != 200) {
      throw _failure(
        resp,
        fallback:
            resp.statusCode == 401 ? 'Unauthorized - check the API key.' : null,
      );
    }
    try {
      return decodeJsonObject(resp, 'command help')['text']?.toString() ?? '';
    } catch (_) {
      throw SonderException('Could not parse command help.');
    }
  }

  static const _clientSchemaBodyLimit = 4 * 1024 * 1024;

  /// Portable client schema and control-stream metadata (`GET /v1/client/schema`).
  ///
  /// Returns null on older servers (404) or hosts without a composed protocol
  /// facade (503 `CLIENT_SCHEMA_UNAVAILABLE`).
  @override
  Future<ClientSchemaEnvelope?> fetchClientSchema() async {
    final http.Response resp;
    try {
      resp = await _get(
        _uri('/v1/client/schema'),
        const Duration(seconds: 15),
        maxBodyBytes: _clientSchemaBodyLimit,
      );
    } on ResponseTooLargeException {
      throw SonderException('Client schema exceeds the response limit.');
    }
    if (resp.statusCode == 404) return null;
    if (resp.statusCode == 503) {
      try {
        final obj = decodeJsonObject(resp, 'the client schema');
        final err = obj['error'];
        if (err is Map && err['code'] == 'CLIENT_SCHEMA_UNAVAILABLE') {
          return null;
        }
      } catch (_) {}
    }
    if (resp.statusCode != 200) {
      throw _failure(
        resp,
        fallback:
            resp.statusCode == 401 ? 'Unauthorized - check the API key.' : null,
        action: 'read the client schema',
      );
    }
    try {
      return ClientSchemaEnvelope.tryFromJson(
          decodeJsonObject(resp, 'the client schema'));
    } catch (_) {
      throw SonderException('Could not parse the client schema.');
    }
  }

  /// Reconcile resumable control streams (`POST /v1/client/reconnect`).
  ///
  /// Returns null when the server does not expose the route (404 or 503
  /// `CLIENT_RECONNECT_UNAVAILABLE`).
  @override
  Future<ClientReconnectResponse?> reconnectClient(
      ClientReconnectRequest request) async {
    late http.Response resp;
    try {
      resp = await requestPost(
        _uri('/v1/client/reconnect'),
        headers: _headers(),
        body: jsonEncode(request.toJson()),
        timeout: const Duration(seconds: 15),
      );
    } catch (e) {
      if (e is SonderException) rethrow;
      throw SonderException.transport(e, baseUrl);
    }
    if (resp.statusCode == 404) return null;
    if (resp.statusCode == 503) {
      try {
        final obj = decodeJsonObject(resp, 'client reconnect');
        final err = obj['error'];
        if (err is Map && err['code'] == 'CLIENT_RECONNECT_UNAVAILABLE') {
          return null;
        }
      } catch (_) {}
    }
    if (resp.statusCode != 200) {
      throw _failure(
        resp,
        fallback:
            resp.statusCode == 401 ? 'Unauthorized - check the API key.' : null,
        action: 'reconnect client streams',
      );
    }
    try {
      return ClientReconnectResponse.fromJson(
          decodeJsonObject(resp, 'client reconnect'));
    } catch (_) {
      throw SonderException('Could not parse client reconnect response.');
    }
  }

  /// The agent's current autonomy mode (GET /v1/permission-mode).
  ///
  /// Returns null when this server does not publish the route, so an older
  /// build simply has no mode indicator. Every other failure throws: a mode
  /// rendered after a failed read would be a guess, and a wrong mode is worse
  /// than none — the whole point of showing it is knowing what the agent will
  /// do before you send.
  @override
  Future<PermissionMode?> fetchPermissionMode() async {
    final resp =
        await _get(_uri('/v1/permission-mode'), const Duration(seconds: 10));
    if (resp.statusCode == 404) return null;
    if (resp.statusCode != 200) {
      throw _failure(
        resp,
        fallback:
            resp.statusCode == 401 ? 'Unauthorized - check the API key.' : null,
        action: 'read the permission mode',
      );
    }
    try {
      return PermissionMode.fromJson(
          decodeJsonObject(resp, 'the permission mode'));
    } catch (_) {
      throw SonderException('Could not parse the permission mode.');
    }
  }

  /// Switch the autonomy mode (POST /v1/permission-mode) and return the state
  /// the server reports afterwards, so the UI shows what actually took effect
  /// rather than what was requested.
  ///
  /// The server treats this POST, sent with an API key or administrator
  /// account, as the attended confirmation for raising the mode, so callers
  /// must confirm a raise with the person first (plan P0-4). A local-open
  /// server (no API key, no account requirement) refuses any raise with a
  /// 403 `PERMISSION_MODE_ESCALATION_REFUSED`, whoever is signed in; that
  /// exception keeps the server's message, which names the console command
  /// and the restart that lifts it, and an empty remedy. Lowering the mode
  /// still works there. Any other 403 becomes "Only an administrator can
  /// change the permission mode." Each call carries a fresh
  /// `Idempotency-Key`: a retried network send cannot switch twice.
  @override
  Future<PermissionMode> setPermissionMode(String mode,
      {String? idempotencyKey, bool confirmBypass = false}) async {
    final wanted = mode.trim();
    if (wanted.isEmpty) {
      throw SonderException('A permission mode name is required.');
    }
    late http.Response resp;
    try {
      resp = await requestPost(
        _uri('/v1/permission-mode'),
        headers: {
          ..._headers(),
          'Idempotency-Key': idempotencyKey ?? newIdempotencyKey('mode'),
        },
        body: jsonEncode({
          'mode': wanted,
          if (confirmBypass) 'confirm_bypass': true,
        }),
        timeout: const Duration(seconds: 10),
      );
    } catch (e) {
      throw SonderException('Cannot reach server: $e',
          cause: e, code: SonderException.unreachableCode, retryable: true);
    }
    if (resp.statusCode == 404) {
      throw SonderException('This server does not support permission modes.',
          httpStatus: 404);
    }
    if (resp.statusCode != 200) {
      // A rejected mode name is the common case here, and the server's own
      // wording ("unknown mode 'x'. modes: ...") is more useful than ours;
      // responseException reads it from the string `error` field.
      throw _failure(
        resp,
        fallback:
            resp.statusCode == 401 ? 'Unauthorized - check the API key.' : null,
        action: 'change the permission mode',
      );
    }
    try {
      return PermissionMode.fromJson(
          decodeJsonObject(resp, 'the permission mode'));
    } catch (_) {
      throw SonderException('Could not parse the permission mode.');
    }
  }

  /// Send the full conversation and return the assistant's reply text.
  ///
  /// The serve layer threads history from the messages we send, and also
  /// handles slash-commands (/stats, /train, /pass, …), passive feedback,
  /// and natural-language control — so we simply forward whatever the user
  /// typed as the last user message.
  ///
  /// Callers that want the model's reasoning alongside the answer should use
  /// [chatDetailed]; this returns the answer only. It is not tied to
  /// [cancelChat]; pass [cancel] to stop it.
  ///
  /// Defaults [allowFallback] to `false` so single-shot slash/admin commands
  /// fail loudly when the configured server is unreachable instead of silently
  /// mutating [localFallbackUrl], and defaults [clientExec] to `false` because
  /// non-streaming calls do not handle client-tool SSE approvals.
  @override
  Future<String> chat(
    List<ChatMessage> messages, {
    String model = 'sonder',
    String contextSize = contextSizeDefault,
    String sessionId = '',
    String project = '',
    bool allowApproximateLocation = false,
    bool allowFallback = false,
    bool clientExec = false,
    CancelToken? cancel,
  }) async {
    final reply = await _chatOnce(
      messages,
      model: model,
      contextSize: contextSize,
      sessionId: sessionId,
      project: project,
      allowApproximateLocation: allowApproximateLocation,
      clientExec: clientExec,
      cancel: cancel ?? CancelToken(),
      allowFallback: allowFallback,
    );
    return reply.text;
  }

  /// Record passive feedback (`/copied`, `/good`, …) for the current thread.
  ///
  /// Uses its own client and no cancel token, so it can never take over a
  /// running turn's Stop, and never falls back to the local server (feedback
  /// recorded on another machine would train the wrong runtime).
  @override
  Future<void> recordFeedback(
    String command, {
    String model = 'sonder',
    String contextSize = contextSizeDefault,
    String sessionId = '',
    String project = '',
  }) async {
    await _chatOnce(
      [ChatMessage(role: Role.user, content: command)],
      model: model,
      contextSize: contextSize,
      sessionId: sessionId,
      project: project,
      allowApproximateLocation: false,
      cancel: CancelToken(),
      allowFallback: false,
      timeout: const Duration(seconds: 30),
    );
  }

  Future<String> _chatBody(
    List<ChatMessage> messages, {
    required String model,
    required String contextSize,
    required String sessionId,
    required String project,
    required bool allowApproximateLocation,
    required bool stream,
    Object? sessionTemperature,
    Object? sessionTopK,
    Object? sessionReasoningEffort,
    String? persona,
    String? executionMode,
    String? history,
  }) async {
    if (history != null && history != 'client' && history != 'auto') {
      throw ArgumentError.value(history, 'history', 'must be client or auto');
    }
    final locationHint =
        allowApproximateLocation && _needsApproximateLocation(messages)
            ? await _discoverApproximateLocation()
            : null;
    final trimmedPersona = persona?.trim();
    final normalizedExecutionMode = normalizeExecutionMode(executionMode);
    return jsonEncode({
      'model': model,
      'context_size': contextSize,
      if (sessionId.trim().isNotEmpty) 'session': sessionId.trim(),
      if (project.trim().isNotEmpty) 'project': project.trim(),
      // A number 0..2 sets the session's temperature, "auto" clears it; an
      // absent field leaves it alone (a typed /temp stays).
      if (sessionTemperature != null) 'session_temperature': sessionTemperature,
      // An integer 1..200 sets the session's top-k, "auto" clears it; an
      // absent field leaves it alone (a typed /topk stays).
      if (sessionTopK != null) 'session_top_k': sessionTopK,
      if (sessionReasoningEffort != null)
        'session_reasoning_effort': sessionReasoningEffort,
      if (trimmedPersona != null && trimmedPersona.isNotEmpty)
        'persona': trimmedPersona,
      if (normalizedExecutionMode != null)
        'execution_mode': normalizedExecutionMode,
      'location_consent': allowApproximateLocation,
      if (locationHint != null) 'location_hint': locationHint,
      // Server S5: "client" means use only the messages sent, never inject
      // the session's durable history (a cancelled turn stays gone).
      if (history != null) 'history': history,
      'messages': messages
          // A transport/policy failure is local UI state, not an assistant
          // answer. Replaying it as model-visible history would make a
          // later turn treat diagnostics as generated content.
          .where((m) => !m.pending && !m.error)
          .map((m) => m.toWire())
          .toList(),
      'stream': stream,
      if (stream) 'stream_options': {'include_usage': true},
    });
  }

  /// Send the conversation and return the reply plus any model reasoning.
  ///
  /// `sonder_reasoning` is present only when the server has been configured to
  /// expose it (SONDER_EXPOSE_REASONING, and the caller clears
  /// SONDER_REASONING_AUDIENCE). Absence is the normal case, and means this
  /// deployment does not expose reasoning — not that the model had none.
  ///
  /// [cancel] stops exactly this call: it owns its own `http.Client`, the
  /// token closes that client, and the call completes with a `CANCELLED`
  /// [SonderException]. The client is closed on every path.
  ///
  /// The turn is re-sent to [localFallbackUrl] (without credentials) only
  /// when the primary refused the connection or did not resolve — never
  /// after a timeout, TLS error or partial response, because the server may
  /// already be running tools. A timeout closes the client.
  ///
  /// When the answer is still being produced by a work run,
  /// [ChatReply.pendingWorkRunId] is set and the text is a neutral
  /// placeholder; fetch the answer with [workRuns].
  @override
  Future<ChatReply> chatDetailed(
    List<ChatMessage> messages, {
    String model = 'sonder',
    String contextSize = contextSizeDefault,
    String sessionId = '',
    String project = '',
    bool allowApproximateLocation = false,
    Object? sessionTemperature,
    Object? sessionTopK,
    Object? sessionReasoningEffort,
    String? persona,
    String? executionMode,
    String? history,
    bool clientExec = true,
    CancelToken? cancel,
  }) async {
    final token = cancel ?? CancelToken();
    _activeTurns.add(token);
    try {
      return await _chatOnce(
        messages,
        model: model,
        contextSize: contextSize,
        sessionId: sessionId,
        project: project,
        allowApproximateLocation: allowApproximateLocation,
        sessionTemperature: sessionTemperature,
        sessionTopK: sessionTopK,
        sessionReasoningEffort: sessionReasoningEffort,
        persona: persona,
        executionMode: executionMode,
        history: history,
        clientExec: clientExec,
        cancel: token,
        allowFallback: true,
      );
    } finally {
      _activeTurns.remove(token);
    }
  }

  Future<ChatReply> _chatOnce(
    List<ChatMessage> messages, {
    required String model,
    required String contextSize,
    required String sessionId,
    required String project,
    required bool allowApproximateLocation,
    required CancelToken cancel,
    required bool allowFallback,
    Object? sessionTemperature,
    Object? sessionTopK,
    Object? sessionReasoningEffort,
    String? persona,
    String? executionMode,
    String? history,
    bool clientExec = true,
    Duration? timeout,
  }) async {
    // Read once: a Settings save while this turn runs must not change the
    // limit its localhost fallback uses.
    final turnTimeout = timeout ?? chatTimeout;
    final body = await _chatBody(
      messages,
      model: model,
      contextSize: contextSize,
      sessionId: sessionId,
      project: project,
      allowApproximateLocation: allowApproximateLocation,
      sessionTemperature: sessionTemperature,
      sessionTopK: sessionTopK,
      sessionReasoningEffort: sessionReasoningEffort,
      persona: persona,
      executionMode: executionMode,
      history: history,
      stream: false,
    );
    if (cancel.isCancelled) throw SonderException.cancelled();

    final chatHeaders = {
      ..._headers(),
      'X-Sonder-Client-Exec': clientExec ? '1' : '0',
    };
    late http.Response resp;
    String warning = '';
    try {
      resp = await requestPost(
        _uri('/v1/chat/completions'),
        headers: chatHeaders,
        body: body,
        timeout: turnTimeout,
        cancel: cancel,
      );
    } on SonderException {
      rethrow; // Cancelled: never re-send.
    } catch (e) {
      if (!(allowFallback && _canFallback && isPreRequestConnectFailure(e))) {
        throw SonderException.transport(e, baseUrl);
      }
      try {
        resp = await requestPost(
          _uri('/v1/chat/completions', localFallbackUrl),
          headers: {
            ..._headers(''),
            'X-Sonder-Client-Exec': clientExec ? '1' : '0',
          },
          body: body,
          timeout: turnTimeout,
          cancel: cancel,
        );
        warning = _fallbackWarning('chat', e);
      } on SonderException {
        rethrow;
      } catch (_) {
        throw SonderException.transport(e, baseUrl);
      }
    }

    if (resp.statusCode != 200) {
      throw _failure(
        resp,
        fallback:
            resp.statusCode == 401 ? 'Unauthorized — check the API key.' : null,
      );
    }

    try {
      final obj =
          jsonDecode(utf8.decode(resp.bodyBytes)) as Map<String, dynamic>;
      final choices = (obj['choices'] as List?) ?? const [];
      if (choices.isEmpty) {
        throw SonderException('Empty response from server.');
      }
      final choice = choices.first as Map<String, dynamic>;
      final msg = choice['message'] as Map<String, dynamic>?;
      return chatReplyFrom(
        content: msg?['content']?.toString() ?? '',
        completion: obj,
        headers: resp.headers,
        finishReason: choice['finish_reason']?.toString() ?? '',
        warning: warning,
      );
    } on SonderException {
      rethrow;
    } catch (_) {
      throw SonderException('Could not parse server response.');
    }
  }

  /// Stream one turn with `stream: true` (plan P1-1).
  ///
  /// Emits [ChatStreamOpened] when the headers arrive, [ChatStreamKeepAlive]
  /// for each `: keep-alive` comment, [ChatStreamDelta] per content
  /// fragment, and one final [ChatStreamDone] carrying the same [ChatReply]
  /// [chatDetailed] would return. Failures are [SonderException] stream
  /// errors (see [openChatStream]). After the headers, [streamStallTimeout]
  /// without a byte abandons the turn; keep-alives reset it.
  @override
  Stream<ChatStreamEvent> chatStream(
    List<ChatMessage> messages, {
    String model = 'sonder',
    String contextSize = contextSizeDefault,
    String sessionId = '',
    String project = '',
    bool allowApproximateLocation = false,
    Object? sessionTemperature,
    Object? sessionTopK,
    Object? sessionReasoningEffort,
    String? persona,
    String? executionMode,
    String? history,
    bool clientExec = true,
    CancelToken? cancel,
  }) async* {
    final token = cancel ?? CancelToken();
    _activeTurns.add(token);
    // Read once: a Settings save while this turn runs must not change the
    // limits its localhost fallback uses.
    final headerTimeout = chatTimeout;
    final stallTimeout = streamStallTimeout;
    try {
      final body = await _chatBody(
        messages,
        model: model,
        contextSize: contextSize,
        sessionId: sessionId,
        project: project,
        allowApproximateLocation: allowApproximateLocation,
        sessionTemperature: sessionTemperature,
        sessionTopK: sessionTopK,
        sessionReasoningEffort: sessionReasoningEffort,
        persona: persona,
        executionMode: executionMode,
        history: history,
        stream: true,
      );
      var warning = '';
      final events = openChatStream(
        ChatStreamRequest(
          uri: _uri('/v1/chat/completions'),
          headers: {
            ..._headers(),
            'X-Sonder-Client-Exec': clientExec ? '1' : '0',
          },
          body: body,
          cancel: token,
          headerTimeout: headerTimeout,
          stallTimeout: stallTimeout,
        ),
        onConnectError: (error) {
          if (!_canFallback || !isPreRequestConnectFailure(error)) return null;
          warning = _fallbackWarning('chat', error);
          return ChatStreamRequest(
            uri: _uri('/v1/chat/completions', localFallbackUrl),
            headers: {
              ..._headers(''),
              'X-Sonder-Client-Exec': clientExec ? '1' : '0',
            },
            body: body,
            cancel: token,
            headerTimeout: headerTimeout,
            stallTimeout: stallTimeout,
          );
        },
      );
      await for (final event in events) {
        if (event is ChatStreamOpened && warning.isNotEmpty) {
          yield ChatStreamOpened(event.headers, localFallback: true);
        } else if (event is ChatStreamDone && warning.isNotEmpty) {
          yield ChatStreamDone(ChatReply(
            text: '$warning\n\n${event.reply.text}',
            localNoticeChars: warning.length + 2,
            reasoning: event.reply.reasoning,
            metadata: event.reply.metadata,
            stats: event.reply.stats,
            allowStreamTiming: event.reply.allowStreamTiming,
          ));
        } else {
          yield event;
        }
      }
    } finally {
      _activeTurns.remove(token);
    }
  }

  @override
  Future<void> logout() async {
    if (accountSession?.matches(baseUrl) != true) {
      throw SonderException('No account session for this server.');
    }
    try {
      final response = await requestPost(_uri('/v1/sonder/logout'),
          headers: _headers(), body: '{}');
      if (response.statusCode != 200 ||
          jsonDecode(response.body)['ok'] != true) {
        throw SonderException(
            'Account revocation was not confirmed. Retry sign out.');
      }
    } catch (_) {
      throw SonderException(
          'Account revocation was not confirmed. Retry sign out.');
    }
  }

  /// Create an account (POST /v1/sonder/register).
  ///
  /// Success is 200 or 201 with `ok: true`; the result reads
  /// "Account <u> created (role <r>)." Creating the first administrator
  /// needs the PC's bootstrap secret: without it the server answers 403 and
  /// this throws a [SonderException] whose `needsBootstrapSecret` is true.
  /// [bootstrapSecret] is sent once as `X-Sonder-Bootstrap-Secret` and is
  /// never stored here.
  @override
  Future<String> register(String username, String password,
      {String bootstrapSecret = ''}) async {
    serverOrigin(baseUrl);
    late http.Response resp;
    try {
      resp = await requestPost(
        _uri('/v1/sonder/register'),
        headers: {
          ..._headers(),
          if (bootstrapSecret.trim().isNotEmpty)
            'X-Sonder-Bootstrap-Secret': bootstrapSecret.trim(),
        },
        body: jsonEncode({'username': username, 'password': password}),
      );
    } catch (e) {
      throw SonderException('Account request could not be completed.',
          cause: e, code: SonderException.unreachableCode, retryable: true);
    }
    Map<String, dynamic>? obj;
    try {
      final decoded = jsonDecode(utf8.decode(resp.bodyBytes));
      if (decoded is Map) obj = Map<String, dynamic>.from(decoded);
    } catch (_) {
      obj = null;
    }
    final ok = obj?['ok'] == true;
    if ((resp.statusCode == 200 || resp.statusCode == 201) && ok) {
      final account = obj?['account'];
      if (account is Map) {
        final name = boundedResponseMetadata(account['username'], 128);
        final role = boundedResponseMetadata(account['role'], 32);
        return 'Account ${name.isEmpty ? username : name} created'
            '${role.isEmpty ? '' : ' (role $role)'}.';
      }
      final message = obj?['message'];
      return message is String && message.trim().isNotEmpty
          ? message.trim()
          : 'Account $username created.';
    }
    if (resp.statusCode >= 200 && resp.statusCode < 300) {
      throw SonderException(
        obj?['message'] is String
            ? boundedResponseMetadata(obj!['message'], 1024)
            : 'Account request failed.',
        httpStatus: resp.statusCode,
      );
    }
    if (resp.statusCode == 403 &&
        obj?['message']?.toString().trim() == 'registration is disabled') {
      // Not a role problem: the server has additional registration off
      // (SONDER_ALLOW_REGISTRATION), so "Only an administrator can …" would
      // send the person looking for an admin who cannot help either.
      throw SonderException(
        'Registration is disabled on this server.',
        httpStatus: 403,
        code: 'REGISTRATION_DISABLED',
        remedy: 'An administrator can enable registration on the PC.',
      );
    }
    throw _failure(resp, action: 'create accounts');
  }

  @override
  Future<String> login(String username, String password) async {
    serverOrigin(baseUrl);
    late http.Response resp;
    try {
      resp = await requestPost(
        _uri('/v1/sonder/login'),
        headers: _headers(),
        body: jsonEncode({'username': username, 'password': password}),
      );
    } catch (e) {
      throw SonderException('Login could not be completed.',
          cause: e, code: SonderException.unreachableCode, retryable: true);
    }
    Map<String, dynamic>? obj;
    try {
      final decoded = jsonDecode(utf8.decode(resp.bodyBytes));
      if (decoded is Map) obj = Map<String, dynamic>.from(decoded);
    } catch (_) {
      obj = null;
    }
    if (resp.statusCode == 200 && obj?['ok'] == true) {
      return obj?['token']?.toString() ?? '';
    }
    if (resp.statusCode == 200 ||
        (resp.statusCode == 401 && obj?['ok'] == false)) {
      throw SonderException('Login was not accepted.',
          httpStatus: resp.statusCode);
    }
    throw _failure(resp);
  }
}

class SystemInfo {
  final String status;
  final String stats;
  final String learnTiers;
  final String improvements;
  final String dbPath;
  final String stateHome;
  final DeploymentInfo? deployment;
  final OperationalCapabilitiesInfo? operationalCapabilities;
  final ContextHealth? context;
  final AgentStatus? agents;
  final AutopilotStatus? autopilot;
  final RuntimePolicyInfo? runtimePolicy;
  final SelfmodInfo? selfmod;
  final McpRuntimeInfo? mcpRuntime;
  final LearningHealthInfo? learningHealth;
  final ActivityStatus? activity;
  final ExecutionStatus? execution;
  final ExecutionFeed? executionFeed;
  final List<SystemModel> models;
  final String role;
  final bool publicHosting;
  final bool clientExecSupported;
  final bool? hostBypassAllowed;
  final AllowedFeatures? allowedFeatures;
  final ServerCapabilities? capabilities;

  /// True when the server withheld its host-wide reports from this caller
  /// (`status: "restricted"`, or `operational.available == false`). The text
  /// reports and the context, agent and activity maps are then absent by
  /// design, not empty.
  final bool diagnosticsUnavailable;

  /// The server's own reason for withholding them, or '' when it gave none.
  final String diagnosticsReason;

  const SystemInfo({
    required this.status,
    required this.stats,
    required this.learnTiers,
    required this.improvements,
    required this.dbPath,
    required this.stateHome,
    this.deployment,
    this.operationalCapabilities,
    required this.context,
    required this.agents,
    required this.autopilot,
    this.runtimePolicy,
    this.selfmod,
    this.mcpRuntime,
    this.learningHealth,
    required this.activity,
    required this.execution,
    this.executionFeed,
    required this.models,
    this.role = '',
    this.publicHosting = false,
    this.clientExecSupported = false,
    this.hostBypassAllowed,
    this.allowedFeatures,
    this.capabilities,
    this.diagnosticsUnavailable = false,
    this.diagnosticsReason = '',
  });

  /// What to tell the user in place of the withheld reports.
  static const diagnosticsNotice =
      'Host diagnostics need an administrator account.';

  SystemInfo withContext(ContextHealth? nextContext) => SystemInfo(
        status: status,
        stats: stats,
        learnTiers: learnTiers,
        improvements: improvements,
        dbPath: dbPath,
        stateHome: stateHome,
        deployment: deployment,
        operationalCapabilities: operationalCapabilities,
        context: nextContext,
        agents: agents,
        autopilot: autopilot,
        runtimePolicy: runtimePolicy,
        selfmod: selfmod,
        mcpRuntime: mcpRuntime,
        learningHealth: learningHealth,
        activity: activity,
        execution: execution,
        executionFeed: executionFeed,
        models: models,
        role: role,
        publicHosting: publicHosting,
        clientExecSupported: clientExecSupported,
        hostBypassAllowed: hostBypassAllowed,
        allowedFeatures: allowedFeatures,
        capabilities: capabilities,
        diagnosticsUnavailable: diagnosticsUnavailable,
        diagnosticsReason: diagnosticsReason,
      );

  factory SystemInfo.fromJson(Map<String, dynamic> json) {
    final operational = json['operational'];
    final restricted =
        json['status']?.toString().trim().toLowerCase() == 'restricted' ||
            (operational is Map && operational['available'] == false);
    final models = (json['models'] as List? ?? const [])
        .whereType<Map<String, dynamic>>()
        .map(SystemModel.fromJson)
        .toList();
    return SystemInfo(
      status: json['status']?.toString() ?? '',
      stats: json['stats']?.toString() ?? '',
      learnTiers: json['learn_tiers']?.toString() ?? '',
      improvements: json['improvements']?.toString() ?? '',
      dbPath: json['db_path']?.toString() ?? '',
      stateHome: json['state_home']?.toString() ?? '',
      deployment: json['deployment'] is Map<String, dynamic>
          ? DeploymentInfo.fromJson(
              json['deployment'] as Map<String, dynamic>,
            )
          : null,
      operationalCapabilities:
          json['operational_capabilities'] is Map<String, dynamic>
              ? OperationalCapabilitiesInfo.fromJson(
                  json['operational_capabilities'] as Map<String, dynamic>,
                )
              : null,
      context: json['context'] is Map<String, dynamic>
          ? ContextHealth.fromJson(json['context'] as Map<String, dynamic>)
          : null,
      agents: json['agents'] is Map<String, dynamic>
          ? AgentStatus.fromJson(json['agents'] as Map<String, dynamic>)
          : null,
      autopilot: json['autopilot'] is Map<String, dynamic>
          ? AutopilotStatus.fromJson(json['autopilot'] as Map<String, dynamic>)
          : null,
      runtimePolicy: json['runtime_policy'] is Map<String, dynamic>
          ? RuntimePolicyInfo.fromJson(
              json['runtime_policy'] as Map<String, dynamic>,
            )
          : null,
      selfmod: json['selfmod'] is Map<String, dynamic>
          ? SelfmodInfo.fromJson(json['selfmod'] as Map<String, dynamic>)
          : null,
      mcpRuntime: json['mcp_runtime'] is Map<String, dynamic>
          ? McpRuntimeInfo.fromJson(json['mcp_runtime'] as Map<String, dynamic>)
          : null,
      learningHealth: json['learning_health'] is Map<String, dynamic>
          ? LearningHealthInfo.fromJson(
              json['learning_health'] as Map<String, dynamic>,
            )
          : null,
      activity: json['activity'] is Map<String, dynamic>
          ? ActivityStatus.fromJson(json['activity'] as Map<String, dynamic>)
          : null,
      execution: json['execution'] is Map<String, dynamic>
          ? ExecutionStatus.fromJson(json['execution'] as Map<String, dynamic>)
          : null,
      executionFeed: json['execution'] is Map<String, dynamic> &&
              (json['execution'] as Map<String, dynamic>)['feed']
                  is Map<String, dynamic>
          ? ExecutionFeed.fromJson(
              (json['execution'] as Map<String, dynamic>)['feed']
                  as Map<String, dynamic>,
            )
          : null,
      models: models,
      role: json['role']?.toString().trim().toLowerCase() ?? '',
      publicHosting: json['public_hosting'] == true,
      clientExecSupported: json['client_exec_supported'] == true,
      hostBypassAllowed: json['host_bypass_allowed'] is bool
          ? json['host_bypass_allowed'] as bool
          : null,
      allowedFeatures: json['allowed_features'] is Map
          ? AllowedFeatures.fromJson(json['allowed_features'])
          : null,
      capabilities: json['capabilities'] is Map
          ? ServerCapabilities.fromJson(
              Map<String, dynamic>.from(json['capabilities'] as Map))
          : null,
      diagnosticsUnavailable: restricted,
      diagnosticsReason: restricted && operational is Map
          ? (operational['reason']?.toString().trim() ?? '')
          : '',
    );
  }

  String get executionSummary =>
      execution?.summary ?? 'lanes unknown | agents unknown';
}

/// A single deployment capability as reported by the runtime.
///
/// Availability is deliberately kept separate from the explanation. A
/// configured peer or preferred primary is not evidence that promotion,
/// fencing, or replication is actually available.
class DeploymentCapabilityInfo {
  final bool available;
  final String reason;

  const DeploymentCapabilityInfo({
    required this.available,
    required this.reason,
  });

  factory DeploymentCapabilityInfo.fromJson(Map<String, dynamic> json) {
    return DeploymentCapabilityInfo(
      available: _asBool(json['available']),
      reason: json['reason']?.toString() ?? '',
    );
  }
}

class RecoveryPostureInfo {
  final bool automaticTakeoverAvailable;
  final bool automaticFailbackAvailable;
  final bool independentWitnessRequired;
  final String reason;

  const RecoveryPostureInfo({
    required this.automaticTakeoverAvailable,
    required this.automaticFailbackAvailable,
    required this.independentWitnessRequired,
    required this.reason,
  });

  factory RecoveryPostureInfo.fromJson(Map<String, dynamic> json) {
    return RecoveryPostureInfo(
      automaticTakeoverAvailable: _asBool(
        json['automatic_takeover_available'],
      ),
      automaticFailbackAvailable: _asBool(
        json['automatic_failback_available'],
      ),
      independentWitnessRequired: _asBool(
        json['independent_witness_required'],
      ),
      reason: json['reason']?.toString() ?? '',
    );
  }

  String get summary {
    if (automaticTakeoverAvailable || automaticFailbackAvailable) {
      return 'Automatic recovery availability is reported above.';
    }
    return independentWitnessRequired
        ? 'Automatic takeover and failback unavailable; independent witness required.'
        : 'Automatic takeover and failback unavailable.';
  }
}

class DeploymentInfo {
  final String profile;
  final String profileId;
  final String localNode;
  final List<String> configuredMembers;
  final String preferredPrimary;
  final String controlStateScope;
  final bool preferenceConfersAuthority;
  final String partitionPolicy;
  final Map<String, DeploymentCapabilityInfo> capabilities;
  final RecoveryPostureInfo? recoveryPosture;

  const DeploymentInfo({
    required this.profile,
    required this.profileId,
    required this.localNode,
    required this.configuredMembers,
    required this.preferredPrimary,
    required this.controlStateScope,
    required this.preferenceConfersAuthority,
    required this.partitionPolicy,
    required this.capabilities,
    this.recoveryPosture,
  });

  factory DeploymentInfo.fromJson(Map<String, dynamic> json) {
    final rawCapabilities = json['capabilities'];
    final capabilities = <String, DeploymentCapabilityInfo>{};
    if (rawCapabilities is Map) {
      for (final entry in rawCapabilities.entries) {
        if (entry.value is Map) {
          capabilities[entry.key.toString()] =
              DeploymentCapabilityInfo.fromJson(
            Map<String, dynamic>.from(entry.value as Map),
          );
        }
      }
    }
    final members = (json['configured_members'] as List? ?? const [])
        .map((value) => value.toString())
        .where((value) => value.isNotEmpty)
        .toList(growable: false);
    return DeploymentInfo(
      profile: json['profile']?.toString() ?? '',
      profileId: json['profile_id']?.toString() ?? '',
      localNode: json['local_node']?.toString() ?? '',
      configuredMembers: members,
      preferredPrimary: json['preferred_primary']?.toString() ?? '',
      controlStateScope: json['control_state_scope']?.toString() ?? '',
      preferenceConfersAuthority: _asBool(
        json['preference_confers_authority'],
      ),
      partitionPolicy: json['partition_policy']?.toString() ?? '',
      capabilities: Map.unmodifiable(capabilities),
      recoveryPosture: json['recovery_posture'] is Map
          ? RecoveryPostureInfo.fromJson(
              Map<String, dynamic>.from(json['recovery_posture'] as Map),
            )
          : null,
    );
  }

  DeploymentCapabilityInfo capability(String name) =>
      capabilities[name] ??
      const DeploymentCapabilityInfo(
        available: false,
        reason: 'The runtime did not report this capability.',
      );

  String get displayProfile {
    final normalized = profileId.trim().toLowerCase();
    if (normalized == 'single-pc') return 'Single PC';
    if (normalized == 'two-pc') return 'Two PC';
    if (profile.trim().isNotEmpty) return profile;
    return 'Unknown';
  }

  String get membersLabel => configuredMembers.isEmpty
      ? 'None reported'
      : configuredMembers.join(', ');
}

/// Read-only distributed capability projection from the runtime status API.
///
/// Each capability carries its own availability and reason. A pool can route
/// requests while model sharding and automatic migration remain unavailable.
class OperationalCapabilityInfo {
  final bool available;
  final String reason;

  const OperationalCapabilityInfo({
    required this.available,
    required this.reason,
  });

  factory OperationalCapabilityInfo.fromJson(Map<String, dynamic> json) {
    return OperationalCapabilityInfo(
      available: _asBool(json['available']),
      reason: json['reason']?.toString() ?? '',
    );
  }
}

class OperationalCapabilitiesInfo {
  final int schemaVersion;
  final String localNode;
  final int configuredPeerCount;
  final bool remoteConfigured;
  final OperationalCapabilityInfo managedAppWork;
  final int workerCount;
  final int healthyWorkerCount;
  final int remoteWorkerCount;
  final int poolSchemaVersion;
  final int eligibleWorkerCount;
  final int availableCapacity;
  final int queueWaiting;
  final int queueLimit;
  final String membershipMode;
  final String membershipState;
  final OperationalCapabilityInfo requestLevelPooling;
  final OperationalCapabilityInfo modelSharding;
  final OperationalCapabilityInfo wholeJobPlacement;
  final OperationalCapabilityInfo indefiniteScale;
  final OperationalCapabilityInfo memoryReplicationTransport;
  final OperationalCapabilityInfo artifactTransferTransport;
  final OperationalCapabilityInfo automaticMemoryMigration;
  final OperationalCapabilityInfo automaticArtifactMigration;
  final bool automaticTakeoverAvailable;
  final bool automaticFailbackAvailable;

  const OperationalCapabilitiesInfo({
    required this.schemaVersion,
    required this.localNode,
    required this.configuredPeerCount,
    required this.remoteConfigured,
    required this.managedAppWork,
    required this.workerCount,
    required this.healthyWorkerCount,
    required this.remoteWorkerCount,
    this.poolSchemaVersion = 1,
    this.eligibleWorkerCount = 0,
    this.availableCapacity = 0,
    this.queueWaiting = 0,
    this.queueLimit = 0,
    this.membershipMode = 'unknown',
    this.membershipState = 'unknown',
    required this.requestLevelPooling,
    required this.modelSharding,
    required this.wholeJobPlacement,
    required this.indefiniteScale,
    required this.memoryReplicationTransport,
    required this.artifactTransferTransport,
    required this.automaticMemoryMigration,
    required this.automaticArtifactMigration,
    required this.automaticTakeoverAvailable,
    required this.automaticFailbackAvailable,
  });

  factory OperationalCapabilitiesInfo.fromJson(Map<String, dynamic> json) {
    Map<String, dynamic> section(String key) {
      final value = json[key];
      return value is Map<String, dynamic> ? value : const <String, dynamic>{};
    }

    OperationalCapabilityInfo capability(
      Map<String, dynamic> owner,
      String key,
    ) {
      final value = owner[key];
      return value is Map<String, dynamic>
          ? OperationalCapabilityInfo.fromJson(value)
          : const OperationalCapabilityInfo(
              available: false,
              reason: 'The runtime did not report this capability.',
            );
    }

    final inference = section('inference');
    final compute = section('compute');
    final mobility = section('mobility');
    final control = section('control');
    // The pool is nested under inference; keep malformed responses bounded.
    final rawPool = inference['pool'];
    final poolMap = rawPool is Map
        ? Map<String, dynamic>.from(rawPool)
        : const <String, dynamic>{};
    final rawMembershipState = poolMap['membership_state'];
    final membershipMode = poolMap['membership_mode'] == 'static' ||
            poolMap['membership_mode'] == 'external'
        ? poolMap['membership_mode'] as String
        // Older status payloads had only the static marker. Preserve that
        // compatible, bounded interpretation without accepting arbitrary text.
        : rawMembershipState == 'static'
            ? 'static'
            : 'unknown';
    final membershipState =
        membershipMode == 'static' && rawMembershipState == 'static'
            ? 'static'
            : membershipMode == 'external' &&
                    (rawMembershipState == 'unrefreshed' ||
                        rawMembershipState == 'current' ||
                        rawMembershipState == 'stale_or_partial')
                ? rawMembershipState as String
                : 'unknown';
    return OperationalCapabilitiesInfo(
      schemaVersion: _asInt(json['schema_version']),
      localNode: compute['local_node']?.toString() ?? '',
      configuredPeerCount: _asInt(compute['configured_peer_count']),
      remoteConfigured: _asBool(compute['remote_enabled']),
      managedAppWork: capability(control, 'managed_app_work'),
      workerCount: _asInt(poolMap['worker_count']),
      healthyWorkerCount: _asInt(poolMap['healthy_worker_count']),
      remoteWorkerCount: _asInt(poolMap['remote_worker_count']),
      poolSchemaVersion: poolMap['schema_version'] == 2 ? 2 : 1,
      eligibleWorkerCount: _asInt(poolMap['eligible_worker_count']),
      availableCapacity: _asInt(poolMap['available_capacity']),
      queueWaiting: _asInt(
          (poolMap['queue'] is Map ? poolMap['queue'] : const {})['waiting']),
      queueLimit: _asInt(
          (poolMap['queue'] is Map ? poolMap['queue'] : const {})['limit']),
      membershipMode: membershipMode,
      membershipState: membershipState,
      requestLevelPooling: capability(inference, 'request_level_pooling'),
      modelSharding: capability(inference, 'model_sharding'),
      wholeJobPlacement: capability(compute, 'whole_job_placement'),
      indefiniteScale: capability(compute, 'indefinite_scale'),
      memoryReplicationTransport:
          capability(mobility, 'memory_replication_transport'),
      artifactTransferTransport:
          capability(mobility, 'artifact_transfer_transport'),
      automaticMemoryMigration:
          capability(mobility, 'automatic_memory_migration'),
      automaticArtifactMigration:
          capability(mobility, 'automatic_artifact_migration'),
      automaticTakeoverAvailable:
          _asBool(mobility['automatic_takeover_available']),
      automaticFailbackAvailable:
          _asBool(mobility['automatic_failback_available']),
    );
  }

  String get workerSummary {
    if (workerCount <= 0) return 'No inference workers reported';
    if (poolSchemaVersion == 2) {
      return '$eligibleWorkerCount/$workerCount eligible workers';
    }
    return '$healthyWorkerCount/$workerCount healthy workers';
  }

  String get poolCapacitySummary =>
      '$availableCapacity available slots; queue $queueWaiting/$queueLimit; ${membershipMode == 'external' ? '$membershipMode/$membershipState' : membershipState}';
}

class OllamaPoolWorker {
  final String origin;
  final String state;
  final int modelCount;
  final List<String> modelPreview;
  final String errorCategory;

  OllamaPoolWorker.fromJson(Map<String, dynamic> json)
      : origin = _poolText(json['origin'], 256),
        state = _poolText(json['state'], 32),
        modelCount = _asInt(json['model_count']).clamp(0, 2048),
        modelPreview = (json['model_preview'] is List
                ? json['model_preview'] as List
                : const [])
            .take(8)
            .whereType<String>()
            .map((value) => _poolText(value, 128))
            .toList(growable: false),
        errorCategory = const {
          'none',
          'transport',
          'timeout',
          'protocol',
          'capability',
          'authorization',
          'unknown'
        }.contains(json['error_category'])
            ? json['error_category'] as String
            : 'unknown';
}

String _poolText(Object? value, int limit) {
  if (value is! String) return '';
  return value.length <= limit ? value : value.substring(0, limit);
}

class OllamaPoolPage {
  final int schemaVersion;
  final int workerCount;
  final int omittedWorkerCount;
  final bool complete;
  final String nextCursor;
  final List<OllamaPoolWorker> workers;

  OllamaPoolPage.fromJson(Map<String, dynamic> json)
      : schemaVersion = json['schema_version'] == 2 ? 2 : 1,
        workerCount = _asInt(json['worker_count']).clamp(0, 256),
        omittedWorkerCount = _asInt(json['omitted_worker_count']).clamp(0, 256),
        complete = json['complete'] == true,
        nextCursor = _poolText(json['next_cursor'], 128),
        workers = (json['schema_version'] == 2 && json['workers'] is List
                ? json['workers'] as List
                : const [])
            .take(128)
            .whereType<Map<String, dynamic>>()
            .map(OllamaPoolWorker.fromJson)
            .toList(growable: false);
}

class ExecutionStatus {
  final bool known;
  final int? runningLanes;
  final int? runningAgents;
  final int? queuedAgents;
  final int? activeAgents;
  final String semantics;
  final String error;

  const ExecutionStatus({
    required this.known,
    required this.runningLanes,
    required this.runningAgents,
    required this.queuedAgents,
    required this.activeAgents,
    required this.semantics,
    required this.error,
  });

  factory ExecutionStatus.fromJson(Map<String, dynamic> json) {
    final known = json['known'] == true;
    int? count(String key) =>
        known && json[key] != null ? _asInt(json[key]) : null;
    return ExecutionStatus(
      known: known,
      runningLanes: count('running_lanes'),
      runningAgents: count('running_agents'),
      queuedAgents: count('queued_agents'),
      activeAgents: count('active_agents'),
      semantics: json['semantics']?.toString() ?? '',
      error: json['error']?.toString() ?? '',
    );
  }

  String get summary {
    if (!known || runningLanes == null || runningAgents == null) {
      return 'lanes unknown | agents unknown';
    }
    final queued = (queuedAgents ?? 0) > 0 ? ' +$queuedAgents queued' : '';
    return 'lanes $runningLanes | agents $runningAgents$queued';
  }
}

class SelfmodInfo {
  final bool enabled;
  final String mode;
  final int active;
  final int deployed;
  final int rollbackPoints;
  final String backupRoot;
  final List<Map<String, dynamic>> runs;

  const SelfmodInfo({
    required this.enabled,
    required this.mode,
    required this.active,
    required this.deployed,
    required this.rollbackPoints,
    required this.backupRoot,
    required this.runs,
  });

  factory SelfmodInfo.fromJson(Map<String, dynamic> json) => SelfmodInfo(
        enabled: json['enabled'] == true,
        mode: json['mode']?.toString() ?? 'propose',
        active: _asInt(json['active']),
        deployed: _asInt(json['deployed']),
        rollbackPoints: _asInt(json['rollback_points']),
        backupRoot: json['backup_root']?.toString() ?? '',
        runs: (json['runs'] as List? ?? const [])
            .whereType<Map<String, dynamic>>()
            .toList(),
      );
}

class RuntimePolicyInfo {
  final int revision;
  final int updatedTs;
  final String path;
  final String source;
  final String error;
  final String inventoryError;
  final Map<String, String> localModels;
  final Map<String, String> routing;
  final List<String> missingModels;

  const RuntimePolicyInfo({
    required this.revision,
    required this.updatedTs,
    required this.path,
    required this.source,
    required this.error,
    required this.inventoryError,
    required this.localModels,
    required this.routing,
    required this.missingModels,
  });

  factory RuntimePolicyInfo.fromJson(Map<String, dynamic> json) {
    return RuntimePolicyInfo(
      revision: _asInt(json['revision']),
      updatedTs: _asInt(json['updated_ts']),
      path: json['path']?.toString() ?? '',
      source: json['source']?.toString() ?? '',
      error: json['error']?.toString() ?? '',
      inventoryError: json['inventory_error']?.toString() ?? '',
      localModels: _stringMap(json['local_models']),
      routing: _stringMap(json['routing']),
      missingModels: (json['missing_models'] as List? ?? const [])
          .map((value) => value.toString())
          .where((value) => value.isNotEmpty)
          .toList(growable: false),
    );
  }

  bool get hasWarning =>
      error.isNotEmpty || inventoryError.isNotEmpty || missingModels.isNotEmpty;

  String modelForLane(String lane) {
    final tier = routing[lane] ?? '';
    return localModels[tier] ?? '';
  }
}

class McpRuntimeInfo {
  final String status;
  final bool enabled;
  final String module;
  final String path;
  final String loadedDigest;
  final String currentDigest;
  final bool sourceChanged;
  final int registeredTools;
  final int refreshCount;
  final int lastRefreshTs;
  final bool lastSurfaceChanged;
  final String lastError;
  final String lastNotificationError;
  final bool protocolListChanged;

  const McpRuntimeInfo({
    required this.status,
    required this.enabled,
    required this.module,
    required this.path,
    required this.loadedDigest,
    required this.currentDigest,
    required this.sourceChanged,
    required this.registeredTools,
    required this.refreshCount,
    required this.lastRefreshTs,
    required this.lastSurfaceChanged,
    required this.lastError,
    required this.lastNotificationError,
    required this.protocolListChanged,
  });

  factory McpRuntimeInfo.fromJson(Map<String, dynamic> json) {
    return McpRuntimeInfo(
      status: json['status']?.toString() ?? 'unknown',
      enabled: _asBool(json['enabled']),
      module: json['module']?.toString() ?? '',
      path: json['path']?.toString() ?? '',
      loadedDigest: json['loaded_digest']?.toString() ?? '',
      currentDigest: json['current_digest']?.toString() ?? '',
      sourceChanged: _asBool(json['source_changed']),
      registeredTools: _asInt(json['registered_tools']),
      refreshCount: _asInt(json['refresh_count']),
      lastRefreshTs: _asInt(json['last_refresh_ts']),
      lastSurfaceChanged: _asBool(json['last_surface_changed']),
      lastError: json['last_error']?.toString() ?? '',
      lastNotificationError: json['last_notification_error']?.toString() ?? '',
      protocolListChanged: _asBool(json['protocol_list_changed']),
    );
  }

  bool get hasWarning =>
      sourceChanged || lastError.isNotEmpty || lastNotificationError.isNotEmpty;

  String get loadedShort =>
      loadedDigest.length <= 12 ? loadedDigest : loadedDigest.substring(0, 12);

  String get currentShort => currentDigest.length <= 12
      ? currentDigest
      : currentDigest.substring(0, 12);
}

class LearningHealthInfo {
  final String status;
  final int interactions;
  final int outcomes;
  final int outcomeInteractions;
  final int goodOutcomes;
  final int badOutcomes;
  final double outcomeCoveragePercent;

  /// Blended positive rate. Dominated by autograded outcomes -- the runtime
  /// marking its own curriculum -- so it is NOT an accuracy figure and must
  /// never be shown on its own. Use [reviewedPositivePercent] for the number
  /// that says whether delegated work was any good.
  final double positivePercent;
  final double reviewedPositivePercent;
  final int reviewedOutcomes;
  final double autogradedPositivePercent;
  final int autogradedOutcomes;
  final int lessons;
  final int facts;
  final int groundedLessons;
  final int syntheticLessons;
  final double lessonsPerInteraction;
  final double? distillationYield;
  final Map<String, int> lessonSources;
  final List<LearningSignalInfo> signals;
  final LearningQualityInfo quality;

  const LearningHealthInfo({
    required this.status,
    required this.interactions,
    required this.outcomes,
    required this.outcomeInteractions,
    required this.goodOutcomes,
    required this.badOutcomes,
    required this.outcomeCoveragePercent,
    required this.positivePercent,
    required this.reviewedPositivePercent,
    required this.reviewedOutcomes,
    required this.autogradedPositivePercent,
    required this.autogradedOutcomes,
    required this.lessons,
    required this.facts,
    required this.groundedLessons,
    required this.syntheticLessons,
    required this.lessonsPerInteraction,
    required this.distillationYield,
    required this.lessonSources,
    required this.signals,
    required this.quality,
  });

  factory LearningHealthInfo.fromJson(Map<String, dynamic> json) {
    return LearningHealthInfo(
      status: json['status']?.toString() ?? 'unknown',
      interactions: _asInt(json['interactions']),
      outcomes: _asInt(json['outcomes']),
      outcomeInteractions: _asInt(json['outcome_interactions']),
      goodOutcomes: _asInt(json['good_outcomes']),
      badOutcomes: _asInt(json['bad_outcomes']),
      outcomeCoveragePercent: _asDouble(json['outcome_coverage_percent']),
      positivePercent: _asDouble(json['positive_percent']),
      reviewedPositivePercent: _asDouble(json['reviewed_positive_percent']),
      reviewedOutcomes: _asInt(json['reviewed_outcomes']),
      autogradedPositivePercent: _asDouble(json['autograded_positive_percent']),
      autogradedOutcomes: _asInt(json['autograded_outcomes']),
      lessons: _asInt(json['lessons']),
      facts: _asInt(json['facts']),
      groundedLessons: _asInt(json['grounded_lessons']),
      syntheticLessons: _asInt(json['synthetic_lessons']),
      lessonsPerInteraction: _asDouble(json['lessons_per_interaction']),
      distillationYield: json['distillation_yield'] == null
          ? null
          : _asDouble(json['distillation_yield']),
      lessonSources: _intMap(json['lesson_sources']),
      signals: (json['signals'] as List? ?? const [])
          .whereType<Map<String, dynamic>>()
          .map(LearningSignalInfo.fromJson)
          .toList(growable: false),
      quality: json['quality'] is Map<String, dynamic>
          ? LearningQualityInfo.fromJson(
              json['quality'] as Map<String, dynamic>,
            )
          : const LearningQualityInfo.empty(),
    );
  }

  bool get hasWarning => status == 'attention' || status == 'watch';
}

class LearningSignalInfo {
  final String signal;
  final int count;
  final double averageReward;
  final bool good;

  const LearningSignalInfo({
    required this.signal,
    required this.count,
    required this.averageReward,
    required this.good,
  });

  factory LearningSignalInfo.fromJson(Map<String, dynamic> json) {
    return LearningSignalInfo(
      signal: json['signal']?.toString() ?? '',
      count: _asInt(json['count']),
      averageReward: _asDouble(json['average_reward']),
      good: _asBool(json['good']),
    );
  }
}

class LearningQualityInfo {
  final int duplicateGroups;
  final int duplicateRows;
  final int missingEmbeddings;
  final int vagueLessons;
  final int privacyFlags;
  final int missingSources;
  final int missingFts;
  final int orphanFts;
  final int embeddingDefects;
  final double embeddingPercent;

  const LearningQualityInfo({
    required this.duplicateGroups,
    required this.duplicateRows,
    required this.missingEmbeddings,
    required this.vagueLessons,
    required this.privacyFlags,
    required this.missingSources,
    required this.missingFts,
    required this.orphanFts,
    required this.embeddingDefects,
    required this.embeddingPercent,
  });

  const LearningQualityInfo.empty()
      : duplicateGroups = 0,
        duplicateRows = 0,
        missingEmbeddings = 0,
        vagueLessons = 0,
        privacyFlags = 0,
        missingSources = 0,
        missingFts = 0,
        orphanFts = 0,
        embeddingDefects = 0,
        embeddingPercent = 0;

  factory LearningQualityInfo.fromJson(Map<String, dynamic> json) {
    return LearningQualityInfo(
      duplicateGroups: _asInt(json['exact_duplicate_groups']),
      duplicateRows: _asInt(json['exact_duplicate_prunable']),
      missingEmbeddings: _asInt(json['no_embedding']),
      vagueLessons: _asInt(json['vague_without_anchor']),
      privacyFlags: _asInt(json['path_or_secret_like']),
      missingSources: _asInt(json['missing_source_interaction']),
      missingFts: _asInt(json['missing_fts']),
      orphanFts: _asInt(json['orphan_fts']),
      // Ignoring invalid/provenance-mismatched vectors let the UI declare
      // hygiene clean while semantic search had known embedding defects.
      embeddingDefects: _asInt(json['embedding_legacy']) +
          _asInt(json['embedding_model_mismatch']) +
          _asInt(json['embedding_revision_mismatch']) +
          _asInt(json['embedding_dimension_missing']) +
          _asInt(json['embedding_dimension_invalid']) +
          _asInt(json['embedding_dimension_mismatch']) +
          _asInt(json['embedding_vector_invalid']) +
          (_asBool(json['embedding_mixed_dimensions']) ? 1 : 0),
      embeddingPercent: _asDouble(json['embedding_percent']),
    );
  }

  int get issueCount =>
      duplicateRows +
      missingEmbeddings +
      vagueLessons +
      privacyFlags +
      missingSources +
      missingFts +
      orphanFts +
      embeddingDefects;
}

class AutopilotStatus {
  final int activeRuns;
  final int resumableRuns;
  final int totalRuns;
  final int totalListed;
  final String database;
  final List<AutopilotRun> runs;
  final AutopilotRun? latest;
  final List<AutopilotEvent> events;

  const AutopilotStatus({
    required this.activeRuns,
    required this.resumableRuns,
    required this.totalRuns,
    required this.totalListed,
    required this.database,
    required this.runs,
    required this.latest,
    required this.events,
  });

  factory AutopilotStatus.fromJson(Map<String, dynamic> json) {
    final runs = (json['runs'] as List? ?? const [])
        .whereType<Map<String, dynamic>>()
        .map(AutopilotRun.fromJson)
        .toList();
    return AutopilotStatus(
      activeRuns: _asInt(json['active_runs']),
      resumableRuns: _asInt(json['resumable_runs']),
      totalRuns: json.containsKey('total_runs')
          ? _asInt(json['total_runs'])
          : _asInt(json['total_listed']),
      totalListed: _asInt(json['total_listed']),
      database: json['database']?.toString() ?? '',
      runs: runs,
      latest: json['latest'] is Map<String, dynamic>
          ? AutopilotRun.fromJson(json['latest'] as Map<String, dynamic>)
          : (runs.isEmpty ? null : runs.first),
      events: (json['events'] as List? ?? const [])
          .whereType<Map<String, dynamic>>()
          .map(AutopilotEvent.fromJson)
          .toList(),
    );
  }
}

class AutopilotRun {
  final String id;
  final String objective;
  final String project;
  final String tier;
  final String policy;
  final bool allowWeb;
  final String status;
  final String phase;
  final int cycles;
  final int failures;
  final int checkpoints;
  final int replans;
  final int maxFailures;
  final int maxTasks;
  final int maxReplans;
  final bool adaptive;
  final String summary;
  final String finalReport;
  final String lastError;
  final List<String> criteria;
  final List<AutopilotTask> tasks;

  const AutopilotRun({
    required this.id,
    required this.objective,
    required this.project,
    required this.tier,
    required this.policy,
    required this.allowWeb,
    required this.status,
    required this.phase,
    required this.cycles,
    required this.failures,
    required this.checkpoints,
    required this.replans,
    required this.maxFailures,
    required this.maxTasks,
    required this.maxReplans,
    required this.adaptive,
    required this.summary,
    required this.finalReport,
    required this.lastError,
    required this.criteria,
    required this.tasks,
  });

  factory AutopilotRun.fromJson(Map<String, dynamic> json) {
    return AutopilotRun(
      id: json['id']?.toString() ?? '',
      objective: json['objective']?.toString() ?? '',
      project: json['project']?.toString() ?? '',
      tier: json['tier']?.toString() ?? '',
      policy: json['policy']?.toString() ?? '',
      allowWeb: json['allow_web'] is bool
          ? json['allow_web'] as bool
          : _asInt(json['allow_web']) != 0,
      status: json['status']?.toString() ?? '',
      phase: json['phase']?.toString() ?? '',
      cycles: _asInt(json['cycles']),
      failures: _asInt(json['failures']),
      checkpoints: _asInt(json['checkpoints']),
      replans: _asInt(json['replans']),
      maxFailures: _asInt(json['max_failures']),
      maxTasks: _asInt(json['max_tasks']),
      maxReplans:
          json.containsKey('max_replans') ? _asInt(json['max_replans']) : 2,
      adaptive: json.containsKey('adaptive')
          ? (json['adaptive'] is bool
              ? json['adaptive'] as bool
              : _asInt(json['adaptive']) != 0)
          : true,
      summary: json['summary']?.toString() ?? '',
      finalReport: json['final_report']?.toString() ?? '',
      lastError: json['last_error']?.toString() ?? '',
      criteria: (json['criteria'] as List? ?? const [])
          .map((value) => value.toString())
          .toList(),
      tasks: (json['plan'] as List? ?? const [])
          .whereType<Map<String, dynamic>>()
          .map(AutopilotTask.fromJson)
          .toList(),
    );
  }

  bool get isActive => status == 'planning' || status == 'running';
  bool get isResumable =>
      const {'ready', 'paused', 'blocked', 'interrupted'}.contains(status);
  bool get isTerminal =>
      const {'completed', 'failed', 'cancelled'}.contains(status);
}

class AutopilotTask {
  final String id;
  final String title;
  final String instruction;
  final String kind;
  final String status;
  final int attempts;
  final String output;
  final String error;

  const AutopilotTask({
    required this.id,
    required this.title,
    required this.instruction,
    required this.kind,
    required this.status,
    required this.attempts,
    required this.output,
    required this.error,
  });

  factory AutopilotTask.fromJson(Map<String, dynamic> json) {
    return AutopilotTask(
      id: json['id']?.toString() ?? '',
      title: json['title']?.toString() ?? '',
      instruction: json['instruction']?.toString() ?? '',
      kind: json['kind']?.toString() ?? '',
      status: json['status']?.toString() ?? 'pending',
      attempts: _asInt(json['attempts']),
      output: json['output']?.toString() ?? '',
      error: json['error']?.toString() ?? '',
    );
  }
}

class AutopilotEvent {
  final int id;
  final String kind;
  final String message;

  const AutopilotEvent({
    required this.id,
    required this.kind,
    required this.message,
  });

  factory AutopilotEvent.fromJson(Map<String, dynamic> json) {
    return AutopilotEvent(
      id: _asInt(json['event_id']),
      kind: json['kind']?.toString() ?? '',
      message: json['message']?.toString() ?? '',
    );
  }
}

class ActivityStatus {
  final int activeCount;
  final int totalToolCalls;
  final ActivityResponse? latest;
  final List<ActivityResponse> active;

  const ActivityStatus({
    required this.activeCount,
    required this.totalToolCalls,
    required this.latest,
    required this.active,
  });

  factory ActivityStatus.fromJson(Map<String, dynamic> json) {
    final active = (json['active'] as List? ?? const [])
        .whereType<Map<String, dynamic>>()
        .map(ActivityResponse.fromJson)
        .toList();
    return ActivityStatus(
      activeCount: _asInt(json['active_count']),
      totalToolCalls: _asInt(json['total_tool_calls']),
      latest: json['latest'] is Map<String, dynamic>
          ? ActivityResponse.fromJson(json['latest'] as Map<String, dynamic>)
          : null,
      active: active,
    );
  }

  ActivityResponse? get displayResponse =>
      active.isNotEmpty ? active.last : latest;
}

class ActivityResponse {
  final String id;
  final String label;
  final String status;
  final int elapsedMs;
  final int toolCalls;
  final int modelCalls;
  final int fileCreates;
  final int fileEdits;
  final int fileDeletes;
  final int linesAdded;
  final int linesEdited;
  final int linesDeleted;
  final List<String> events;
  final List<String> files;
  final List<ActivityEvent> actions;
  final List<ActivityChecklistItem> checklist;
  final String checklistTitle;
  final String checklistStatus;
  final String resultSummary;

  const ActivityResponse({
    required this.id,
    required this.label,
    required this.status,
    required this.elapsedMs,
    required this.toolCalls,
    required this.modelCalls,
    required this.fileCreates,
    required this.fileEdits,
    required this.fileDeletes,
    required this.linesAdded,
    required this.linesEdited,
    required this.linesDeleted,
    required this.events,
    required this.files,
    required this.actions,
    required this.checklist,
    required this.checklistTitle,
    required this.checklistStatus,
    required this.resultSummary,
  });

  factory ActivityResponse.fromJson(Map<String, dynamic> json) {
    final events = (json['events'] as List? ?? const [])
        .whereType<Map<String, dynamic>>()
        .map((e) {
          final kind = e['kind']?.toString() ?? 'event';
          final detail = e['summary']?.toString().trim().isNotEmpty == true
              ? e['summary'].toString()
              : (e['tool'] ?? e['path'] ?? e['model'] ?? '').toString();
          final ms = _asInt(e['elapsed_ms']);
          return '+${ms}ms $kind${detail.isEmpty ? '' : ' $detail'}';
        })
        .where((s) => s.trim().isNotEmpty)
        .toList();
    final files = (json['files'] as List? ?? const [])
        .whereType<Map<String, dynamic>>()
        .map((f) {
          final action = f['action']?.toString() ?? 'file';
          final path = f['path']?.toString() ?? '';
          final added = _asInt(f['lines_added']);
          final edited = _asInt(f['lines_edited']);
          final deleted = _asInt(f['lines_deleted']);
          return '$action $path  lines +$added ~$edited -$deleted';
        })
        .where((s) => s.trim().isNotEmpty)
        .toList();
    final actions = (json['events'] as List? ?? const [])
        .whereType<Map<String, dynamic>>()
        .where((event) => event['kind']?.toString() == 'tool_call')
        .map(ActivityEvent.fromJson)
        .toList();
    final checklistJson = json['checklist'] is Map<String, dynamic>
        ? json['checklist'] as Map<String, dynamic>
        : const <String, dynamic>{};
    final checklist = (checklistJson['items'] as List? ?? const [])
        .whereType<Map<String, dynamic>>()
        .map(ActivityChecklistItem.fromJson)
        .toList();
    return ActivityResponse(
      id: json['id']?.toString() ?? '',
      label: json['label']?.toString() ?? '',
      status: json['status']?.toString() ?? '',
      elapsedMs: _asInt(json['elapsed_ms']),
      toolCalls: _asInt(json['tool_calls']),
      modelCalls: _asInt(json['model_calls']),
      fileCreates: _asInt(json['file_creates']),
      fileEdits: _asInt(json['file_edits']),
      fileDeletes: _asInt(json['file_deletes']),
      linesAdded: _asInt(json['lines_added']),
      linesEdited: _asInt(json['lines_edited']),
      linesDeleted: _asInt(json['lines_deleted']),
      events: events,
      files: files,
      actions: actions,
      checklist: checklist,
      checklistTitle: checklistJson['title']?.toString() ?? '',
      checklistStatus: checklistJson['status']?.toString() ?? '',
      resultSummary: json['result_summary']?.toString() ?? '',
    );
  }

  String get summary {
    final labelText = label.isEmpty ? id : label;
    return '$labelText $status | model $modelCalls | tools $toolCalls | files +$fileCreates ~$fileEdits -$fileDeletes | lines +$linesAdded ~$linesEdited -$linesDeleted';
  }
}

class ExecutionFeed {
  static const hardMaxEvents = 32;

  final bool known;
  final int schemaVersion;
  final String runtimeId;
  final int? activeResponses;
  final bool truncated;
  final bool redactionApplied;
  final int? oldestSeq;
  final int? nextSeq;
  final int? droppedEvents;
  final int? sequenceGap;
  final int eventLimit;
  final int previewCharLimit;
  final String error;
  final int bytes;
  final List<ExecutionFeedEvent> events;

  const ExecutionFeed({
    required this.known,
    required this.schemaVersion,
    required this.runtimeId,
    required this.activeResponses,
    required this.truncated,
    required this.redactionApplied,
    required this.oldestSeq,
    required this.nextSeq,
    required this.droppedEvents,
    required this.sequenceGap,
    required this.eventLimit,
    required this.previewCharLimit,
    required this.error,
    required this.bytes,
    required this.events,
  });

  factory ExecutionFeed.fromJson(Map<String, dynamic> json) {
    final limits = json['limits'] is Map<String, dynamic>
        ? json['limits'] as Map<String, dynamic>
        : const <String, dynamic>{};
    final advertisedLimit = _asInt(limits['events']);
    final eventLimit = advertisedLimit <= 0
        ? 20
        : advertisedLimit.clamp(1, hardMaxEvents).toInt();
    final parsed = (json['events'] as List? ?? const [])
        .whereType<Map<String, dynamic>>()
        .map(ExecutionFeedEvent.fromJson)
        .toList();
    final events = parsed.length <= eventLimit
        ? parsed
        : parsed.sublist(parsed.length - eventLimit);
    return ExecutionFeed(
      known: json['known'] == true,
      schemaVersion: _asInt(json['schema_version']),
      runtimeId: json['runtime_id']?.toString() ?? '',
      activeResponses: json['active_responses'] == null
          ? null
          : _asInt(json['active_responses']),
      truncated: json['truncated'] == true || parsed.length > eventLimit,
      redactionApplied: json['redaction_applied'] == true,
      oldestSeq: json['oldest_seq'] == null ? null : _asInt(json['oldest_seq']),
      nextSeq: json['next_seq'] == null ? null : _asInt(json['next_seq']),
      droppedEvents: json['dropped_events'] == null
          ? null
          : _asInt(json['dropped_events']),
      sequenceGap:
          json['sequence_gap'] == null ? null : _asInt(json['sequence_gap']),
      eventLimit: eventLimit,
      previewCharLimit: _asInt(limits['preview_chars']),
      error: json['error']?.toString() ?? '',
      bytes: _asInt(json['bytes']),
      events: events,
    );
  }

  bool get hasGap {
    if (sequenceGap != null || droppedEvents != null) {
      return (sequenceGap ?? 0) > 0 || (droppedEvents ?? 0) > 0;
    }
    final lastByResponse = <String, int>{};
    for (final event in events) {
      final previous = lastByResponse[event.responseId];
      if (previous != null && event.seq > previous + 1) return true;
      if (previous == null || event.seq > previous) {
        lastByResponse[event.responseId] = event.seq;
      }
    }
    return false;
  }

  bool get detailsDisabled =>
      events.any((event) => event.previewState == 'disabled') &&
      events.every((event) => event.previewState != 'available');
}

class ExecutionFeedEvent {
  final String responseId;
  final String responseStatus;
  final int seq;
  final DateTime? timestamp;
  final String kind;
  final String phase;
  final int elapsedMs;
  final String model;
  final int promptChars;
  final int historyMessages;
  final int tokensIn;
  final int tokensOut;
  final String tool;
  final String title;
  final String fileOperation;
  final String path;
  final int linesAdded;
  final int linesEdited;
  final int linesDeleted;
  final int bytes;
  final bool dryRun;
  final String previewKind;
  final bool? ok;
  final ExecutionPreview requestPreview;
  final ExecutionPreview responsePreview;
  final ExecutionPreview argsPreview;
  final ExecutionPreview commandPreview;
  final ExecutionPreview resultPreview;
  final ExecutionPreview contentPreview;
  final ExecutionPreview summaryPreview;

  const ExecutionFeedEvent({
    required this.responseId,
    required this.responseStatus,
    required this.seq,
    required this.timestamp,
    required this.kind,
    required this.phase,
    required this.elapsedMs,
    required this.model,
    required this.promptChars,
    required this.historyMessages,
    required this.tokensIn,
    required this.tokensOut,
    required this.tool,
    required this.title,
    required this.fileOperation,
    required this.path,
    required this.linesAdded,
    required this.linesEdited,
    required this.linesDeleted,
    required this.bytes,
    required this.dryRun,
    required this.previewKind,
    required this.ok,
    required this.requestPreview,
    required this.responsePreview,
    required this.argsPreview,
    required this.commandPreview,
    required this.resultPreview,
    required this.contentPreview,
    required this.summaryPreview,
  });

  factory ExecutionFeedEvent.fromJson(Map<String, dynamic> json) {
    return ExecutionFeedEvent(
      responseId: _safeExecutionText(
        json['response_id']?.toString() ?? '',
        128,
      ),
      responseStatus: _safeExecutionText(
        json['response_status']?.toString() ?? 'unknown',
        64,
      ),
      seq: _asInt(json['seq']),
      timestamp: _executionTimestamp(json['ts']),
      kind: _safeExecutionText(json['kind']?.toString() ?? '', 64).isNotEmpty
          ? _safeExecutionText(json['kind']?.toString() ?? '', 64)
          : 'unknown',
      phase: _safeExecutionText(json['phase']?.toString() ?? '', 64),
      elapsedMs: _asInt(json['elapsed_ms']),
      model: _safeExecutionText(json['model']?.toString() ?? '', 160),
      promptChars: _asInt(json['prompt_chars']),
      historyMessages: _asInt(json['history_messages']),
      tokensIn: _asInt(json['tokens_in']),
      tokensOut: _asInt(json['tokens_out']),
      tool: _safeExecutionText(json['tool']?.toString() ?? '', 160),
      title: _safeExecutionText(json['title']?.toString() ?? '', 160),
      fileOperation: _safeExecutionText(json['action']?.toString() ?? '', 80),
      path: _safeExecutionText(json['path']?.toString() ?? '', 200),
      linesAdded: _asInt(json['lines_added']),
      linesEdited: _asInt(json['lines_edited']),
      linesDeleted: _asInt(json['lines_deleted']),
      bytes: _asInt(json['bytes']),
      dryRun: json['dry_run'] == true,
      previewKind: _safeExecutionText(
        json['preview_kind']?.toString() ?? '',
        80,
      ),
      ok: json['ok'] is bool ? json['ok'] as bool : null,
      requestPreview: ExecutionPreview.fromJson(json['request_preview']),
      responsePreview: ExecutionPreview.fromJson(json['response_preview']),
      argsPreview: ExecutionPreview.fromJson(json['args_preview']),
      commandPreview: ExecutionPreview.fromJson(json['command_preview']),
      resultPreview: ExecutionPreview.fromJson(json['result_preview']),
      contentPreview: ExecutionPreview.fromJson(json['content_preview']),
      summaryPreview: ExecutionPreview.fromJson(json['summary_preview']),
    );
  }

  String get status {
    if (ok == true) return 'ok';
    if (ok == false) return 'error';
    return phase.isEmpty ? responseStatus : phase;
  }

  String get deltaLabel {
    if (linesAdded == 0 && linesEdited == 0 && linesDeleted == 0) return '';
    return 'lines +$linesAdded ~$linesEdited -$linesDeleted';
  }

  List<ExecutionPreview> get previews => [
        responsePreview,
        resultPreview,
        contentPreview,
        commandPreview,
        argsPreview,
        requestPreview,
        summaryPreview,
      ];

  ExecutionPreview get displayPreview => previews.firstWhere(
        (preview) => preview.state == 'available' && preview.text.isNotEmpty,
        orElse: () => previews.firstWhere(
          (preview) => preview.state != 'unavailable',
          orElse: () => ExecutionPreview.unavailable,
        ),
      );

  String get previewState => displayPreview.state;
  String get preview => displayPreview.text;

  String get summary {
    if ((kind == 'model' || kind == 'model_call') && model.isNotEmpty) {
      return 'Model $model';
    }
    if (kind == 'tool' || kind == 'tool_call') {
      return title.isNotEmpty ? title : tool;
    }
    if (kind == 'file' || kind == 'file_op' || kind == 'file_change') {
      return [fileOperation, path].where((value) => value.isNotEmpty).join(' ');
    }
    return summaryPreview.text;
  }
}

class ExecutionPreview {
  static const maxTextRunes = 300;
  static const unavailable = ExecutionPreview(
    state: 'unavailable',
    text: '',
    chars: null,
    truncated: false,
    redacted: false,
  );

  final String state;
  final String text;
  final int? chars;
  final bool truncated;
  final bool redacted;

  const ExecutionPreview({
    required this.state,
    required this.text,
    required this.chars,
    required this.truncated,
    required this.redacted,
  });

  factory ExecutionPreview.fromJson(dynamic value) {
    if (value is! Map<String, dynamic>) return unavailable;
    final reportedState = value['state']?.toString() ?? 'unavailable';
    final state =
        const {'available', 'unavailable', 'disabled'}.contains(reportedState)
            ? reportedState
            : 'unavailable';
    final rawText = value['text']?.toString() ?? '';
    final text =
        state == 'available' ? _safeExecutionText(rawText, maxTextRunes) : '';
    return ExecutionPreview(
      state: state,
      text: text,
      chars: value['chars'] == null ? null : _asInt(value['chars']),
      truncated:
          value['truncated'] == true || rawText.runes.length > maxTextRunes,
      redacted: value['redacted'] == true,
    );
  }
}

DateTime? _executionTimestamp(dynamic value) {
  if (value is num) {
    final raw = value.toInt();
    final milliseconds = raw.abs() < 100000000000 ? raw * 1000 : raw;
    return DateTime.fromMillisecondsSinceEpoch(milliseconds, isUtc: true);
  }
  final raw = value?.toString().trim() ?? '';
  return raw.isEmpty ? null : DateTime.tryParse(raw)?.toUtc();
}

String _safeExecutionText(String value, int maxRunes) {
  var safe = value
      .replaceAll(
        RegExp(r'[\x00-\x1F\x7F-\x9F\u202A-\u202E\u2066-\u2069]+'),
        ' ',
      )
      .trim();
  safe = safe.replaceAllMapped(
    RegExp(
      r'\b(authorization\s*:\s*bearer|bearer|api[_-]?key|token|password|secret)\b(\s*[:=]\s*|\s+)[^\s,;]+',
      caseSensitive: false,
    ),
    (match) => '${match.group(1)}=<redacted>',
  );
  safe = safe.replaceAll(
    RegExp(r'\b(?:sk-proj|sk)-[A-Za-z0-9_-]{8,}\b'),
    '<redacted>',
  );
  safe = safe.replaceAll(
    RegExp(r'(?:[A-Za-z]:\\Users\\|/home/)[^\\/\s]+', caseSensitive: false),
    '<user-home>',
  );
  final runes = safe.runes.toList(growable: false);
  if (runes.length <= maxRunes) return safe;
  return '${String.fromCharCodes(runes.take(maxRunes - 1))}…';
}

class ActivityEvent {
  final String kind;
  final String tool;
  final String title;
  final String command;
  final String output;
  final String summary;
  final int elapsedMs;
  final bool ok;

  const ActivityEvent({
    required this.kind,
    required this.tool,
    required this.title,
    required this.command,
    required this.output,
    required this.summary,
    required this.elapsedMs,
    required this.ok,
  });

  factory ActivityEvent.fromJson(Map<String, dynamic> json) {
    final tool = json['tool']?.toString() ?? '';
    final fallbackTitle = tool
        .split('_')
        .where((part) => part.isNotEmpty)
        .map((part) => '${part[0].toUpperCase()}${part.substring(1)}')
        .join(' ');
    return ActivityEvent(
      kind: json['kind']?.toString() ?? '',
      tool: tool,
      title: json['title']?.toString().trim().isNotEmpty == true
          ? json['title'].toString()
          : fallbackTitle,
      command: json['command']?.toString() ?? '',
      output: json['output']?.toString() ?? '',
      summary: json['summary']?.toString() ?? '',
      elapsedMs: _asInt(json['elapsed_ms']),
      ok: json['ok'] is bool ? json['ok'] as bool : true,
    );
  }

  String get evidence {
    final lines = <String>[
      command,
      output.isNotEmpty ? output : summary,
    ].where((value) => value.trim().isNotEmpty).toList();
    return lines.join('\n');
  }
}

class ActivityChecklistItem {
  final String id;
  final String title;
  final String status;

  const ActivityChecklistItem({
    required this.id,
    required this.title,
    required this.status,
  });

  factory ActivityChecklistItem.fromJson(Map<String, dynamic> json) {
    return ActivityChecklistItem(
      id: json['id']?.toString() ?? '',
      title: json['title']?.toString() ?? '',
      status: json['status']?.toString() ?? 'pending',
    );
  }
}

class AgentStatus {
  final int activeAgents;
  final int cancelPending;
  final int interruptedAgents;
  final int totalAgents;
  final int totalListed;
  final int tokensIn;
  final int tokensOut;
  final List<AgentActivity> agents;
  final List<String> events;
  final AgentCapacity? capacity;

  const AgentStatus({
    required this.activeAgents,
    required this.cancelPending,
    required this.interruptedAgents,
    required this.totalAgents,
    required this.totalListed,
    required this.tokensIn,
    required this.tokensOut,
    required this.agents,
    required this.events,
    required this.capacity,
  });

  factory AgentStatus.fromJson(Map<String, dynamic> json) {
    final agents = (json['agents'] as List? ?? const [])
        .whereType<Map<String, dynamic>>()
        .map(AgentActivity.fromJson)
        .toList();
    final events = (json['events'] as List? ?? const [])
        .whereType<Map<String, dynamic>>()
        .map((e) {
          final id = e['agent_id']?.toString() ?? '';
          final msg = e['message']?.toString() ?? '';
          return id.isEmpty ? msg : '$id: $msg';
        })
        .where((s) => s.trim().isNotEmpty)
        .toList();
    final totalListed = _asInt(json['total_listed']);
    return AgentStatus(
      activeAgents: _asInt(json['active_agents']),
      cancelPending: _asInt(json['cancel_pending']),
      interruptedAgents: _asInt(json['interrupted_agents']),
      totalAgents: json.containsKey('total_agents')
          ? _asInt(json['total_agents'])
          : totalListed,
      totalListed: totalListed,
      tokensIn: _asInt(json['tokens_in']),
      tokensOut: _asInt(json['tokens_out']),
      agents: agents,
      events: events,
      capacity: json['capacity'] is Map<String, dynamic>
          ? AgentCapacity.fromJson(json['capacity'] as Map<String, dynamic>)
          : null,
    );
  }
}

class AgentCapacity {
  final int logicalCpus;
  final int agentCeiling;
  final int workerSlots;
  final int automaticWorkerSlots;
  final int totalMemoryBytes;
  final int availableMemoryBytes;
  final String source;

  const AgentCapacity({
    required this.logicalCpus,
    required this.agentCeiling,
    required this.workerSlots,
    required this.automaticWorkerSlots,
    required this.totalMemoryBytes,
    required this.availableMemoryBytes,
    required this.source,
  });

  factory AgentCapacity.fromJson(Map<String, dynamic> json) {
    return AgentCapacity(
      logicalCpus: _asInt(json['logical_cpus']),
      agentCeiling: _asInt(json['agent_ceiling']),
      workerSlots: _asInt(json['worker_slots']),
      automaticWorkerSlots: _asInt(json['automatic_worker_slots']),
      totalMemoryBytes: _asInt(json['total_memory_bytes']),
      availableMemoryBytes: _asInt(json['available_memory_bytes']),
      source: json['source']?.toString() ?? 'auto',
    );
  }
}

class AgentActivity {
  final String id;
  final String role;
  final String status;
  final String activity;
  final String task;
  final String summary;
  final int toolCalls;
  final int tokensIn;
  final int tokensOut;

  const AgentActivity({
    required this.id,
    required this.role,
    required this.status,
    required this.activity,
    required this.task,
    required this.summary,
    required this.toolCalls,
    required this.tokensIn,
    required this.tokensOut,
  });

  factory AgentActivity.fromJson(Map<String, dynamic> json) {
    return AgentActivity(
      id: json['id']?.toString() ?? '',
      role: json['role']?.toString() ?? '',
      status: json['status']?.toString() ?? '',
      activity: json['activity']?.toString() ?? '',
      task: json['task']?.toString() ?? '',
      summary: json['summary']?.toString() ?? '',
      toolCalls: _asInt(json['tool_calls']),
      tokensIn: _asInt(json['tokens_in']),
      tokensOut: _asInt(json['tokens_out']),
    );
  }
}

class ContextHealth {
  final String session;
  final String project;
  final String title;
  final String status;
  final int contextLimit;
  final int nativeContextLimit;
  final String contextMode;
  final int estimatedTokens;
  final double contextPercent;
  final String contextBar;
  final int liveTurns;
  final int maxLiveTurns;
  final int totalTurns;
  final double turnPercent;
  final String turnBar;
  final int summaryTokens;
  final int liveTokens;
  final int summaryChars;
  final String summarizedThrough;
  final String updatedTs;
  final int sessions;
  final int lessons;
  final int facts;
  final int interactions;
  final int outcomes;
  final double memoryPercent;
  final String memoryBar;
  final String dbPath;
  final String stateHome;

  const ContextHealth({
    required this.session,
    required this.project,
    required this.title,
    required this.status,
    required this.contextLimit,
    required this.nativeContextLimit,
    required this.contextMode,
    required this.estimatedTokens,
    required this.contextPercent,
    required this.contextBar,
    required this.liveTurns,
    required this.maxLiveTurns,
    required this.totalTurns,
    required this.turnPercent,
    required this.turnBar,
    required this.summaryTokens,
    required this.liveTokens,
    required this.summaryChars,
    required this.summarizedThrough,
    required this.updatedTs,
    required this.sessions,
    required this.lessons,
    required this.facts,
    required this.interactions,
    required this.outcomes,
    required this.memoryPercent,
    required this.memoryBar,
    required this.dbPath,
    required this.stateHome,
  });

  ContextHealth copyWithUsage({
    String? session,
    String? project,
    int? estimatedTokens,
    int? liveTurns,
    int? totalTurns,
  }) {
    final nextTokens = estimatedTokens ?? this.estimatedTokens;
    final limit = contextLimit > 0 ? contextLimit : nativeContextLimit;
    final pct = limit > 0 ? (nextTokens * 100.0 / limit) : 0.0;
    return ContextHealth(
      session: session ?? this.session,
      project: project ?? this.project,
      title: title,
      status: status,
      contextLimit: contextLimit,
      nativeContextLimit: nativeContextLimit,
      contextMode: contextMode,
      estimatedTokens: nextTokens,
      contextPercent: pct,
      contextBar: contextBar,
      liveTurns: liveTurns ?? this.liveTurns,
      maxLiveTurns: maxLiveTurns,
      totalTurns: totalTurns ?? this.totalTurns,
      turnPercent: turnPercent,
      turnBar: turnBar,
      summaryTokens: summaryTokens,
      liveTokens: nextTokens,
      summaryChars: summaryChars,
      summarizedThrough: summarizedThrough,
      updatedTs: updatedTs,
      sessions: sessions,
      lessons: lessons,
      facts: facts,
      interactions: interactions,
      outcomes: outcomes,
      memoryPercent: memoryPercent,
      memoryBar: memoryBar,
      dbPath: dbPath,
      stateHome: stateHome,
    );
  }

  factory ContextHealth.fromJson(Map<String, dynamic> json) {
    return ContextHealth(
      session: json['session']?.toString() ?? '',
      project: json['project']?.toString() ?? '',
      title: json['title']?.toString() ?? '',
      status: json['status']?.toString() ?? '',
      contextLimit: _asInt(json['context_limit']),
      nativeContextLimit: _asInt(json['native_context_limit']),
      contextMode: json['context_mode']?.toString() ?? 'native',
      estimatedTokens: _asInt(json['estimated_tokens']),
      contextPercent: _asDouble(json['context_percent']),
      contextBar: json['context_bar']?.toString() ?? '',
      liveTurns: _asInt(json['live_turns']),
      maxLiveTurns: _asInt(json['max_live_turns']),
      totalTurns: _asInt(json['total_turns']),
      turnPercent: _asDouble(json['turn_percent']),
      turnBar: json['turn_bar']?.toString() ?? '',
      summaryTokens: _asInt(json['summary_tokens']),
      liveTokens: _asInt(json['live_tokens']),
      summaryChars: _asInt(json['summary_chars']),
      summarizedThrough: json['summarized_through']?.toString() ?? '',
      updatedTs: json['updated_ts']?.toString() ?? '',
      sessions: _asInt(json['sessions']),
      lessons: _asInt(json['lessons']),
      facts: _asInt(json['facts']),
      interactions: _asInt(json['interactions']),
      outcomes: _asInt(json['outcomes']),
      memoryPercent: _asDouble(json['memory_percent']),
      memoryBar: json['memory_bar']?.toString() ?? '',
      dbPath: json['db_path']?.toString() ?? '',
      stateHome: json['state_home']?.toString() ?? '',
    );
  }

  String consoleText() {
    return [
      'context $contextBar ${contextPercent.toStringAsFixed(1)}%  ~$estimatedTokens/$contextLimit tokens',
      'native  ~$nativeContextLimit tokens ($contextMode mode)',
      'live    $turnBar $liveTurns/$maxLiveTurns turns ($totalTurns total)',
      'memory  $memoryBar $lessons lessons, $facts facts, $interactions interactions',
      'summary $summaryChars chars, ~$summaryTokens tokens',
    ].join('\n');
  }
}

int _asInt(Object? value) {
  if (value is int) return value;
  if (value is num) return value.round();
  return int.tryParse(value?.toString() ?? '') ?? 0;
}

double _asDouble(Object? value) {
  if (value is double) return value;
  if (value is num) return value.toDouble();
  return double.tryParse(value?.toString() ?? '') ?? 0;
}

bool _asBool(Object? value) {
  if (value is bool) return value;
  if (value is num) return value != 0;
  return const {
    '1',
    'true',
    'yes',
    'on',
  }.contains(value?.toString().trim().toLowerCase());
}

Map<String, String> _stringMap(Object? value) {
  if (value is! Map) return const {};
  return Map.unmodifiable({
    for (final entry in value.entries)
      entry.key.toString(): entry.value?.toString() ?? '',
  });
}

Map<String, int> _intMap(Object? value) {
  if (value is! Map) return const {};
  return Map.unmodifiable({
    for (final entry in value.entries)
      entry.key.toString(): _asInt(entry.value),
  });
}

class SystemModel {
  final String id;
  final String ownedBy;

  const SystemModel({required this.id, required this.ownedBy});

  factory SystemModel.fromJson(Map<String, dynamic> json) {
    return SystemModel(
      id: json['id']?.toString() ?? '',
      ownedBy: json['owned_by']?.toString() ?? '',
    );
  }
}

class DrainReceipt {
  final bool draining;
  final String correlationId;

  const DrainReceipt({required this.draining, this.correlationId = ''});

  factory DrainReceipt.fromJson(Map<String, dynamic> json) {
    return DrainReceipt(
      draining: _asBool(json['draining']),
      correlationId: json['correlation_id']?.toString() ?? '',
    );
  }
}

class ServerHealth {
  final String state;
  final bool draining;
  final int activeMutations;
  final bool live;
  final bool ready;

  const ServerHealth({
    this.state = '',
    this.draining = false,
    this.activeMutations = 0,
    this.live = true,
    this.ready = false,
  });

  bool get isIdleForRestart =>
      !live ||
      state == 'stopping' ||
      state == 'stopped' ||
      (draining && activeMutations == 0);

  /// Parses `GET /health`. The server sends the process state as
  /// `process_state` (`StateSnapshot.as_dict`) and `typed_health` as
  /// `{states: [...], dependencies, detail}` (`HealthSnapshot.as_dict`),
  /// where `states` lists the flags that hold: `live`, `ready`, `draining`,
  /// `degraded`, `dependency_unhealthy`, `recovery_required`. The older
  /// `process` / `state` keys and boolean `typed_health` flags are still
  /// read as fallbacks.
  factory ServerHealth.fromJson(Map<String, dynamic> json) {
    final typed = json['typed_health'] is Map
        ? Map<String, dynamic>.from(json['typed_health'] as Map)
        : const <String, dynamic>{};
    final rawStates = typed['states'];
    final states = rawStates is List
        ? rawStates.map((s) => s.toString().trim().toLowerCase()).toSet()
        : null;
    bool flag(String name, {required bool absent}) {
      if (states != null) return states.contains(name);
      return typed.containsKey(name) ? _asBool(typed[name]) : absent;
    }

    final rawState =
        (json['process_state'] ?? json['process'] ?? json['state'] ?? '')
            .toString()
            .trim()
            .toLowerCase();
    return ServerHealth(
      state: rawState,
      draining: _asBool(json['draining']) || flag('draining', absent: false),
      activeMutations: _asInt(json['active_mutations']),
      live: flag('live', absent: true),
      ready: flag('ready', absent: false),
    );
  }
}

class SaasConfig {
  final Map<String, bool> features;
  final Map<String, int> tierLimits;
  final int apiKeyTtlSeconds;

  const SaasConfig({
    this.features = const {},
    this.tierLimits = const {},
    this.apiKeyTtlSeconds = 0,
  });

  factory SaasConfig.fromJson(Map<String, dynamic> json) {
    final rawFeatures = json['features'];
    final features = <String, bool>{};
    if (rawFeatures is Map) {
      for (final entry in rawFeatures.entries) {
        features[entry.key.toString()] = _asBool(entry.value);
      }
    }
    return SaasConfig(
      features: Map.unmodifiable(features),
      tierLimits: _intMap(json['tier_limits']),
      apiKeyTtlSeconds: _asInt(json['api_key_ttl_seconds']),
    );
  }
}

/// Extension record that also preserves the server's `project_id` field for
/// scoped enable/disable/repair requests, and `health_reasons` so a health
/// re-check can say why an extension is not healthy.
class ScopedExtensionRecord extends ExtensionRecord {
  final String? projectId;

  /// Why the extension is not healthy (`health_reasons`); empty when it is.
  final List<String> healthReasons;

  const ScopedExtensionRecord({
    required super.extensionId,
    required super.scope,
    required super.version,
    required super.enabled,
    required super.healthState,
    super.memoryLimitBytes,
    super.artifactDigest,
    this.projectId,
    this.healthReasons = const [],
  });

  factory ScopedExtensionRecord.fromJson(Map<String, dynamic> json) {
    final base = ExtensionRecord.fromJson(json);
    final rawProject = json['project_id']?.toString().trim() ?? '';
    final rawReasons = json['health_reasons'];
    return ScopedExtensionRecord(
      extensionId: base.extensionId,
      scope: base.scope,
      version: base.version,
      enabled: base.enabled,
      healthState: base.healthState,
      memoryLimitBytes: base.memoryLimitBytes,
      artifactDigest: base.artifactDigest,
      projectId: rawProject.isEmpty ? null : rawProject,
      healthReasons: rawReasons is List
          ? rawReasons
              .take(8)
              .map((r) => boundedResponseMetadata(r, 160))
              .where((r) => r.isNotEmpty)
              .toList(growable: false)
          : const [],
    );
  }
}
