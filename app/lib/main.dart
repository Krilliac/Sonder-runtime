import 'package:flutter/material.dart';

import 'local_manager.dart';
import 'settings.dart';
import 'shell/app_shell.dart';
import 'shell/chat_link.dart';
import 'shell/preferences.dart';
import 'shell/splash.dart';
import 'theme.dart';
import 'ui/status_vocab.dart';
import 'workspace_ui.dart' show ReadingWidth, readingWidthFor;

void main() {
  WidgetsFlutterBinding.ensureInitialized();
  runApp(const SonderRuntimeApp());
}

class SonderRuntimeApp extends StatefulWidget {
  final bool manageLocalServer;

  const SonderRuntimeApp({super.key, this.manageLocalServer = true});

  @override
  State<SonderRuntimeApp> createState() => _SonderRuntimeAppState();
}

class _SonderRuntimeAppState extends State<SonderRuntimeApp>
    with WidgetsBindingObserver {
  Settings? _settings;
  String? _loadError;

  /// Whether Retry can help: only when the store itself did not answer. A
  /// stored value that cannot be read stays unreadable however often it is
  /// loaded, so that notice offers Reset settings alone.
  bool _loadRetryable = false;

  /// The notice is good news (a reset that found nothing to erase), not a
  /// warning.
  bool _loadNoticeOk = false;
  bool _retryingLoad = false;
  bool _resettingSettings = false;
  bool _sidebarCollapsed = false;
  bool _startedLocalServer = false;
  bool _startingLocalServer = false;

  @override
  void initState() {
    super.initState();
    WidgetsBinding.instance.addObserver(this);
    _load();
  }

  Future<void> _load() async {
    var collapsed = false;
    try {
      collapsed = await ShellPreferences.sidebarCollapsed();
    } catch (_) {
      collapsed = false;
    }
    Settings settings;
    String? loadError;
    var retryable = false;
    try {
      settings = await Settings.load();
      final unreadable = Settings.unreadableLabels;
      if (unreadable.isNotEmpty) {
        final what =
            unreadable.length == 1 ? 'a saved setting' : 'some saved settings';
        loadError = 'Could not read $what '
            '(${unreadable.join(', ')}), so the default is used there. '
            'Everything else loaded. Retrying will not fix a damaged value: '
            'Reset settings clears it.';
      }
    } catch (_) {
      // Defaults keep the app usable, but must never be written over what
      // is really stored: saves stay blocked until a load succeeds or the
      // person resets.
      Settings.markLoadFailed();
      settings = Settings.defaults();
      retryable = true;
      loadError = 'Could not load saved preferences. Using defaults for now. '
          'Appearance choices are still saved as you make them; your other '
          "settings aren't saved until they load. Retry, or Reset settings "
          'to erase the saved settings and credentials and start over.';
    }
    if (!mounted) return;
    setState(() {
      _sidebarCollapsed = collapsed;
      _settings = settings;
      _loadError = loadError;
      _loadNoticeOk = false;
      _loadRetryable = retryable;
      _retryingLoad = false;
    });
    _autoStartServer(settings);
  }

  Future<void> _retryLoad() async {
    if (_retryingLoad) return;
    setState(() => _retryingLoad = true);
    await _load();
  }

  /// Runs after the person confirmed the banner's Reset settings.
  Future<void> _resetSettings() async {
    if (_resettingSettings) return;
    setState(() => _resettingSettings = true);
    try {
      if (Settings.loadFailed) {
        // The failure may have passed: when the stored settings load now,
        // there is nothing to erase, and they are simply used.
        await _load();
        if (!Settings.loadFailed) {
          if (!mounted) return;
          setState(() {
            _resettingSettings = false;
            // Say why the reset just confirmed did not happen.
            const loaded = 'Nothing was erased: your saved settings loaded '
                'this time, so they are in use again.';
            final damaged = _loadError;
            _loadNoticeOk = damaged == null;
            _loadError = damaged == null ? loaded : '$loaded $damaged';
          });
          return;
        }
        await Settings.resetStored();
      } else {
        await Settings.resetUnreadable();
      }
    } on SettingsResetException catch (error) {
      if (!mounted) return;
      setState(() {
        _resettingSettings = false;
        // Says which credentials went and which are still stored.
        _loadError = error.message;
      });
      return;
    } catch (_) {
      if (!mounted) return;
      setState(() {
        _resettingSettings = false;
        _loadError = 'Reset settings stopped partway: the preference store '
            'could not be changed, so some of the damaged values may still '
            'be stored. Every other setting and every saved key is as it '
            'was.';
      });
      return;
    }
    await _load();
    if (mounted) setState(() => _resettingSettings = false);
  }

  void _dismissLoadError() {
    setState(() => _loadError = null);
  }

  Future<void> _autoStartServer(Settings settings) async {
    if (!widget.manageLocalServer ||
        _startedLocalServer ||
        _startingLocalServer ||
        settings.hasHostLauncher ||
        !LocalManager.canRunLocalTools) {
      return;
    }
    // Never start a server from guessed values: after a failed load these
    // are defaults (the real ones may name a host launcher or forbid cloud
    // tiers), and an unreadable server setting is a guess too.
    if (Settings.loadFailed || Settings.localServerSettingsUnreadable) return;
    _startingLocalServer = true;
    try {
      final result = await LocalManager.startServer(
        allowHosted: settings.allowHosted,
        contextSize: settings.contextSize,
        persistOnAppClose: settings.keepServerRunning,
      );
      _startedLocalServer = result.ok;
    } finally {
      _startingLocalServer = false;
    }
  }

  void _update(Settings s) {
    final previous = _settings;
    if (_startedLocalServer &&
        !(previous?.hasHostLauncher ?? false) &&
        s.hasHostLauncher &&
        !(previous?.keepServerRunning ?? false)) {
      LocalManager.stopManagedServerNow();
      _startedLocalServer = false;
    }
    setState(() => _settings = s);
    _autoStartServer(s);
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    if (widget.manageLocalServer &&
        _startedLocalServer &&
        state == AppLifecycleState.detached &&
        !(_settings?.hasHostLauncher ?? false) &&
        !(_settings?.keepServerRunning ?? false)) {
      LocalManager.stopManagedServerNow();
    }
  }

  @override
  void dispose() {
    WidgetsBinding.instance.removeObserver(this);
    if (widget.manageLocalServer &&
        _startedLocalServer &&
        !(_settings?.hasHostLauncher ?? false) &&
        !(_settings?.keepServerRunning ?? false)) {
      LocalManager.stopManagedServerNow();
    }
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final settings = _settings;
    final forceHighContrast = settings?.highContrast == 'on';

    return MaterialApp(
      title: 'Sonder Runtime',
      debugShowCheckedModeBanner: false,
      theme: forceHighContrast ? SonderTheme.highContrastLight : SonderTheme.light,
      darkTheme: forceHighContrast ? SonderTheme.highContrastDark : SonderTheme.dark,
      highContrastTheme: SonderTheme.highContrastLight,
      highContrastDarkTheme: SonderTheme.highContrastDark,
      // Light and dark are both first-class: the app follows the platform
      // until Settings > Appearance picks one.
      themeMode: switch (settings?.themeMode) {
        'light' => ThemeMode.light,
        'dark' => ThemeMode.dark,
        _ => ThemeMode.system,
      },
      builder: (context, child) {
        final media = MediaQuery.of(context);
        final scaleMultiplier =
            settings?.textScale ?? Settings.defaultTextScale;
        final textScaler = scaleMultiplier == 1.0
            ? media.textScaler
            : TextScaler.linear(media.textScaler.scale(1.0) * scaleMultiplier);
        final disableAnimations =
            media.disableAnimations || settings?.reduceMotion == 'on';
        final highContrast = media.highContrast || forceHighContrast;
        return MediaQuery(
          data: media.copyWith(
            textScaler: textScaler,
            disableAnimations: disableAnimations,
            highContrast: highContrast,
          ),
          child: ReadingWidth(
            maxWidth: readingWidthFor(settings?.readingWidth),
            child: child ?? const SizedBox.shrink(),
          ),
        );
      },
      // `/app/#/c/<session id>` opens that chat (see chat_link.dart).
      onGenerateRoute: chatLinkRoute,
      home: _Boot(
        child: settings == null
            ? const ShellSplash(key: ValueKey('splash'))
            : Column(
                key: const ValueKey('shell'),
                children: [
                  if (_loadError != null)
                    _PreferencesLoadBanner(
                      message: _loadError!,
                      kind: _loadNoticeOk ? StatusKind.ok : StatusKind.warn,
                      retrying: _retryingLoad,
                      resetting: _resettingSettings,
                      // A reset that failed with nothing left to reset has
                      // nothing more to offer than Dismiss.
                      onRetry: _loadRetryable ? _retryLoad : null,
                      onReset: Settings.loadFailed ||
                              Settings.unreadableKeys.isNotEmpty
                          ? _resetSettings
                          : null,
                      resetEverything: Settings.loadFailed,
                      resetLabels: Settings.unreadableLabels,
                      onDismiss:
                          Settings.loadFailed ? null : _dismissLoadError,
                    ),
                  Expanded(
                    child: AppShell(
                      settings: settings,
                      onSettingsChanged: _update,
                      initialSidebarCollapsed: _sidebarCollapsed,
                    ),
                  ),
                ],
              ),
      ),
    );
  }
}

/// Visible recovery banner shown when startup preferences could not be
/// loaded (the app runs on [Settings.defaults], saves blocked) or when some
/// stored values could not be read (each fell back alone).
///
/// Retry is offered only when it can help; Reset settings asks first and
/// says exactly what it erases.
class _PreferencesLoadBanner extends StatelessWidget {
  final String message;

  /// Warn for a failed or partial load; ok for a notice that all is well.
  final StatusKind kind;
  final bool retrying;
  final bool resetting;

  /// Null when loading again cannot change the outcome.
  final VoidCallback? onRetry;

  /// Called once the person confirmed the reset; null hides the button.
  final VoidCallback? onReset;

  /// Whether the reset erases every stored setting and credential, chats
  /// excepted (the whole load failed), or only the values in [resetLabels].
  final bool resetEverything;
  final List<String> resetLabels;

  /// Null while saves are blocked: the notice is then the only way back.
  final VoidCallback? onDismiss;

  const _PreferencesLoadBanner({
    required this.message,
    required this.kind,
    required this.retrying,
    required this.resetting,
    required this.onRetry,
    required this.onReset,
    required this.resetEverything,
    required this.resetLabels,
    required this.onDismiss,
  });

  Future<void> _confirmReset(BuildContext context) async {
    final reset = onReset;
    if (reset == null) return;
    final confirmed = await showDialog<bool>(
      context: context,
      builder: (context) => AlertDialog(
        key: const Key('preferences-reset-dialog'),
        title: Text(resetEverything
            ? 'Reset all settings?'
            : 'Reset the damaged settings?'),
        content: Text(resetEverything
            ? "This erases the app's saved settings on this device (the "
                'server URL, connection profiles, hosts allowed the API key '
                'over plain HTTP and every other preference) and its saved '
                'credentials: the API key, host launcher token, client '
                'companion token and account session. Your chats are kept. '
                'The app then starts from defaults. This cannot be undone.'
            : 'These go back to their defaults: ${resetLabels.join(', ')}. '
                'Every other setting and every saved key is kept. This '
                'cannot be undone.'),
        actions: [
          TextButton(
            onPressed: () => Navigator.of(context).pop(false),
            child: const Text('Cancel'),
          ),
          FilledButton(
            key: const Key('preferences-reset-confirm'),
            onPressed: () => Navigator.of(context).pop(true),
            child: const Text('Reset settings'),
          ),
        ],
      ),
    );
    if (confirmed == true) reset();
  }

  @override
  Widget build(BuildContext context) {
    final tokens = SonderTokens.of(context);
    final text = Theme.of(context).textTheme;
    final color = kind.color(tokens);
    final busy = retrying || resetting;
    return Material(
      key: const Key('preferences-load-error-banner'),
      color: tokens.panel,
      child: SafeArea(
        bottom: false,
        child: Container(
          width: double.infinity,
          decoration: BoxDecoration(
            border: Border(bottom: BorderSide(color: tokens.hairline)),
          ),
          padding: const EdgeInsets.symmetric(
            horizontal: SonderSpace.lg,
            vertical: SonderSpace.sm,
          ),
          child: Semantics(
            liveRegion: true,
            label: '${kind.word}: $message',
            child: Row(
              children: [
                ExcludeSemantics(
                  child: Text(
                    '${kind.glyph} ${kind.word}',
                    style: tokens.mono(
                      12.5,
                      color: color,
                      weight: FontWeight.w600,
                    ),
                  ),
                ),
                const SizedBox(width: SonderSpace.md),
                Expanded(
                  child: Text(
                    message,
                    style: text.bodySmall?.copyWith(color: tokens.text),
                  ),
                ),
                if (onRetry != null)
                  TextButton(
                    key: const Key('preferences-load-retry'),
                    onPressed: busy ? null : onRetry,
                    child: Text(retrying ? 'Retrying…' : 'Retry'),
                  ),
                if (onReset != null)
                  TextButton(
                    key: const Key('preferences-load-reset'),
                    onPressed: busy ? null : () => _confirmReset(context),
                    child: Text(resetting ? 'Resetting…' : 'Reset settings'),
                  ),
                if (onDismiss != null)
                  IconButton(
                  key: const Key('preferences-load-dismiss'),
                  tooltip: 'Dismiss notice',
                  iconSize: 18,
                  icon: Icon(Icons.close, color: tokens.text2),
                  onPressed: onDismiss,
                ),
              ],
            ),
          ),
        ),
      ),
    );
  }
}

/// Cross-fades from the splash to the app once settings are read.
class _Boot extends StatelessWidget {
  final Widget child;
  const _Boot({required this.child});

  @override
  Widget build(BuildContext context) => AnimatedSwitcher(
        duration: SonderMotion.of(context, SonderMotion.slow),
        switchInCurve: SonderMotion.enter,
        switchOutCurve: SonderMotion.exit,
        child: child,
      );
}
