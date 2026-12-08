import 'dart:convert';
import 'context_defaults.dart';
import 'account_session.dart';
import 'api/transport.dart' show CleartextKeyPolicy;
import 'local_manager.dart';
import 'settings/execution_mode_choice.dart'
    show normalizeExecutionMode, parseExecutionMode;
import 'settings/persona_choice.dart' show normalizePersona, parsePersona;
import 'settings/reasoning_effort.dart' show normalizeEffort, parseEffort;
import 'settings/temperature.dart' show normalizeTemperature, parseTemperature;
import 'settings/timeouts.dart'
    show
        chatTimeoutDefaultSeconds,
        normalizeChatTimeoutSeconds,
        normalizeStreamStallSeconds,
        parseSeconds,
        streamStallDefaultSeconds;
import 'settings/top_k.dart' show normalizeTopK, parseTopK;
import 'package:flutter/foundation.dart';
import 'package:flutter_secure_storage/flutter_secure_storage.dart';
import 'package:shared_preferences/shared_preferences.dart';

/// Persistent storage for bearer credentials.
///
/// Keeping this small interface lets the settings model be tested without
/// emulating a platform keychain. Production uses [FlutterSecureStorage],
/// backed by the OS-specific credential store.
abstract interface class CredentialStore {
  Future<String?> read(String key);
  Future<void> write(String key, String value);
  Future<void> delete(String key);
}

class PlatformCredentialStore implements CredentialStore {
  const PlatformCredentialStore([this._storage = const FlutterSecureStorage()]);

  final FlutterSecureStorage _storage;

  @override
  Future<String?> read(String key) => _storage.read(key: key);

  @override
  Future<void> write(String key, String value) =>
      _storage.write(key: key, value: value);

  @override
  Future<void> delete(String key) => _storage.delete(key: key);
}

/// What [Settings.save] could do with the bearer credentials.
///
/// Non-sensitive preferences are always written. Credentials go only to the
/// platform keyring; when that fails, or on the web (memory-only by
/// default), the key stays usable in memory for this run and is never
/// written anywhere in plaintext (plan P2-20).
class SettingsSaveResult {
  /// Every credential that needed persisting reached the keyring.
  final bool credentialsStored;

  /// The platform keeps credentials in memory only (web default).
  final bool memoryOnly;

  /// Nothing was written: stored preferences could not be loaded this run
  /// ([Settings.loadFailed]), so writing would replace them with defaults.
  final bool blocked;

  const SettingsSaveResult({
    this.credentialsStored = true,
    this.memoryOnly = false,
    this.blocked = false,
  });

  bool get keyringUnavailable => !blocked && !credentialsStored && !memoryOnly;

  /// The warning a settings surface shows, or null when all was stored.
  String? get warning {
    if (blocked) return Settings.saveBlockedMessage;
    if (keyringUnavailable) {
      return 'System keyring unavailable: key not saved. It stays in memory '
          'until the app closes; save again once the keyring works.';
    }
    if (!credentialsStored && memoryOnly) {
      return 'Keys stay in memory in the browser and are not saved. Enter '
          'them again after reloading the page.';
    }
    return null;
  }
}

/// [Settings.resetStored] could not finish. Credentials are removed one by
/// one before any setting, so this says how far it got.
class SettingsResetException implements Exception {
  /// Credentials erased before the failure, by the names the app shows.
  final List<String> removedCredentials;

  /// Credentials not known to be gone: the one whose removal failed (one
  /// of its copies may already be deleted) and those after it, which were
  /// not touched. Empty when every credential went and the preference
  /// store failed.
  final List<String> keptCredentials;

  const SettingsResetException({
    required this.removedCredentials,
    required this.keptCredentials,
  });

  /// What the recovery notice says: exactly what was and was not erased.
  String get message {
    if (keptCredentials.isEmpty) {
      return 'Reset settings stopped partway: the saved credentials '
          '(${removedCredentials.join(', ')}) were removed, but the '
          'preference store could not be changed, so some settings may '
          'still be stored.';
    }
    if (removedCredentials.isEmpty) {
      return 'Reset settings failed: the preference store or system keyring '
          'could not be changed. No credential is known to be removed '
          '(${keptCredentials.join(', ')} may still be stored) and no '
          'setting was erased.';
    }
    return 'Reset settings stopped partway: the system keyring or '
        'preference store could not be changed. Removed: '
        '${removedCredentials.join(', ')}. May still be stored: '
        '${keptCredentials.join(', ')}. No setting was erased.';
  }

  @override
  String toString() => message;
}

/// A named runtime server address (for example "Home PC" or "Laptop").
///
/// Profiles store a name and a URL only. The API key is not saved per
/// profile: the app keeps one API key, and Settings holds it back from a
/// server it was not entered for until it is re-entered or confirmed there.
/// An account session stays bound to the origin it signed in to.
class ConnectionProfile {
  final String name;
  final String url;

  const ConnectionProfile({required this.name, required this.url});

  Map<String, dynamic> toJson() => {'name': name, 'url': url};

  static ConnectionProfile? tryFromJson(Object? raw) {
    if (raw is! Map) return null;
    final name = (raw['name'] as String?)?.trim() ?? '';
    final url = (raw['url'] as String?)?.trim() ?? '';
    if (name.isEmpty || url.isEmpty) return null;
    return ConnectionProfile(name: name, url: url);
  }

  @override
  bool operator ==(Object other) =>
      other is ConnectionProfile && other.name == name && other.url == url;

  @override
  int get hashCode => Object.hash(name, url);
}

/// The most named connection profiles the app keeps.
const maxConnectionProfiles = 50;

/// Why [url] cannot be saved as a connection profile, or null when it can:
/// an http(s) address with a host and no embedded credentials.
String? connectionProfileUrlError(String url) {
  final uri = Uri.tryParse(url.trim());
  if (uri == null ||
      !const {'http', 'https'}.contains(uri.scheme.toLowerCase()) ||
      uri.host.isEmpty) {
    return 'Enter a full http:// or https:// server URL first.';
  }
  if (uri.userInfo.isNotEmpty) {
    return 'A profile URL cannot contain a user name or password.';
  }
  return null;
}

/// [url] in the form two spellings of one server address share: lower-case
/// scheme and host, default port dropped, no trailing slash. Text that is
/// not an http(s) URL is only trimmed of whitespace and trailing slashes.
String normalizedServerUrl(String url) {
  final trimmed = url.trim().replaceAll(RegExp(r'/+$'), '');
  final uri = Uri.tryParse(trimmed);
  if (uri == null ||
      !const {'http', 'https'}.contains(uri.scheme.toLowerCase()) ||
      uri.host.isEmpty) {
    return trimmed;
  }
  try {
    final path = uri.path.replaceAll(RegExp(r'/+$'), '');
    final query = uri.hasQuery ? '?${uri.query}' : '';
    return '${uri.origin}$path$query';
  } catch (_) {
    return trimmed;
  }
}

/// Trims, drops empty entries, deduplicates by name (case-insensitive, keeping
/// the latest URL), and caps [profiles] to a bounded list.
List<ConnectionProfile> normalizeConnectionProfiles(
  Iterable<ConnectionProfile> profiles, {
  int maxCount = maxConnectionProfiles,
}) {
  final order = <String>[];
  final byKey = <String, ConnectionProfile>{};
  for (final raw in profiles) {
    final name = raw.name.trim();
    final url = raw.url.trim();
    if (name.isEmpty || url.isEmpty) continue;
    final key = name.toLowerCase();
    if (!byKey.containsKey(key)) {
      if (order.length >= maxCount) continue;
      order.add(key);
    }
    byKey[key] = ConnectionProfile(name: name, url: url);
  }
  return [for (final key in order) byKey[key]!];
}

/// Per-server-origin client PC tool execution settings so elevated permission
/// modes and workspace roots never leak from a trusted local server onto a
/// remote or newly selected server.
class ClientExecPolicy {
  final bool enabled;
  final String permissionMode;
  final String workspaceRoot;

  const ClientExecPolicy({
    required this.enabled,
    this.permissionMode = 'manual',
    this.workspaceRoot = '',
  });

  factory ClientExecPolicy.defaultsFor(String serverUrl) => ClientExecPolicy(
        enabled: Settings.defaultClientExecEnabledFor(serverUrl),
        permissionMode: 'manual',
        workspaceRoot: '',
      );

  Map<String, dynamic> toJson() => {
        'enabled': enabled,
        'mode': Settings.normalizeClientPermissionMode(permissionMode),
        'workspace_root': workspaceRoot.trim(),
      };

  static ClientExecPolicy? tryFromJson(Object? raw) {
    if (raw is! Map) return null;
    final enabled = raw['enabled'];
    if (enabled is! bool) return null;
    final mode = Settings.normalizeClientPermissionMode(
        raw['mode'] is String ? raw['mode'] as String : null);
    final workspace = raw['workspace_root'] is String
        ? (raw['workspace_root'] as String).trim()
        : '';
    return ClientExecPolicy(
      enabled: enabled,
      permissionMode: mode,
      workspaceRoot: workspace,
    );
  }

  @override
  bool operator ==(Object other) =>
      other is ClientExecPolicy &&
      other.enabled == enabled &&
      other.permissionMode == permissionMode &&
      other.workspaceRoot == workspaceRoot;

  @override
  int get hashCode => Object.hash(enabled, permissionMode, workspaceRoot);
}

/// Persisted connection settings (server URL, API key, theme).
class Settings {
  static const _kServer = 'sonder_server_url';
  static const _kConnectionProfiles = 'sonder_connection_profiles';
  static const _kKey = 'sonder_api_key';
  static const _kAccount = 'sonder_account_session';
  static const _kDark = 'sonder_dark_mode';
  static const _kThemeMode = 'sonder_theme_mode';
  static const _kTextScale = 'sonder_text_scale';
  static const _kReadingWidth = 'sonder_reading_width';
  static const _kReduceMotion = 'sonder_reduce_motion';
  static const _kHighContrast = 'sonder_high_contrast';
  static const _kModel = 'sonder_model';
  static const _kAllowHosted = 'sonder_allow_hosted';
  static const _kContextSize = 'sonder_context_size';
  static const _kTemperature = 'sonder_temperature';
  static const _kTopK = 'sonder_top_k';
  static const _kChatTimeout = 'sonder_chat_timeout_seconds';
  static const _kStreamStall = 'sonder_stream_stall_seconds';
  static const _kReasoningEffort = 'sonder_reasoning_effort';
  static const _kPersona = 'sonder_persona';
  static const _kExecutionMode = 'sonder_execution_mode';
  static const _kKeepServerRunning = 'sonder_keep_server_running';
  static const _kAllowApproximateLocation = 'sonder_allow_approximate_location';
  static const _kLauncherUrl = 'sonder_launcher_url';
  static const _kLauncherToken = 'sonder_launcher_token';
  static const _kObservatoryExecutable = 'sonder_observatory_executable';
  static const _kObservatoryWebUrl = 'sonder_observatory_web_url';
  static const _kCleartextKeyHosts = 'sonder_cleartext_key_hosts';
  static const _kClientExecEnabled = 'sonder_client_exec_enabled';
  static const _kClientPermissionMode = 'sonder_client_permission_mode';
  static const _kClientWorkspaceRoot = 'sonder_client_workspace_root';
  static const _kClientExecByOrigin = 'sonder_client_exec_by_origin';
  static const _kClientAgentUrl = 'sonder_client_agent_url';
  static const _kClientAgentToken = 'sonder_client_agent_token';
  static const _credentials = PlatformCredentialStore();

  /// Every credential key, in the keyring (or, from older builds, in
  /// preferences).
  static const _credentialKeys = [
    _kKey,
    _kLauncherToken,
    _kClientAgentToken,
    _kAccount,
  ];

  /// What each credential is called in the app.
  static const _credentialLabels = <String, String>{
    _kKey: 'API key',
    _kLauncherToken: 'Host launcher token',
    _kClientAgentToken: 'Client companion token',
    _kAccount: 'Account session',
  };

  /// What each stored preference is called in the app, for the notice that
  /// names the ones that could not be read.
  static const _preferenceLabels = <String, String>{
    _kServer: 'Server URL',
    _kConnectionProfiles: 'Connection profiles',
    _kThemeMode: 'Theme',
    _kDark: 'Theme',
    _kTextScale: 'Text size',
    _kReadingWidth: 'Reading width',
    _kReduceMotion: 'Reduce motion',
    _kHighContrast: 'High contrast',
    _kModel: 'Model',
    _kAllowHosted: 'Hosted/cloud tiers',
    _kContextSize: 'Context size',
    _kTemperature: 'Temperature',
    _kTopK: 'Top-k',
    _kChatTimeout: 'Wait for a reply to start',
    _kStreamStall: 'Stream stall timeout',
    _kReasoningEffort: 'Reasoning effort',
    _kPersona: 'Persona',
    _kExecutionMode: 'Execution mode',
    _kKeepServerRunning: 'Keep local server running',
    _kAllowApproximateLocation: 'Approximate location',
    _kLauncherUrl: 'Host launcher URL',
    _kObservatoryExecutable: 'Observatory executable',
    _kObservatoryWebUrl: 'Observatory web URL',
    _kCleartextKeyHosts: 'Hosts allowed the API key over plain HTTP',
    _kClientExecEnabled: 'Tool execution on this device',
    _kClientPermissionMode: 'Tool permission mode',
    _kClientWorkspaceRoot: 'Workspace folder',
    _kClientExecByOrigin: 'Tool execution settings per server',
    _kClientAgentUrl: 'Client companion URL',
  };

  /// The stored values a server this app starts is configured from. When
  /// one is unreadable the app does not start a server on a guess.
  static const _localServerKeys = {
    _kAllowHosted,
    _kContextSize,
    _kKeepServerRunning,
    _kLauncherUrl,
  };

  static bool _loadFailed = false;
  static List<String> _unreadableKeys = const <String>[];

  /// For each of [_unreadableKeys], what the last [load] used in its place,
  /// in the form [save] would write it. [save] leaves such a key alone while
  /// its value is still this fallback, so the damaged value stays on disk
  /// until the person resets it or chooses a value for it.
  static Map<String, Object?> _unreadableFallbacks = const <String, Object?>{};

  /// Whether stored preferences could not be loaded at all this run. While
  /// true, [save], [saveConnectionProfiles] and [storeAccountSession] write
  /// nothing and the `clear*` methods delete nothing: the settings in memory
  /// are defaults, and the stored ones were never seen. Only the
  /// single-value appearance savers ([saveThemeMode], [saveTextScale],
  /// [saveReadingWidth], [saveReduceMotion], [saveHighContrast]) still
  /// write: each stores one explicit choice and touches nothing else.
  /// A later successful [load] or an explicit [resetStored] clears it.
  ///
  /// Process-wide state, read and written on the UI isolate only.
  static bool get loadFailed => _loadFailed;

  /// Records that [load] threw and the app is running on [Settings.defaults].
  static void markLoadFailed() => _loadFailed = true;

  /// The preference keys the last [load] found but could not read (a value
  /// of the wrong type, or text that does not parse). Each fell back to its
  /// default on its own; every other key loaded normally. A key leaves the
  /// list when it is reset ([resetUnreadable]) or given a value on purpose.
  static List<String> get unreadableKeys => List.unmodifiable(_unreadableKeys);

  /// [keys] now hold a value someone chose: they are no longer damaged.
  static void _release(Iterable<String> keys) {
    final gone = keys.toSet();
    if (!_unreadableKeys.any(gone.contains)) return;
    _unreadableKeys = [
      for (final key in _unreadableKeys)
        if (!gone.contains(key)) key,
    ];
    _unreadableFallbacks = {
      for (final entry in _unreadableFallbacks.entries)
        if (!gone.contains(entry.key)) entry.key: entry.value,
    };
  }

  static bool _sameStoredValue(Object? a, Object? b) =>
      a is List && b is List ? listEquals(a, b) : a == b;

  /// [unreadableKeys] by the names the app shows, without duplicates.
  static List<String> get unreadableLabels => [
        ...{for (final key in _unreadableKeys) _preferenceLabels[key] ?? key},
      ];

  /// Whether an unreadable key is one a locally started server depends on.
  static bool get localServerSettingsUnreadable =>
      _unreadableKeys.any(_localServerKeys.contains);

  /// What a settings surface says when [save] was blocked.
  static const saveBlockedMessage =
      'Nothing was saved: your saved preferences could not be loaded, and '
      'saving now would replace them with defaults. Use Retry or Reset '
      'settings in the notice at the top of the window.';

  @visibleForTesting
  static void debugResetLoadState() {
    _loadFailed = false;
    _unreadableKeys = const <String>[];
    _unreadableFallbacks = const <String, Object?>{};
  }

  /// Test-only override: widget tests do not load desktop/mobile plugins, and
  /// must never wait indefinitely on an unimplemented credential channel.
  @visibleForTesting
  static CredentialStore? testingCredentialStore;

  /// Test-only override for the web credential policy; null means "web".
  @visibleForTesting
  static bool? debugMemoryOnlyCredentials;

  /// Test-only override for the platform default of [clientExecEnabled];
  /// null uses [LocalManager.canRunLocalTools] (`true` on desktop, `false` on
  /// Web/Android/iOS).
  @visibleForTesting
  static bool? debugDefaultClientExecEnabled;

  /// Default value of [clientExecEnabled] on the current platform for a local
  /// loopback server: enabled on desktop where native tools run in-process,
  /// disabled on Web/mobile so remote and phone users do not get stuck waiting
  /// for a local companion.
  static bool get defaultClientExecEnabled =>
      debugDefaultClientExecEnabled ?? LocalManager.canRunLocalTools;

  static const _validClientPermissionModes = <String>{
    'plan',
    'manual',
    'acceptEdits',
    'auto',
    'bypass',
  };

  /// Normalizes a client-local permission mode, defaulting unknown/blank values
  /// to `'manual'`.
  static String normalizeClientPermissionMode(String? value) {
    final trimmed = value?.trim() ?? '';
    return _validClientPermissionModes.contains(trimmed) ? trimmed : 'manual';
  }

  /// Whether [url] points at the local loopback interface (`127.0.0.0/8`,
  /// `localhost`, or `::1`) with an `http` or `https` scheme and no embedded
  /// credentials.
  static bool isLoopbackServerUrl(String url) {
    final uri = Uri.tryParse(url.trim());
    if (uri == null ||
        !const {'http', 'https'}.contains(uri.scheme.toLowerCase()) ||
        uri.host.isEmpty ||
        uri.userInfo.isNotEmpty) {
      return false;
    }
    return _isStrictLoopbackHost(uri.host);
  }

  /// Canonical origin key used to scope client PC tool execution policies per
  /// server (`scheme://host[:port]` in lower case).
  static String clientExecOriginKey(String url) {
    final trimmed = url.trim();
    final uri = Uri.tryParse(trimmed);
    if (uri != null &&
        const {'http', 'https'}.contains(uri.scheme.toLowerCase()) &&
        uri.host.isNotEmpty) {
      try {
        return uri.origin.toLowerCase();
      } catch (_) {}
    }
    return trimmed.toLowerCase();
  }

  /// Platform default of [clientExecEnabled] for [serverUrl]: off-loopback
  /// remote servers ALWAYS default disabled so connecting to a remote server
  /// never advertises client PC tools without explicit opt-in.
  static bool defaultClientExecEnabledFor(String serverUrl) =>
      defaultClientExecEnabled && isLoopbackServerUrl(serverUrl);

  /// On the web, bearer keys are kept in memory only by default: browser
  /// storage is readable by any script on the origin (plan P2-20).
  static bool get memoryOnlyCredentials => debugMemoryOnlyCredentials ?? kIsWeb;

  static const defaultModel = 'sonder';

  /// The saved server. In a browser it is always the page origin: a stored
  /// or typed URL must never make the page a credentialed cross-origin client.
  static String _storedServer(SharedPreferences p,
          [List<String>? unreadable]) =>
      pageOrigin ??
      _read(unreadable, _kServer, () => p.getString(_kServer)) ??
      defaultServerUrl;

  /// One stored value, or null when it is missing or cannot be read. A
  /// value of the wrong type throws inside the plugin; that key is recorded
  /// in [unreadable] and falls back alone, so one corrupt key never costs
  /// the others.
  static T? _read<T>(List<String>? unreadable, String key, T? Function() read) {
    try {
      return read();
    } catch (_) {
      if (unreadable != null && !unreadable.contains(key)) {
        unreadable.add(key);
      }
      return null;
    }
  }

  /// Test-only page origin; non-null makes [defaultServerUrl] behave as it
  /// does in a browser.
  @visibleForTesting
  static String? debugPageOrigin;

  /// The origin that served the app when it runs in a browser (the Sonder
  /// server's `/app/`), else null. The browser app talks only to this origin.
  static String? get pageOrigin =>
      debugPageOrigin ?? (kIsWeb ? Uri.base.origin : null);

  /// The server a fresh install talks to: the page origin in a browser, the
  /// local runtime on loopback elsewhere.
  static String get defaultServerUrl => pageOrigin ?? 'http://127.0.0.1:11435';

  String serverUrl;
  List<ConnectionProfile> connectionProfiles;
  String apiKey;
  AccountSession? accountSession;

  /// `dark`, `light` or `system`. Both themes are first-class; a new
  /// install follows the platform ([defaultThemeMode]) until Appearance
  /// says otherwise. [darkMode] is derived for older call sites.
  String themeMode;

  /// Multiplier layered on top of the OS text scale, clamped to
  /// [textScaleMin]..[textScaleMax] (`1.0` keeps the OS scale unchanged).
  double textScale;

  /// One of [readingWidths]: how wide conversation columns may grow.
  String readingWidth;

  /// `system` or `on`. `on` forces reduced motion across [SonderMotion] and
  /// `MediaQuery.disableAnimations`.
  String reduceMotion;

  /// `system` or `on`. `on` selects the high-contrast token palette.
  String highContrast;
  // Inference route/model identifier exposed by the Sonder Runtime server.
  String model;
  bool allowHosted;
  String _contextSize;
  String get contextSize => _contextSize;
  set contextSize(String value) => _contextSize = normalizeContextSize(value);

  /// Sampling temperature for new chat requests, 0 to 2 in steps of 0.05;
  /// null is Auto (the model's own preset applies).
  double? temperature;

  /// Top-k sampling for new chat requests, an integer 1 to 200; null is
  /// Auto (the model/backend default applies).
  int? topK;

  /// How long to wait for a chat reply to start, in seconds: the response
  /// headers of a streamed turn, the whole reply of a non-streamed one. A
  /// streamed turn stops at 30 minutes in total, this wait included. Clamped to
  /// 30..1800; 300 by default. (Stored under `sonder_chat_timeout_seconds`,
  /// a name that predates this wording.)
  int chatTimeoutSeconds;

  /// How long a streamed turn may send nothing before it is abandoned, in
  /// seconds. Clamped to 20..600; 45 by default.
  int streamStallSeconds;

  /// Reasoning effort for chat requests (`off`, `minimal`, `low`, `medium`,
  /// `high`, `xhigh`); null is Auto (the server/model default applies).
  String? reasoningEffort;

  /// Persona for chat requests (`off`, or one of the 9 canonical personas);
  /// null is Auto (auto-route by tier and prompt).
  String? _persona;
  String? get persona => _persona;
  set persona(String? value) => _persona = normalizePersona(value);

  /// Optional execution-mode override (`single`, `ensemble`, `fanout`);
  /// null is Auto (omits `execution_mode` so the server difficulty router runs).
  String? _executionMode;
  String? get executionMode => _executionMode;
  set executionMode(String? value) =>
      _executionMode = normalizeExecutionMode(value);
  bool keepServerRunning;
  bool allowApproximateLocation;
  String launcherUrl;
  String launcherToken;

  /// Path of the Sonder Observatory executable (desktop). Empty means
  /// "use SONDER_OBSERVATORY_BIN, then sonder-observatory on PATH". Not a
  /// secret: kept in shared preferences.
  String observatoryExecutable;

  /// Observatory web URL opened when no executable is found. Empty by
  /// default: the Vite dev port is shared by every Vite project, so the app
  /// never guesses one.
  String observatoryWebUrl;

  /// Plain-HTTP, non-loopback `host:port`s the person explicitly allowed to
  /// receive the deployment API key unencrypted. Applied to
  /// [CleartextKeyPolicy] on load and save; not a secret.
  List<String> cleartextKeyHosts;

  /// Whether client-side tool execution (`X-Sonder-Client-Exec: 1`) is active.
  bool clientExecEnabled;

  /// User's own client-local permission mode (`plan|manual|acceptEdits|auto|bypass`).
  String clientPermissionMode;

  /// Client PC workspace root for native desktop execution (must be explicitly
  /// set to an absolute path; empty refuses local execution).
  String clientWorkspaceRoot;

  /// Per-server-origin client PC execution settings keyed by
  /// [clientExecOriginKey].
  Map<String, ClientExecPolicy> clientExecByOrigin;

  /// Loopback URL of the optional web client companion (default `http://127.0.0.1:11439`).
  String clientAgentUrl;

  /// Bearer token for the local client companion (kept in secure storage / memory-only on web).
  String clientAgentToken;

  static const defaultClientAgentUrl = 'http://127.0.0.1:11439';

  Settings({
    String? serverUrl,
    List<ConnectionProfile> connectionProfiles = const [],
    this.apiKey = '',
    this.accountSession,
    this.themeMode = defaultThemeMode,
    double textScale = defaultTextScale,
    String readingWidth = defaultReadingWidth,
    String reduceMotion = defaultAccessibilityMode,
    String highContrast = defaultAccessibilityMode,
    this.model = defaultModel,
    this.allowHosted = false,
    String contextSize = contextSizeDefault,
    double? temperature,
    int? topK,
    int? chatTimeoutSeconds,
    int? streamStallSeconds,
    String? reasoningEffort,
    String? persona,
    String? executionMode,
    this.keepServerRunning = false,
    this.allowApproximateLocation = false,
    this.launcherUrl = '',
    this.launcherToken = '',
    this.observatoryExecutable = '',
    this.observatoryWebUrl = '',
    this.cleartextKeyHosts = const [],
    bool? clientExecEnabled,
    String clientPermissionMode = 'manual',
    this.clientWorkspaceRoot = '',
    Map<String, ClientExecPolicy> clientExecByOrigin = const {},
    this.clientAgentUrl = defaultClientAgentUrl,
    this.clientAgentToken = '',
  })  : clientExecEnabled = clientExecEnabled ??
            defaultClientExecEnabledFor(serverUrl ?? defaultServerUrl),
        clientPermissionMode =
            normalizeClientPermissionMode(clientPermissionMode),
        clientExecByOrigin = _normalizeClientExecByOrigin(clientExecByOrigin),
        textScale = normalizeTextScale(textScale),
        readingWidth = normalizeReadingWidth(readingWidth),
        reduceMotion = normalizeAccessibilityMode(reduceMotion),
        highContrast = normalizeAccessibilityMode(highContrast),
        _contextSize = normalizeContextSize(contextSize),
        temperature = normalizeTemperature(temperature),
        topK = normalizeTopK(topK),
        chatTimeoutSeconds = normalizeChatTimeoutSeconds(chatTimeoutSeconds),
        streamStallSeconds = normalizeStreamStallSeconds(streamStallSeconds),
        reasoningEffort = normalizeEffort(reasoningEffort),
        _persona = normalizePersona(persona),
        _executionMode = normalizeExecutionMode(executionMode),
        connectionProfiles = normalizeConnectionProfiles(connectionProfiles),
        serverUrl = serverUrl ?? defaultServerUrl;

  /// Fresh default settings used when persisted preferences cannot be read.
  factory Settings.defaults() => Settings();

  bool get isConfigured => serverUrl.trim().isNotEmpty;

  static Map<String, ClientExecPolicy> _normalizeClientExecByOrigin(
      Map<String, ClientExecPolicy> raw) {
    final out = <String, ClientExecPolicy>{};
    for (final entry in raw.entries) {
      final key = clientExecOriginKey(entry.key);
      if (key.isEmpty) continue;
      if (!out.containsKey(key) && out.length >= maxConnectionProfiles) {
        continue;
      }
      out[key] = ClientExecPolicy(
        enabled: entry.value.enabled,
        permissionMode:
            normalizeClientPermissionMode(entry.value.permissionMode),
        workspaceRoot: entry.value.workspaceRoot.trim(),
      );
    }
    return out;
  }

  /// Effective per-origin client PC execution policy for [url]: returns the
  /// current fields when [url] matches [serverUrl], else the saved policy for
  /// [url]'s origin, else safe defaults (disabled off-loopback, manual mode,
  /// empty workspace root).
  ClientExecPolicy clientExecPolicyFor(String url) {
    final key = clientExecOriginKey(url);
    if (key.isNotEmpty && key == clientExecOriginKey(serverUrl)) {
      return ClientExecPolicy(
        enabled: clientExecEnabled,
        permissionMode: normalizeClientPermissionMode(clientPermissionMode),
        workspaceRoot: clientWorkspaceRoot.trim(),
      );
    }
    return clientExecByOrigin[key] ?? ClientExecPolicy.defaultsFor(url);
  }

  Map<String, ClientExecPolicy> _mergedClientExecByOrigin() {
    final merged = _normalizeClientExecByOrigin(clientExecByOrigin);
    final key = clientExecOriginKey(serverUrl);
    if (key.isNotEmpty) {
      if (!merged.containsKey(key) && merged.length >= maxConnectionProfiles) {
        merged.remove(merged.keys.first);
      }
      merged[key] = ClientExecPolicy(
        enabled: clientExecEnabled,
        permissionMode: normalizeClientPermissionMode(clientPermissionMode),
        workspaceRoot: clientWorkspaceRoot.trim(),
      );
    }
    return merged;
  }

  /// A copy with the given fields replaced. A null [accountSession] keeps
  /// the current one; [withoutAccountSession] drops it (sign out, forget).
  ///
  /// Switching [serverUrl] to a different origin does not carry over the old
  /// origin's [clientExecEnabled], [clientPermissionMode], or
  /// [clientWorkspaceRoot]: it resolves the target origin's own scoped policy
  /// (resetting permission mode to `manual`) unless explicitly overridden.
  Settings copyWith({
    String? serverUrl,
    List<ConnectionProfile>? connectionProfiles,
    String? apiKey,
    AccountSession? accountSession,
    bool withoutAccountSession = false,
    String? themeMode,
    double? textScale,
    String? readingWidth,
    String? reduceMotion,
    String? highContrast,
    String? model,
    bool? allowHosted,
    String? contextSize,
    double? temperature,
    bool autoTemperature = false,
    int? topK,
    bool autoTopK = false,
    int? chatTimeoutSeconds,
    int? streamStallSeconds,
    String? reasoningEffort,
    bool autoReasoningEffort = false,
    String? persona,
    bool autoPersona = false,
    String? executionMode,
    bool autoExecutionMode = false,
    bool? keepServerRunning,
    bool? allowApproximateLocation,
    String? launcherUrl,
    String? launcherToken,
    String? observatoryExecutable,
    String? observatoryWebUrl,
    List<String>? cleartextKeyHosts,
    bool? clientExecEnabled,
    String? clientPermissionMode,
    String? clientWorkspaceRoot,
    Map<String, ClientExecPolicy>? clientExecByOrigin,
    String? clientAgentUrl,
    String? clientAgentToken,
  }) {
    final nextServerUrl = serverUrl ?? this.serverUrl;
    final mergedByOrigin = _mergedClientExecByOrigin();
    final originChanged =
        clientExecOriginKey(nextServerUrl) != clientExecOriginKey(this.serverUrl);
    final scopedNext = originChanged
        ? (mergedByOrigin[clientExecOriginKey(nextServerUrl)] ??
            ClientExecPolicy.defaultsFor(nextServerUrl))
        : null;
    return Settings(
      serverUrl: nextServerUrl,
      connectionProfiles: [
        ...connectionProfiles ?? this.connectionProfiles,
      ],
      apiKey: apiKey ?? this.apiKey,
      accountSession: withoutAccountSession
          ? null
          : accountSession ?? this.accountSession,
      themeMode: themeMode ?? this.themeMode,
      textScale: textScale ?? this.textScale,
      readingWidth: readingWidth ?? this.readingWidth,
      reduceMotion: reduceMotion ?? this.reduceMotion,
      highContrast: highContrast ?? this.highContrast,
      model: model ?? this.model,
      allowHosted: allowHosted ?? this.allowHosted,
      contextSize: contextSize ?? this.contextSize,
      temperature: autoTemperature ? null : temperature ?? this.temperature,
      topK: autoTopK ? null : topK ?? this.topK,
      chatTimeoutSeconds: chatTimeoutSeconds ?? this.chatTimeoutSeconds,
      streamStallSeconds: streamStallSeconds ?? this.streamStallSeconds,
      reasoningEffort: autoReasoningEffort
          ? null
          : reasoningEffort ?? this.reasoningEffort,
      persona: autoPersona ? null : persona ?? this.persona,
      executionMode:
          autoExecutionMode ? null : executionMode ?? this.executionMode,
      keepServerRunning: keepServerRunning ?? this.keepServerRunning,
      allowApproximateLocation:
          allowApproximateLocation ?? this.allowApproximateLocation,
      launcherUrl: launcherUrl ?? this.launcherUrl,
      launcherToken: launcherToken ?? this.launcherToken,
      observatoryExecutable:
          observatoryExecutable ?? this.observatoryExecutable,
      observatoryWebUrl: observatoryWebUrl ?? this.observatoryWebUrl,
      cleartextKeyHosts: [...cleartextKeyHosts ?? this.cleartextKeyHosts],
      clientExecEnabled: clientExecEnabled ??
          (originChanged ? scopedNext!.enabled : this.clientExecEnabled),
      clientPermissionMode: clientPermissionMode ??
          (originChanged ? 'manual' : this.clientPermissionMode),
      clientWorkspaceRoot: clientWorkspaceRoot ??
          (originChanged ? scopedNext!.workspaceRoot : this.clientWorkspaceRoot),
      clientExecByOrigin: clientExecByOrigin ?? mergedByOrigin,
      clientAgentUrl: clientAgentUrl ?? this.clientAgentUrl,
      clientAgentToken: clientAgentToken ?? this.clientAgentToken,
    );
  }

  static const themeModes = ['dark', 'light', 'system'];

  /// What a new install uses, and what an unreadable value falls back to.
  static const defaultThemeMode = 'system';

  static const textScaleMin = 0.9;
  static const textScaleMax = 1.5;
  static const defaultTextScale = 1.0;

  /// Named reading widths, narrowest first. The column width each one gives
  /// lives with the layout (`readingWidths` in workspace_ui.dart).
  static const readingWidths = ['narrow', 'default', 'wide', 'full'];
  static const defaultReadingWidth = 'default';

  static String normalizeReadingWidth(String? value) =>
      readingWidths.contains(value) ? value! : defaultReadingWidth;

  static const accessibilityModes = ['system', 'on'];
  static const defaultAccessibilityMode = 'system';

  static double normalizeTextScale(double? value) {
    if (value == null || !value.isFinite) return defaultTextScale;
    final clamped = value.clamp(textScaleMin, textScaleMax);
    return (clamped * 20).round() / 20.0;
  }

  static String normalizeAccessibilityMode(String? value) =>
      value == 'on' ? 'on' : defaultAccessibilityMode;

  bool get darkMode => themeMode != 'light';

  /// Host control is intentionally explicit. Deriving this from [serverUrl]
  /// could send a persisted launcher credential to a newly selected server.
  String get effectiveLauncherUrl =>
      launcherUrl.trim().replaceAll(RegExp(r'/+$'), '');

  bool get hasHostLauncher => effectiveLauncherUrl.isNotEmpty;

  static bool _isStrictLoopbackHost(String host) {
    final h = host.toLowerCase();
    if (h == 'localhost' || h == '::1' || h == '0:0:0:0:0:0:0:1') return true;
    final octets = h.split('.');
    return octets.length == 4 &&
        octets.first == '127' &&
        octets.every((part) {
          final n = int.tryParse(part);
          return n != null && n >= 0 && n <= 255 && n.toString() == part;
        });
  }

  String? get launcherConfigurationError {
    if (!hasHostLauncher) return null;
    final uri = Uri.tryParse(effectiveLauncherUrl);
    if (uri == null ||
        !const {'http', 'https'}.contains(uri.scheme.toLowerCase()) ||
        uri.host.isEmpty ||
        uri.userInfo.isNotEmpty ||
        uri.hasQuery ||
        uri.hasFragment ||
        uri.path.isNotEmpty && uri.path != '/') {
      return 'Host launcher URL must be an http(s) origin without credentials or a path.';
    }
    final loopback = _isStrictLoopbackHost(uri.host);
    if (!loopback && uri.scheme.toLowerCase() != 'https') {
      return 'A non-loopback host launcher requires an HTTPS endpoint.';
    }
    if (!loopback && launcherToken.trim().length < 24) {
      return 'A non-loopback host launcher requires a token of at least 24 characters.';
    }
    return null;
  }

  /// Why [observatoryWebUrl] cannot be used, or null.
  String? get observatoryConfigurationError =>
      observatoryWebUrlError(observatoryWebUrl);

  bool get usesHostLauncher =>
      hasHostLauncher && launcherConfigurationError == null;

  /// Loads non-sensitive preferences and credentials from separate stores.
  ///
  /// Earlier releases stored bearer tokens in SharedPreferences. Migrate an
  /// existing value only after it was successfully written to secure storage;
  /// if the keychain is unavailable, do not fall back to that plaintext value.
  static Future<Settings> load({CredentialStore? credentialStore}) async {
    final p = await SharedPreferences.getInstance();
    final credentials =
        credentialStore ?? testingCredentialStore ?? _credentials;
    final unreadable = <String>[];
    var apiKey = '';
    var launcherToken = '';
    var clientAgentToken = '';
    AccountSession? account;
    if (memoryOnlyCredentials) {
      // Memory-only means nothing at rest on Web: purge any legacy plaintext
      // or older browser-stored tokens rather than restoring or migrating them.
      for (final key in _credentialKeys) {
        await p.remove(key);
        try {
          await credentials.delete(key);
        } catch (_) {}
      }
    } else {
      apiKey = await _readCredential(
        credentials: credentials,
        preferences: p,
        key: _kKey,
      );
      launcherToken = await _readCredential(
        credentials: credentials,
        preferences: p,
        key: _kLauncherToken,
      );
      clientAgentToken = await _readCredential(
        credentials: credentials,
        preferences: p,
        key: _kClientAgentToken,
      );
      try {
        final raw = await credentials.read(_kAccount);
        if (raw != null) {
          final data = jsonDecode(raw) as Map<String, dynamic>;
          account = AccountSession(
              token: data['token'] as String, origin: data['origin'] as String);
        }
      } catch (_) {
        account = null;
      }
    }
    String? string(String key) =>
        _read(unreadable, key, () => p.getString(key));
    bool? boolean(String key) => _read(unreadable, key, () => p.getBool(key));
    final cleartextKeyHosts = _read(unreadable, _kCleartextKeyHosts,
            () => p.getStringList(_kCleartextKeyHosts)) ??
        const <String>[];
    CleartextKeyPolicy.allowOnly(cleartextKeyHosts);
    final loadedServerUrl = _storedServer(p, unreadable);
    final loadedByOrigin = _clientExecByOriginFrom(p, unreadable);
    final loadedOriginKey = clientExecOriginKey(loadedServerUrl);
    final scopedPolicy = loadedByOrigin[loadedOriginKey];
    final bool loadedClientExecEnabled;
    final String loadedClientPermissionMode;
    final String loadedClientWorkspaceRoot;
    if (scopedPolicy != null) {
      loadedClientExecEnabled = scopedPolicy.enabled;
      loadedClientPermissionMode = scopedPolicy.permissionMode;
      loadedClientWorkspaceRoot = scopedPolicy.workspaceRoot;
    } else if (isLoopbackServerUrl(loadedServerUrl)) {
      loadedClientExecEnabled =
          boolean(_kClientExecEnabled) ??
              defaultClientExecEnabledFor(loadedServerUrl);
      loadedClientPermissionMode =
          normalizeClientPermissionMode(string(_kClientPermissionMode));
      loadedClientWorkspaceRoot = string(_kClientWorkspaceRoot) ?? '';
    } else {
      // Never inherit legacy global client PC execution permissions onto a
      // remote (non-loopback) server origin.
      loadedClientExecEnabled = false;
      loadedClientPermissionMode = 'manual';
      loadedClientWorkspaceRoot = '';
    }
    final settings = Settings(
      cleartextKeyHosts: cleartextKeyHosts,
      accountSession: account,
      serverUrl: loadedServerUrl,
      connectionProfiles: _connectionProfilesFrom(p, unreadable),
      apiKey: apiKey,
      themeMode: _themeModeFrom(p, unreadable),
      textScale: _textScaleFrom(p, unreadable),
      readingWidth: normalizeReadingWidth(string(_kReadingWidth)),
      reduceMotion: normalizeAccessibilityMode(string(_kReduceMotion)),
      highContrast: normalizeAccessibilityMode(string(_kHighContrast)),
      model: string(_kModel) ?? defaultModel,
      allowHosted: boolean(_kAllowHosted) ?? false,
      contextSize: normalizeContextSize(string(_kContextSize)),
      temperature: _read(unreadable, _kTemperature,
          () => parseTemperature(p.getString(_kTemperature))),
      topK: _read(unreadable, _kTopK, () => parseTopK(p.getString(_kTopK))),
      chatTimeoutSeconds: _read(unreadable, _kChatTimeout,
          () => parseSeconds(p.getString(_kChatTimeout))),
      streamStallSeconds: _read(unreadable, _kStreamStall,
          () => parseSeconds(p.getString(_kStreamStall))),
      reasoningEffort: _read(unreadable, _kReasoningEffort,
          () => parseEffort(p.getString(_kReasoningEffort))),
      persona: _read(
          unreadable, _kPersona, () => parsePersona(p.getString(_kPersona))),
      executionMode: _read(unreadable, _kExecutionMode,
          () => parseExecutionMode(p.getString(_kExecutionMode))),
      keepServerRunning: boolean(_kKeepServerRunning) ?? false,
      allowApproximateLocation: boolean(_kAllowApproximateLocation) ?? false,
      launcherUrl: string(_kLauncherUrl) ?? '',
      launcherToken: launcherToken,
      observatoryExecutable: string(_kObservatoryExecutable) ?? '',
      observatoryWebUrl: string(_kObservatoryWebUrl) ?? '',
      clientExecEnabled: loadedClientExecEnabled,
      clientPermissionMode: loadedClientPermissionMode,
      clientWorkspaceRoot: loadedClientWorkspaceRoot,
      clientExecByOrigin: loadedByOrigin,
      clientAgentUrl: string(_kClientAgentUrl) ?? defaultClientAgentUrl,
      clientAgentToken: clientAgentToken,
    );
    // The store answered: later saves start from what it really holds.
    _loadFailed = false;
    _unreadableKeys = unreadable;
    final fallbacks = settings._preferenceValues();
    _unreadableFallbacks = {
      for (final key in unreadable) key: fallbacks[key],
    };
    return settings;
  }

  static Map<String, ClientExecPolicy> _clientExecByOriginFrom(
      SharedPreferences p, List<String> unreadable) {
    final decoded = _read<Object>(unreadable, _kClientExecByOrigin, () {
      final raw = p.getString(_kClientExecByOrigin);
      if (raw == null || raw.isEmpty) return null;
      final value = jsonDecode(raw);
      if (value is! Map) throw const FormatException('not a map');
      return value;
    });
    if (decoded is! Map) return const <String, ClientExecPolicy>{};
    final out = <String, ClientExecPolicy>{};
    for (final entry in decoded.entries) {
      final key = clientExecOriginKey(entry.key.toString());
      final policy = ClientExecPolicy.tryFromJson(entry.value);
      if (key.isEmpty || policy == null) continue;
      if (!out.containsKey(key) && out.length >= maxConnectionProfiles) {
        continue;
      }
      out[key] = policy;
    }
    return out;
  }

  /// Stored named connection profiles. Missing data is an empty list; data
  /// that is not a JSON list is recorded in [unreadable] and falls back to
  /// an empty list on its own.
  static List<ConnectionProfile> _connectionProfilesFrom(
      SharedPreferences p, List<String> unreadable) {
    final decoded = _read<Object>(unreadable, _kConnectionProfiles, () {
      final raw = p.getString(_kConnectionProfiles);
      if (raw == null || raw.isEmpty) return null;
      final value = jsonDecode(raw);
      if (value is! List) throw const FormatException('not a list');
      return value;
    });
    if (decoded is! List) return const <ConnectionProfile>[];
    return normalizeConnectionProfiles(
      decoded.map(ConnectionProfile.tryFromJson).whereType<ConnectionProfile>(),
    );
  }

  /// The stored preference, falling back to the boolean older builds wrote
  /// (a choice someone made stays theirs), then to [defaultThemeMode].
  static String _themeModeFrom(SharedPreferences p, List<String> unreadable) {
    final stored =
        _read(unreadable, _kThemeMode, () => p.getString(_kThemeMode));
    if (stored != null && themeModes.contains(stored)) return stored;
    final dark = _read(unreadable, _kDark, () => p.getBool(_kDark));
    if (dark == null) return defaultThemeMode;
    return dark ? 'dark' : 'light';
  }

  static double _textScaleFrom(SharedPreferences p, List<String> unreadable) =>
      normalizeTextScale(
          _read(unreadable, _kTextScale, () => p.getDouble(_kTextScale)));

  /// Writes bearer credentials only to the platform credential store.
  ///
  /// Preferences are written even when the keyring fails; the result says
  /// whether credentials were stored so the UI can say so instead of
  /// discarding every other change.
  Future<SettingsSaveResult> save({CredentialStore? credentialStore}) async {
    if (accountSession != null && !accountSession!.matches(serverUrl)) {
      throw StateError(
          'Handle the existing account session before switching servers');
    }
    // Nothing loaded means these are defaults: writing them would replace
    // the real server URL, profiles and allowed hosts.
    if (_loadFailed) return const SettingsSaveResult(blocked: true);
    final p = await SharedPreferences.getInstance();
    final credentials =
        credentialStore ?? testingCredentialStore ?? _credentials;
    final memoryOnly = memoryOnlyCredentials;
    var stored = true;
    var needed = false;
    Future<void> guarded(String key, Future<void> Function() write) async {
      needed = true;
      if (memoryOnly) {
        stored = false;
        // Memory only means nothing at rest: drop a legacy plaintext copy
        // and any value an older build put in browser storage, so a reload
        // cannot bring back a key the person has since replaced.
        await p.remove(key);
        try {
          await credentials.delete(key);
        } catch (_) {}
        return;
      }
      try {
        await write();
      } catch (_) {
        stored = false;
      }
    }

    // Empty fields are not enough evidence that an existing credential should
    // be erased: Settings is also constructed for first-run preferences and
    // platform/test environments that do not have a credential provider.
    // The UI uses the explicit clear methods below when a user removes a
    // previously saved credential or signs out.
    if (apiKey.trim().isNotEmpty) {
      await guarded(
          _kKey,
          () => _writeCredential(
                credentials: credentials,
                preferences: p,
                key: _kKey,
                value: apiKey,
              ));
    } else {
      await p.remove(_kKey);
    }
    if (launcherToken.trim().isNotEmpty) {
      await guarded(
          _kLauncherToken,
          () => _writeCredential(
                credentials: credentials,
                preferences: p,
                key: _kLauncherToken,
                value: launcherToken,
              ));
    } else {
      await p.remove(_kLauncherToken);
    }
    if (clientAgentToken.trim().isNotEmpty) {
      await guarded(
          _kClientAgentToken,
          () => _writeCredential(
                credentials: credentials,
                preferences: p,
                key: _kClientAgentToken,
                value: clientAgentToken,
              ));
    } else {
      await p.remove(_kClientAgentToken);
    }
    final account = accountSession;
    if (account != null && account.matches(serverUrl)) {
      await guarded(
          _kAccount,
          () => credentials.write(_kAccount,
              jsonEncode({'token': account.token, 'origin': account.origin})));
    }
    await p.remove(_kAccount);
    // A key the last load could not read keeps its damaged value while this
    // save would only put the fallback in its place: a silent save from Chat
    // must not turn, say, a profile list with one bad character into [].
    // A value that differs from the fallback was chosen on purpose.
    clientExecByOrigin = _mergedClientExecByOrigin();
    final chosen = <String>[];
    for (final entry in _preferenceValues().entries) {
      final key = entry.key;
      if (_unreadableKeys.contains(key)) {
        if (!_unreadableFallbacks.containsKey(key) ||
            _sameStoredValue(entry.value, _unreadableFallbacks[key])) {
          continue;
        }
        chosen.add(key);
      }
      await _writePreference(p, key, entry.value);
    }
    _release(chosen);
    CleartextKeyPolicy.allowOnly(cleartextKeyHosts);
    return SettingsSaveResult(
      credentialsStored: stored || !needed,
      memoryOnly: memoryOnly && needed,
    );
  }

  /// Every non-credential preference as [save] stores it, in write order.
  /// A null value means the key is removed.
  Map<String, Object?> _preferenceValues() => <String, Object?>{
        _kServer: serverUrl.trim(),
        _kConnectionProfiles: jsonEncode(
            [for (final profile in connectionProfiles) profile.toJson()]),
        _kThemeMode:
            themeModes.contains(themeMode) ? themeMode : defaultThemeMode,
        // Kept for builds that still read the boolean.
        _kDark: darkMode,
        _kTextScale: normalizeTextScale(textScale),
        _kReadingWidth: normalizeReadingWidth(readingWidth),
        _kReduceMotion: normalizeAccessibilityMode(reduceMotion),
        _kHighContrast: normalizeAccessibilityMode(highContrast),
        _kModel: model,
        _kAllowHosted: allowHosted,
        _kContextSize: normalizeContextSize(contextSize),
        _kTemperature: temperature == null ? null : '$temperature',
        _kTopK: topK == null ? null : '$topK',
        // The default is stored as "no value", so a later change to the
        // default reaches installs that never chose one.
        _kChatTimeout: chatTimeoutSeconds == chatTimeoutDefaultSeconds
            ? null
            : '$chatTimeoutSeconds',
        _kStreamStall: streamStallSeconds == streamStallDefaultSeconds
            ? null
            : '$streamStallSeconds',
        _kReasoningEffort: reasoningEffort,
        _kPersona: persona,
        _kExecutionMode: executionMode,
        _kKeepServerRunning: keepServerRunning,
        _kAllowApproximateLocation: allowApproximateLocation,
        _kLauncherUrl: launcherUrl.trim(),
        _kObservatoryExecutable: observatoryExecutable.trim(),
        _kObservatoryWebUrl: observatoryWebUrl.trim(),
        _kCleartextKeyHosts: cleartextKeyHosts,
        _kClientExecByOrigin: jsonEncode({
          for (final entry in _mergedClientExecByOrigin().entries)
            entry.key: entry.value.toJson(),
        }),
        // Legacy global keys are superseded by per-origin storage; remove them
        // on save so a prior local bypass mode cannot resurface later.
        _kClientExecEnabled: null,
        _kClientPermissionMode: null,
        _kClientWorkspaceRoot: null,
        _kClientAgentUrl: clientAgentUrl.trim().isEmpty
            ? defaultClientAgentUrl
            : clientAgentUrl.trim(),
      };

  static Future<void> _writePreference(
      SharedPreferences p, String key, Object? value) async {
    switch (value) {
      case null:
        await p.remove(key);
      case final String text:
        await p.setString(key, text);
      case final bool flag:
        await p.setBool(key, flag);
      case final double number:
        await p.setDouble(key, number);
      case final List<String> list:
        await p.setStringList(key, list);
      default:
        throw ArgumentError.value(value, key, 'Not a storable preference');
    }
  }

  /// Persists only the theme. Appearance applies at once and carries no
  /// credentials, so it never writes (or waits for) staged settings.
  ///
  /// Like the other single-value savers below it also works while
  /// [loadFailed]: it stores one explicit choice and replaces nothing else.
  static Future<void> saveThemeMode(String themeMode) async {
    final mode = themeModes.contains(themeMode) ? themeMode : defaultThemeMode;
    final p = await SharedPreferences.getInstance();
    await p.setString(_kThemeMode, mode);
    // Kept for builds that still read the boolean.
    await p.setBool(_kDark, mode != 'light');
    _release(const [_kThemeMode, _kDark]);
  }

  /// Persists only the in-app text scale multiplier.
  static Future<void> saveTextScale(double textScale) async {
    final p = await SharedPreferences.getInstance();
    await p.setDouble(_kTextScale, normalizeTextScale(textScale));
    _release(const [_kTextScale]);
  }

  /// Persists only the reading width (one of [readingWidths]).
  static Future<void> saveReadingWidth(String width) async {
    final p = await SharedPreferences.getInstance();
    await p.setString(_kReadingWidth, normalizeReadingWidth(width));
    _release(const [_kReadingWidth]);
  }

  /// Persists only the reduced-motion preference (`system` or `on`).
  static Future<void> saveReduceMotion(String mode) async {
    final p = await SharedPreferences.getInstance();
    await p.setString(_kReduceMotion, normalizeAccessibilityMode(mode));
    _release(const [_kReduceMotion]);
  }

  /// Persists only the high-contrast preference (`system` or `on`).
  static Future<void> saveHighContrast(String mode) async {
    final p = await SharedPreferences.getInstance();
    await p.setString(_kHighContrast, normalizeAccessibilityMode(mode));
    _release(const [_kHighContrast]);
  }

  /// Persists only the named connection profile list. Profiles carry no
  /// credentials and never bypass the staged server URL / session guard.
  ///
  /// Throws [StateError] while [loadFailed]: the list in memory did not come
  /// from the store, so writing it would drop the profiles really saved.
  static Future<void> saveConnectionProfiles(
      List<ConnectionProfile> profiles) async {
    if (_loadFailed) {
      throw StateError('Saved preferences were not loaded');
    }
    final normalized = normalizeConnectionProfiles(profiles);
    final p = await SharedPreferences.getInstance();
    await p.setString(
      _kConnectionProfiles,
      jsonEncode([for (final profile in normalized) profile.toJson()]),
    );
    // Saving a profile list is a choice about that list.
    _release(const [_kConnectionProfiles]);
  }

  /// Removes the stored values the last [load] could not read, so each
  /// goes back to its default and stops being reported. Every readable
  /// preference and every credential is left alone. Call only after the
  /// person confirmed it.
  static Future<void> resetUnreadable() async {
    final p = await SharedPreferences.getInstance();
    for (final key in _unreadableKeys) {
      await p.remove(key);
    }
    _unreadableKeys = const <String>[];
    _unreadableFallbacks = const <String, Object?>{};
  }

  /// Erases every stored setting ([_preferenceLabels]) and credential
  /// ([_credentialKeys]), so the app continues from defaults and saves work
  /// again. Chats and the sidebar layout are not settings and are kept.
  /// Call only after the person confirmed it.
  ///
  /// Throws [SettingsResetException], changing nothing about [loadFailed],
  /// when the store or the keyring still cannot be written. Credentials go
  /// one by one, so the exception names the ones already removed and the
  /// ones that may still be stored.
  static Future<void> resetStored({CredentialStore? credentialStore}) async {
    final labels = [for (final key in _credentialKeys) _credentialLabels[key]!];
    final SharedPreferences p;
    try {
      p = await SharedPreferences.getInstance();
    } catch (_) {
      throw SettingsResetException(
          removedCredentials: const [], keptCredentials: labels);
    }
    final credentials =
        credentialStore ?? testingCredentialStore ?? _credentials;
    // Credentials first: a key left behind would be paired with the default
    // server on the next start.
    for (var i = 0; i < _credentialKeys.length; i++) {
      final key = _credentialKeys[i];
      try {
        // The legacy plaintext copy first. If the keyring delete then
        // fails, the keyring copy is still there; if the first step
        // fails, both are. Either way it is reported as possibly stored.
        await p.remove(key);
        await credentials.delete(key);
      } catch (_) {
        throw SettingsResetException(
          removedCredentials: labels.sublist(0, i),
          keptCredentials: labels.sublist(i),
        );
      }
    }
    try {
      for (final key in _preferenceLabels.keys) {
        await p.remove(key);
      }
    } catch (_) {
      throw SettingsResetException(
          removedCredentials: labels, keptCredentials: const []);
    }
    CleartextKeyPolicy.allowOnly(const <String>[]);
    _loadFailed = false;
    _unreadableKeys = const <String>[];
    _unreadableFallbacks = const <String, Object?>{};
  }

  /// Stores a freshly signed-in [session] in the secure store, so a login
  /// needs no second Save.
  ///
  /// The session must belong to [serverUrl], the server the caller has
  /// saved, and to the server URL actually persisted (the default when none
  /// is): a stored session always matches the stored server, the invariant
  /// [save] enforces. Anything else throws [StateError] and stores nothing.
  /// Like [save], the record goes only to the credential store; the web
  /// keeps it in memory, and a keyring failure is reported, not hidden.
  ///
  /// While [loadFailed] nothing is stored and the result is `blocked`: the
  /// session record already in the keyring was never read this run, and it
  /// stays as it is until the person resets settings or a load succeeds.
  static Future<SettingsSaveResult> storeAccountSession(
    AccountSession session, {
    required String serverUrl,
    CredentialStore? credentialStore,
  }) async {
    if (_loadFailed) return const SettingsSaveResult(blocked: true);
    final p = await SharedPreferences.getInstance();
    final storedServer = _storedServer(p);
    if (!session.matches(serverUrl) || !session.matches(storedServer)) {
      throw StateError('The session belongs to a server that is not saved');
    }
    final credentials =
        credentialStore ?? testingCredentialStore ?? _credentials;
    if (memoryOnlyCredentials) {
      // Nothing at rest: drop any copy an older build left behind.
      await p.remove(_kAccount);
      try {
        await credentials.delete(_kAccount);
      } catch (_) {}
      return const SettingsSaveResult(
          credentialsStored: false, memoryOnly: true);
    }
    try {
      await credentials.write(_kAccount,
          jsonEncode({'token': session.token, 'origin': session.origin}));
    } catch (_) {
      return const SettingsSaveResult(credentialsStored: false);
    }
    await p.remove(_kAccount);
    return const SettingsSaveResult();
  }

  /// Removes the stored account session. Like the other `clear*` methods it
  /// deletes nothing while [loadFailed]: what is stored was never read this
  /// run, so it is not the credential the person is looking at.
  static Future<void> clearAccountSession({CredentialStore? credentialStore}) =>
      _deleteCredential(
          credentialStore ?? testingCredentialStore ?? _credentials, _kAccount);

  /// Removes the stored account session only while it is still [token], so
  /// a newer sign-in stored meanwhile survives a late rejection of the old
  /// one. An unreadable record is removed (it could never be restored);
  /// returns whether anything was removed.
  static Future<bool> clearAccountSessionIfToken(String token,
      {CredentialStore? credentialStore}) async {
    final credentials =
        credentialStore ?? testingCredentialStore ?? _credentials;
    final raw = await credentials.read(_kAccount);
    if (raw == null) return false;
    Object? stored;
    try {
      final data = jsonDecode(raw);
      stored = data is Map ? data['token'] : null;
    } catch (_) {
      stored = null;
    }
    if (stored is String && stored != token) return false;
    await _deleteCredential(credentials, _kAccount);
    return true;
  }

  /// Removes only the deployment API credential from this device.
  static Future<void> clearApiKey({CredentialStore? credentialStore}) =>
      _deleteCredential(
        credentialStore ?? testingCredentialStore ?? _credentials,
        _kKey,
      );

  /// Removes the distinct launcher-control credential from the device.
  static Future<void> clearLauncherToken({CredentialStore? credentialStore}) =>
      _deleteCredential(
        credentialStore ?? testingCredentialStore ?? _credentials,
        _kLauncherToken,
      );

  /// Removes the local client-companion token from this device.
  static Future<void> clearClientAgentToken(
          {CredentialStore? credentialStore}) =>
      _deleteCredential(
        credentialStore ?? testingCredentialStore ?? _credentials,
        _kClientAgentToken,
      );

  static Future<String> _readCredential({
    required CredentialStore credentials,
    required SharedPreferences preferences,
    required String key,
  }) async {
    try {
      final stored = await credentials.read(key);
      if (stored != null) return stored;
      final legacy = preferences.getString(key)?.trim() ?? '';
      if (legacy.isEmpty) return '';
      await credentials.write(key, legacy);
      await preferences.remove(key);
      return legacy;
    } catch (_) {
      // A missing/unavailable credential store must not silently re-enable an
      // old plaintext token. The user can retry saving after fixing it.
      return '';
    }
  }

  static Future<void> _writeCredential({
    required CredentialStore credentials,
    required SharedPreferences preferences,
    required String key,
    required String value,
  }) async {
    final trimmed = value.trim();
    await credentials.write(key, trimmed);
    // Remove a legacy plaintext copy only after the secure operation above
    // completed. This also covers explicit logout/credential clearing.
    await preferences.remove(key);
  }

  static Future<void> _deleteCredential(
    CredentialStore credentials,
    String key,
  ) async {
    // Never loaded: the stored credential is not the one being removed.
    // Reset settings is the way to erase it.
    if (_loadFailed) return;
    await credentials.delete(key);
    final preferences = await SharedPreferences.getInstance();
    await preferences.remove(key);
  }
}
