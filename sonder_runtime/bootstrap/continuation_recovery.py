"""Reconcile a bound child store before the host admits continuation work."""

from threading import RLock
from types import TracebackType

from sonder_runtime.application.ports.continuation_mutations import (
    ContinuationCleanupRequired,
    ContinuationCommitAmbiguous,
)
from sonder_runtime.application.subagents.durable_continuation import (
    DurableContinuationService,
)


class ContinuationRecoveryGate:
    """Host-owned startup gate with an explicit, repeatable cleanup check.

    Recheck a blocked startup under lock. A clean startup stays open. Inspection and
    cancellation remain available through the provider while recovery is blocked.
    The existing resume path proves old-owner cleanup before checking this gate
    again. A fresh check never starts a runner or changes ownership itself.
    """

    def __init__(self, service: DurableContinuationService) -> None:
        self._lock = RLock()
        self._service = service
        self.failure: ContinuationCommitAmbiguous | ContinuationCleanupRequired | None = None
        self.recovered: tuple[str, ...] = ()
        self._refresh()

    def _refresh(self) -> None:
        """Retain expected startup refusals so the cleanup path stays usable."""
        try:
            self.recovered = self._service.recover_after_restart()
        except (ContinuationCommitAmbiguous, ContinuationCleanupRequired) as error:
            self.failure = error
        else:
            self.failure = None

    def require_ready(self) -> None:
        """Recheck after any external reconciliation and propagate its refusal."""
        with self._lock:
            if self.failure is not None:
                self._refresh()
                if self.failure is not None:
                    raise self.failure

    def __enter__(self) -> None:
        # The registry can reserve a child before provider.spawn. Gate its writes
        # too, and only then take the service's existing non-reentrant leaf lock.
        self.require_ready()
        self._service.mutation_lock.acquire()

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._service.mutation_lock.release()
