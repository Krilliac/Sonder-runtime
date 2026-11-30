part of '../runtime_screen.dart';

/// Installed extensions and where their registry persists.
class _ExtensionRegistrySection extends StatelessWidget {
  final ExtensionRegistryStatus status;

  const _ExtensionRegistrySection({required this.status});

  Future<void> _confirmAndRun(
    BuildContext context,
    _RuntimeScreenState s,
    ExtensionRecord record,
    String action,
  ) async {
    final projectId = record is ScopedExtensionRecord ? record.projectId : null;
    // The server's `repair` action re-evaluates the extension's health; it
    // does not fix anything, and it disables an extension it finds
    // unhealthy. The dialog says so.
    final title = switch (action) {
      'enable' => 'Enable extension?',
      'disable' => 'Disable extension?',
      _ => 'Re-check extension health?',
    };
    final verb = switch (action) {
      'enable' => 'Enable',
      'disable' => 'Disable',
      _ => 'Re-check health',
    };
    final what = '${record.extensionId} (v${record.version})';
    final body = switch (action) {
      'enable' => 'Enable $what? An extension that is not healthy stays '
          'disabled.',
      'disable' => 'Disable $what?',
      _ => 'Re-check the health of $what? Nothing is repaired or '
          'reinstalled. If the extension is found unhealthy, it is disabled.',
    };
    final scopeLine = projectId == null || projectId.isEmpty
        ? 'Scope: ${record.scope.isEmpty ? 'global' : record.scope}'
        : 'Scope: ${record.scope} (project $projectId)';
    final confirmed = await showDialog<bool>(
      context: context,
      builder: (context) => AlertDialog(
        key: const Key('ext-confirm-dialog'),
        title: Text(title),
        content: Text('$body\n$scopeLine'),
        actions: [
          TextButton(
            onPressed: () => Navigator.of(context).pop(false),
            child: const Text('Cancel'),
          ),
          FilledButton(
            key: const Key('ext-confirm-submit'),
            onPressed: () => Navigator.of(context).pop(true),
            child: Text(verb),
          ),
        ],
      ),
    );
    if (confirmed == true) {
      await s._runExtensionAction(record, action);
    }
  }

  @override
  Widget build(BuildContext context) {
    final s = context.findAncestorStateOfType<_RuntimeScreenState>();
    final canControl = s != null &&
        s._hostAdminAllowed &&
        s._data is ExtensionControlDataSource;
    return SettingsSection(
      key: const Key('extensions-section'),
      title: 'Extensions',
      children: [
        StatusValueRow(
          label: 'Persistence',
          value: status.persistence,
          kind:
              status.persistence == 'durable' ? StatusKind.ok : StatusKind.warn,
        ),
        if (status.records.isEmpty)
          const RuntimeEmptyRow('No extension installations are registered.',
              icon: Icons.extension_outlined)
        else
          for (final record in status.records) ...[
            Builder(builder: (context) {
              final projectId =
                  record is ScopedExtensionRecord ? record.projectId : null;
              final rowKey = s?._extensionRowKey(record) ?? record.extensionId;
              final busy = s?._extensionBusy.contains(rowKey) ?? false;
              final outcome = s?._extensionOutcomes[rowKey];
              final toggleAction = record.enabled ? 'disable' : 'enable';
              // The same extension can be installed globally and in one or
              // more projects, so the id alone does not name a row.
              final keySuffix = '${record.extensionId}@'
                  '${projectId == null || projectId.isEmpty ? (record.scope.isEmpty ? 'global' : record.scope) : '${record.scope}:$projectId'}';
              return RuntimeRow(
                kind: record.enabled && record.healthState == 'healthy'
                    ? StatusKind.ok
                    : record.enabled
                        ? StatusKind.warn
                        : StatusKind.skipped,
                word: record.enabled ? record.healthState : 'off',
                title: RuntimeRowTitle(record.extensionId, mono: true),
                subtitle: RuntimeRowDetail([
                  '${record.scope} · v${record.version}',
                  if (projectId != null && projectId.isNotEmpty)
                    'project $projectId',
                  record.enabled ? 'enabled' : 'disabled',
                  if (record.memoryLimitBytes != null)
                    'memory ${record.memoryLimitBytes} B',
                ].join(' · ')),
                actions: !canControl
                    ? const []
                    : [
                        OutlinedButton(
                          key: Key('ext-toggle-$keySuffix'),
                          onPressed: busy
                              ? null
                              : () => _confirmAndRun(
                                  context, s, record, toggleAction),
                          child: Text(record.enabled ? 'Disable' : 'Enable'),
                        ),
                        OutlinedButton(
                          key: Key('ext-repair-$keySuffix'),
                          onPressed: busy
                              ? null
                              : () => _confirmAndRun(
                                  context, s, record, 'repair'),
                          child: const Text('Re-check health'),
                        ),
                      ],
                below: outcome == null
                    ? null
                    : OutcomeView(
                        outcome,
                        onDismiss: s == null
                            ? null
                            : () => s._dismissExtensionOutcome(rowKey),
                      ),
              );
            }),
          ],
      ],
    );
  }
}

/// Releases (SPEC-4 section 14): the installed version, active and previous
/// releases, verified updates and rollback. Install and rollback are
/// administrator operations done at the console with an explicit nonce, so
/// this page shows the exact command to copy instead of pretending to run
/// them.
class _UpdateSection extends StatelessWidget {
  final UpdateStatus status;

  const _UpdateSection({required this.status});

  @override
  Widget build(BuildContext context) {
    final active = status.activeRelease;
    final previous = status.previousRelease;
    final available = status.plans.where((p) => p.isAvailable).toList();
    final inFlight =
        status.plans.where((p) => !p.isAvailable && !p.isTerminal).toList();
    final rollbackNonce = previous == null
        ? ''
        : previous.releaseId.length >= 8
            ? previous.releaseId.substring(previous.releaseId.length - 8)
            : previous.releaseId;
    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        SettingsSection(
          key: const Key('updates-section'),
          title: 'This runtime',
          children: [
            ValueRow(
              label: 'Running',
              value: '${status.runningVersion} '
                  '(${status.platform}/${status.architecture})',
            ),
            if (status.runningCommit.isNotEmpty)
              ValueRow(
                label: 'Commit',
                value: status.runningCommit.length > 12
                    ? status.runningCommit.substring(0, 12)
                    : status.runningCommit,
                mono: true,
              ),
            ValueRow(
              label: 'Active release',
              value: active != null
                  ? '${active.version} (${active.releaseId})'
                  : 'source checkout',
            ),
            if (previous != null)
              ValueRow(
                label: 'Previous',
                value: '${previous.version} (${previous.releaseId})',
              ),
          ],
        ),
        SettingsSection(
          title: 'Updates',
          description: 'Installing drains the runtime, takes a verified '
              'backup, health-checks the new release and switches '
              'atomically.',
          children: [
            if (available.isEmpty && inFlight.isEmpty)
              const RuntimeEmptyRow(
                  'No pending updates. Import a signed bundle to check.',
                  icon: Icons.system_update_alt_outlined),
            for (final plan in available)
              SettingRow(
                label: 'Install ${plan.targetVersion}',
                description: '${plan.channel} · verified. Run on the '
                    'runtime host:',
                below: _CommandLine(
                  'sonder update install ${plan.updateId} '
                  '--confirm ${plan.confirmNonce ?? '<nonce>'}',
                  label: 'install command',
                ),
              ),
            for (final plan in inFlight)
              RuntimeRow(
                kind: StatusKind.running,
                word: plan.status,
                title: RuntimeRowTitle(plan.targetVersion, mono: true),
                subtitle: RuntimeRowDetail(plan.channel),
              ),
            if (status.canRollback && previous != null)
              SettingRow(
                label: 'Roll back to ${previous.version}',
                description: 'Restores the previous release; the failed '
                    'release and its evidence are kept. Run on the runtime '
                    'host:',
                below: _CommandLine(
                  'sonder update rollback --confirm $rollbackNonce',
                  label: 'rollback command',
                ),
              ),
          ],
        ),
      ],
    );
  }
}
