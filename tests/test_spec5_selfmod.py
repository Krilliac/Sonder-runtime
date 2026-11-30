"""SPEC-5 WP7: Self-modification domain contract tests."""
from __future__ import annotations

import pytest

from sonder_runtime.domain.selfmod.models import (
    InvalidPhaseTransition,
    SelfmodPhase,
    SelfmodRun,
    TERMINAL_PHASES,
)


# ---------------------------------------------------------------------------
# Domain: state machine
# ---------------------------------------------------------------------------

class TestSelfmodPhases:
    def test_guarded_happy_path(self):
        run = SelfmodRun(id="r1", phase=SelfmodPhase.OBSERVED, objective="test")
        run.transition(SelfmodPhase.PROPOSED)
        run.transition(SelfmodPhase.BACKED_UP)
        run.transition(SelfmodPhase.EDITING)
        run.transition(SelfmodPhase.TESTING)
        run.transition(SelfmodPhase.REVIEWING)
        run.transition(SelfmodPhase.APPROVED)
        run.transition(SelfmodPhase.DEPLOYED)
        assert run.is_terminal

    def test_rejection_path(self):
        run = SelfmodRun(id="r1", phase=SelfmodPhase.TESTING, objective="test")
        run.transition(SelfmodPhase.REJECTED)
        run.transition(SelfmodPhase.RESTORED)
        assert run.is_terminal

    def test_rollback_path(self):
        run = SelfmodRun(id="r1", phase=SelfmodPhase.DEPLOYED, objective="test")
        run.transition(SelfmodPhase.ROLLBACK_REQUESTED)
        run.transition(SelfmodPhase.RESTORED)
        assert run.is_terminal

    def test_invalid_skip(self):
        run = SelfmodRun(id="r1", phase=SelfmodPhase.OBSERVED, objective="test")
        with pytest.raises(InvalidPhaseTransition):
            run.transition(SelfmodPhase.DEPLOYED)

    def test_deployed_is_terminal(self):
        assert SelfmodPhase.DEPLOYED in TERMINAL_PHASES

    def test_restored_is_terminal(self):
        assert SelfmodPhase.RESTORED in TERMINAL_PHASES

    def test_can_deploy_requires_all(self):
        run = SelfmodRun(
            id="r1", phase=SelfmodPhase.APPROVED, objective="test",
            test_passed=True, approval_given=True, backup_hash="abc",
        )
        assert run.can_deploy

    def test_can_deploy_fails_without_tests(self):
        run = SelfmodRun(
            id="r1", phase=SelfmodPhase.APPROVED, objective="test",
            test_passed=False, approval_given=True, backup_hash="abc",
        )
        assert not run.can_deploy
