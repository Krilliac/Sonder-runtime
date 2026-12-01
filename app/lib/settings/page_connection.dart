part of '../settings_screen.dart';

/// Connection: where this app reaches Sonder, the key it sends, and the
/// launcher that starts Sonder on another device.
extension _ConnectionPage on _SettingsScreenState {
  Widget _connectionPage(BuildContext context) {
    final diagnosis = _connection;
    final refused = diagnosis?.state == ServerReachability.refused;
    final account = _account;
    final sessionElsewhere =
        account != null && !account.matches(_server.text);
    final hosts = ({..._saved.cleartextKeyHosts, ..._cleartextKeyHosts}
            .toList())
      ..sort();
    final profiles = _saved.connectionProfiles;
    final activeProfile = _matchingConnectionProfile();
    final profileNote = _profileNote;
    final keyNotes = <Widget>[
      if (_keyHeldBack) _heldBackKeyChoice(context),
      if (_keyUnbound)
        FieldNote(
          StatusKind.note,
          'This key is not sent to '
          '${_SettingsScreenState._hostOr(_server.text, 'this server')} yet. '
          'Test connection or Save starts using it there; until then '
          'Login, Register and the model picker go without it.',
          key: const Key('settings-key-unbound'),
        ),
      if (_cleartextKeyAtRisk) _cleartextKeyChoice(context),
      if (_keyringWarning != null)
        FieldNote(
          StatusKind.warn,
          _keyringWarning!,
          key: const Key('settings-keyring-warning'),
        ),
    ];
    final launcherOutcome = _launcherOutcome;
    final runtimeLink = _runtimeLink('Open Runtime');
    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        SettingsSection(
          key: const Key('settings-connect-card'),
          title: _firstRun || refused ? 'Connect to your PC' : 'Server',
          description: _firstRun
              ? 'Use the HTTPS address your PC publishes on your tailnet or '
                  'through a TLS proxy. On an emulator, adb reverse lets you '
                  'use http://127.0.0.1:11435.'
              : null,
          children: [
            if (Settings.pageOrigin == null)
              SettingsFieldRow(
                label: 'Saved profiles',
                description:
                    'Switch between named runtimes such as Home PC or Laptop. '
                    'A profile stores a name and URL only: the API key is '
                    'not saved per profile.',
                field: profiles.isEmpty
                    ? Text(
                        'No saved profiles yet.',
                        style: Theme.of(context).textTheme.bodySmall,
                      )
                    : InputDecorator(
                        decoration: const InputDecoration(
                          isDense: true,
                          contentPadding: EdgeInsets.symmetric(
                            horizontal: SonderSpace.md,
                            vertical: SonderSpace.xs,
                          ),
                        ),
                        child: DropdownButtonHideUnderline(
                          child: DropdownButton<String>(
                            key: const Key(
                                'settings-connection-profile-dropdown'),
                            isExpanded: true,
                            isDense: true,
                            value: activeProfile?.name,
                            hint: const Text('Choose a saved profile'),
                            items: [
                              for (final profile in profiles)
                                DropdownMenuItem<String>(
                                  value: profile.name,
                                  child: Text(
                                    profile.name,
                                    overflow: TextOverflow.ellipsis,
                                  ),
                                ),
                            ],
                            onChanged: _selectConnectionProfile,
                          ),
                        ),
                      ),
                action: Wrap(
                  spacing: SonderSpace.xs,
                  runSpacing: SonderSpace.xs,
                  children: [
                    OutlinedButton.icon(
                      key: const Key('settings-save-profile'),
                      icon: const Icon(Icons.bookmark_add_outlined, size: 18),
                      label: const Text('Save as profile…'),
                      onPressed: _server.text.trim().isEmpty
                          ? null
                          : _promptSaveConnectionProfile,
                    ),
                    if (activeProfile != null)
                      IconButton(
                        key: const Key('settings-delete-profile'),
                        tooltip: 'Delete profile ${activeProfile.name}',
                        icon: const Icon(Icons.delete_outline, size: 18),
                        onPressed: () =>
                            _deleteConnectionProfile(activeProfile),
                      ),
                  ],
                ),
                below: profileNote == null
                    ? null
                    : FieldNote(
                        StatusKind.warn,
                        profileNote,
                        key: const Key('settings-profile-note'),
                      ),
              ),
            SettingsFieldRow(
              label: 'Server URL',
              description: Settings.pageOrigin != null
                  ? 'The browser app talks to the server that served it.'
                  : 'HTTPS off this device; plain HTTP only on loopback.',
              modified: _serverChanged,
              field: LabeledTextField(
                fieldKey: const Key('settings-server-url'),
                label: 'Server URL',
                controller: _server,
                hint: 'https://your-host.example',
                readOnly: Settings.pageOrigin != null,
                mono: true,
                keyboardType: TextInputType.url,
              ),
              action: AsyncActionButton(
                buttonKey: const Key('settings-test-connection'),
                label: 'Test connection',
                busyLabel: 'Testing…',
                doneLabel: null,
                icon: Icons.wifi_tethering,
                onPressed: _testConnection,
              ),
              below: diagnosis == null && !sessionElsewhere
                  ? null
                  : Column(
                      crossAxisAlignment: CrossAxisAlignment.stretch,
                      children: [
                        if (sessionElsewhere)
                          FieldNote(
                              StatusKind.warn,
                              'Signed in to ${account.origin}. Sign out there, '
                              'or forget that session, to save another '
                              'server.'),
                        if (sessionElsewhere && diagnosis != null)
                          const SizedBox(height: SonderSpace.md),
                        if (diagnosis != null)
                          _DiagnosisView(
                            diagnosis: diagnosis,
                            onCopy: _copyServerSetting,
                          ),
                      ],
                    ),
            ),
            SettingsFieldRow(
              label: 'API key (optional)',
              description: _isAccountAuthMode
                  ? 'Not needed in account auth mode — sign in on the Account '
                      'page.'
                  : Settings.memoryOnlyCredentials
                      ? 'Kept in memory only in the browser.'
                      : 'Leave blank if the server has auth disabled.',
              modified: _keyChanged,
              field: LabeledTextField(
                fieldKey: const Key('settings-api-key'),
                label: 'API key (optional)',
                controller: _key,
                obscureText: _obscureKey,
                mono: true,
                onPaste: () => _observePaste(_keyBinding, _server),
                suffix: VisibilityToggle(
                  obscured: _obscureKey,
                  what: 'API key',
                  onPressed: () => _update(() => _obscureKey = !_obscureKey),
                ),
              ),
              below: keyNotes.isEmpty
                  ? null
                  : Column(
                      crossAxisAlignment: CrossAxisAlignment.stretch,
                      children: [
                        for (var i = 0; i < keyNotes.length; i++) ...[
                          if (i > 0) const SizedBox(height: SonderSpace.md),
                          keyNotes[i],
                        ],
                      ],
                    ),
            ),
          ],
        ),
        if (hosts.isNotEmpty)
          SettingsSection(
            title: 'API key over plain HTTP',
            description: 'These hosts get the API key unencrypted. Turn one '
                'off to stop sending it there.',
            children: [
              for (final host in hosts)
                _HostRow(
                  host: host,
                  allowed: _cleartextKeyHosts.contains(host),
                  modified: _cleartextKeyHosts.contains(host) !=
                      _saved.cleartextKeyHosts.contains(host),
                  onChanged: (allowed) => _setHostAllowed(host, allowed),
                ),
            ],
          ),
        if (!_isHostAdminFalse)
          SettingsSection(
            title: 'Host launcher',
            description: 'Start, stop and restart Sonder on another device.',
          trailing: runtimeLink,
          children: [
            SettingsFieldRow(
              label: 'Host launcher URL (optional)',
              description:
                  'An HTTPS control endpoint, never derived from the server '
                  'URL.',
              modified: _launcherUrlChanged,
              field: LabeledTextField(
                fieldKey: const Key('settings-launcher-url'),
                label: 'Host launcher URL (optional)',
                controller: _launcherUrl,
                hint: 'https://your-host:11436',
                mono: true,
                keyboardType: TextInputType.url,
              ),
            ),
            SettingsFieldRow(
              label: 'Host launcher token',
              description: 'Separate from the API key; required off this '
                  'device.',
              modified: _launcherTokenChanged,
              field: LabeledTextField(
                fieldKey: const Key('settings-launcher-token'),
                label: 'Host launcher token',
                controller: _launcherToken,
                obscureText: _obscureLauncherToken,
                mono: true,
                onPaste: () =>
                    _observePaste(_launcherBinding, _launcherUrl),
                suffix: VisibilityToggle(
                  obscured: _obscureLauncherToken,
                  what: 'launcher token',
                  onPressed: () => _update(
                      () => _obscureLauncherToken = !_obscureLauncherToken),
                ),
              ),
              below: _launcherTokenHeldBack
                  ? _heldBackLauncherTokenChoice(context)
                  : null,
            ),
            _ActionRow(
              buttons: [
                AsyncActionButton(
                  buttonKey: const Key('settings-test-launcher'),
                  label: 'Test host control',
                  busyLabel: 'Testing…',
                  doneLabel: null,
                  icon: Icons.power_settings_new_outlined,
                  onPressed: _testLauncher,
                ),
              ],
              outcome: launcherOutcome,
              onDismiss: () => _update(() => _launcherOutcome = null),
            ),
          ],
        ),
        _advancedSection(context),
      ],
    );
  }

  /// Chat timeouts: the wait for a reply to start and the silence limit, in
  /// seconds.
  Widget _advancedSection(BuildContext context) {
    final totalError = chatTimeoutError(_chatTimeout.text);
    final stallError = streamStallError(_streamStall.text);
    Widget seconds({
      required String label,
      required String description,
      required Key fieldKey,
      required TextEditingController controller,
      required bool modified,
      required String hint,
      required String? error,
    }) =>
        SettingsFieldRow(
          label: label,
          description: description,
          modified: modified,
          field: LabeledTextField(
            fieldKey: fieldKey,
            label: label,
            controller: controller,
            mono: true,
            hint: hint,
            textAlign: TextAlign.end,
            suffixText: ' seconds',
            keyboardType: TextInputType.number,
            inputFormatters: [
              FilteringTextInputFormatter.digitsOnly,
              LengthLimitingTextInputFormatter(7),
            ],
          ),
          below: error == null ? null : FieldNote(StatusKind.warn, error),
        );
    return SettingsSection(
      key: const Key('settings-advanced-section'),
      title: 'Advanced',
      description: 'How long the app waits on a chat turn before giving up. '
          'Blank uses the default.',
      children: [
        seconds(
          label: 'Wait for a reply to start',
          description: 'How long to wait for the first response before giving '
              'up. A streamed turn stops at 30 minutes in total, wait included. '
              '$chatTimeoutMinSeconds to $chatTimeoutMaxSeconds seconds.',
          fieldKey: const Key('settings-chat-timeout'),
          controller: _chatTimeout,
          modified: _chatTimeoutChanged,
          hint: '$chatTimeoutDefaultSeconds',
          error: totalError,
        ),
        seconds(
          label: 'Stream stall timeout',
          description: 'How long a streaming reply may send nothing, '
              'keep-alives included, before it is abandoned. '
              '$streamStallMinSeconds to $streamStallMaxSeconds seconds.',
          fieldKey: const Key('settings-stream-stall'),
          controller: _streamStall,
          modified: _streamStallChanged,
          hint: '$streamStallDefaultSeconds',
          error: stallError,
        ),
      ],
    );
  }

  /// The staged key belongs to another server: say it is held back, and
  /// offer the explicit ways to settle it.
  Widget _heldBackKeyChoice(BuildContext context) {
    final here = _SettingsScreenState._hostOr(_server.text, 'this server');
    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        FieldNote(
          StatusKind.warn,
          'This API key was entered for $_keyHeldFor, so it is not '
          'sent to $here. If it is the key for $here too, choose "Use this '
          'key for $here". For a different key, clear this one and enter '
          'the other, or paste it over the whole field. Save waits for one '
          'of those.',
          key: const Key('settings-key-held-back'),
        ),
        const SizedBox(height: SonderSpace.xs),
        Wrap(
          spacing: SonderSpace.sm,
          runSpacing: SonderSpace.xs,
          children: [
            OutlinedButton(
              key: const Key('settings-key-use-here'),
              onPressed: _useKeyHere,
              child: Text('Use this key for $here'),
            ),
            TextButton(
              key: const Key('settings-key-clear'),
              onPressed: _key.clear,
              child: const Text('Clear key'),
            ),
          ],
        ),
      ],
    );
  }

  /// The staged launcher token belongs to another launcher: say it is held
  /// back, and offer the explicit ways to settle it.
  Widget _heldBackLauncherTokenChoice(BuildContext context) {
    final here =
        _SettingsScreenState._hostOr(_launcherUrl.text, 'this launcher');
    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        FieldNote(
          StatusKind.warn,
          'This token was entered for $_launcherTokenHeldFor, so it is '
          'not sent to $here. If it is the token for $here too, choose '
          '"Use this token for $here". For a different token, clear this '
          'one and enter the other, or paste it over the whole field. Save '
          'waits for one of those.',
          key: const Key('settings-launcher-token-held-back'),
        ),
        const SizedBox(height: SonderSpace.xs),
        Wrap(
          spacing: SonderSpace.sm,
          runSpacing: SonderSpace.xs,
          children: [
            OutlinedButton(
              key: const Key('settings-launcher-token-use-here'),
              onPressed: _useLauncherTokenHere,
              child: Text('Use this token for $here'),
            ),
            TextButton(
              key: const Key('settings-launcher-token-clear'),
              onPressed: _launcherToken.clear,
              child: const Text('Clear token'),
            ),
          ],
        ),
      ],
    );
  }

  /// The per-host choice for a plain-HTTP server with a key typed.
  Widget _cleartextKeyChoice(BuildContext context) {
    final hostKey = CleartextKeyPolicy.hostKeyOf(_server.text);
    final allowed = _cleartextKeyHosts.contains(hostKey);
    final text = Theme.of(context).textTheme;
    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        FieldNote(
          StatusKind.warn,
          allowed
              ? 'The API key is sent to $hostKey over unencrypted HTTP. '
                  'Anyone on the network path can read and reuse it.'
              : 'The API key is not sent to $hostKey: this address uses '
                  'unencrypted HTTP. Use HTTPS, or allow this host.',
          key: const Key('settings-cleartext-key-warning'),
        ),
        const SizedBox(height: SonderSpace.xs),
        // Its own Material: the card's surface would hide the tile's ink.
        Material(
          type: MaterialType.transparency,
          child: CheckboxListTile(
            key: const Key('settings-cleartext-key-allow'),
            contentPadding: EdgeInsets.zero,
            controlAffinity: ListTileControlAffinity.leading,
            value: allowed,
            title: Text('Send the API key to $hostKey over unencrypted HTTP',
                style: text.bodyMedium?.copyWith(fontWeight: FontWeight.w500)),
            subtitle: Text(
                'Only on a network you trust. This host and port only.',
                style: text.bodySmall),
            onChanged: hostKey.isEmpty
                ? null
                : (v) => _setHostAllowed(hostKey, v == true),
          ),
        ),
      ],
    );
  }
}

/// What "Test connection" found: the reachability word, what it means, and
/// the PC-side fix when there is one.
class _DiagnosisView extends StatelessWidget {
  final ConnectionDiagnosis diagnosis;
  final ValueChanged<String> onCopy;

  const _DiagnosisView({required this.diagnosis, required this.onCopy});

  @override
  Widget build(BuildContext context) {
    final tokens = SonderTokens.of(context);
    final text = Theme.of(context).textTheme;
    final setting = diagnosis.serverSetting;
    final hint = diagnosis.adbHint;
    final mark = StatusMark(diagnosis.state.status,
        word: diagnosis.state.word, size: 12.5);
    final body = Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Text(diagnosis.title,
            style: text.bodyMedium?.copyWith(color: tokens.text)),
        if (diagnosis.detail.isNotEmpty)
          Padding(
            padding: const EdgeInsets.only(top: SonderSpace.xxs),
            child: Text(diagnosis.detail, style: text.bodySmall),
          ),
        if (hint != null)
          Padding(
            padding: const EdgeInsets.only(top: SonderSpace.xs),
            child: Text('${SonderStrings.hintLabel} $hint',
                style: text.bodySmall?.copyWith(color: tokens.muted)),
          ),
        if (setting != null)
          Padding(
            padding: const EdgeInsets.only(top: SonderSpace.xs),
            child: Wrap(
              spacing: SonderSpace.sm,
              runSpacing: SonderSpace.xs,
              crossAxisAlignment: WrapCrossAlignment.center,
              children: [
                Text(setting, style: tokens.mono(12.5)),
                TextButton.icon(
                  onPressed: () => onCopy(setting),
                  icon: const Icon(Icons.copy_outlined, size: 16),
                  label: const Text('Copy server setting'),
                ),
              ],
            ),
          ),
      ],
    );
    return Semantics(
      key: const Key('settings-connection-notice'),
      container: true,
      liveRegion: true,
      child: LayoutBuilder(builder: (context, constraints) {
        if (constraints.maxWidth < 420) {
          return Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [mark, const SizedBox(height: SonderSpace.xs), body],
          );
        }
        return Row(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Padding(padding: const EdgeInsets.only(top: SonderSpace.xxs), child: mark),
            const SizedBox(width: SonderSpace.md),
            Expanded(child: body),
          ],
        );
      }),
    );
  }
}

/// One allowed plain-HTTP host: its `host:port` and a switch.
class _HostRow extends StatelessWidget {
  final String host;
  final bool allowed;
  final bool modified;
  final ValueChanged<bool> onChanged;

  const _HostRow({
    required this.host,
    required this.allowed,
    required this.modified,
    required this.onChanged,
  });

  @override
  Widget build(BuildContext context) {
    final tokens = SonderTokens.of(context);
    return MergeSemantics(
      child: HoverSurface(
        onTap: () => onChanged(!allowed),
        borderRadius: BorderRadius.zero,
        child: Container(
          constraints: const BoxConstraints(minHeight: 48),
          padding: const EdgeInsets.symmetric(
              horizontal: SonderSpace.lg, vertical: SonderSpace.xs),
          child: Row(children: [
            Expanded(
              child: Row(children: [
                Flexible(
                  child: Text(host,
                      overflow: TextOverflow.ellipsis,
                      style: tokens.mono(13,
                          color: allowed ? tokens.text : tokens.muted)),
                ),
                if (modified) ...[
                  const SizedBox(width: SonderSpace.sm),
                  const ModifiedDot(),
                ],
              ]),
            ),
            Switch(value: allowed, onChanged: onChanged),
          ]),
        ),
      ),
    );
  }
}

/// Dialog that asks for a friendly name for a saved runtime connection profile.
class _SaveProfileDialog extends StatefulWidget {
  final String url;
  final String initialName;

  const _SaveProfileDialog({required this.url, required this.initialName});

  @override
  State<_SaveProfileDialog> createState() => _SaveProfileDialogState();
}

class _SaveProfileDialogState extends State<_SaveProfileDialog> {
  late final TextEditingController _controller =
      TextEditingController(text: widget.initialName);
  String? _errorText;

  @override
  void dispose() {
    _controller.dispose();
    super.dispose();
  }

  void _submit() {
    final value = _controller.text.trim();
    if (value.isEmpty) {
      setState(() => _errorText = 'Enter a profile name.');
      return;
    }
    Navigator.of(context).pop(value);
  }

  @override
  Widget build(BuildContext context) {
    return AlertDialog(
      title: const Text('Save connection profile'),
      content: Column(
        mainAxisSize: MainAxisSize.min,
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          Text(
            'Save ${widget.url} under a name you recognize. The profile '
            "stores this name and URL only; the API key isn't saved per "
            'profile.',
            style: Theme.of(context).textTheme.bodySmall,
          ),
          const SizedBox(height: SonderSpace.md),
          TextField(
            key: const Key('settings-profile-name-field'),
            controller: _controller,
            autofocus: true,
            decoration: InputDecoration(
              labelText: 'Profile name',
              hintText: 'Home PC, Laptop…',
              errorText: _errorText,
            ),
            onSubmitted: (_) => _submit(),
          ),
        ],
      ),
      actions: [
        TextButton(
          onPressed: () => Navigator.of(context).pop(),
          child: const Text('Cancel'),
        ),
        FilledButton(
          key: const Key('settings-profile-save-confirm'),
          onPressed: _submit,
          child: const Text('Save profile'),
        ),
      ],
    );
  }
}

/// A row of buttons that act on the section above, and their result.
class _ActionRow extends StatelessWidget {
  final List<Widget> buttons;
  final ActionOutcome? outcome;
  final VoidCallback onDismiss;

  const _ActionRow({
    required this.buttons,
    required this.outcome,
    required this.onDismiss,
  });

  @override
  Widget build(BuildContext context) {
    final outcome = this.outcome;
    return Padding(
      padding: const EdgeInsets.fromLTRB(
          SonderSpace.lg, SonderSpace.md, SonderSpace.lg, SonderSpace.md),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          Wrap(
            spacing: SonderSpace.sm,
            runSpacing: SonderSpace.sm,
            children: buttons,
          ),
          SonderReveal(
            visible: outcome != null,
            child: outcome == null
                ? const SizedBox.shrink()
                : Padding(
                    padding: const EdgeInsets.only(top: SonderSpace.md),
                    child: OutcomeView(outcome, onDismiss: onDismiss),
                  ),
          ),
        ],
      ),
    );
  }
}
