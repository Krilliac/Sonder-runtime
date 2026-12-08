import 'dart:async';
import 'dart:convert';

import 'package:flutter/foundation.dart';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';

import 'account_session.dart';
import 'api.dart';
import 'chat/permission_mode.dart';
import 'local_manager.dart';
import 'models.dart';
import 'runtime/model_routing.dart';
import 'settings.dart';
import 'settings/connection.dart';
import 'settings/context_size.dart';
import 'settings/execution_mode_choice.dart';
import 'settings/persona_choice.dart';
import 'settings/reasoning_effort.dart';
import 'settings/temperature.dart';
import 'settings/timeouts.dart';
import 'settings/top_k.dart';
import 'settings/model_picker.dart';
import 'settings/widgets.dart';
import 'theme.dart';
import 'ui/kit.dart';
import 'ui/status_row.dart';
import 'ui/strings.dart';
import 'workspace_ui.dart';

export 'settings/connection.dart';

part 'settings/page_account.dart';
part 'settings/page_connection.dart';
part 'settings/page_general.dart';
part 'settings/page_more.dart';

/// Stable ids of the Settings pages: deep links ([SettingsScreen]'s
/// `initialCategory`) and the kit's `category-<id>` / `category-page-<id>`
/// keys.
abstract final class SettingsCategory {
  static const general = 'general';
  static const connection = 'connection';
  static const account = 'account';
  static const appearance = 'appearance';
  static const privacy = 'privacy';

  /// Native desktop builds only: the server the app itself starts.
  static const desktop = 'desktop';
  static const observatory = 'observatory';
  static const about = 'about';
}

/// Settings: one calm page per category beside a category rail (a list,
/// then a page, on phones).
///
/// Connection, account, model and privacy values are staged and written
/// together by Save, which a sticky bar offers only while something is
/// unsaved; leaving with unsaved changes asks first. The theme applies and
/// persists at once. Every network action has its own busy state and shows
/// its result under the control that ran it.
class SettingsScreen extends StatefulWidget {
  final Settings settings;
  final ValueChanged<Settings> onChanged;
  final ValueChanged<WorkspaceDestination>? onNavigate;
  final SettingsConnection connection;

  /// The page to open first, e.g. [SettingsCategory.account] for the
  /// `/login` intercept. Null opens General on a wide window and the list of
  /// pages on a phone (Connection on a phone that has never connected).
  final String? initialCategory;

  /// Prefills the sign-in user name (the `/login` intercept's argument).
  /// Never a password.
  final String? initialUsername;

  /// Lets an app shell run the unsaved-changes guard before it switches to
  /// another destination. Called with the guard when the screen mounts and
  /// with null when it goes away; store it (do not call setState from this
  /// callback). The guard resolves true when leaving is fine: nothing was
  /// unsaved, or the person chose to discard it.
  final void Function(Future<bool> Function()? guard)? registerLeaveGuard;

  const SettingsScreen({
    super.key,
    required this.settings,
    required this.onChanged,
    this.onNavigate,
    this.connection = const SettingsConnection(),
    this.initialCategory,
    this.initialUsername,
    this.registerLeaveGuard,
  });

  @override
  State<SettingsScreen> createState() => _SettingsScreenState();
}

class _SettingsScreenState extends State<SettingsScreen> {
  /// Reading width of every page: the app's conversation width.
  static const _contentWidth = 760.0;

  /// What is persisted and what the app runs with. Staged edits compare
  /// against it; Save, the theme and a fresh sign-in move it.
  late Settings _saved;

  late final TextEditingController _server;
  late final TextEditingController _key;
  late final TextEditingController _model;
  late final TextEditingController _contextSize;

  /// Staged chat timeouts, in seconds as typed (blank is the default).
  late final TextEditingController _chatTimeout;
  late final TextEditingController _streamStall;
  late final TextEditingController _launcherUrl;
  late final TextEditingController _launcherToken;
  late final TextEditingController _observatoryExecutable;
  late final TextEditingController _observatoryWebUrl;
  late final TextEditingController _clientWorkspaceRoot;
  late final TextEditingController _clientAgentUrl;
  late final TextEditingController _clientAgentToken;
  late final List<TextEditingController> _stagedText;

  /// Sign-in inputs: not settings, so never persisted and never "unsaved".
  late final TextEditingController _username;
  final TextEditingController _password = TextEditingController();

  /// First-admin bootstrap secret: memory only, never in [Settings], cleared
  /// after each use, when the server URL changes and when this screen goes
  /// away (plan P0-9).
  final TextEditingController _bootstrapSecret = TextEditingController();
  bool _needsBootstrap = false;

  /// The server the bootstrap secret was asked for. The secret belongs to
  /// that PC only, so editing the URL forgets it rather than sending it to
  /// whatever host is typed next.
  String _bootstrapServer = '';
  String _lastServerOrigin = '';
  String _lastLauncherUrl = '';
  String _lastLauncherOrigin = '';

  /// The origin (scheme, host, port) the staged API key is bound to. The app
  /// keeps one API key, so a key is only ever sent to that origin: pick a
  /// profile or type another server and the key is held back from it until
  /// it is confirmed there or another key is entered from scratch.
  ///
  /// Typing never binds, editing a bound key never frees it, and every
  /// key that was ever bound keeps its own origin (see [SecretBinding]).
  /// A key entered from scratch is bound nowhere and is
  /// not sent by the probes that follow each keystroke in the server field;
  /// Test connection, Save and "Use this key" bind it to the address on
  /// screen at that moment.
  late final SecretBinding _keyBinding;

  /// The same for the host launcher token and the launcher origin.
  late final SecretBinding _launcherBinding;

  /// Why the last "Save as profile" did nothing, until the next attempt.
  String? _profileNote;

  late bool _allowHosted;

  /// Staged sampling temperature; null is Auto.
  double? _temperature;

  /// Staged top-k; null is Auto.
  int? _topK;

  /// Staged reasoning effort; null is Auto.
  String? _reasoningEffort;

  /// Staged persona; null is Auto.
  String? _persona;

  /// Staged execution mode; null is Auto.
  String? _executionMode;
  late bool _keepServerRunning;
  late bool _allowApproximateLocation;

  /// Plain-HTTP hosts allowed to receive the API key (see
  /// [CleartextKeyPolicy]); changed only by an explicit per-host choice.
  late Set<String> _cleartextKeyHosts;
  AccountSession? _account;
  late bool _clientExecEnabled;
  late String _clientPermissionMode;

  bool _obscureKey = true;
  bool _obscureLauncherToken = true;
  bool _obscureBootstrap = true;
  bool _obscureClientAgentToken = true;

  ServerCapabilities? _capabilities;
  WhoamiInfo? _whoami;
  ClientAgentHealth? _companionHealth;
  bool _checkingCompanion = false;
  int _capabilitiesEpoch = 0;

  /// Monotonic counter bumped whenever the active account session or target
  /// server changes, so in-flight account/key replies from a prior identity
  /// are discarded instead of rendering under the new one.
  int _accountGeneration = 0;

  ConnectionDiagnosis? _connection;
  ActionOutcome? _launcherOutcome;
  ActionOutcome? _accountOutcome;
  ActionOutcome? _apiOutcome;
  ActionOutcome? _swarmOutcome;

  /// A freshly generated API key, held only until the person dismisses it:
  /// the server keeps a hash and cannot show it again.
  String? _newApiKey;

  /// `key_id`s from the last key listing, one revoke button each.
  List<String> _apiKeyIds = const <String>[];
  String? _keyringWarning;
  String? _saveError;

  /// Why the exact context entry was adjusted, until the next edit.
  String? _contextNote;
  bool _contextEdited = false;
  final FocusNode _contextFocus = FocusNode();

  /// Login and Register share one form, Sign out and Forget one session:
  /// each waits for its sibling. Nothing else on the page is locked.
  bool _signInBusy = false;
  bool _sessionBusy = false;

  /// Who signed in during this run, for that exact session only. The
  /// stored session holds no user name (token and origin are its whole
  /// record), so a restored session shows its server alone.
  String? _signedInUser;
  String? _signedInToken;

  /// The last `/v1/models` answer, for the model picker.
  ModelChoices? _models;
  String? _modelsServer;

  late final _StagedKeyPolicy _keyPolicy =
      _StagedKeyPolicy(() => _cleartextKeyHosts);
  late String? _initialCategory;

  /// The shell's last section request this screen applied, and a counter
  /// that rebuilds the category scaffold at that section.
  ShellSection? _appliedSection;
  int _sectionEpoch = 0;
  bool _leaving = false;

  @override
  void initState() {
    super.initState();
    final s = widget.settings;
    _saved = s.copyWith();
    _account = s.accountSession;
    _server = TextEditingController(text: s.serverUrl);
    _key = TextEditingController(text: s.apiKey);
    _model = TextEditingController(text: s.model);
    _contextSize = TextEditingController(text: s.contextSize);
    _chatTimeout = TextEditingController(text: '${s.chatTimeoutSeconds}');
    _streamStall = TextEditingController(text: '${s.streamStallSeconds}');
    _launcherUrl = TextEditingController(text: s.launcherUrl);
    _launcherToken = TextEditingController(text: s.launcherToken);
    _observatoryExecutable =
        TextEditingController(text: s.observatoryExecutable);
    _observatoryWebUrl = TextEditingController(text: s.observatoryWebUrl);
    _clientWorkspaceRoot = TextEditingController(text: s.clientWorkspaceRoot);
    _clientAgentUrl = TextEditingController(text: s.clientAgentUrl);
    _clientAgentToken = TextEditingController(text: s.clientAgentToken);
    _username = TextEditingController(text: widget.initialUsername ?? '');
    _allowHosted = s.allowHosted;
    _temperature = s.temperature;
    _topK = s.topK;
    _reasoningEffort = s.reasoningEffort;
    _persona = s.persona;
    _executionMode = s.executionMode;
    _keepServerRunning = s.keepServerRunning;
    _allowApproximateLocation = s.allowApproximateLocation;
    _cleartextKeyHosts = {...s.cleartextKeyHosts};
    _clientExecEnabled = s.clientExecEnabled;
    _clientPermissionMode = s.clientPermissionMode;
    _stagedText = [
      _server,
      _key,
      _model,
      _contextSize,
      _chatTimeout,
      _streamStall,
      _launcherUrl,
      _launcherToken,
      _observatoryExecutable,
      _observatoryWebUrl,
      _clientWorkspaceRoot,
      _clientAgentUrl,
      _clientAgentToken,
    ];
    for (final controller in _stagedText) {
      controller.addListener(_stagedEdited);
    }
    _bootstrapServer = _server.text;
    _lastServerOrigin = _originKey(_server.text);
    _lastLauncherUrl = _launcherUrl.text;
    _lastLauncherOrigin = _originKey(_launcherUrl.text);
    _keyBinding = SecretBinding(_key, origin: _originKey(s.serverUrl));
    _launcherBinding =
        SecretBinding(_launcherToken, origin: _originKey(s.launcherUrl));
    _server.addListener(_serverEdited);
    _launcherUrl.addListener(_launcherUrlEdited);
    _key.addListener(_keyBinding.edited);
    _launcherToken.addListener(_launcherBinding.edited);
    _contextFocus.addListener(_contextFocusChanged);
    _initialCategory = widget.initialCategory ??
        (_firstRun ? SettingsCategory.connection : null);
    widget.registerLeaveGuard?.call(_leaveGuard);
    unawaited(_probeServerPolicy());
  }

  @override
  void didChangeDependencies() {
    super.didChangeDependencies();
    // The shell asks for a section (the connection footer, a /login
    // intercept) with a new ShellSection each time; apply each one once.
    final section = ShellScope.maybeOf(context)?.section;
    if (section == null || identical(section, _appliedSection)) return;
    _appliedSection = section;
    _initialCategory = section.id;
    _sectionEpoch++;
    final username = section.params['username'];
    if (username != null && username.isNotEmpty && _username.text.isEmpty) {
      _username.text = username;
    }
  }

  @override
  void didUpdateWidget(covariant SettingsScreen oldWidget) {
    super.didUpdateWidget(oldWidget);
    // Only a new object is news: a parent rebuilding with the same one must
    // not wind the baseline back past what this screen just saved.
    if (!identical(oldWidget.settings, widget.settings)) {
      _rebase(widget.settings);
    }
  }

  @override
  void dispose() {
    widget.registerLeaveGuard?.call(null);
    for (final controller in _stagedText) {
      controller.removeListener(_stagedEdited);
    }
    _server.removeListener(_serverEdited);
    _launcherUrl.removeListener(_launcherUrlEdited);
    _key.removeListener(_keyBinding.edited);
    _launcherToken.removeListener(_launcherBinding.edited);
    _contextFocus.removeListener(_contextFocusChanged);
    _contextFocus.dispose();
    for (final controller in _stagedText) {
      controller.dispose();
    }
    _username.dispose();
    _password.dispose();
    _bootstrapSecret.clear();
    _bootstrapSecret.dispose();
    super.dispose();
  }

  // -- Staged values ---------------------------------------------------------

  void _stagedEdited() {
    if (mounted) setState(() => _saveError = null);
  }

  void _serverEdited() {
    if (_server.text == _bootstrapServer) return;
    _bootstrapServer = _server.text;
    final nextOrigin = _originKey(_server.text);
    if (nextOrigin != _lastServerOrigin) {
      _lastServerOrigin = nextOrigin;
      _keyBinding.leftOrigin();
      final scoped = _saved.clientExecPolicyFor(_server.text);
      _clientExecEnabled = scoped.enabled;
      _clientPermissionMode = nextOrigin == _originKey(_saved.serverUrl)
          ? scoped.permissionMode
          : 'manual';
      _setText(_clientWorkspaceRoot, scoped.workspaceRoot);
    }
    _accountGeneration++;
    setState(() {
      // A result for another address would mislead.
      _connection = null;
      _capabilities = null;
      _whoami = null;
      _newApiKey = null;
      _apiKeyIds = const <String>[];
      _apiOutcome = null;
      _swarmOutcome = null;
      _accountOutcome = null;
      _profileNote = null;
      if (_needsBootstrap || _bootstrapSecret.text.isNotEmpty) {
        _forgetBootstrapSecret();
      }
    });
    unawaited(_probeServerPolicy());
  }

  void _launcherUrlEdited() {
    if (_launcherUrl.text == _lastLauncherUrl) return;
    _lastLauncherUrl = _launcherUrl.text;
    final nextOrigin = _originKey(_launcherUrl.text);
    if (nextOrigin != _lastLauncherOrigin) {
      _lastLauncherOrigin = nextOrigin;
      _launcherBinding.leftOrigin();
    }
    if (mounted && _launcherOutcome != null) {
      setState(() => _launcherOutcome = null);
    }
  }

  /// The origin a server address names, for comparing where a key belongs;
  /// text that is not a URL yet compares as typed.
  static String _originKey(String server) {
    final trimmed = server.trim();
    final uri = Uri.tryParse(trimmed);
    if (uri != null && uri.host.isNotEmpty) {
      try {
        return uri.origin.toLowerCase();
      } catch (_) {
        // Not http(s): fall through to the text itself.
      }
    }
    return trimmed.toLowerCase();
  }

  /// Sets the key field to a value that belongs to [server] (the saved
  /// pair), without treating it as entered by hand.
  void _setKeyFor(String text, String server) {
    _setText(_key, text);
    _keyBinding.bind(_originKey(server));
  }

  /// Whether the staged key may go to [server]: it is bound to that origin,
  /// or the two are the saved pair the app already uses.
  bool _keyBelongsTo(String server) {
    final origin = _originKey(server);
    return _keyBinding.belongsTo(origin) ||
        (origin == _originKey(_saved.serverUrl) &&
            _key.text.trim() == _saved.apiKey.trim());
  }

  /// A key is staged, and it is held to another origin than the staged
  /// server (or to more than one): it needs the person's word before it
  /// goes anywhere new.
  bool get _keyHeldBack =>
      _key.text.trim().isNotEmpty &&
      _keyBinding.originsAt(_originKey(_server.text)).isNotEmpty &&
      !_keyBelongsTo(_server.text);

  /// The origin a held-back key was entered for, for a sentence.
  String get _keyHeldFor =>
      _keyBinding.heldFrom(_originKey(_server.text)) ?? 'another server';

  /// A key is staged that is bound nowhere yet (entered from scratch).
  /// It is not sent until Test connection or Save binds it.
  bool get _keyUnbound =>
      _key.text.trim().isNotEmpty &&
      _keyBinding.originsAt(_originKey(_server.text)).isEmpty &&
      !_keyBelongsTo(_server.text);

  /// The key to send to [server]: the staged key when it belongs there,
  /// otherwise none.
  String _keyFor(String server) => _keyBelongsTo(server) ? _key.text : '';

  /// The person confirmed the staged key for the staged server.
  void _useKeyHere() {
    _stage(() => _keyBinding.bind(_originKey(_server.text)));
    unawaited(_probeServerPolicy());
  }

  /// A paste into a secret field is starting, beside the address in
  /// [beside] (see [SecretBinding.pasting]).
  void _observePaste(SecretBinding binding, TextEditingController beside) {
    unawaited(binding.pasting(_originKey(beside.text)).then((entered) {
      if (entered && mounted) setState(() {});
    }));
  }

  /// Whether the staged launcher token may go to the launcher at [url]: it
  /// is bound to that origin, or the two are the saved pair.
  bool _launcherTokenBelongsTo(String url) {
    final origin = _originKey(url);
    return _launcherBinding.belongsTo(origin) ||
        (origin == _originKey(_saved.launcherUrl) &&
            _launcherToken.text.trim() == _saved.launcherToken.trim());
  }

  /// The launcher, other than the one staged, that the staged token is
  /// held to, or null. A token saved without any launcher URL was bound to
  /// none.
  String? get _launcherTokenHeldFor {
    final here = _originKey(_launcherUrl.text);
    for (final origin in _launcherBinding.originsAt(here)) {
      if (origin.isNotEmpty && origin != here) return origin;
    }
    return null;
  }

  /// The staged launcher token is held to another launcher than the one
  /// staged.
  bool get _launcherTokenHeldBack =>
      _launcherUrl.text.trim().isNotEmpty &&
      _launcherTokenHeldFor != null &&
      !_launcherTokenBelongsTo(_launcherUrl.text);

  /// The person confirmed the staged token for the staged launcher.
  void _useLauncherTokenHere() => _stage(() {
        _launcherBinding.bind(_originKey(_launcherUrl.text));
        _launcherOutcome = null;
      });

  /// The host of [url] for a sentence, or [fallback] when it has none.
  static String _hostOr(String url, String fallback) {
    final host = Uri.tryParse(url.trim())?.host ?? '';
    return host.isEmpty ? fallback : host;
  }

  void _forgetBootstrapSecret() {
    _bootstrapSecret.clear();
    _needsBootstrap = false;
  }

  static void _setText(TextEditingController controller, String text) {
    if (controller.text == text) return;
    controller.value = TextEditingValue(
        text: text, selection: TextSelection.collapsed(offset: text.length));
  }

  static bool _sameSession(AccountSession? a, AccountSession? b) =>
      a?.token == b?.token && a?.origin == b?.origin;

  /// Settings changed elsewhere while this screen stayed open (Chat's model
  /// menu, a shell handing back what Settings saved): the baseline follows,
  /// and so does any field still showing its old saved value. Edits made
  /// here are kept.
  void _rebase(Settings next) {
    final before = _saved;
    void follow(
        TextEditingController controller, String Function(Settings) of) {
      final was = of(before);
      final now = of(next);
      if (was != now && controller.text.trim() == was.trim()) {
        _setText(controller, now);
      }
    }

    // The key before the server: moving the server field probes at once,
    // and that probe must carry the key saved with the new server instead
    // of going without one.
    final serverFollows = before.serverUrl != next.serverUrl &&
        _server.text.trim() == before.serverUrl.trim();
    if (_key.text.trim() == before.apiKey.trim() &&
        (before.apiKey != next.apiKey || serverFollows)) {
      _setKeyFor(next.apiKey, next.serverUrl);
    }
    follow(_server, (s) => s.serverUrl);
    follow(_model, (s) => s.model);
    follow(_contextSize, (s) => s.contextSize);
    follow(_chatTimeout, (s) => '${s.chatTimeoutSeconds}');
    follow(_streamStall, (s) => '${s.streamStallSeconds}');
    follow(_launcherUrl, (s) => s.launcherUrl);
    // A token that follows belongs to the launcher it is saved with, even
    // when the launcher URL field holds something typed here and stays.
    if (before.launcherToken != next.launcherToken &&
        _launcherToken.text.trim() == before.launcherToken.trim()) {
      _setText(_launcherToken, next.launcherToken);
      _launcherBinding.bind(_originKey(next.launcherUrl));
    }
    follow(_observatoryExecutable, (s) => s.observatoryExecutable);
    follow(_observatoryWebUrl, (s) => s.observatoryWebUrl);
    follow(_clientWorkspaceRoot, (s) => s.clientWorkspaceRoot);
    follow(_clientAgentUrl, (s) => s.clientAgentUrl);
    follow(_clientAgentToken, (s) => s.clientAgentToken);
    if (_allowHosted == before.allowHosted) _allowHosted = next.allowHosted;
    if (_temperature == before.temperature) _temperature = next.temperature;
    if (_topK == before.topK) _topK = next.topK;
    if (_reasoningEffort == before.reasoningEffort) {
      _reasoningEffort = next.reasoningEffort;
    }
    if (_persona == before.persona) {
      _persona = next.persona;
    }
    if (_executionMode == before.executionMode) {
      _executionMode = next.executionMode;
    }
    if (_keepServerRunning == before.keepServerRunning) {
      _keepServerRunning = next.keepServerRunning;
    }
    if (_allowApproximateLocation == before.allowApproximateLocation) {
      _allowApproximateLocation = next.allowApproximateLocation;
    }
    if (_clientExecEnabled == before.clientExecEnabled) {
      _clientExecEnabled = next.clientExecEnabled;
    }
    if (_clientPermissionMode == before.clientPermissionMode) {
      _clientPermissionMode = next.clientPermissionMode;
    }
    if (setEquals(_cleartextKeyHosts, before.cleartextKeyHosts.toSet())) {
      _cleartextKeyHosts = {...next.cleartextKeyHosts};
    }
    var identityChanged = false;
    if (_sameSession(_account, before.accountSession)) {
      if (!_sameSession(_account, next.accountSession)) {
        identityChanged = true;
        _accountGeneration++;
        _newApiKey = null;
        _apiKeyIds = const <String>[];
        _apiOutcome = null;
        _swarmOutcome = null;
        // Who the last identity was says nothing about this one.
        _whoami = null;
      }
      _account = next.accountSession;
    }
    _saved = next.copyWith();
    if (identityChanged) unawaited(_probeServerPolicy());
  }

  String get _modelValue {
    final model = _model.text.trim();
    return model.isEmpty ? Settings.defaultModel : model;
  }

  int? get _contextTokens => parseContextTokens(_contextSize.text.trim().isEmpty
      ? contextSizeDefault
      : _contextSize.text);

  bool _textChanged(TextEditingController controller, String saved) =>
      controller.text.trim() != saved.trim();

  bool get _serverChanged => _textChanged(_server, _saved.serverUrl);
  bool get _keyChanged => _textChanged(_key, _saved.apiKey);
  bool get _modelChanged => _modelValue != _saved.model.trim();
  bool get _contextChanged {
    final staged = _contextTokens;
    final saved = parseContextTokens(_saved.contextSize);
    if (staged == null || saved == null) {
      return _textChanged(_contextSize, _saved.contextSize);
    }
    return staged != saved;
  }

  bool get _temperatureChanged => _temperature != _saved.temperature;
  bool get _topKChanged => _topK != _saved.topK;
  bool get _effortChanged => _reasoningEffort != _saved.reasoningEffort;
  bool get _personaChanged => _persona != _saved.persona;
  bool get _executionModeChanged => _executionMode != _saved.executionMode;
  bool get _launcherUrlChanged =>
      _textChanged(_launcherUrl, _saved.launcherUrl);
  bool get _launcherTokenChanged =>
      _textChanged(_launcherToken, _saved.launcherToken);
  bool get _hostsChanged =>
      !setEquals(_cleartextKeyHosts, _saved.cleartextKeyHosts.toSet());
  bool get _accountStaged => !_sameSession(_account, _saved.accountSession);
  bool get _approximateLocationChanged =>
      _allowApproximateLocation != _saved.allowApproximateLocation;
  bool get _allowHostedChanged => _allowHosted != _saved.allowHosted;
  bool get _keepServerRunningChanged =>
      _keepServerRunning != _saved.keepServerRunning;
  bool get _observatoryExecutableChanged =>
      _textChanged(_observatoryExecutable, _saved.observatoryExecutable);
  bool get _observatoryWebUrlChanged =>
      _textChanged(_observatoryWebUrl, _saved.observatoryWebUrl);
  bool get _clientExecChanged =>
      _clientExecEnabled != _saved.clientExecEnabled ||
      _clientPermissionMode != _saved.clientPermissionMode ||
      _textChanged(_clientWorkspaceRoot, _saved.clientWorkspaceRoot) ||
      _textChanged(_clientAgentUrl, _saved.clientAgentUrl) ||
      _textChanged(_clientAgentToken, _saved.clientAgentToken);

  /// Which pages hold staged changes.
  Map<String, bool> get _changes => {
        SettingsCategory.general: _modelChanged ||
            _contextChanged ||
            _temperatureChanged ||
            _topKChanged ||
            _effortChanged ||
            _personaChanged ||
            _executionModeChanged ||
            _clientExecChanged,
        SettingsCategory.connection: _serverChanged ||
            _keyChanged ||
            _hostsChanged ||
            _launcherUrlChanged ||
            _launcherTokenChanged ||
            _chatTimeoutChanged ||
            _streamStallChanged,
        SettingsCategory.account: _accountStaged,
        SettingsCategory.privacy:
            _approximateLocationChanged || _allowHostedChanged,
        SettingsCategory.desktop: _keepServerRunningChanged,
        SettingsCategory.observatory:
            _observatoryExecutableChanged || _observatoryWebUrlChanged,
      };

  static const _pageNames = {
    SettingsCategory.general: 'General',
    SettingsCategory.connection: 'Connection',
    SettingsCategory.account: 'Account',
    SettingsCategory.privacy: 'Privacy',
    SettingsCategory.desktop: 'Desktop',
    SettingsCategory.observatory: 'Observatory',
  };

  List<String> get _changedPages => [
        for (final entry in _changes.entries)
          if (entry.value) _pageNames[entry.key]!,
      ];

  bool get _dirty => !_leaving && _changes.values.any((changed) => changed);

  /// A phone still pointing at its own loopback has not been connected yet.
  bool get _firstRun {
    final host = Uri.tryParse(_server.text.trim())?.host ?? '';
    return !LocalManager.canRunLocalTools &&
        (host.isEmpty || isLoopbackServerHost(host));
  }

  /// Plain HTTP to another device with a key typed: the key would cross the
  /// network unencrypted, so it is withheld unless this host is allowed.
  bool get _cleartextKeyAtRisk =>
      _key.text.trim().isNotEmpty &&
      CleartextKeyPolicy.isCleartextRemote(_server.text);

  /// The staged values as [Settings]. The theme is never staged.
  Settings _current() => Settings(
        serverUrl: _server.text.trim(),
        connectionProfiles: _saved.connectionProfiles,
        apiKey: _key.text,
        accountSession:
            _account?.matches(_server.text) == true ? _account : null,
        themeMode: _saved.themeMode,
        textScale: _saved.textScale,
        readingWidth: _saved.readingWidth,
        reduceMotion: _saved.reduceMotion,
        highContrast: _saved.highContrast,
        allowHosted: _allowHosted,
        contextSize: canonicalContextSize(_contextSize.text),
        temperature: _temperature,
        topK: _topK,
        chatTimeoutSeconds: normalizeChatTimeoutSeconds(_chatTimeoutStaged),
        streamStallSeconds: normalizeStreamStallSeconds(_streamStallStaged),
        reasoningEffort: _reasoningEffort,
        persona: _persona,
        executionMode: _executionMode,
        keepServerRunning: _keepServerRunning,
        allowApproximateLocation: _allowApproximateLocation,
        launcherUrl: _launcherUrl.text.trim(),
        launcherToken: _launcherToken.text,
        observatoryExecutable: _observatoryExecutable.text.trim(),
        observatoryWebUrl: _observatoryWebUrl.text.trim(),
        cleartextKeyHosts: _cleartextKeyHosts.toList()..sort(),
        model: _modelValue,
        clientExecEnabled: _clientExecEnabled,
        clientPermissionMode: _clientPermissionMode,
        clientWorkspaceRoot: _clientWorkspaceRoot.text.trim(),
        clientExecByOrigin: _saved.clientExecByOrigin,
        clientAgentUrl: _clientAgentUrl.text.trim().isEmpty
            ? Settings.defaultClientAgentUrl
            : _clientAgentUrl.text.trim(),
        clientAgentToken: _clientAgentToken.text,
      );

  /// For page code (extensions may not call the protected [setState]).
  void _update(VoidCallback change) => setState(change);

  /// A staged edit: it also clears a refused Save's reason.
  void _stage(VoidCallback change) {
    setState(() {
      change();
      _saveError = null;
    });
  }

  void _setHostAllowed(String host, bool allowed) => _stage(() {
        if (allowed) {
          _cleartextKeyHosts.add(host);
        } else {
          _cleartextKeyHosts.remove(host);
        }
      });

  void _contextEditedByHand() {
    _contextEdited = true;
    if (_contextNote != null) setState(() => _contextNote = null);
  }

  /// Blank is the default; otherwise what was typed, or null when it does
  /// not parse (that is refused on save).
  int? get _chatTimeoutStaged => _chatTimeout.text.trim().isEmpty
      ? chatTimeoutDefaultSeconds
      : parseSeconds(_chatTimeout.text);
  int? get _streamStallStaged => _streamStall.text.trim().isEmpty
      ? streamStallDefaultSeconds
      : parseSeconds(_streamStall.text);
  bool get _chatTimeoutChanged =>
      _chatTimeoutStaged != _saved.chatTimeoutSeconds;
  bool get _streamStallChanged =>
      _streamStallStaged != _saved.streamStallSeconds;

  void _contextFocusChanged() {
    if (!_contextFocus.hasFocus) _normalizeContextSize();
  }

  /// Leaving the exact entry clamps it into range, and says so.
  void _normalizeContextSize() {
    if (!_contextEdited || !mounted) return;
    final text = _contextSize.text.trim();
    final tokens = parseContextTokens(text);
    if (tokens == null) return;
    final clamped = clampContextTokens(tokens);
    _contextEdited = false;
    _setText(_contextSize, '$clamped');
    setState(() => _contextNote = clamped == tokens
        ? null
        : clamped == contextSizeMin
            ? 'Raised to $contextSizeMin, the smallest useful window.'
            : 'Lowered to ${contextSizeLabel(clamped)}, the most the '
                'runtime accepts.');
  }

  void _setContextPreset(int tokens) {
    _contextEdited = false;
    _setText(_contextSize, '$tokens');
    setState(() => _contextNote = null);
  }

  void _setTemperature(double? value) =>
      _stage(() => _temperature = normalizeTemperature(value));

  void _setTopK(int? value) => _stage(() => _topK = normalizeTopK(value));

  void _setReasoningEffort(String? value) =>
      _stage(() => _reasoningEffort = normalizeEffort(value));

  void _setPersona(String? value) =>
      _stage(() => _persona = normalizePersona(value));

  /// Staging agent mode asks first: it lets the agent change files and run
  /// commands. Cancel leaves the staged mode as it was.
  Future<void> _setExecutionMode(String? value) async {
    final mode = normalizeExecutionMode(value);
    if (mode == agentExecutionMode && _executionMode != mode) {
      final accepted = await confirmAgentExecutionMode(context);
      if (!accepted || !mounted) return;
    }
    _stage(() => _executionMode = mode);
  }

  void _discard() {
    // The key before the server: restoring the server probes at once, and
    // that probe must carry the saved key, not go without one.
    _setKeyFor(_saved.apiKey, _saved.serverUrl);
    _setText(_server, _saved.serverUrl);
    _setText(_model, _saved.model);
    _setText(_contextSize, _saved.contextSize);
    _setText(_chatTimeout, '${_saved.chatTimeoutSeconds}');
    _setText(_streamStall, '${_saved.streamStallSeconds}');
    _setText(_launcherUrl, _saved.launcherUrl);
    _setText(_launcherToken, _saved.launcherToken);
    _launcherBinding.bind(_originKey(_saved.launcherUrl));
    _setText(_observatoryExecutable, _saved.observatoryExecutable);
    _setText(_observatoryWebUrl, _saved.observatoryWebUrl);
    _setText(_clientWorkspaceRoot, _saved.clientWorkspaceRoot);
    _setText(_clientAgentUrl, _saved.clientAgentUrl);
    _setText(_clientAgentToken, _saved.clientAgentToken);
    setState(() {
      _allowHosted = _saved.allowHosted;
      _temperature = _saved.temperature;
      _topK = _saved.topK;
      _reasoningEffort = _saved.reasoningEffort;
      _persona = _saved.persona;
      _executionMode = _saved.executionMode;
      _keepServerRunning = _saved.keepServerRunning;
      _allowApproximateLocation = _saved.allowApproximateLocation;
      _cleartextKeyHosts = {..._saved.cleartextKeyHosts};
      _clientExecEnabled = _saved.clientExecEnabled;
      _clientPermissionMode = _saved.clientPermissionMode;
      _account = _saved.accountSession;
      _saveError = null;
      _contextNote = null;
      _contextEdited = false;
      _launcherOutcome = null;
    });
  }

  // -- Leaving ---------------------------------------------------------------

  Future<bool> _confirmDiscard() async {
    if (!_dirty || !mounted) return true;
    final pages = _changedPages;
    final where = pages.length <= 1
        ? pages.join()
        : '${pages.sublist(0, pages.length - 1).join(', ')} and ${pages.last}';
    final discard = await showDialog<bool>(
      context: context,
      builder: (context) => AlertDialog(
        title: const Text('Discard unsaved settings?'),
        content: Text(where.isEmpty
            ? 'Your changes have not been saved.'
            : 'Changes in $where have not been saved.'),
        actions: [
          TextButton(
            onPressed: () => Navigator.of(context).pop(false),
            child: const Text('Keep editing'),
          ),
          FilledButton(
            onPressed: () => Navigator.of(context).pop(true),
            child: const Text('Discard changes'),
          ),
        ],
      ),
    );
    return discard == true;
  }

  /// The guard an app shell runs before switching away. A discard really
  /// discards, since a shell may keep this screen alive.
  Future<bool> _leaveGuard() async {
    if (!mounted) return true;
    if (!await _confirmDiscard()) return false;
    if (mounted) {
      _forgetBootstrapSecret();
      _discard();
    }
    return true;
  }

  Future<void> _leaveSettings() async {
    if (!await _confirmDiscard() || !mounted) return;
    _forgetBootstrapSecret();
    setState(() => _leaving = true);
    final popped = await Navigator.of(context).maybePop();
    if (!popped && mounted) {
      // Nowhere to go back to: the person still chose to discard.
      setState(() => _leaving = false);
      _discard();
    }
  }

  bool get _canNavigate =>
      ShellScope.maybeOf(context) != null || widget.onNavigate != null;

  Future<void> _navigate(WorkspaceDestination destination) async {
    if (!await _confirmDiscard() || !mounted) return;
    _forgetBootstrapSecret();
    final shell = ShellScope.maybeOf(context);
    if (shell != null) {
      // Already confirmed: the shell's own guard must not ask again.
      _discard();
      shell.navigate(destination);
    } else {
      widget.onNavigate?.call(destination);
    }
  }

  // -- Network actions -------------------------------------------------------

  bool get _isPublicHosting =>
      _capabilities?.publicHosting == true || _whoami?.publicHosting == true;

  bool get _isAccountAuthMode =>
      (_capabilities?.authMode ?? _whoami?.authMode ?? '') == 'account';

  /// Whether agent mode is offered: the server takes it from a developer or
  /// administrator only (`host_tools`). Unknown means offered.
  bool get _agentModeAllowed => agentModeAllowedFor(
        whoami: _whoami,
        capabilities: _capabilities,
      );

  bool get _isHostAdminFalse {
    final who = _whoami;
    if (who != null) return !who.allowedFeatures.hostAdmin;
    final caps = _capabilities;
    if (caps != null && (caps.role.isNotEmpty || caps.publicHosting)) {
      return !caps.allowedFeatures.hostAdmin;
    }
    return false;
  }

  Future<void> _probeServerPolicy() async {
    final epoch = ++_capabilitiesEpoch;
    final server = _server.text;
    // Never the key of another server: see [_keyBinding].
    final key = _keyFor(server);
    final account = _account?.matches(server) == true ? _account : null;
    final caps = await widget.connection.capabilities(server, key, account);
    WhoamiInfo? who;
    if (account != null || key.trim().isNotEmpty) {
      who = await widget.connection.whoami(server, key, account);
    }
    if (!mounted || epoch != _capabilitiesEpoch || _server.text != server) {
      return;
    }
    setState(() {
      _capabilities = caps;
      _whoami = who;
      if (caps?.publicHosting == true) {
        _forgetBootstrapSecret();
      }
    });
  }

  Future<void> _checkCompanion() async {
    setState(() => _checkingCompanion = true);
    final health = await LocalManager.checkClientAgent(
      companionUrl: _clientAgentUrl.text.trim(),
      token: _clientAgentToken.text,
      workspaceRoot: _clientWorkspaceRoot.text.trim(),
    );
    if (!mounted) return;
    setState(() {
      _checkingCompanion = false;
      _companionHealth = health;
    });
  }

  Future<void> _pickClientPermissionMode() async {
    final state = PermissionMode(
      mode: _clientPermissionMode,
      label: _clientPermissionMode,
      blurb: modeBlurbs[_clientPermissionMode] ?? '',
      canBypass: true,
      modes: [
        for (final name in permissionModes)
          PermissionModeOption(
            name: name,
            label: name,
            blurb: modeBlurbs[name] ?? '',
          ),
      ],
    );
    final picked = await showDialog<String>(
      context: context,
      builder: (_) => PermissionModeDialog(state: state),
    );
    if (picked == null || !mounted || picked == _clientPermissionMode) return;
    final ok = await confirmModeChange(
      context,
      from: _clientPermissionMode,
      to: picked,
      host: 'this PC',
    );
    if (!ok || !mounted) return;
    _stage(() => _clientPermissionMode = picked);
  }

  void _rememberModels(
      String server, ModelCatalog catalog, ModelRouting routing) {
    _models = ModelChoices(catalog.ids, routing);
    _modelsServer = server.trim();
  }

  /// `GET /v1/models` and the routing document for the staged server, with
  /// this screen's staged plain-HTTP choice for that host.
  Future<(ModelCatalog, ModelRouting)> _probe(String server, String key) {
    final account = _account?.matches(server) == true ? _account : null;
    return _keyPolicy.run(server, () async {
      final catalog = await widget.connection.testServer(server, key, account);
      final status =
          await widget.connection.routingStatus(server, key, account);
      return (catalog, ModelRouting.of(status, origins: catalog.origins));
    });
  }

  Future<void> _testConnection() async {
    final server = _server.text;
    setState(() {
      _connection = null;
      // An explicit test is the first use of a key bound nowhere yet: it
      // binds the key to the address on screen. A key bound to another
      // server stays held back.
      if (_keyUnbound) _keyBinding.bind(_originKey(server));
    });
    ConnectionDiagnosis diagnosis;
    try {
      final (catalog, routing) = await _probe(server, _keyFor(server));
      if (mounted) _rememberModels(server, catalog, routing);
      diagnosis = diagnoseReachable(server,
          modelCount: catalog.ids.length,
          routing: routing,
          models: catalog.ids);
    } catch (error) {
      diagnosis = diagnoseConnectionError(error, server);
    }
    // A result for an address that has since been edited would mislead.
    if (!mounted || _server.text != server) return;
    setState(() => _connection = diagnosis);
    unawaited(_probeServerPolicy());
  }

  Future<ModelChoices> _loadModelChoices() async {
    final server = _server.text;
    final (catalog, routing) = await _probe(server, _keyFor(server));
    if (mounted && _server.text == server) {
      _rememberModels(server, catalog, routing);
    }
    return ModelChoices(catalog.ids, routing);
  }

  Future<void> _pickModel() async {
    final cached = _modelsServer == _server.text.trim() ? _models : null;
    final picked = await showModelPicker(context,
        current: _modelValue, cached: cached, load: _loadModelChoices);
    if (picked == null || !mounted) return;
    _setText(_model, picked);
  }

  Future<void> _testLauncher() async {
    final launcherUrl = _launcherUrl.text;
    final settings = _current();
    final error = settings.launcherConfigurationError;
    if (!settings.hasHostLauncher || error != null) {
      setState(() => _launcherOutcome = ActionOutcome(
          StatusKind.warn, error ?? 'Enter the host launcher URL first.'));
      return;
    }
    if (_launcherTokenHeldBack) {
      // The saved token goes only to the launcher it was saved with.
      final there = _hostOr(_launcherUrl.text, 'this launcher');
      setState(() => _launcherOutcome = ActionOutcome(
            StatusKind.warn,
            'The launcher token was entered for $_launcherTokenHeldFor, '
            'so nothing was sent to $there.',
            detail: 'If it is the token for $there too, choose "Use this '
                'token for $there". For a different token, clear this one '
                'and enter the other, or paste it over the whole field.',
          ));
      return;
    }
    setState(() {
      _launcherOutcome = null;
      // An explicit test is the first use of a token bound nowhere yet.
      final here = _originKey(_launcherUrl.text);
      if (_launcherBinding.originsAt(here).isEmpty) {
        _launcherBinding.bind(here);
      }
    });
    ActionOutcome outcome;
    try {
      final status = await widget.connection.launcherStatus(
          settings.effectiveLauncherUrl, settings.launcherToken);
      if (status.serverState == 'foreign_listener') {
        outcome = const ActionOutcome(
            StatusKind.warn,
            'The launcher answered, but another service holds '
            'the main server port.');
      } else if (status.ok) {
        outcome = ActionOutcome.ok('The launcher is ready; the main server is '
            '${status.serverRunning ? 'running' : 'stopped'}.');
      } else {
        outcome = const ActionOutcome(
            StatusKind.warn, 'The launcher did not report ready.');
      }
    } on SonderException catch (e) {
      outcome = ActionOutcome.failed(e.message);
    } catch (_) {
      outcome = const ActionOutcome.failed('The launcher check failed.');
    }
    if (!mounted || _launcherUrl.text != launcherUrl) return;
    setState(() => _launcherOutcome = outcome);
  }

  Future<void> _login() => _accountAction(register: false);

  Future<void> _register() => _accountAction(register: true);

  Future<void> _accountAction({required bool register}) async {
    if (_account != null) {
      setState(() => _accountOutcome = const ActionOutcome(
          StatusKind.warn,
          'Sign out or explicitly forget the current session before '
          'switching accounts.'));
      return;
    }
    final server = _server.text;
    final key = _keyFor(server);
    // Held here: once this screen is gone its widget must not be read.
    final connection = widget.connection;
    // Read before any await: the form can be edited while a request runs.
    final username = _username.text;
    final password = _password.text;
    final generation = _accountGeneration;
    // A reply belongs to the server it was asked of. Once the server (or
    // the identity) changed, it must not sign this screen in, or explain
    // itself under another address.
    bool current() =>
        mounted && _accountGeneration == generation && _server.text == server;
    setState(() {
      _signInBusy = true;
      _accountOutcome = null;
    });
    try {
      final loginOrigin = serverOrigin(server);
      if (register) {
        if (_isPublicHosting) {
          final hintError = validatePublicHostingPassword(
            password,
            username: username,
          );
          if (hintError != null) {
            setState(() => _accountOutcome = ActionOutcome.failed(hintError));
            return;
          }
        }
        final secret =
            !_isPublicHosting && _needsBootstrap ? _bootstrapSecret.text : null;
        String message;
        try {
          message = await widget.connection.register(
            server,
            key,
            username,
            password,
            bootstrapSecret: secret,
          );
        } finally {
          // Used once, whatever the outcome.
          if (secret != null) _bootstrapSecret.clear();
        }
        if (!current()) return;
        TextInput.finishAutofillContext();
        setState(() {
          _needsBootstrap = false;
          _accountOutcome = ActionOutcome.ok(message);
        });
      } else {
        final token = await connection.login(server, key, username, password);
        if (!mounted) {
          // Nobody is left to keep this session: ask the server to end it
          // rather than leave a live token no one holds.
          unawaited(_revokeQuietly(connection, token, loginOrigin, key));
          return;
        }
        if (!current()) {
          // The session is for a server no longer on screen: do not keep
          // it, and ask that server to end it.
          _password.clear();
          unawaited(_revokeQuietly(connection, token, loginOrigin, key));
          setState(() => _accountOutcome = ActionOutcome(
                StatusKind.warn,
                'Signed in to $loginOrigin, but the server changed '
                'meanwhile, so that session was not kept.',
                detail: 'Sign in again on the server you want.',
              ));
          return;
        }
        AccountSession session;
        try {
          session = AccountSession(token: token, origin: loginOrigin);
        } on ArgumentError {
          _password.clear();
          setState(() => _accountOutcome = const ActionOutcome.failed(
              'The server did not return a usable session.'));
          return;
        }
        TextInput.finishAutofillContext();
        _password.clear();
        await _adoptSession(session, username);
      }
    } on BootstrapSecretRequired {
      if (!current()) return;
      if (_isPublicHosting) {
        setState(() {
          _needsBootstrap = false;
          _accountOutcome = const ActionOutcome.failed(
              'Public registration does not accept a bootstrap secret.');
        });
        return;
      }
      setState(() {
        _needsBootstrap = true;
        _accountOutcome = const ActionOutcome(
          StatusKind.warn,
          'The first administrator needs the SONDER_BOOTSTRAP_SECRET value '
          "set in the server's environment. The server does not display it.",
          detail: 'Enter it as the bootstrap secret and register again. It '
              'is used once and never saved.',
        );
      });
    } on SonderException catch (e) {
      if (!current()) return;
      final diagnosis = diagnoseConnectionError(e, server);
      final explained = diagnosis.state == ServerReachability.refused ||
          diagnosis.state == ServerReachability.rateLimited;
      setState(() {
        if (explained) _connection = diagnosis;
        _accountOutcome = ActionOutcome.failed(
            explained ? diagnosis.title : e.message,
            detail: explained && diagnosis.detail.isNotEmpty
                ? diagnosis.detail
                : null);
      });
    } on ArgumentError {
      if (!current()) return;
      setState(() => _accountOutcome = const ActionOutcome.failed(
          'Sign-in needs an https:// server URL off this device.'));
    } catch (_) {
      if (!current()) return;
      setState(() => _accountOutcome = const ActionOutcome.failed(
          'Account request could not be completed.'));
    } finally {
      if (mounted) setState(() => _signInBusy = false);
    }
  }

  /// Best effort: ends a session this screen decided not to keep. A failure
  /// changes nothing here; the token is dropped either way. Static, so it
  /// also runs after the screen is gone.
  static Future<void> _revokeQuietly(SettingsConnection connection,
      String token, String origin, String key) async {
    try {
      await connection.logout(key, AccountSession(token: token, origin: origin));
    } catch (_) {}
  }

  /// A fresh sign-in as [username]. When it belongs to the saved server it
  /// is stored at once, in the secure store and bound to its exact origin
  /// ([Settings.storeAccountSession]), and handed to the app: no second
  /// Save. A sign-in to a server URL that is not saved yet stays staged, and
  /// Save stores both together.
  Future<void> _adoptSession(AccountSession session, String username) async {
    final origin = session.origin;
    final user = username.trim();
    _signedInUser = user.isEmpty ? null : user;
    _signedInToken = session.token;
    SettingsSaveResult? stored;
    if (session.matches(_saved.serverUrl)) {
      try {
        stored = await Settings.storeAccountSession(session,
            serverUrl: _saved.serverUrl);
      } on StateError {
        stored = null;
      }
    }
    if (!mounted) return;
    final result = stored;
    if (result == null) {
      setState(() {
        _accountGeneration++;
        _account = session;
        _newApiKey = null;
        _apiKeyIds = const <String>[];
        _apiOutcome = null;
        _swarmOutcome = null;
        _accountOutcome = ActionOutcome.ok('Signed in to $origin.',
            detail: 'Save to keep this session with the new server URL.');
      });
      unawaited(_probeServerPolicy());
      return;
    }
    setState(() {
      _accountGeneration++;
      _account = session;
      _newApiKey = null;
      _apiKeyIds = const <String>[];
      _apiOutcome = null;
      _swarmOutcome = null;
      _saved = _saved.copyWith(accountSession: session);
      _accountOutcome = result.blocked
          ? ActionOutcome(StatusKind.warn,
              'Signed in to $origin, but the session was not stored.',
              detail: 'Your saved preferences could not be loaded, so '
                  'nothing is written over them. The session lasts until '
                  'the app closes.')
          : result.credentialsStored
          ? ActionOutcome.ok('Signed in to $origin.',
              detail: 'The session is stored in the system keyring.')
          : result.memoryOnly
              ? ActionOutcome.ok('Signed in to $origin.',
                  detail: 'The browser keeps the session in memory until '
                      'the page reloads.')
              : ActionOutcome(StatusKind.warn,
                  'Signed in to $origin, but the system keyring is unavailable.',
                  detail: 'The session lasts until the app closes.');
    });
    widget.onChanged(_saved.copyWith());
    unawaited(_probeServerPolicy());
  }

  void _dropSession() {
    _accountGeneration++;
    _account = null;
    _signedInUser = null;
    _signedInToken = null;
    _newApiKey = null;
    _apiKeyIds = const <String>[];
    _apiOutcome = null;
    _swarmOutcome = null;
    _whoami = null;
    _password.clear();
    _saved = _saved.copyWith(withoutAccountSession: true);
    unawaited(_probeServerPolicy());
  }

  Future<void> _signOut() async {
    final account = _account;
    if (account == null || !account.matches(_server.text)) return;
    setState(() {
      _sessionBusy = true;
      _accountOutcome = null;
    });
    try {
      await widget.connection.logout(_keyFor(_server.text), account);
      await Settings.clearAccountSession();
      if (!mounted) return;
      setState(() {
        _dropSession();
        _accountOutcome = const ActionOutcome.ok('Signed out.',
            detail: 'The server revoked this session.');
      });
      widget.onChanged(_saved.copyWith());
    } catch (_) {
      if (!mounted) return;
      setState(() => _accountOutcome =
          const ActionOutcome.failed('Revocation not confirmed.',
              detail: 'Retry Sign out, or explicitly Forget local session. The '
                  'session is kept for the retry.'));
    } finally {
      if (mounted) setState(() => _sessionBusy = false);
    }
  }

  Future<void> _forgetSession() async {
    setState(() {
      _sessionBusy = true;
      _accountOutcome = null;
    });
    try {
      await Settings.clearAccountSession();
      if (!mounted) return;
      setState(() {
        _dropSession();
        _accountOutcome = const ActionOutcome.ok(
            'Account session forgotten locally.',
            detail: 'Server revocation was not requested.');
      });
      widget.onChanged(_saved.copyWith());
    } catch (_) {
      if (!mounted) return;
      setState(() => _accountOutcome = const ActionOutcome.failed(
          'Could not remove the account session securely.'));
    } finally {
      if (mounted) setState(() => _sessionBusy = false);
    }
  }

  // -- Save, theme -----------------------------------------------------------

  Future<void> _save(CategoryNavigator? pages) async {
    void refuse(String message, {String? page}) {
      setState(() => _saveError = message);
      if (page != null && pages != null && pages.selectedId != page) {
        pages.select(page);
      }
    }

    if (Settings.loadFailed) {
      refuse(Settings.saveBlockedMessage);
      return;
    }
    final account = _account;
    if (account != null && !account.matches(_server.text)) {
      refuse('Sign out on the account server, or forget the local session, '
          'before switching servers.');
      return;
    }
    if (_keyHeldBack) {
      // One key, one server: it is never stored beside a server it was not
      // entered or confirmed for.
      final here = _hostOr(_server.text, 'this server');
      refuse(
          'The API key was entered for $_keyHeldFor, not this server. To '
          'save, choose "Use this key for $here", or clear it and enter a '
          'different one, or paste a key over the whole field.',
          page: SettingsCategory.connection);
      return;
    }
    if (_launcherTokenHeldBack) {
      // The same for the launcher token and the launcher it was saved with.
      final here = _hostOr(_launcherUrl.text, 'this launcher');
      refuse(
          'The host launcher token was entered for $_launcherTokenHeldFor, '
          'not this launcher. To save, choose "Use this token for $here", '
          'or clear it and enter a different one, or paste a token over '
          'the whole field.',
          page: SettingsCategory.connection);
      return;
    }
    final contextError = contextSizeError(_contextSize.text);
    if (contextError != null) {
      refuse('Context size: $contextError', page: SettingsCategory.general);
      return;
    }
    final timeoutError = chatTimeoutError(_chatTimeout.text);
    if (timeoutError != null) {
      refuse('Chat timeout: $timeoutError', page: SettingsCategory.connection);
      return;
    }
    final stallError = streamStallError(_streamStall.text);
    if (stallError != null) {
      refuse('Stream stall timeout: $stallError',
          page: SettingsCategory.connection);
      return;
    }
    final s = _current();
    final launcherError = s.launcherConfigurationError;
    if (launcherError != null) {
      setState(() =>
          _launcherOutcome = ActionOutcome(StatusKind.warn, launcherError));
      refuse(launcherError, page: SettingsCategory.connection);
      return;
    }
    final observatoryError = s.observatoryConfigurationError;
    if (observatoryError != null) {
      refuse(observatoryError, page: SettingsCategory.observatory);
      return;
    }
    // A blank field explicitly replaces a credential that was saved. Do not
    // leave an old keychain value usable.
    SettingsSaveResult result;
    try {
      if (_saved.apiKey.trim().isNotEmpty && s.apiKey.trim().isEmpty) {
        await Settings.clearApiKey();
      }
      if (_saved.launcherToken.trim().isNotEmpty &&
          s.launcherToken.trim().isEmpty) {
        await Settings.clearLauncherToken();
      }
      if (_saved.clientAgentToken.trim().isNotEmpty &&
          s.clientAgentToken.trim().isEmpty) {
        await Settings.clearClientAgentToken();
      }
      result = await s.save();
    } catch (_) {
      if (!mounted) return;
      setState(() {
        _keyringWarning = 'System keyring unavailable: a removed key could '
            'not be deleted, so nothing was saved. Try again once the '
            'keyring works.';
        _saveError = 'Nothing was saved: the system keyring is unavailable.';
      });
      return;
    }
    if (result.blocked) {
      if (mounted) setState(() => _saveError = Settings.saveBlockedMessage);
      return;
    }
    // A connection check still running restores the policy just saved.
    _keyPolicy.saved(s.cleartextKeyHosts);
    if (!mounted) return;
    // Saving is what binds: each secret now belongs with what it was saved
    // beside.
    _keyBinding.bind(_originKey(s.serverUrl), secret: s.apiKey);
    _launcherBinding.bind(_originKey(s.launcherUrl), secret: s.launcherToken);
    widget.onChanged(s);
    if (parseContextTokens(_contextSize.text) != null) {
      _setText(_contextSize, s.contextSize);
    }
    _setText(_chatTimeout, '${s.chatTimeoutSeconds}');
    _setText(_streamStall, '${s.streamStallSeconds}');
    setState(() {
      _saved = s.copyWith();
      _keyringWarning = result.warning;
      _saveError = null;
      _contextNote = null;
      _contextEdited = false;
    });
    showSonderToast(
      context,
      result.warning == null
          ? 'Settings saved'
          : 'Settings saved; keys kept in memory only',
      kind: result.warning == null ? StatusKind.ok : StatusKind.warn,
    );
  }

  /// The theme applies and persists at once: it carries no credential, so
  /// it never waits for Save.
  Future<void> _setTheme(String mode) async {
    if (mode == _saved.themeMode) return;
    setState(() => _saved = _saved.copyWith(themeMode: mode));
    widget.onChanged(_saved.copyWith());
    try {
      await Settings.saveThemeMode(mode);
    } catch (_) {
      if (mounted) {
        showSonderToast(context, "The theme changed but couldn't be saved.",
            kind: StatusKind.warn);
      }
    }
  }

  Future<void> _setTextScale(double scale) async {
    final normalized = Settings.normalizeTextScale(scale);
    if (normalized == _saved.textScale) return;
    setState(() => _saved = _saved.copyWith(textScale: normalized));
    widget.onChanged(_saved.copyWith());
    try {
      await Settings.saveTextScale(normalized);
    } catch (_) {
      if (mounted) {
        showSonderToast(
            context, "Text size changed but couldn't be saved.",
            kind: StatusKind.warn);
      }
    }
  }

  /// Applies and persists at once, like the theme and the text size.
  Future<void> _setReadingWidth(String width) async {
    final normalized = Settings.normalizeReadingWidth(width);
    if (normalized == _saved.readingWidth) return;
    setState(() => _saved = _saved.copyWith(readingWidth: normalized));
    widget.onChanged(_saved.copyWith());
    try {
      await Settings.saveReadingWidth(normalized);
    } catch (_) {
      if (mounted) {
        showSonderToast(
            context, "Reading width changed but couldn't be saved.",
            kind: StatusKind.warn);
      }
    }
  }

  Future<void> _setHighContrast(String mode) async {
    final normalized = Settings.normalizeAccessibilityMode(mode);
    if (normalized == _saved.highContrast) return;
    setState(() => _saved = _saved.copyWith(highContrast: normalized));
    widget.onChanged(_saved.copyWith());
    try {
      await Settings.saveHighContrast(normalized);
    } catch (_) {
      if (mounted) {
        showSonderToast(
            context, "High contrast changed but couldn't be saved.",
            kind: StatusKind.warn);
      }
    }
  }

  Future<void> _setReduceMotion(String mode) async {
    final normalized = Settings.normalizeAccessibilityMode(mode);
    if (normalized == _saved.reduceMotion) return;
    setState(() => _saved = _saved.copyWith(reduceMotion: normalized));
    widget.onChanged(_saved.copyWith());
    try {
      await Settings.saveReduceMotion(normalized);
    } catch (_) {
      if (mounted) {
        showSonderToast(
            context, "Reduce motion changed but couldn't be saved.",
            kind: StatusKind.warn);
      }
    }
  }

  /// The profile whose address is the staged one. Spellings of the same
  /// address match (a trailing slash, letter case of the host).
  ConnectionProfile? _matchingConnectionProfile() {
    final current = normalizedServerUrl(_server.text);
    if (current.isEmpty) return null;
    for (final profile in _saved.connectionProfiles) {
      if (normalizedServerUrl(profile.url) == current) return profile;
    }
    return null;
  }

  /// Stages a profile's URL. Nothing else moves: the API key is not part of
  /// a profile, and [_keyFor] holds it back from the new origin.
  void _selectConnectionProfile(String? name) {
    if (name == null) return;
    for (final profile in _saved.connectionProfiles) {
      if (profile.name == name) {
        _setText(_server, profile.url);
        return;
      }
    }
  }

  Future<void> _persistConnectionProfiles(
    List<ConnectionProfile> profiles, {
    required String savedToast,
  }) async {
    if (Settings.loadFailed) {
      setState(() => _profileNote = Settings.saveBlockedMessage);
      return;
    }
    final normalized = normalizeConnectionProfiles(profiles);
    setState(() {
      _saved = _saved.copyWith(connectionProfiles: normalized);
      _profileNote = null;
    });
    widget.onChanged(_saved.copyWith());
    try {
      await Settings.saveConnectionProfiles(normalized);
      if (mounted) showSonderToast(context, savedToast);
    } catch (_) {
      if (mounted) {
        showSonderToast(
          context,
          'Could not save connection profiles.',
          kind: StatusKind.warn,
        );
      }
    }
  }

  Future<bool> _confirmProfileChange({
    required String title,
    required String body,
    required String action,
    required Key confirmKey,
  }) async {
    final confirmed = await showDialog<bool>(
      context: context,
      builder: (context) => AlertDialog(
        title: Text(title),
        content: Text(body),
        actions: [
          TextButton(
            onPressed: () => Navigator.of(context).pop(false),
            child: const Text('Cancel'),
          ),
          FilledButton(
            key: confirmKey,
            onPressed: () => Navigator.of(context).pop(true),
            child: Text(action),
          ),
        ],
      ),
    );
    return confirmed == true;
  }

  Future<void> _promptSaveConnectionProfile() async {
    final url = _server.text.trim();
    if (url.isEmpty) return;
    final urlError = connectionProfileUrlError(url);
    if (urlError != null) {
      setState(() => _profileNote = urlError);
      return;
    }
    setState(() => _profileNote = null);
    final existing = _matchingConnectionProfile();
    final name = await showDialog<String>(
      context: context,
      builder: (context) => _SaveProfileDialog(
        url: url,
        initialName: existing?.name ?? '',
      ),
    );
    if (name == null || name.isEmpty || !mounted) return;
    ConnectionProfile? sameName;
    for (final profile in _saved.connectionProfiles) {
      if (profile.name.toLowerCase() == name.toLowerCase()) sameName = profile;
    }
    if (sameName == null &&
        _saved.connectionProfiles.length >= maxConnectionProfiles) {
      setState(() => _profileNote =
          'You already have $maxConnectionProfiles profiles, the most the '
          'app keeps. Delete one, then save "$name".');
      return;
    }
    if (sameName != null &&
        normalizedServerUrl(sameName.url) != normalizedServerUrl(url)) {
      final replace = await _confirmProfileChange(
        title: 'Replace profile ${sameName.name}?',
        body: '${sameName.name} currently opens ${sameName.url}. Replacing '
            'it points the profile at $url instead.',
        action: 'Replace',
        confirmKey: const Key('settings-profile-replace-confirm'),
      );
      if (!replace || !mounted) return;
    }
    final updated = [
      ..._saved.connectionProfiles,
      ConnectionProfile(name: name, url: url),
    ];
    await _persistConnectionProfiles(updated, savedToast: 'Saved profile $name');
  }

  Future<void> _deleteConnectionProfile(ConnectionProfile profile) async {
    final delete = await _confirmProfileChange(
      title: 'Delete profile ${profile.name}?',
      body: 'The profile for ${profile.url} is removed from this device. '
          'The server, its API key and any account session are not touched.',
      action: 'Delete profile',
      confirmKey: const Key('settings-profile-delete-confirm'),
    );
    if (!delete || !mounted) return;
    final updated = _saved.connectionProfiles
        .where((p) => p.name.toLowerCase() != profile.name.toLowerCase())
        .toList(growable: false);
    await _persistConnectionProfiles(
      updated,
      savedToast: 'Removed profile ${profile.name}',
    );
  }

  Future<void> _copyServerSetting(String setting) async {
    await Clipboard.setData(ClipboardData(text: setting));
    if (mounted) showSonderToast(context, 'Copied $setting');
  }

  // -- Layout ----------------------------------------------------------------

  /// "Open Runtime", where navigation exists (a shell, or the old routes).
  Widget? _runtimeLink(String label) {
    if (!_canNavigate) return null;
    return TextButton(
      onPressed: () => _navigate(WorkspaceDestination.runtime),
      child: Text(label),
    );
  }

  List<SonderCategory> _categories() {
    final changes = _changes;
    Widget? unsaved(String id) => changes[id] == true
        ? const ModifiedDot(
            tooltip: 'Unsaved changes', semanticLabel: 'unsaved changes')
        : null;
    final account = _account;
    return [
      SonderCategory(
        id: SettingsCategory.general,
        label: 'General',
        icon: Icons.tune,
        description: 'Default model and context size.',
        keywords: const ['model', 'route', 'context', 'tokens', 'window'],
        badge: unsaved(SettingsCategory.general),
        builder: _generalPage,
      ),
      SonderCategory(
        id: SettingsCategory.connection,
        label: 'Connection',
        icon: Icons.lan_outlined,
        description: 'Server, API key and host launcher.',
        keywords: const [
          'server',
          'url',
          'api key',
          'https',
          'http',
          'launcher',
          'token',
          'test',
          'keyring',
        ],
        badge: unsaved(SettingsCategory.connection),
        builder: _connectionPage,
      ),
      SonderCategory(
        id: SettingsCategory.account,
        label: 'Account',
        icon: Icons.person_outline,
        description: account == null
            ? 'Sign in to this server.'
            : 'Signed in to ${Uri.tryParse(account.origin)?.host ?? account.origin}.',
        keywords: const [
          'login',
          'sign in',
          'sign out',
          'register',
          'username',
          'password',
          'session',
          'bootstrap',
        ],
        badge: unsaved(SettingsCategory.account),
        builder: _accountPage,
      ),
      SonderCategory(
        id: SettingsCategory.appearance,
        label: 'Appearance',
        icon: Icons.palette_outlined,
        description: 'Light, dark or system theme.',
        keywords: const ['theme', 'dark', 'light', 'system', 'colour'],
        builder: _appearancePage,
      ),
      SonderCategory(
        id: SettingsCategory.privacy,
        label: 'Privacy',
        icon: Icons.shield_outlined,
        description: LocalManager.canRunLocalTools
            ? 'Location, cloud tiers and stored keys.'
            : 'Location and stored keys.',
        keywords: const ['location', 'ip', 'cloud', 'hosted', 'keyring'],
        badge: unsaved(SettingsCategory.privacy),
        builder: _privacyPage,
      ),
      if (LocalManager.canRunLocalTools && !_isHostAdminFalse)
        SonderCategory(
          id: SettingsCategory.desktop,
          label: 'Desktop',
          icon: Icons.desktop_windows_outlined,
          description: 'The server this app starts.',
          keywords: const ['local server', 'background', 'headless'],
          badge: unsaved(SettingsCategory.desktop),
          builder: _desktopPage,
        ),
      if (!_isHostAdminFalse)
        SonderCategory(
          id: SettingsCategory.observatory,
          label: 'Observatory',
          icon: Icons.insights_outlined,
          description: 'Where Runtime opens the Observatory.',
          keywords: const ['executable', 'web url', 'path', 'cors'],
          badge: unsaved(SettingsCategory.observatory),
          builder: _observatoryPage,
        ),
      SonderCategory(
        id: SettingsCategory.about,
        label: 'About',
        icon: Icons.info_outline,
        description: 'Version and server.',
        keywords: const ['version', 'build', 'platform'],
        builder: _aboutPage,
      ),
    ];
  }

  @override
  Widget build(BuildContext context) {
    final shell = ShellScope.maybeOf(context);
    final Widget? leading;
    double? leadingWidth;
    final List<Widget> actions;
    if (shell != null) {
      // The shell's sidebar or drawer owns navigation.
      leading = shell.sidebarVisible
          ? null
          : IconButton(
              tooltip: 'Open navigation',
              icon: const Icon(Icons.menu),
              onPressed: shell.openNavigation,
            );
      actions = const [];
    } else {
      // One return control (plan P2-11), at the leading edge so its tooltip
      // never collides with the window's own Close tooltip.
      leading = Padding(
        padding: const EdgeInsets.only(left: SonderSpace.sm),
        child: Tooltip(
          message: 'Back to chat',
          child: TextButton.icon(
            onPressed: _leaveSettings,
            icon: const Icon(Icons.arrow_back, size: 20),
            label: const Text('Chat'),
          ),
        ),
      );
      leadingWidth = 104;
      actions = [
        if (widget.onNavigate != null)
          WorkspaceMenu(
              current: WorkspaceDestination.settings, onSelected: _navigate),
      ];
    }
    final dirty = _dirty;
    return ShellLeaveGuard(
        canLeave: _leaveGuard,
        child: CategoryScaffold(
          key: ValueKey('settings-sections-$_sectionEpoch'),
          title: 'Settings',
          categories: _categories(),
          initialId: _initialCategory,
          leading: leading,
          leadingWidth: leadingWidth,
          actions: actions,
          searchHint: 'Search settings',
          contentMaxWidth: _contentWidth,
          navigationKey: const Key('settings-categories'),
          bottomBar: Builder(
            builder: (context) {
              final pages = CategoryNavigator.maybeOf(context);
              return UnsavedChangesBar(
                visible: dirty,
                where: _changedPages,
                error: _saveError,
                contentMaxWidth: _contentWidth,
                onDiscard: _discard,
                onSave: () => _save(pages),
              );
            },
          ),
        ));
  }
}

/// Which origins a staged secret (the API key, the host launcher token) is
/// held to, so that it is never sent anywhere else without the person's
/// word.
///
/// The model is a record per secret, not one current binding: every secret
/// that was ever bound ([bind]: on load, Save, an explicit test or an
/// explicit confirmation) keeps the origin it was bound to, and binding
/// another secret changes nothing about the earlier ones.
///
/// The staged text is held to the origin of every bound secret it comes
/// from, and the rule for that set is a union: nothing ever picks one
/// secret over another. The text may go to an origin only when that is
/// the one origin in the set ([belongsTo]); text that involves secrets of
/// two origins is held back from both. The text comes from:
///
/// 1. Itself and nothing else, when it is exactly a bound secret: [bind]
///    spoke for that exact text.
/// 2. Every bound secret it contains whole, however the field got to it:
///    typed, pasted, undone, redone, or put there in one step by an input
///    method.
/// 3. When it was made by editing held text in place: every secret the
///    text it was edited from came from, and every bound secret it still
///    shares at least half of (as one run of characters, anywhere). Such
///    a text is recorded with its secrets, and comes from them again
///    whenever the field returns to it.
///
/// Anything else was entered from scratch and is bound nowhere.
///
/// So editing never releases. Text stops being held only through [bind]
/// (the confirmation, for that exact text), or by the field being emptied
/// or wholly replaced and then holding text that is none of the above.
///
/// A paste over the whole field is the one way to enter a bound secret
/// anew: a deliberate act that no undo can produce. It changes nothing
/// about what the text comes from. It only lets the pasted text count as
/// bound nowhere for the one origin that was on screen when it was pasted
/// ([originsAt]), so that an explicit test or Save there can bind it. The
/// As soon as the address field leaves that origin, the screen calls
/// [leftOrigin], forgetting the paste for good so the text is held to what
/// it comes from again: a paste never speaks for a second origin, nor for
/// the first one after the person has been elsewhere. [originsAt] itself is
/// a pure query with no side effects.
///
/// One allowance, for a recorded text that is shorter than half of every
/// bound secret (the first letters left after deleting the rest): it is
/// not held when it is reached by a single character typed into, or
/// deleted from, text bound nowhere or an emptied field. A new key that
/// starts like the old one would otherwise be held from its first
/// character on. A text freed this way is shorter than half of any
/// secret, and the same text arriving in one step (an undo or a redo) is
/// held.
///
/// Short bound secrets make for holds that look unfounded: once "z" is
/// bound, every edited text with a "z" in it is held to its origin, and
/// the allowance above no longer applies to anything. That is accepted;
/// the confirmation settles it.
///
/// Owned by the screen state together with [_controller], which it does not
/// dispose. One per controller. UI isolate only. The bound secrets and the
/// recorded edits stay in memory for the life of the screen, as the
/// controller's own undo history does.
@visibleForTesting
class SecretBinding {
  SecretBinding(this._controller, {required String origin})
      : _last = _controller.value {
    final secret = _controller.text.trim();
    if (secret.isNotEmpty) {
      _origins[secret] = origin;
      _sources = {secret};
    }
  }

  final TextEditingController _controller;
  TextEditingValue _last;

  /// Every secret that was ever bound, and the origin it is bound to.
  /// Secrets are never removed; [bind] alone moves one to another origin.
  final Map<String, String> _origins = {};

  /// Every text that was held without being a bound secret, and the bound
  /// secrets it came from then. The sets are never changed once stored.
  final Map<String, Set<String>> _edits = {};

  /// The bound secrets the text in [_last] comes from; empty when it is
  /// bound nowhere. Never changed in place.
  Set<String> _sources = const {};

  /// Text pasted over the whole field since the last [bind], and the
  /// origin that was on screen then ([_pastedAt]). Both are forgotten by
  /// [leftOrigin] as soon as the address field moves to another origin.
  String? _pasted;
  String? _pastedAt;

  /// Forgets any paste release when the address field leaves its origin.
  void leftOrigin() {
    _pasted = null;
    _pastedAt = null;
  }

  /// Pure query returning the origins the staged text is held to when it is
  /// to go to [origin] (the one on screen): empty when there is no text or
  /// it is bound nowhere (including a paste made while [origin] was on screen).
  Set<String> originsAt(String origin) {
    final staged = _controller.text.trim();
    if (staged.isEmpty ||
        (_pasted != null && _pastedAt == origin && staged == _pasted)) {
      return const {};
    }
    return {for (final secret in _sources) _origins[secret]!};
  }

  /// Whether the staged text is held to [origin] and to nothing else.
  bool belongsTo(String origin) {
    final held = originsAt(origin);
    return held.length == 1 && held.contains(origin);
  }

  /// An origin other than [origin] that the staged text is held to, or
  /// null when there is none.
  String? heldFrom(String origin) {
    for (final held in originsAt(origin)) {
      if (held != origin) return held;
    }
    return null;
  }

  /// Binds [secret] (the staged text when omitted) to [origin], and leaves
  /// every other bound secret with its own origin. Text staged beside a
  /// different [secret] is taken for an edit of it.
  void bind(String origin, {String? secret}) {
    final bound = (secret ?? _controller.text).trim();
    final staged = _controller.text.trim();
    _pasted = null;
    _pastedAt = null;
    _last = _controller.value;
    if (bound.isNotEmpty) {
      _origins[bound] = origin;
      _edits.remove(bound);
    }
    if (staged.isEmpty) {
      _sources = const {};
    } else {
      _sources = _sourcesOf(staged,
          from: bound.isEmpty ? const {} : {bound}, edited: true);
    }
  }

  static bool _coversAll(TextEditingValue value) {
    final selection = value.selection;
    return selection.isValid &&
        selection.start == 0 &&
        selection.end == value.text.length;
  }

  /// The length of the longest run of characters [a] and [b] share.
  /// O(a * b) time and O(b) space; both are a key's length.
  static int _sharedRun(String a, String b) {
    var best = 0;
    var row = List<int>.filled(b.length + 1, 0);
    for (var i = 0; i < a.length; i++) {
      final next = List<int>.filled(b.length + 1, 0);
      final unit = a.codeUnitAt(i);
      for (var j = 0; j < b.length; j++) {
        if (unit == b.codeUnitAt(j)) {
          final run = row[j] + 1;
          next[j + 1] = run;
          if (run > best) best = run;
        }
      }
      row = next;
    }
    return best;
  }

  /// Whether [to] is [from] with one character inserted or one removed.
  static bool _oneCharacterApart(String from, String to) {
    final String shorter;
    final String longer;
    if (from.length < to.length) {
      shorter = from;
      longer = to;
    } else {
      shorter = to;
      longer = from;
    }
    if (longer.length - shorter.length != 1) return false;
    var same = 0;
    while (same < shorter.length &&
        shorter.codeUnitAt(same) == longer.codeUnitAt(same)) {
      same++;
    }
    return shorter.substring(same) == longer.substring(same + 1);
  }

  /// The bound secrets [text] (trimmed, not empty) comes from, recorded
  /// when there are any. [from] is what the text it was edited from came
  /// from (empty when that text was bound nowhere, or the field was
  /// emptied or wholly replaced first). [edited] is for text known to be
  /// an edit of a secret; [typed] for text one character away from what
  /// was there.
  ///
  /// Only ever adds: [from], every secret contained, and, for an edit or
  /// a recorded text, every secret half shared and the recorded secrets.
  /// The one thing left out is the allowance described on the class.
  Set<String> _sourcesOf(
    String text, {
    Set<String> from = const {},
    bool edited = false,
    bool typed = false,
  }) {
    if (_origins.containsKey(text)) return {text};
    final sources = <String>{...from};
    final halfShared = <String>[];
    var remnant = true;
    for (final secret in _origins.keys) {
      if (text.length * 2 >= secret.length) remnant = false;
      if (text.contains(secret)) {
        sources.add(secret);
      } else if (_sharedRun(text, secret) * 2 >= secret.length) {
        halfShared.add(secret);
      }
    }
    final recorded = _edits[text];
    if (from.isNotEmpty ||
        edited ||
        (recorded != null && !(typed && remnant))) {
      sources.addAll(halfShared);
      if (recorded != null) sources.addAll(recorded);
    }
    if (sources.isEmpty) return const {};
    _edits[text] = sources;
    return sources;
  }

  /// The controller's listener: decides which secrets the staged text
  /// comes from after each change.
  void edited() {
    final before = _last;
    _last = _controller.value;
    if (before.text == _last.text) return;
    final staged = _last.text.trim();
    final previous = before.text.trim();
    if (staged.isEmpty) {
      _sources = const {};
      return;
    }
    // Emptied or wholly selected first: what comes next starts from nothing.
    // Pasted text is no exception to any of this: it comes from what it
    // comes from, and an edit of it inherits that.
    final cleared = previous.isEmpty || _coversAll(before);
    _sources = _sourcesOf(
      staged,
      from: cleared ? const {} : _sources,
      typed: _oneCharacterApart(cleared ? '' : previous, staged),
    );
  }

  /// A paste is starting while [origin] is on screen. Pasting over the
  /// whole field, or into an empty one, enters the pasted text anew for
  /// [origin] even when it is the very text that was there, which no text
  /// change would show. Resolves true when that happened.
  Future<bool> pasting(String origin) async {
    final value = _controller.value;
    if (value.text.isNotEmpty && !_coversAll(value)) return false;
    final String pasted;
    try {
      final data = await Clipboard.getData(Clipboard.kTextPlain);
      pasted = (data?.text ?? '').trim();
    } catch (_) {
      return false;
    }
    if (pasted.isEmpty) return false;
    _pasted = pasted;
    _pastedAt = origin;
    return true;
  }
}

/// The plain-HTTP key allowance while Settings checks unsaved values.
///
/// "Test connection" and the model list use this screen's unsaved per-host
/// choice for the host they contact, and only that host: every other host
/// keeps the saved policy, so requests elsewhere in the app are unaffected.
/// Overlapping checks share one restore point, and the saved policy comes
/// back when the last one ends, whatever happened (Save during a check
/// updates the restore point instead of being undone).
class _StagedKeyPolicy {
  final Set<String> Function() _staged;
  final _hosts = <String, int>{};
  Set<String>? _restore;

  _StagedKeyPolicy(this._staged);

  Future<T> run<T>(String serverUrl, Future<T> Function() request) async {
    final host = CleartextKeyPolicy.hostKeyOf(serverUrl);
    _restore ??= {...CleartextKeyPolicy.allowedHosts};
    _hosts.update(host, (n) => n + 1, ifAbsent: () => 1);
    _apply();
    try {
      return await request();
    } finally {
      final left = _hosts[host]! - 1;
      if (left == 0) {
        _hosts.remove(host);
      } else {
        _hosts[host] = left;
      }
      if (_hosts.isEmpty) {
        CleartextKeyPolicy.allowOnly(_restore!);
        _restore = null;
      } else {
        _apply();
      }
    }
  }

  /// Settings were saved while checks run: restore to the new policy.
  void saved(Iterable<String> hosts) {
    if (_restore == null) return;
    _restore = {...hosts};
    _apply();
  }

  void _apply() {
    final staged = _staged();
    final allowed = {..._restore!};
    for (final host in _hosts.keys) {
      if (host.isEmpty) continue;
      allowed.remove(host);
      if (staged.contains(host)) allowed.add(host);
    }
    CleartextKeyPolicy.allowOnly(allowed);
  }
}
