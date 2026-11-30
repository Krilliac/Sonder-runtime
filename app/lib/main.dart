import 'package:flutter/material.dart';

import 'local_manager.dart';
import 'settings.dart';
import 'shell/app_shell.dart';
import 'shell/chat_link.dart';
import 'shell/preferences.dart';
import 'shell/splash.dart';
import 'theme.dart';
import 'ui/status_vocab.dart';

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
  bool _retryingLoad = false;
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
    try {
      settings = await Settings.load();
    } catch (_) {
      settings = Settings.defaults();
      loadError = 'Could not load saved preferences. Using defaults.';
    }
    if (!mounted) return;
    setState(() {
      _sidebarCollapsed = collapsed;
      _settings = settings;
      _loadError = loadError;
      _retryingLoad = false;
    });
    _autoStartServer(settings);
  }

  Future<void> _retryLoad() async {
    if (_retryingLoad) return;
    setState(() => _retryingLoad = true);
    await _load();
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
          child: child ?? const SizedBox.shrink(),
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
                      retrying: _retryingLoad,
                      onRetry: _retryLoad,
                      onDismiss: _dismissLoadError,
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

/// Visible recovery banner shown when startup preferences could not be read
/// and the app fell back to [Settings.defaults].
class _PreferencesLoadBanner extends StatelessWidget {
  final String message;
  final bool retrying;
  final VoidCallback onRetry;
  final VoidCallback onDismiss;

  const _PreferencesLoadBanner({
    required this.message,
    required this.retrying,
    required this.onRetry,
    required this.onDismiss,
  });

  @override
  Widget build(BuildContext context) {
    final tokens = SonderTokens.of(context);
    final text = Theme.of(context).textTheme;
    const kind = StatusKind.warn;
    final color = kind.color(tokens);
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
                TextButton(
                  key: const Key('preferences-load-retry'),
                  onPressed: retrying ? null : onRetry,
                  child: Text(retrying ? 'Retrying…' : 'Retry'),
                ),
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
