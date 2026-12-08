/// The API surface the chat, settings and runtime screens depend on, so a
/// widget test can pass a fake instead of a [SonderApi] (plan §4).
///
/// `SonderApi` implements this. A fake implements only what its test needs
/// and throws `UnimplementedError` (or uses `noSuchMethod`) for the rest.
library;

import '../api.dart' show SystemInfo, CommandCatalog, PermissionMode;
import '../models.dart';
import '../runtime/ecosystem.dart' show EcosystemReading;
import '../runtime/model_catalog.dart' show ModelCatalog;
import 'approvals.dart';
import 'chat.dart';
import 'client_protocol.dart';
import 'sessions.dart';
import 'stream.dart';
import 'transport.dart';
import 'work_runs.dart';

abstract interface class SonderApiPort {
  String get baseUrl;
  SonderEndpoint get endpoint;

  Future<List<String>> listModels();
  Future<ModelCatalog> modelCatalog();
  Future<EcosystemReading> ecosystemStatus();
  Future<SystemInfo> systemInfo({String? sessionId, String? project});
  Future<ServerCapabilities?> fetchCapabilities();
  Future<WhoamiInfo?> fetchWhoami();
  Future<CommandCatalog> fetchCommands();
  Future<PermissionMode?> fetchPermissionMode();
  Future<ClientSchemaEnvelope?> fetchClientSchema();
  Future<ClientReconnectResponse?> reconnectClient(
      ClientReconnectRequest request);
  Future<PermissionMode> setPermissionMode(String mode,
      {String? idempotencyKey, bool confirmBypass = false});
  Future<void> submitClientToolResult(
    String callId, {
    required bool ok,
    String output = '',
    String error = '',
    bool denied = false,
    String session = '',
  });

  Future<String> chat(
    List<ChatMessage> messages, {
    String model,
    String contextSize,
    String sessionId,
    String project,
    bool allowApproximateLocation,
    bool allowFallback,
    bool clientExec,
    CancelToken? cancel,
  });

  Future<ChatReply> chatDetailed(
    List<ChatMessage> messages, {
    String model,
    String contextSize,
    String sessionId,
    String project,
    bool allowApproximateLocation,
    Object? sessionTemperature,
    Object? sessionTopK,
    Object? sessionReasoningEffort,
    String? persona,
    String? executionMode,
    String? history,
    bool clientExec,
    CancelToken? cancel,
  });

  Stream<ChatStreamEvent> chatStream(
    List<ChatMessage> messages, {
    String model,
    String contextSize,
    String sessionId,
    String project,
    bool allowApproximateLocation,
    Object? sessionTemperature,
    Object? sessionTopK,
    Object? sessionReasoningEffort,
    String? persona,
    String? executionMode,
    String? history,
    bool clientExec,
    CancelToken? cancel,
  });

  Future<void> recordFeedback(
    String command, {
    String model,
    String contextSize,
    String sessionId,
    String project,
  });

  void cancelChat();

  Future<String> register(String username, String password,
      {String bootstrapSecret});
  Future<String> login(String username, String password);
  Future<void> logout();

  WorkRunsApi get workRuns;
  ApprovalsApi get approvals;
  SessionsApi get sessions;
}
