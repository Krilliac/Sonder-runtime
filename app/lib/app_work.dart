part of 'app_control.dart';

String _digest(Object? value) {
  if (value is! String || !RegExp(r'^[0-9a-f]{64}$').hasMatch(value)) {
    throw const AppControlFailure('INVALID_RESPONSE');
  }
  return value;
}

class AppWorkApproval {
  final String callId, digest;
  final DateTime expiresAt;
  const AppWorkApproval(this.callId, this.digest, this.expiresAt);
  factory AppWorkApproval.decode(Object? raw) {
    final value = _object(raw);
    final digest = _digest(value['call_digest']);
    if (value['tool'] != 'workspace_run' ||
        value['surface'] != 'app-control' ||
        value['call_id'] != digest.substring(0, 16)) {
      throw const AppControlFailure('INVALID_RESPONSE');
    }
    return AppWorkApproval(
        digest.substring(0, 16), digest, _expiry(value['expires_at']));
  }
}

class AppManagedWork {
  final String id, state, project, tier;
  final int revision, maxSteps;
  final bool allowWeb, allowLocation;
  final DateTime expiresAt;
  final AppWorkApproval? verificationApproval;
  final Map<String, Object?>? verificationIdentity;
  final String? completion;
  const AppManagedWork(
      {required this.id,
      required this.state,
      required this.project,
      required this.tier,
      required this.revision,
      required this.maxSteps,
      required this.allowWeb,
      required this.allowLocation,
      required this.expiresAt,
      this.verificationApproval,
      this.verificationIdentity,
      this.completion});
  factory AppManagedWork.decode(Object? raw) {
    final value = _object(raw);
    final options = _object(value['options']);
    const states = {
      'prepared',
      'admitted',
      'run_binding',
      'running',
      'verification_pending',
      'unknown',
      'terminal'
    };
    final steps = _integer(options['max_steps']);
    if (!states.contains(value['state']) ||
        steps < 1 ||
        steps > 100 ||
        options['allow_web'] is! bool ||
        options['allow_location'] is! bool) {
      throw const AppControlFailure('INVALID_RESPONSE');
    }
    AppWorkApproval? pending;
    Map<String, Object?>? pendingIdentity;
    if (value['pending'] != null) {
      final p = _object(value['pending']);
      if (p['kind'] != 'verification_approval') {
        throw const AppControlFailure('INVALID_RESPONSE');
      }
      final identity = _object(p['identity']);
      for (final key in ['bundle_digest', 'projection_digest']) {
        _digest(identity[key]);
      }
      for (final key in ['continuation_id', 'verification_id', 'command_id']) {
        _id(identity[key]);
      }
      if (identity['parent_session_id'] is! String ||
          (identity['parent_session_id'] as String).length > 256) {
        throw const AppControlFailure('INVALID_RESPONSE');
      }
      for (final key in [
        'generation',
        'parent_grant_revision',
        'projection_revision'
      ]) {
        _integer(identity[key]);
      }
      pendingIdentity = Map.unmodifiable({
        for (final key in [
          'continuation_id',
          'verification_id',
          'parent_session_id',
          'parent_grant_revision',
          'generation',
          'bundle_digest',
          'command_id',
          'projection_digest',
          'projection_revision'
        ])
          key: identity[key]
      });
      pending = AppWorkApproval.decode(p['approval']);
    }
    String? completion;
    if (value['completion'] != null) {
      final c = _object(value['completion'])['phase'];
      if (!const {
            'not_required',
            'refused',
            'certified',
            'certified_after_return'
          }.contains(c) ||
          value['state'] != 'terminal') {
        throw const AppControlFailure('INVALID_RESPONSE');
      }
      completion = c as String;
    }
    return AppManagedWork(
        id: _digest(value['work_id']),
        state: value['state'] as String,
        project: _id(value['project']),
        tier: _id(options['tier']),
        revision: _integer(value['revision']),
        maxSteps: steps,
        allowWeb: options['allow_web'] as bool,
        allowLocation: options['allow_location'] as bool,
        expiresAt: _expiry(value['expires_at']),
        verificationApproval: pending,
        verificationIdentity: pendingIdentity,
        completion: completion);
  }
}

class _RecoveryPreparation {
  final String workId, attachmentCommandId, completionCommandId, body;
  const _RecoveryPreparation(
    this.workId,
    this.attachmentCommandId,
    this.completionCommandId,
    this.body,
  );
  factory _RecoveryPreparation.prepare(String workId) {
    final attachment = newAgentCommandId();
    final completion = newAgentCommandId();
    return _RecoveryPreparation(
      workId,
      attachment,
      completion,
      jsonEncode({
        'attachment_command_id': attachment,
        'completion_command_id': completion,
      }),
    );
  }
}

class AppWorkRecovery {
  final String attemptId, workId, phase, code;
  final bool busy;
  final AppWorkApproval? approval;
  final AppManagedWork? work;
  const AppWorkRecovery({
    required this.attemptId,
    required this.workId,
    required this.phase,
    required this.code,
    required this.busy,
    this.approval,
    this.work,
  });
  factory AppWorkRecovery.decode(Object? raw) {
    final value = _object(raw);
    const phases = {
      'preparing',
      'prepared',
      'attachment_pending',
      'attached',
      'approval_pending',
      'running',
      'queued',
      'verifying',
      'failed',
      'refused',
      'not_required',
      'certified',
      'certified_after_return',
      'unknown',
      'terminal',
      'closed',
    };
    final phase = _id(value['phase']);
    final rawCode = value['code'];
    if (!phases.contains(phase) ||
        value['busy'] is! bool ||
        rawCode is! String ||
        (rawCode.isNotEmpty &&
            !RegExp(r'^[A-Za-z0-9_-]{1,128}$').hasMatch(rawCode))) {
      throw const AppControlFailure('INVALID_RESPONSE');
    }
    return AppWorkRecovery(
      attemptId: _digest(value['attempt_id']),
      workId: _digest(value['work_id']),
      phase: phase,
      code: rawCode,
      busy: value['busy'] as bool,
      approval: value['approval'] == null
          ? null
          : AppWorkApproval.decode(value['approval']),
      work: value['work'] == null
          ? null
          : AppManagedWork.decode(value['work']),
    );
  }
}

class AppRecoveryItem {
  final String continuationId, parentSessionId, ownerState, authorityState;
  final String attachmentState, verificationPhase, verificationCode;
  final int epoch;
  final DateTime expiresAt;
  final AppWorkApproval? pendingApproval;
  const AppRecoveryItem({
    required this.continuationId,
    required this.parentSessionId,
    required this.epoch,
    required this.ownerState,
    required this.expiresAt,
    required this.authorityState,
    this.attachmentState = '',
    this.verificationPhase = '',
    this.verificationCode = '',
    this.pendingApproval,
  });
  factory AppRecoveryItem.decode(Object? raw) {
    final value = _object(raw);
    final parent = value['parent_session_id'];
    if (parent is! String || parent.isEmpty || parent.length > 256) {
      throw const AppControlFailure('INVALID_RESPONSE');
    }
    String optionalToken(Object? v) {
      if (v == null || v == '') return '';
      return _id(v);
    }

    return AppRecoveryItem(
      continuationId: _id(value['continuation_id']),
      parentSessionId: parent,
      epoch: _integer(value['epoch']),
      ownerState: _id(value['owner_state']),
      expiresAt: _expiry(value['expires_at']),
      authorityState: _id(value['authority_state']),
      attachmentState: optionalToken(value['attachment_state']),
      verificationPhase: optionalToken(value['verification_phase']),
      verificationCode: optionalToken(value['verification_code']),
      pendingApproval: value['pending_approval'] == null
          ? null
          : AppWorkApproval.decode(value['pending_approval']),
    );
  }
}

extension AppControlWork on AppControlClient {
  AppManagedWork? get work => _work;
  String get workPrompt => _workPrompt;
  AppWorkApproval? get workApproval => _workApproval;
  bool get workPreparationPending => _workCommand != null;
  bool get workExecutionUnknown => _workExecutionUnknown;
  AppWorkRecovery? get workRecovery => _workRecovery;
  bool get workRecoveryPreparationPending => _recoveryPreparation != null;
  bool get workRecoveryActionUnknown => _workRecoveryActionUnknown;
  List<AppRecoveryItem> get recoveryItems => _recoveryItems;
  int? get recoveryNextPosition => _recoveryNextPosition;
  bool get canPrepareWorkRecovery =>
      workScopeCurrent &&
      _work != null &&
      (_work!.state == 'verification_pending' ||
          (_work!.state == 'unknown' && _work!.verificationIdentity != null)) &&
      (_workRecovery == null || _workRecovery!.phase == 'closed');
  bool get workScopeCurrent =>
      hasSession && selectionKnown && _sameWorkScope(_selection, _workScope);
  bool _sameWorkScope(AppControlSelection? a, AppControlSelection? b) =>
      a != null &&
      b != null &&
      a.bindingId != null &&
      a.id == b.id &&
      a.epoch == b.epoch &&
      a.bindingId == b.bindingId &&
      a.bindingRevision == b.bindingRevision;
  void _clearWork() {
    _workCommand = null;
    _work = null;
    _workScope = null;
    _workPrompt = '';
    _workApproval = null;
    _workExecutionUnknown = false;
    _recoveryPreparation = null;
    _workRecovery = null;
    _workRecoveryActionUnknown = false;
    _recoveryItems = const [];
    _recoveryNextPosition = null;
  }

  void _requireWorkScope() {
    if (!workScopeCurrent) {
      throw const AppControlFailure('WORK_SELECTION_CHANGED');
    }
    if (_pending != null) throw const AppControlFailure('REQUEST_PENDING');
  }

  Future<void> prepareWork({required String prompt}) {
    synchronize();
    if (_workCommand != null ||
        _work != null ||
        _pending != null ||
        !selectionKnown ||
        _selection?.bindingId == null) {
      throw const AppControlFailure('REQUEST_PENDING');
    }
    if (prompt.trim().isEmpty || utf8.encode(prompt).length > 8000) {
      throw const AppControlFailure('INVALID_REQUEST');
    }
    _workScope = _selection;
    _workPrompt = prompt;
    _workCommand = _Command.prepare('work', {
      'prompt': prompt,
      'tier': 'auto',
      'max_steps': 8,
      'allow_web': false,
      'allow_location': false
    });
    return retryWorkPreparation();
  }

  Future<void> retryWorkPreparation() => _run((generation) async {
        _requireWorkScope();
        final command = _workCommand;
        if (command == null) throw const AppControlFailure('NOTHING_PENDING');
        final Map<String, dynamic> value;
        try {
          value =
              await _request(generation, 'POST', 'work', body: command.body);
        } on AppControlFailure catch (error) {
          // A definitive refusal means the server did not create the work, so
          // the held command must not lock preparation. An unknown outcome
          // keeps the command for an idempotent retry.
          if (!error.unknown && error.code != 'CONTEXT_CHANGED') {
            _workCommand = null;
            _workScope = null;
            _workPrompt = '';
          }
          rethrow;
        }
        try {
          final next = AppManagedWork.decode(value['work']);
          final receipt = _object(value['receipt']);
          if (next.project != project ||
              next.tier != 'auto' ||
              next.maxSteps != 8 ||
              next.allowWeb ||
              next.allowLocation ||
              receipt['command_id'] != command.id ||
              receipt['action'] != 'prepare_work' ||
              receipt['result_code'] != 'COMMITTED' ||
              receipt['entity_id'] != next.id ||
              receipt['entity_revision'] != 1 ||
              receipt['selection_epoch'] != null) {
            throw const AppControlFailure('INVALID_RESPONSE');
          }
          _work = next;
          _workCommand = null;
        } catch (_) {
          throw const AppControlFailure('INVALID_RESPONSE', unknown: true);
        }
      });
  Future<void> executeWork() => _run((generation) async {
        _requireWorkScope();
        final current = _work;
        if (current == null ||
            current.state != 'prepared' ||
            _workExecutionUnknown ||
            _workCommand != null) {
          throw const AppControlFailure('WORK_NOT_DISPATCHABLE');
        }
        try {
          final value = await _request(
              generation, 'POST', 'work/${current.id}/execute',
              body: '{}');
          _acceptWork(value, current);
          _workApproval = null;
        } on AppControlFailure catch (error) {
          if (error.approval != null) {
            _workApproval = error.approval;
          } else if (error.unknown || error.code == 'INVALID_RESPONSE') {
            _workExecutionUnknown = true;
          }
          rethrow;
        }
      });
  void _acceptWork(Map<String, dynamic> value, AppManagedWork current) {
    final next = AppManagedWork.decode(value['work']);
    if (next.id != current.id ||
        next.project != current.project ||
        next.revision < current.revision ||
        next.revision == current.revision && next.state != current.state ||
        current.state != 'prepared' && next.state == 'prepared' ||
        next.tier != current.tier ||
        next.maxSteps != current.maxSteps ||
        next.allowWeb != current.allowWeb ||
        next.allowLocation != current.allowLocation ||
        next.expiresAt != current.expiresAt) {
      throw const AppControlFailure('INVALID_RESPONSE');
    }
    _work = next;
    if (next.state != 'prepared') _workApproval = null;
  }

  Future<void> refreshWork() => _run((generation) async {
        _requireWorkScope();
        final current = _work;
        if (current == null) throw const AppControlFailure('NOTHING_PENDING');
        final value = await _request(generation, 'GET', 'work/${current.id}');
        _acceptWork(value, current);
      });

  Future<void> loadWork(String workId) async {
    synchronize();
    final normalized = workId.trim().toLowerCase();
    if (!RegExp(r'^[0-9a-f]{64}$').hasMatch(normalized)) {
      throw const AppControlFailure('INVALID_WORK_ID');
    }
    if (_workCommand != null ||
        _work != null ||
        _pending != null ||
        _recoveryPreparation != null ||
        !selectionKnown ||
        _selection?.bindingId == null) {
      throw const AppControlFailure('REQUEST_PENDING');
    }
    final selected = _selection;
    await _run((generation) async {
      if (!hasSession ||
          !selectionKnown ||
          !_sameWorkScope(_selection, selected)) {
        throw const AppControlFailure('WORK_SELECTION_CHANGED');
      }
      final value = await _request(generation, 'GET', 'work/$normalized');
      final loaded = AppManagedWork.decode(value['work']);
      if (loaded.id != normalized || loaded.project != project) {
        throw const AppControlFailure('INVALID_RESPONSE');
      }
      _workScope = _selection;
      _work = loaded;
      _workPrompt = '';
      _workApproval = null;
      _workExecutionUnknown = false;
      _recoveryPreparation = null;
      _workRecovery = null;
      _workRecoveryActionUnknown = false;
    });
  }

  Future<void> loadRecovery({String? bindingId, int afterPosition = 0}) =>
      _run((generation) async {
        _integer(afterPosition);
        final targetBindingId = _id(bindingId ?? _selection?.bindingId);
        final value = await _request(
          generation,
          'GET',
          'recovery',
          query: {
            'binding_id': targetBindingId,
            'after_position': '$afterPosition',
            'limit': '32',
          },
        );
        final binding = AppConversationBinding.decode(value['binding']);
        if (binding.id != targetBindingId || binding.project != project) {
          throw const AppControlFailure('INVALID_RESPONSE');
        }
        final raw = value['items'];
        if (raw is! List || raw.length > 32) {
          throw const AppControlFailure('INVALID_RESPONSE');
        }
        final items = raw.map(AppRecoveryItem.decode).toList(growable: false);
        final next = value['next_position'] == null
            ? null
            : _integer(value['next_position']);
        if (next != null && next <= afterPosition) {
          throw const AppControlFailure('INVALID_RESPONSE');
        }
        _check(generation);
        _recoveryItems = List.unmodifiable(items);
        _recoveryNextPosition = next;
      });

  void _acceptRecovery(
    Map<String, dynamic> value, {
    required String expectedWorkId,
    String? expectedAttemptId,
  }) {
    final rawRecovery = _object(value['recovery']);
    final next = AppWorkRecovery.decode(rawRecovery);
    if (next.workId != expectedWorkId ||
        (expectedAttemptId != null && next.attemptId != expectedAttemptId)) {
      throw const AppControlFailure('INVALID_RESPONSE');
    }
    final currentWork = _work;
    if (next.work != null && currentWork != null) {
      _acceptWork({'work': rawRecovery['work']}, currentWork);
    } else if (next.work != null) {
      if (next.work!.project != project) {
        throw const AppControlFailure('INVALID_RESPONSE');
      }
      _work = next.work;
    }
    _workRecovery = next;
    if (!next.busy && next.phase != 'unknown') {
      _workRecoveryActionUnknown = false;
    }
    if (next.phase == 'closed') {
      _workRecoveryActionUnknown = false;
    }
  }

  Future<void> prepareWorkRecovery() async {
    synchronize();
    _requireWorkScope();
    final current = _work;
    if (current == null ||
        (current.state != 'verification_pending' &&
            (current.state != 'unknown' ||
                current.verificationIdentity == null))) {
      throw const AppControlFailure('WORK_RECOVERY_NOT_READY');
    }
    if (_workCommand != null ||
        _recoveryPreparation != null ||
        (_workRecovery != null && _workRecovery!.phase != 'closed')) {
      throw const AppControlFailure('REQUEST_PENDING');
    }
    _recoveryPreparation = _RecoveryPreparation.prepare(current.id);
    await retryWorkRecoveryPreparation();
  }

  Future<void> retryWorkRecoveryPreparation() => _run((generation) async {
        _requireWorkScope();
        final prep = _recoveryPreparation;
        if (prep == null) throw const AppControlFailure('NOTHING_PENDING');
        final Map<String, dynamic> value;
        try {
          value = await _request(
            generation,
            'POST',
            'work/${prep.workId}/recovery',
            body: prep.body,
          );
        } on AppControlFailure catch (error) {
          if (!error.unknown && error.code != 'CONTEXT_CHANGED') {
            _recoveryPreparation = null;
          }
          rethrow;
        }
        try {
          _acceptRecovery(value, expectedWorkId: prep.workId);
          _recoveryPreparation = null;
          _workRecoveryActionUnknown = false;
        } catch (_) {
          throw const AppControlFailure('INVALID_RESPONSE', unknown: true);
        }
      });

  Future<void> refreshWorkRecovery() => _run((generation) async {
        _requireWorkScope();
        final current = _workRecovery;
        if (current == null) throw const AppControlFailure('NOTHING_PENDING');
        final value = await _request(
          generation,
          'GET',
          'recovery/${current.attemptId}',
        );
        _acceptRecovery(
          value,
          expectedWorkId: current.workId,
          expectedAttemptId: current.attemptId,
        );
      });

  Future<void> attachWorkRecovery() =>
      _actOnRecovery('attach', const {'prepared', 'attachment_pending'});

  Future<void> resumeWorkRecovery() =>
      _actOnRecovery('resume', const {'attached', 'approval_pending'});

  Future<void> closeWorkRecovery() => _run((generation) async {
        _requireWorkScope();
        final current = _workRecovery;
        if (current == null || current.phase == 'closed') {
          throw const AppControlFailure('NOTHING_PENDING');
        }
        final value = await _request(
          generation,
          'POST',
          'recovery/${current.attemptId}/close',
          body: '{}',
        );
        _acceptRecovery(
          value,
          expectedWorkId: current.workId,
          expectedAttemptId: current.attemptId,
        );
      });

  Future<void> _actOnRecovery(String action, Set<String> allowedPhases) =>
      _run((generation) async {
        _requireWorkScope();
        final current = _workRecovery;
        if (current == null ||
            current.busy ||
            _workRecoveryActionUnknown ||
            !allowedPhases.contains(current.phase)) {
          throw const AppControlFailure('WORK_RECOVERY_NOT_READY');
        }
        try {
          final value = await _request(
            generation,
            'POST',
            'recovery/${current.attemptId}/$action',
            body: '{}',
          );
          _acceptRecovery(
            value,
            expectedWorkId: current.workId,
            expectedAttemptId: current.attemptId,
          );
        } on AppControlFailure catch (error) {
          if (error.unknown || error.code == 'INVALID_RESPONSE') {
            _workRecoveryActionUnknown = true;
          }
          rethrow;
        }
      });
}
