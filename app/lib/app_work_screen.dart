import 'package:flutter/material.dart';
import 'app_control.dart';
import 'theme.dart';
import 'workspace_ui.dart';

class AppWorkScreen extends StatefulWidget {
  final AppControlClient client;
  const AppWorkScreen({super.key, required this.client});
  @override
  State<AppWorkScreen> createState() => _AppWorkScreenState();
}

class _AppWorkScreenState extends State<AppWorkScreen> {
  final _prompt = TextEditingController();
  final _focus = FocusNode();
  String? _notice;
  late int _generation;
  bool _leave = false;
  AppControlClient get client => widget.client;
  @override
  void initState() {
    super.initState();
    _generation = client.contextRevision;
    _prompt.text = client.workPrompt;
    client.addListener(_changed);
    _prompt.addListener(_changed);
  }

  @override
  void didUpdateWidget(covariant AppWorkScreen oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (oldWidget.client != widget.client) {
      oldWidget.client.removeListener(_changed);
      _generation = client.contextRevision;
      _prompt.text = client.workPrompt;
      _notice = null;
      client.addListener(_changed);
    }
  }

  void _changed() {
    if (!mounted) return;
    if (_generation != client.contextRevision) {
      _generation = client.contextRevision;
      _prompt.clear();
      _notice =
          'App control changed. Return to server conversations to reconnect.';
    }
    setState(() {});
  }

  @override
  void dispose() {
    client.removeListener(_changed);
    _prompt.dispose();
    _focus.dispose();
    super.dispose();
  }

  Future<void> _perform(Future<void> Function() action) async {
    setState(() => _notice = null);
    try {
      await action();
    } on AppControlFailure catch (error) {
      if (!mounted) return;
      setState(() => _notice = switch (error.code) {
            'APP_WORK_APPROVAL_PENDING' =>
              'Host approval is required before this work can run.',
            'APP_WORK_UNAVAILABLE' ||
            'APP_CONTROL_ROUTE_NOT_FOUND' =>
              'Managed work is not available on this server. No execution was confirmed.',
            'APP_RECOVERY_UNAVAILABLE' =>
              'Recovery is unavailable on this server right now. Wait a moment and refresh, or finish verification from the host console.',
            'APP_RECOVERY_BUSY' ||
            'APP_WORK_BUSY' ||
            'APP_CONTROL_BUSY' ||
            'APP_CONTROL_CAPACITY' =>
              'The server is busy with another control or recovery request. Wait a moment, then try again.',
            'APP_WORK_APPROVAL_UNKNOWN' =>
              'The approval outcome is unknown. Check status; do not submit another run.',
            'WORK_SELECTION_CHANGED' =>
              'The selected conversation changed. This work cannot be controlled from the new selection.',
            'INVALID_WORK_ID' =>
              'Enter the full 64-character lowercase hex server reference ID for the task.',
            'WORK_RECOVERY_NOT_READY' =>
              'That recovery step is not available right now. Refresh recovery to check the current step.',
            'APP_BINDING_NOT_FOUND' =>
              'The server could not find that task or recovery session on this conversation. Check the ID or refresh your conversation.',
            'INVALID_REQUEST' => 'Enter a task of at most 8,000 UTF-8 bytes.',
            'APP_CONTROL_AUTH_REQUIRED' ||
            'SESSION_REQUIRED' ||
            'CONTEXT_REQUIRED' =>
              'Your control session is unavailable. Return to server conversations.',
            'APP_CONTROL_CONFLICT' ||
            'APP_CONTROL_GRANT_CHANGED' =>
              'Server authority changed. Refresh your conversation selection before continuing.',
            _ => error.unknown
                ? 'The request outcome is unknown. Keep this screen open and check the same request or status.'
                : 'The server could not confirm this request. Review the current session and try again.'
          });
      if (error.code == 'INVALID_REQUEST') _focus.requestFocus();
    } catch (_) {
      if (mounted) {
        setState(() => _notice =
            'The request could not be confirmed. Check status before attempting another action.');
      }
    }
  }

  Future<void> _back(bool didPop) async {
    if (didPop) return;
    final leave = await showDialog<bool>(
        context: context,
        builder: (context) => AlertDialog(
                title: const Text('Discard this draft?'),
                content: const Text(
                    'This task has not been prepared. Its draft is only held on this screen.'),
                actions: [
                  TextButton(
                      onPressed: () => Navigator.pop(context, false),
                      child: const Text('Keep editing')),
                  FilledButton(
                      onPressed: () => Navigator.pop(context, true),
                      child: const Text('Discard draft'))
                ]));
    if (leave == true && mounted) {
      setState(() => _leave = true);
      Navigator.pop(context);
    }
  }

  Future<void> _promptLoadWork() async {
    var entered = '';
    final submitted = await showDialog<String>(
      context: context,
      builder: (dialogContext) => AlertDialog(
        title: const Text('Load existing task'),
        content: Column(
          mainAxisSize: MainAxisSize.min,
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            const Text(
              'Enter the 64-character server reference ID from an earlier task on this conversation.',
            ),
            const SizedBox(height: SonderSpace.md),
            TextField(
              key: const Key('load-work-id'),
              autofocus: true,
              onChanged: (value) => entered = value,
              decoration: const InputDecoration(
                labelText: 'Server reference ID',
                hintText: '64 lowercase hex characters',
              ),
            ),
          ],
        ),
        actions: [
          TextButton(
            onPressed: () => Navigator.pop(dialogContext),
            child: const Text('Cancel'),
          ),
          FilledButton(
            onPressed: () => Navigator.pop(dialogContext, entered),
            child: const Text('Load task'),
          ),
        ],
      ),
    );
    if (submitted == null || !mounted) return;
    await _perform(() => client.loadWork(submitted));
  }

  (String title, String message) _recoveryCopy(AppWorkRecovery recovery) {
    if (client.workRecoveryActionUnknown || recovery.phase == 'unknown') {
      return (
        'Recovery outcome unknown',
        'The server could not confirm the last recovery step. Tap Refresh recovery to check its status, or tap Close recovery to release this recovery session without repeating the step.',
      );
    }
    if (recovery.busy ||
        const {'preparing', 'running', 'queued', 'verifying'}
            .contains(recovery.phase)) {
      return (
        'Recovery in progress',
        'The server is working on the current recovery step. Tap Refresh recovery to check whether the next step is ready.',
      );
    }
    return switch (recovery.phase) {
      'prepared' => (
          'Recovery ready to attach',
          'Recovery is prepared for this task. Tap Attach recovery to reconnect to the saved host session, or tap Close recovery to stop.',
        ),
      'attachment_pending' => (
          'Host approval needed to attach',
          'Reconnecting to the saved host session requires host approval. Ask the host operator to approve the request ID below, then tap Attach after approval.',
        ),
      'attached' => (
          'Attached · ready for verification',
          'This app is reconnected to the saved host session. Tap Resume verification to run or check the verification steps, or tap Close recovery to stop.',
        ),
      'approval_pending' => (
          'Host approval needed for verification',
          'Running verification requires host approval. Ask the host operator to approve the request ID below, then tap Resume after approval.',
        ),
      'failed' || 'refused' => (
          'Verification failed',
          'A verification check failed on the host, so the task could not be marked verified. Tap Close recovery here, then inspect the repository on the host before starting a new task.',
        ),
      'terminal' ||
      'certified' ||
      'certified_after_return' ||
      'not_required' =>
        (
          'Verification finished',
          'The server finished verifying this task and recorded the result. Tap Close recovery when you are done reviewing this status.',
        ),
      'closed' => (
          'Recovery closed',
          'This recovery session is closed. If the task still needs verification, you can prepare a new recovery attempt below.',
        ),
      _ => (
          'Recovery status',
          'Tap Refresh recovery to check the latest server state, or tap Close recovery to end this recovery session.',
        ),
    };
  }

  Widget _recoverySection(BuildContext context, AppManagedWork work) {
    final recovery = client.workRecovery;
    final canAct = !client.busy && client.workScopeCurrent;
    final needsRecovery = work.state == 'verification_pending' ||
        (work.state == 'unknown' && work.verificationIdentity != null);
    if (!needsRecovery &&
        !client.workRecoveryPreparationPending &&
        recovery == null) {
      return const SizedBox.shrink();
    }
    final activeRecovery = recovery != null && recovery.phase != 'closed';
    final copy = recovery == null ? null : _recoveryCopy(recovery);
    final approval = recovery?.approval ??
        (recovery == null ? work.verificationApproval : null);

    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        const SizedBox(height: SonderSpace.xxl),
        const Divider(),
        const SizedBox(height: SonderSpace.md),
        Text(
          copy?.$1 ?? 'Task recovery',
          style: Theme.of(context).textTheme.titleSmall,
        ),
        const SizedBox(height: SonderSpace.sm),
        WorkspaceNotice(
          message: copy?.$2 ??
              (work.state == 'verification_pending'
                  ? 'The task finished its turn on the host, and verification is waiting to be resumed. Prepare recovery below to reconnect and finish verification.'
                  : 'The task stopped with an unconfirmed verification status. Prepare recovery below to reconnect and check or finish verification.'),
          tone: (client.workRecoveryActionUnknown ||
                  recovery?.phase == 'unknown' ||
                  recovery?.phase == 'failed' ||
                  recovery?.phase == 'refused')
              ? NoticeTone.warning
              : NoticeTone.info,
        ),
        if (approval != null && (recovery == null || recovery.phase != 'closed')) ...[
          const SizedBox(height: SonderSpace.md),
          const Text(
            'Approval request ID for the host operator (this app cannot grant approval):',
          ),
          const SizedBox(height: SonderSpace.xs),
          SelectableText(approval.callId),
        ],
        const SizedBox(height: SonderSpace.lg),
        Wrap(
          spacing: SonderSpace.md,
          runSpacing: SonderSpace.md,
          children: [
            if (!activeRecovery &&
                !client.workRecoveryPreparationPending &&
                client.canPrepareWorkRecovery)
              FilledButton(
                onPressed:
                    canAct ? () => _perform(client.prepareWorkRecovery) : null,
                child: const Text('Prepare recovery'),
              ),
            if (client.workRecoveryPreparationPending)
              OutlinedButton(
                onPressed: canAct
                    ? () => _perform(client.retryWorkRecoveryPreparation)
                    : null,
                child: const Text('Check same recovery'),
              ),
            if (activeRecovery &&
                !recovery.busy &&
                !client.workRecoveryActionUnknown &&
                (recovery.phase == 'prepared' ||
                    recovery.phase == 'attachment_pending'))
              FilledButton(
                onPressed:
                    canAct ? () => _perform(client.attachWorkRecovery) : null,
                child: Text(
                  recovery.phase == 'attachment_pending'
                      ? 'Attach after approval'
                      : 'Attach recovery',
                ),
              ),
            if (activeRecovery &&
                !recovery.busy &&
                !client.workRecoveryActionUnknown &&
                (recovery.phase == 'attached' ||
                    recovery.phase == 'approval_pending'))
              FilledButton(
                onPressed:
                    canAct ? () => _perform(client.resumeWorkRecovery) : null,
                child: Text(
                  recovery.phase == 'approval_pending'
                      ? 'Resume after approval'
                      : 'Resume verification',
                ),
              ),
            if (activeRecovery)
              OutlinedButton.icon(
                onPressed:
                    canAct ? () => _perform(client.refreshWorkRecovery) : null,
                icon: const Icon(Icons.refresh),
                label: const Text('Refresh recovery'),
              ),
            if (activeRecovery)
              OutlinedButton(
                onPressed:
                    canAct ? () => _perform(client.closeWorkRecovery) : null,
                child: const Text('Close recovery'),
              ),
          ],
        ),
      ],
    );
  }

  @override
  Widget build(BuildContext context) {
    final work = client.work;
    final pending = client.workApproval;
    final available = client.hasSession &&
        client.selectionKnown &&
        client.selection?.bindingId != null;
    final locked = work != null ||
        client.workPreparationPending ||
        client.workRecoveryPreparationPending;
    final status = client.workExecutionUnknown && work?.state == 'prepared'
        ? 'Execution outcome unknown'
        : switch (work?.state) {
            'prepared' => 'Prepared · not started',
            'admitted' || 'run_binding' => 'Accepted · waiting for host',
            'running' => 'Running',
            'verification_pending' => 'Verification needs approval',
            'unknown' => 'Outcome unknown',
            'terminal' => 'Host turn recorded',
            _ => 'Prepare a task'
          };
    return PopScope(
        canPop: _leave || _prompt.text.isEmpty || locked,
        onPopInvokedWithResult: (didPop, _) => _back(didPop),
        child: Scaffold(
            appBar: AppBar(title: const Text('Managed work')),
            body: SafeArea(
                child: Align(
                    alignment: Alignment.topCenter,
                    child: ConstrainedBox(
                        constraints:
                            BoxConstraints(maxWidth: ReadingWidth.of(context)),
                        child: ListView(
                            padding: const EdgeInsets.all(SonderSpace.xl),
                            children: [
                              SizedBox(
                                  height: 4,
                                  child: client.busy
                                      ? const LinearProgressIndicator()
                                      : null),
                              const SizedBox(height: SonderSpace.xl),
                              Text(status,
                                  style: Theme.of(context)
                                      .textTheme
                                      .headlineSmall),
                              const SizedBox(height: SonderSpace.sm),
                              Text(
                                  '${client.project ?? 'No project'} · ${client.origin ?? 'Server unavailable'}',
                                  style: Theme.of(context).textTheme.bodySmall),
                              const SizedBox(height: SonderSpace.xl),
                              const WorkspaceNotice(
                                  message:
                                      'Prepare first, then explicitly run on the selected server conversation. Server support and host approval are required.'),
                              if (_notice != null) ...[
                                const SizedBox(height: SonderSpace.md),
                                WorkspaceNotice(
                                    message: _notice!, tone: NoticeTone.warning)
                              ],
                              if (!available ||
                                  locked && !client.workScopeCurrent) ...[
                                const SizedBox(height: SonderSpace.md),
                                const WorkspaceNotice(
                                    message:
                                        'This selection is no longer available. Return to server conversations. Reconnecting does not automatically resume this work.',
                                    tone: NoticeTone.warning)
                              ],
                              const SizedBox(height: SonderSpace.xxl),
                              TextField(
                                  key: const Key('work-prompt'),
                                  controller: _prompt,
                                  focusNode: _focus,
                                  readOnly: locked,
                                  enabled: available && !client.busy,
                                  minLines: 5,
                                  maxLines: 12,
                                  decoration: InputDecoration(
                                      labelText: 'Task',
                                      hintText:
                                          'Describe the repository work to perform',
                                      helperText: locked
                                          ? (_prompt.text.isEmpty
                                              ? 'Loaded from the server by reference ID. Original prompt text is not stored here.'
                                              : 'Original task sent for preparation.')
                                          : 'Your draft stays in this app until you prepare it.')),
                              const SizedBox(height: SonderSpace.lg),
                              Text(
                                  'Automatic model route · 8 steps · web and location off',
                                  style: Theme.of(context).textTheme.bodySmall),
                              const SizedBox(height: SonderSpace.xl),
                              Wrap(spacing: SonderSpace.md, runSpacing: SonderSpace.md, children: [
                                if (!locked) ...[
                                  FilledButton(
                                      onPressed: !client.busy && available
                                          ? () => _perform(() =>
                                              client.prepareWork(
                                                  prompt: _prompt.text))
                                          : null,
                                      child: const Text('Prepare task')),
                                  OutlinedButton(
                                      onPressed: !client.busy && available
                                          ? _promptLoadWork
                                          : null,
                                      child: const Text('Load existing task')),
                                ],
                                if (client.workPreparationPending)
                                  OutlinedButton(
                                      onPressed: !client.busy &&
                                              client.workScopeCurrent
                                          ? () => _perform(
                                              client.retryWorkPreparation)
                                          : null,
                                      child:
                                          const Text('Check same preparation')),
                                if (work?.state == 'prepared')
                                  FilledButton(
                                      onPressed: !client.busy &&
                                              client.workScopeCurrent &&
                                              !client.workExecutionUnknown
                                          ? () => _perform(client.executeWork)
                                          : null,
                                      child: Text(pending == null
                                          ? 'Run prepared task'
                                          : 'Retry after host approval')),
                                if (work != null)
                                  OutlinedButton.icon(
                                      onPressed: !client.busy &&
                                              client.workScopeCurrent
                                          ? () => _perform(client.refreshWork)
                                          : null,
                                      icon: const Icon(Icons.refresh),
                                      label: const Text('Refresh status')),
                              ]),
                              if (pending != null) ...[
                                const SizedBox(height: SonderSpace.xxl),
                                const Divider(),
                                const Text(
                                    'Ask the host operator to review this exact approval request. This app cannot grant approval.'),
                                const SizedBox(height: SonderSpace.sm),
                                SelectableText(pending.callId)
                              ],
                              if (client.workExecutionUnknown) ...[
                                const SizedBox(height: SonderSpace.lg),
                                const WorkspaceNotice(
                                    message:
                                        'Execution may have been admitted. Only status checks are available here; another run will not be submitted.',
                                    tone: NoticeTone.warning)
                              ],
                              if (work != null) ...[
                                const SizedBox(height: SonderSpace.xxl),
                                const Divider(),
                                Text('Server reference',
                                    style:
                                        Theme.of(context).textTheme.titleSmall),
                                const SizedBox(height: SonderSpace.sm),
                                SelectableText(work.id),
                                const SizedBox(height: SonderSpace.lg),
                                WorkspaceNotice(
                                    message: work.state ==
                                            'verification_pending'
                                        ? 'Verification approval is pending on the host. Status alone does not resume the task; use Task recovery below to reconnect and finish verification.'
                                        : 'This view shows server status only. A recorded host turn does not confirm success. Task output is not available in this view.'),
                                _recoverySection(context, work),
                              ],
                            ]))))));
  }
}
