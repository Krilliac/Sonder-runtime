import 'package:flutter/material.dart';

import '../../api.dart';
import '../../theme.dart';
import '../../ui/kit.dart';
import '../../workspace_ui.dart';

/// Admin form for the server's SaaS settings (`POST /v1/sonder/admin/saas`).
///
/// The server enforces one setting group per write (`{feature, enabled}`,
/// `{tier, limit}`, or `{api_key_ttl_seconds}`), so each toggle and field
/// saves independently and refreshes state from the returned snapshot.
class SaasConfigPanel extends StatefulWidget {
  final SonderApi? api;

  const SaasConfigPanel({super.key, this.api});

  @override
  State<SaasConfigPanel> createState() => _SaasConfigPanelState();
}

class _SaasConfigPanelState extends State<SaasConfigPanel> {
  SaasConfig? _config;
  bool _loading = false;
  bool _adminForbidden = false;
  String? _loadError;
  String? _saveError;
  String? _saveNote;
  final Set<String> _savingKeys = {};
  final Map<String, TextEditingController> _tierControllers = {};
  late final TextEditingController _ttlController = TextEditingController();
  int _generation = 0;

  @override
  void initState() {
    super.initState();
    if (widget.api != null) {
      _load();
    }
  }

  @override
  void didUpdateWidget(covariant SaasConfigPanel oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (oldWidget.api != widget.api) {
      _generation++;
      _config = null;
      _adminForbidden = false;
      _loadError = null;
      _saveError = null;
      _saveNote = null;
      _savingKeys.clear();
      if (widget.api != null) {
        _load();
      }
    }
  }

  @override
  void dispose() {
    for (final c in _tierControllers.values) {
      c.dispose();
    }
    _ttlController.dispose();
    super.dispose();
  }

  /// Brings the text fields in line with [config].
  ///
  /// A load ([savedKey] null) overwrites every field: Reload is how edits
  /// are discarded. A save passes the key it wrote (`tier:<name>`, `ttl` or
  /// `feature:<name>`) and only that field takes the server's value, so
  /// unsaved edits in the other fields survive. Fields for tiers the server
  /// newly reports are always filled; fields for tiers it dropped go away.
  void _syncControllers(SaasConfig config, {String? savedKey}) {
    final activeTiers = config.tierLimits.keys.toSet();
    final stale = _tierControllers.keys
        .where((k) => !activeTiers.contains(k))
        .toList();
    for (final key in stale) {
      _tierControllers.remove(key)?.dispose();
    }
    for (final entry in config.tierLimits.entries) {
      final existing = _tierControllers[entry.key];
      final controller = existing ??
          (_tierControllers[entry.key] = TextEditingController());
      final overwrite = existing == null ||
          savedKey == null ||
          savedKey == 'tier:${entry.key}';
      final next = '${entry.value}';
      if (overwrite && controller.text != next) {
        controller.text = next;
      }
    }
    final ttlText = '${config.apiKeyTtlSeconds}';
    if ((savedKey == null || savedKey == 'ttl') &&
        _ttlController.text != ttlText) {
      _ttlController.text = ttlText;
    }
  }

  Future<void> _load() async {
    final api = widget.api;
    if (api == null) return;
    final gen = ++_generation;
    setState(() {
      _loading = true;
      _adminForbidden = false;
      _loadError = null;
    });
    try {
      final config = await api.fetchSaasConfig();
      if (!mounted || gen != _generation) return;
      setState(() {
        _config = config;
        _loading = false;
        _syncControllers(config);
      });
    } on SonderException catch (e) {
      if (!mounted || gen != _generation) return;
      setState(() {
        _loading = false;
        if (e.httpStatus == 403) {
          _adminForbidden = true;
        } else {
          _loadError = e.message;
        }
      });
    } catch (e) {
      if (!mounted || gen != _generation) return;
      setState(() {
        _loading = false;
        _loadError = 'Could not read SaaS settings: $e';
      });
    }
  }

  Future<void> _save(
    String key,
    Future<SaasConfig> Function(SonderApi api) run,
    String successMessage,
  ) async {
    final api = widget.api;
    if (api == null || _savingKeys.contains(key)) return;
    final gen = _generation;
    setState(() {
      _savingKeys.add(key);
      _saveError = null;
      _saveNote = null;
    });
    try {
      final updated = await run(api);
      if (!mounted || gen != _generation) return;
      setState(() {
        _config = updated;
        _syncControllers(updated, savedKey: key);
        _saveNote = successMessage;
      });
    } on SonderException catch (e) {
      if (!mounted || gen != _generation) return;
      setState(() {
        if (e.httpStatus == 403) {
          _adminForbidden = true;
          _config = null;
        } else {
          _saveError = e.message;
        }
      });
    } catch (e) {
      if (!mounted || gen != _generation) return;
      setState(() => _saveError = 'Could not save SaaS setting: $e');
    } finally {
      if (mounted && gen == _generation) {
        setState(() => _savingKeys.remove(key));
      }
    }
  }

  Future<void> _saveTierLimit(String tier) async {
    final raw = _tierControllers[tier]?.text.trim() ?? '';
    final parsed = int.tryParse(raw);
    if (parsed == null || parsed < 0) {
      setState(() {
        _saveError = 'Tier limit for "$tier" must be a non-negative integer.';
        _saveNote = null;
      });
      return;
    }
    await _save(
      'tier:$tier',
      (api) => api.setSaasTierLimit(tier, parsed),
      'Saved limit for "$tier".',
    );
  }

  Future<void> _saveTtl() async {
    final raw = _ttlController.text.trim();
    final parsed = int.tryParse(raw);
    if (parsed == null || parsed <= 0) {
      setState(() {
        _saveError = 'API key lifetime must be a positive number of seconds.';
        _saveNote = null;
      });
      return;
    }
    await _save(
      'ttl',
      (api) => api.setSaasApiKeyTtl(parsed),
      'Saved API key lifetime.',
    );
  }

  @override
  Widget build(BuildContext context) {
    if (widget.api == null) {
      return const Padding(
        padding: EdgeInsets.all(SonderSpace.md),
        child: WorkspaceNotice(
          key: Key('saas-unconfigured'),
          kind: StatusKind.note,
          title: 'SaaS configuration unavailable',
          detail: 'Connect to a runtime server to manage SaaS settings.',
        ),
      );
    }

    if (_loading && _config == null) {
      return const Center(
        child: Padding(
          padding: EdgeInsets.all(SonderSpace.xl),
          child: CircularProgressIndicator(),
        ),
      );
    }

    if (_adminForbidden) {
      return const Padding(
        padding: EdgeInsets.all(SonderSpace.md),
        child: WorkspaceNotice(
          key: Key('saas-admin-only'),
          kind: StatusKind.warn,
          title: 'Administrator session required',
          detail: 'Sign in with an administrator account to view or change '
              'SaaS feature flags, tier limits and API key lifetime.',
        ),
      );
    }

    if (_loadError != null && _config == null) {
      return Padding(
        padding: const EdgeInsets.all(SonderSpace.md),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            WorkspaceNotice(
              key: const Key('saas-load-error'),
              kind: StatusKind.fail,
              title: 'Could not load SaaS settings',
              detail: _loadError,
            ),
            const SizedBox(height: SonderSpace.md),
            Align(
              alignment: Alignment.centerLeft,
              child: OutlinedButton.icon(
                key: const Key('saas-retry'),
                onPressed: _loading ? null : _load,
                icon: const Icon(Icons.refresh, size: 18),
                label: const Text('Retry'),
              ),
            ),
          ],
        ),
      );
    }

    final config = _config;
    if (config == null) return const SizedBox.shrink();

    final featureKeys = config.features.keys.toList()..sort();
    final tierKeys = config.tierLimits.keys.toList()..sort();

    return ListView(
      padding: const EdgeInsets.all(SonderSpace.md),
      children: [
        Row(
          children: [
            Expanded(
              child: Text(
                'SaaS Configuration',
                style: Theme.of(context).textTheme.titleMedium,
              ),
            ),
            IconButton(
              key: const Key('saas-refresh'),
              tooltip: 'Reload SaaS settings',
              onPressed: _loading ? null : _load,
              icon: const Icon(Icons.refresh, size: 20),
            ),
          ],
        ),
        if (_saveError != null) ...[
          const SizedBox(height: SonderSpace.sm),
          WorkspaceNotice(
            key: const Key('saas-save-error'),
            kind: StatusKind.fail,
            title: _saveError!,
          ),
        ] else if (_saveNote != null) ...[
          const SizedBox(height: SonderSpace.sm),
          WorkspaceNotice(
            key: const Key('saas-save-note'),
            kind: StatusKind.ok,
            title: _saveNote!,
          ),
        ],
        const SizedBox(height: SonderSpace.md),
        SettingsSection(
          key: const Key('saas-features-section'),
          title: 'Feature flags',
          description: 'Each toggle saves immediately to the server.',
          children: [
            if (featureKeys.isEmpty)
              const Padding(
                padding: EdgeInsets.all(SonderSpace.lg),
                child: Text('No feature flags reported by this server.'),
              )
            else
              for (final name in featureKeys)
                SettingRow(
                  label: name,
                  trailing: Switch(
                    key: Key('saas-feature-$name'),
                    value: config.features[name] ?? false,
                    onChanged: _savingKeys.contains('feature:$name')
                        ? null
                        : (value) => _save(
                              'feature:$name',
                              (api) => api.setSaasFeature(name, value),
                              'Updated feature "$name".',
                            ),
                  ),
                ),
          ],
        ),
        const SizedBox(height: SonderSpace.lg),
        SettingsSection(
          key: const Key('saas-tiers-section'),
          title: 'Tier limits',
          description: 'Daily or plan limits per tier, saved one tier at a time.',
          children: [
            if (tierKeys.isEmpty)
              const Padding(
                padding: EdgeInsets.all(SonderSpace.lg),
                child: Text('No tier limits reported by this server.'),
              )
            else
              for (final tier in tierKeys)
                SettingRow(
                  label: tier,
                  trailing: Wrap(
                    spacing: SonderSpace.sm,
                    crossAxisAlignment: WrapCrossAlignment.center,
                    children: [
                      SizedBox(
                        width: 120,
                        child: TextField(
                          key: Key('saas-tier-input-$tier'),
                          controller: _tierControllers[tier],
                          keyboardType: TextInputType.number,
                          textAlign: TextAlign.end,
                          decoration: const InputDecoration(
                            isDense: true,
                            labelText: 'Limit',
                          ),
                        ),
                      ),
                      OutlinedButton(
                        key: Key('saas-tier-save-$tier'),
                        onPressed: _savingKeys.contains('tier:$tier')
                            ? null
                            : () => _saveTierLimit(tier),
                        child: Text(
                          _savingKeys.contains('tier:$tier')
                              ? 'Saving…'
                              : 'Save',
                        ),
                      ),
                    ],
                  ),
                ),
          ],
        ),
        const SizedBox(height: SonderSpace.lg),
        SettingsSection(
          key: const Key('saas-ttl-section'),
          title: 'API key lifetime',
          description: 'Default TTL in seconds for newly issued API keys.',
          children: [
            SettingRow(
              label: 'TTL (seconds)',
              trailing: Wrap(
                spacing: SonderSpace.sm,
                crossAxisAlignment: WrapCrossAlignment.center,
                children: [
                  SizedBox(
                    width: 140,
                    child: TextField(
                      key: const Key('saas-ttl-input'),
                      controller: _ttlController,
                      keyboardType: TextInputType.number,
                      textAlign: TextAlign.end,
                      decoration: const InputDecoration(
                        isDense: true,
                        labelText: 'Seconds',
                      ),
                    ),
                  ),
                  OutlinedButton(
                    key: const Key('saas-ttl-save'),
                    onPressed: _savingKeys.contains('ttl') ? null : _saveTtl,
                    child: Text(
                      _savingKeys.contains('ttl') ? 'Saving…' : 'Save',
                    ),
                  ),
                ],
              ),
            ),
          ],
        ),
      ],
    );
  }
}
