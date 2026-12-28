"""Bounded execution of routed HTTP work: wall budget, cancel, persisted answer.

A chat turn that the host routes to a workbench, fleet, or autopilot lane used
to run synchronously inside the HTTP request with only a *step* bound.  A slow
model turned that into tens of minutes; a client that timed out lost the
answer, and nothing could stop the run.  This module gives each routed turn:

* a **run id** recorded durably before the lane starts (``http_work_runs``);
* a **wall-clock budget**.  Past it, and after an explicit **cancel**, the
  run's effect fence stops holding, so ``permission_modes.decide`` refuses
  every further file change, host program, or destructive tool the lane
  attempts (``source="fence"``).  The lane's body also runs inside a
  ``foreground_turns.check_scope`` on that fence, so the model-request and
  step boundaries the lane already consults (``cancel_requested()``) stop it
  at its next checkpoint instead of running on to its step bound.  A model
  call already in flight is not preempted from the HTTP layer; its answer is
  discarded by the lane;
* a **bounded wait**: the request waits at most ``wait_seconds`` and then
  answers with the run id.  The lane keeps its admission slot here (bounded by
  ``max_running``), and its answer is persisted for ``GET /v1/work-runs/<id>``;
* **approval parking**: a lane that stops on an operator approval parks (see
  :class:`RunHandle`).  A parked run holds no ``max_running`` slot and takes
  one again when it resumes.  Only the run's own thread releases the slot; a
  thread that inherited the run's context waits without touching slot state.

Runs are process-local threads; a restart reconciles rows left ``running`` to
``interrupted`` once their owner process is provably gone (see the store's
``reconcile``).  A terminal answer the store could not record is held in
memory, served to the caller, retried, and its row kept heartbeated until the
write lands (see ``WorkRunner._persist_finish``).

The durable store (``adapters.persistence.http_work_runs``) and the effect
fence (``adapters.execution.effect_fence``) are injected by the HTTP
composition in ``serve.py``; this module stays free of adapter imports.
"""
from __future__ import annotations

import contextlib
import contextvars
import dataclasses
import hashlib
import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Callable, ContextManager

from sonder_runtime.application import foreground_turns


_LOG = logging.getLogger(__name__)

DEFAULT_WAIT_SECONDS = 240
DEFAULT_BUDGET_SECONDS = 1800
DEFAULT_MAX_RUNNING = 2
# 0 means "derive it": max(AUTO_MIN_LIVE, max_running), so a config that only
# raises max_running keeps working without also raising the live bound.
DEFAULT_MAX_LIVE = 0
AUTO_MIN_LIVE = 8
HEARTBEAT_INTERVAL_SECONDS = 5.0
RECONCILE_INTERVAL_SECONDS = 30.0
FINISH_RETRY_DELAYS = (0.05, 0.10)
MAX_UNPERSISTED_TERMINAL = 64
# A fixed identity for this process: rows written by another process id and
# still ``running`` are reconciled only after owner liveness/heartbeat checks.
PROCESS_ID = "proc-" + uuid.uuid4().hex


_CURRENT_RUN: contextvars.ContextVar[str] = contextvars.ContextVar(
    "sonder_http_work_run", default="",
)


def current_run_id() -> str:
    """The work run executing on this thread, or ``""``."""
    return _CURRENT_RUN.get()


class WorkCapacityExhausted(RuntimeError):
    """Every routed-work slot is taken; the new run was not started."""


@dataclass
class _Run:
    run_id: str
    deadline: float
    parked: bool = False
    park_depth: int = 0
    last_heartbeat_mono: float = 0.0
    done: threading.Event = field(default_factory=threading.Event)
    result: object = None
    error: BaseException | None = None


@dataclass(frozen=True)
class _UnpersistedTerminal:
    run_id: str
    owner_scope: str
    status: str
    raw_output: str
    sanitized_output: str
    output_truncated: bool
    created_at: float
    updated_at: float
    deadline_at: float
    cancel_requested: bool
    # True once ``finish`` reported that the durable row was already terminal
    # (a peer reconciled it): the answer lives only here, so it is served from
    # memory and never written again.
    superseded: bool = False

    def to_public(self, base: dict | None = None) -> dict:
        narration = dict((base or {}).get("narration") or {})
        for stale in ("awaiting_approval", "awaiting_approvals"):
            narration.pop(stale, None)
        if self.status in {"returned", "cancelled", "interrupted", "delegated"}:
            narration.pop("pending_refusal") if "pending_refusal" in narration else None
        return {
            "id": self.run_id,
            "status": self.status,
            "phase": self.status,
            "awaiting_approval": None,
            "awaiting_approvals": [],
            "has_output": bool(self.sanitized_output),
            "created_at": (base or {}).get("created_at", self.created_at),
            "updated_at": self.updated_at,
            "deadline_at": (base or {}).get("deadline_at", self.deadline_at),
            "cancel_requested": bool((base or {}).get("cancel_requested", self.cancel_requested)),
            "output": self.sanitized_output,
            "output_truncated": self.output_truncated,
            "narration": narration,
            "acknowledgement": narration.get("acknowledgement", ""),
            "result_receipt": narration.get("result_receipt", {}),
            "pending_refusal": narration.get("pending_refusal") or None,
        }


@dataclass(frozen=True)
class WorkOutcome:
    """``finished`` carries the lane's result; otherwise it is still running."""

    run_id: str
    finished: bool
    result: object = None


def owner_scope(principal: str) -> str:
    """Opaque per-principal key; the store never holds account identity."""
    material = "http-work-run-owner\0" + str(principal or "")
    return "wo-" + hashlib.sha256(material.encode("utf-8")).hexdigest()


class RunHandle:
    """What a run's body scope may ask of its runner: abort state and parking.

    Thread affinity: created on the run's own thread, but reachable from any
    thread that inherited the run's context (delegated children, speculative
    read-only dispatch).  Only the run's own thread releases the routed-work
    slot; other threads wait without touching slot state.  A speculative
    read-only dispatch thread may still run a tool (no model call) while the
    owner thread is parked.
    """

    def __init__(self, runner: "WorkRunner", run: _Run, fence):
        self._runner = runner
        self._run = run
        self._fence = fence
        self.run_id = run.run_id
        self._owner = threading.get_ident()

    def on_run_thread(self) -> bool:
        """True when called on the thread that runs the work body."""
        return threading.get_ident() == self._owner

    def aborted(self) -> bool:
        """True once the run was cancelled, ran out of budget, or the host is draining."""
        return bool(self._runner._effects.reason_lost(self._fence))

    @contextlib.contextmanager
    def parked(self):
        """Release this run's routed-work slot while it waits on an operator.

        Yields ``True`` when the slot was released (the run's own thread) and
        ``False`` on any other thread, which waits without touching slot state.
        On the run's own thread, parking nests (depth-counted); on the outermost
        exit the run re-admits: it waits for a free slot, and gives up the wait
        only once the run is aborted (so a cancel or the wall budget always
        ends a wait).
        """
        if not self.on_run_thread():
            yield False
            return
        runner, run = self._runner, self._run
        with runner._lock:
            run.park_depth += 1
            run.parked = True
        try:
            yield True
        finally:
            with runner._lock:
                run.park_depth -= 1
                outermost = run.park_depth <= 0
            while outermost:
                with runner._lock:
                    busy = sum(1 for other in runner._runs.values()
                               if other is not run and not other.parked)
                    if busy < runner.max_running:
                        run.parked = False
                        break
                if self.aborted():
                    with runner._lock:
                        run.parked = False
                    break
                runner._heartbeat_run(run)
                threading.Event().wait(0.05)


class WorkRunner:
    """Process-wide registry of routed HTTP work runs."""

    def __init__(self, *, store, effects, wait_seconds=DEFAULT_WAIT_SECONDS,
                 budget_seconds=DEFAULT_BUDGET_SECONDS,
                 max_running=DEFAULT_MAX_RUNNING, max_live=DEFAULT_MAX_LIVE,
                 clock=time.monotonic,
                 stop_reason: Callable[[], str] | None = None,
                 lifetime: Callable[[], object] | None = None,
                 thread_factory: Callable[..., object],
                 process_id: str = ""):
        # ``store``: start/finish/get/recent/request_cancel/cancel_requested/
        # reconcile.  ``effects``: Fence, held(fence), reason_lost(fence).
        # ``stop_reason()``: a process-wide reason every run must stop
        # changing things (the runtime is draining), or "".  ``lifetime()``:
        # a context manager held by the run's thread for its whole life, so a
        # graceful drain can count a run that outlived its request.
        self._store = store
        self._effects = effects
        self._stop_reason = stop_reason
        self._lifetime = lifetime
        # The runtime's owned-thread constructor, injected by the serving entry
        # point: interfaces may not import the platform layer directly.
        self._thread_factory = thread_factory
        self._process_id = str(process_id or PROCESS_ID)
        self.configure(wait_seconds=wait_seconds, budget_seconds=budget_seconds,
                       max_running=max_running, max_live=max_live)
        self._clock = clock
        self._lock = threading.Lock()
        self._runs: dict[str, _Run] = {}
        self._unpersisted: dict[str, _UnpersistedTerminal] = {}
        self._flush_lock = threading.Lock()
        self._reconcile_lock = threading.Lock()
        self._keeper: threading.Timer | None = None
        self._keeper_stopped = False
        self._reconciler: threading.Timer | None = None
        self._reconciler_active = False
        self._reconciled = False
        self._last_reconcile_mono = 0.0

    def configure(self, *, wait_seconds, budget_seconds, max_running,
                  max_live=DEFAULT_MAX_LIVE):
        budget = max(30, min(24 * 3600, int(budget_seconds)))
        self.budget_seconds = budget
        self.wait_seconds = max(1, min(budget, int(wait_seconds)))
        self.max_running = max(1, min(64, int(max_running)))
        # Total live runs, parked ones included: a parked run frees its running
        # slot but still costs a thread and a poll loop, so it needs its own bound.
        live = int(max_live)
        self.max_live = (max(AUTO_MIN_LIVE, self.max_running) if live <= 0
                         else max(self.max_running, min(256, live)))

    # -- lifecycle ---------------------------------------------------------

    def _sanitize_output(self, text: str) -> tuple[str, bool]:
        sanitizer = getattr(self._store, "sanitize_terminal_output", None)
        if callable(sanitizer):
            return sanitizer(text)
        raw = text if isinstance(text, str) else ""
        limit = 256 * 1024
        return raw[:limit], len(raw) > limit

    def _store_finish(self, run_id: str, status: str, text: str) -> bool:
        """Write a terminal status; ``False`` only when the row was not ``running``.

        A store whose ``finish`` returns nothing (older stores, test fakes) is
        taken at its word; only an explicit ``False`` means a peer already
        terminalized the row.  Store exceptions propagate.
        """
        return self._store.finish(run_id, status, text) is not False

    def _log_superseded(self, run_id: str, status: str) -> None:
        _LOG.error(
            "HTTP work run %s finished as %s, but its durable record was already "
            "terminal (a peer reconciled it); serving the answer from memory only",
            run_id, status,
        )

    def _try_flush_one(self, run_id: str) -> bool:
        """Retry one held answer; ``False`` while the store still fails.

        Retries are serialized by ``_flush_lock`` so that a caller's read and
        the keeper never race one write: the loser of such a race would see
        ``finish`` report the row terminal and wrongly mark the answer
        superseded.
        """
        with self._lock:
            entry = self._unpersisted.get(run_id)
        if entry is None or entry.superseded:
            return True
        with self._flush_lock:
            with self._lock:
                entry = self._unpersisted.get(run_id)
            if entry is None or entry.superseded:
                return True
            try:
                persisted = self._store_finish(entry.run_id, entry.status, entry.raw_output)
            except Exception:
                return False
            with self._lock:
                # Eviction may have dropped the entry meanwhile; never revive it.
                if self._unpersisted.get(run_id) is entry:
                    if persisted:
                        self._unpersisted.pop(run_id, None)
                    else:
                        self._unpersisted[run_id] = dataclasses.replace(entry, superseded=True)
        if not persisted:
            self._log_superseded(run_id, entry.status)
        return True

    def _flush_all_unpersisted(self) -> None:
        with self._lock:
            pending_ids = [rid for rid, entry in self._unpersisted.items() if not entry.superseded]
        for rid in pending_ids:
            self._try_flush_one(rid)

    def _persist_finish(
        self, run_id: str, scope: str, status: str, text: str,
        *, created_ts: float, deadline_ts: float, cancel_requested: bool = False,
    ) -> bool:
        """Record a run's terminal answer; ``True`` when the durable row holds it.

        Otherwise the answer is held in ``_unpersisted`` and served from there:
        either the store kept failing (the keeper retries the write and keeps
        the row heartbeated meanwhile) or a peer already terminalized the row
        (``superseded``; logged at error, never rewritten).
        """
        delays = tuple(float(d) for d in FINISH_RETRY_DELAYS)
        last_exc: Exception | None = None
        superseded = False
        for attempt in range(len(delays) + 1):
            try:
                persisted = self._store_finish(run_id, status, text)
            except Exception as exc:
                last_exc = exc
                if attempt < len(delays):
                    threading.Event().wait(max(0.0, delays[attempt]))
                continue
            if persisted:
                with self._lock:
                    self._unpersisted.pop(run_id, None)
                return True
            superseded = True
            break
        if superseded:
            self._log_superseded(run_id, status)
        else:
            _LOG.error(
                "HTTP work run %s result could not be persisted",
                run_id, exc_info=last_exc,
            )
        sanitized, truncated = self._sanitize_output(text)
        fallback = _UnpersistedTerminal(
            run_id=run_id,
            owner_scope=scope,
            status=status,
            raw_output=text if isinstance(text, str) else "",
            sanitized_output=sanitized,
            output_truncated=truncated,
            created_at=created_ts,
            updated_at=time.time(),
            deadline_at=deadline_ts,
            cancel_requested=cancel_requested,
            superseded=superseded,
        )
        with self._lock:
            self._unpersisted[run_id] = fallback
            bound = max(MAX_UNPERSISTED_TERMINAL, self.max_live)
            while len(self._unpersisted) > bound:
                oldest = next(iter(self._unpersisted))
                if oldest == run_id and len(self._unpersisted) == 1:
                    break
                # An evicted answer is gone from memory; its row stays
                # ``running`` (its owner is alive) until this process exits
                # and a peer's reconcile finds the owner dead.
                _LOG.error("HTTP work run %s unrecorded answer evicted from memory", oldest)
                self._unpersisted.pop(oldest, None)
            if not superseded:
                self._ensure_keeper_locked()
        return False

    # -- unrecorded-answer keeper -------------------------------------------
    #
    # Thread affinity: ``_keeper`` is read and replaced only under ``_lock``.
    # The decision to stop (no retryable entry left) and the insertion of a
    # new entry happen under that same lock, so a held answer is never left
    # without a keeper.  Ticks run on daemon ``threading.Timer`` threads, the
    # same mechanism as the per-run heartbeat.

    def _ensure_keeper_locked(self) -> None:
        if self._keeper is not None or self._keeper_stopped:
            return
        timer = threading.Timer(self._heartbeat_interval(), self._keeper_tick)
        timer.daemon = True
        self._keeper = timer
        timer.start()

    def _keeper_tick(self) -> None:
        """Retry each held write; while it still fails, keep its row heartbeated.

        A peer interrupts a row whose owner liveness it cannot prove once the
        row's heartbeat is stale, so the row of an answer still waiting for
        the store keeps beating until the write lands or is superseded.
        """
        with self._lock:
            if self._keeper_stopped:
                self._keeper = None
                return
            pending = [rid for rid, entry in self._unpersisted.items() if not entry.superseded]
        heartbeat_fn = getattr(self._store, "heartbeat", None)
        for rid in pending:
            if self._try_flush_one(rid) or not callable(heartbeat_fn):
                continue
            try:
                heartbeat_fn(rid, process_id=self._process_id)
            except Exception:
                _LOG.debug("HTTP work run %s held-answer heartbeat failed", rid, exc_info=True)
        with self._lock:
            self._keeper = None
            if any(not entry.superseded for entry in self._unpersisted.values()):
                self._ensure_keeper_locked()

    def _stop_keeper(self) -> None:
        """Stop retrying held answers and periodic reconciliation (test teardown)."""
        with self._lock:
            self._keeper_stopped = True
            timer, self._keeper = self._keeper, None
        if timer is not None:
            timer.cancel()
        self.stop_periodic_reconcile()

    def _reconcile_interval(self) -> float:
        return max(0.02, float(RECONCILE_INTERVAL_SECONDS))

    def _schedule_reconciler_locked(self) -> None:
        if self._reconciler is not None or not self._reconciler_active or self._keeper_stopped:
            return
        timer = threading.Timer(self._reconcile_interval(), self._reconciler_tick)
        timer.daemon = True
        self._reconciler = timer
        timer.start()

    def _reconciler_tick(self) -> None:
        with self._lock:
            self._reconciler = None
            if not self._reconciler_active or self._keeper_stopped:
                return
        if self._stop_reason is not None and self._stop_reason():
            self.stop_periodic_reconcile()
            return
        try:
            with self._reconcile_lock:
                # Stop may have run since the check above; it waits on this
                # lock, so re-checking here keeps a stopped timer from starting
                # a fresh pass after stop has returned.
                with self._lock:
                    still_active = self._reconciler_active and not self._keeper_stopped
                if still_active:
                    self._reconcile_locked()
        except Exception:
            _LOG.error("periodic HTTP work run reconciliation failed", exc_info=True)
        with self._lock:
            if self._reconciler_active and not self._keeper_stopped:
                self._schedule_reconciler_locked()

    def start_periodic_reconcile(self) -> int:
        """Run an immediate reconcile pass and keep reconciling periodically.

        Pre-upgrade legacy rows (no owner stamp, no heartbeat) wait out their
        recorded deadline plus the stale threshold before settling; running
        reconcile periodically settles them without waiting for a restart.
        """
        with self._lock:
            self._reconciler_active = True
        try:
            return self.reconcile()
        finally:
            with self._lock:
                self._schedule_reconciler_locked()

    def start_periodic_reconcile_logged(self, logger: logging.Logger) -> None:
        """``start_periodic_reconcile`` for startup: a failed first pass is logged, not raised."""
        try:
            self.start_periodic_reconcile()
        except Exception:
            logger.error("HTTP work run reconciliation failed at startup", exc_info=True)

    def stop_periodic_reconcile(self) -> None:
        """Stop periodic background reconciliation."""
        with self._lock:
            self._reconciler_active = False
            timer, self._reconciler = self._reconciler, None
        if timer is not None:
            timer.cancel()
        # Wait for a pass already inside reconcile() (a tick past the timer).
        with self._reconcile_lock:
            pass

    def _reconcile_locked(self) -> int:
        """Run one pass; the caller holds ``_reconcile_lock``."""
        self._flush_all_unpersisted()
        changed = self._store.reconcile(self._process_id)
        self._reconciled = True
        self._last_reconcile_mono = float(self._clock())
        if changed:
            _LOG.warning("reconciled %d interrupted HTTP work run(s) from an earlier process", changed)
        return changed

    def reconcile(self) -> int:
        """Mark runs another, now-gone process left ``running`` as ``interrupted``."""
        with self._reconcile_lock:
            return self._reconcile_locked()

    def _reconcile_due(self) -> bool:
        if not self._reconciled:
            return True
        return (float(self._clock()) - self._last_reconcile_mono) >= self._reconcile_interval()

    def reconcile_if_due(self) -> int:
        """Re-run reconcile when never reconciled or the periodic interval elapsed.

        "Due" is re-checked under ``_reconcile_lock`` so two callers that both
        saw it due cannot run back-to-back passes.
        """
        if not callable(getattr(self._store, "reconcile", None)):
            return 0
        if not self._reconcile_due():
            return 0
        try:
            with self._reconcile_lock:
                if not self._reconcile_due():
                    return 0
                return self._reconcile_locked()
        except Exception:
            _LOG.error("HTTP work run reconciliation failed", exc_info=True)
            return 0

    def _heartbeat_interval(self) -> float:
        return max(0.02, float(HEARTBEAT_INTERVAL_SECONDS))

    def _heartbeat_run(self, run: _Run, *, force: bool = False) -> None:
        heartbeat_fn = getattr(self._store, "heartbeat", None)
        if not callable(heartbeat_fn) or run.done.is_set():
            return
        now_mono = time.monotonic()
        if not force and (now_mono - run.last_heartbeat_mono) < self._heartbeat_interval():
            return
        run.last_heartbeat_mono = now_mono
        try:
            heartbeat_fn(run.run_id, process_id=self._process_id)
        except Exception:
            _LOG.debug("HTTP work run %s heartbeat update failed", run.run_id, exc_info=True)

    def _start_heartbeat_timer(self, run: _Run) -> Callable[[], None]:
        if not callable(getattr(self._store, "heartbeat", None)):
            return lambda: None
        stop_event = threading.Event()
        holder: dict[str, threading.Timer | None] = {"timer": None}

        def tick() -> None:
            if stop_event.is_set() or run.done.is_set():
                return
            self._heartbeat_run(run, force=True)
            if stop_event.is_set() or run.done.is_set():
                return
            nxt = threading.Timer(self._heartbeat_interval(), tick)
            nxt.daemon = True
            holder["timer"] = nxt
            nxt.start()

        first = threading.Timer(self._heartbeat_interval(), tick)
        first.daemon = True
        holder["timer"] = first
        first.start()

        def stop() -> None:
            stop_event.set()
            current = holder.get("timer")
            if current is not None:
                current.cancel()

        return stop

    def _fence(self, run: _Run):
        run_id = run.run_id

        def check() -> str:
            self._heartbeat_run(run)
            if self._stop_reason is not None:
                stopping = self._stop_reason()
                if stopping:
                    return "HTTP work run %s was interrupted: %s" % (run_id, stopping)
            if self._clock() >= run.deadline:
                return "HTTP work run %s exceeded its wall-clock budget" % run_id
            if self._store.cancel_requested(run_id):
                return "HTTP work run %s was cancelled" % run_id
            return ""

        return self._effects.Fence("http-work:%s" % run_id, check)

    def running_count(self) -> int:
        """Runs in flight, parked ones included (a drain must wait for them)."""
        with self._lock:
            return len(self._runs)

    def slots_in_use(self) -> int:
        """Runs holding a routed-work slot: in flight and not parked on an approval."""
        with self._lock:
            return sum(1 for run in self._runs.values() if not run.parked)

    def capacity_snapshot(self) -> dict[str, int]:
        """Return live routed-work capacity separating active slots from parked runs."""
        running = self.running_count()
        in_use = self.slots_in_use()
        return {
            "running_count": running,
            "slots_in_use": in_use,
            "parked_on_approval": max(0, running - in_use),
            "max_running": self.max_running,
            "max_live": self.max_live,
        }

    def run(self, principal: str, call: Callable[[], object], *,
            classify: Callable[[object], tuple[str, str]],
            thread_wrapper: Callable[[Callable[[], None]], Callable[[], None]] | None = None,
            wait_seconds: int | float | None = None,
            on_admitted: Callable[[str], None] | None = None,
            defer_start: Callable[[Callable[[], None]], bool] | None = None,
            body_scope: Callable[[RunHandle], ContextManager] | None = None,
            ) -> WorkOutcome:
        """Start ``call`` under a fence and wait up to the wait budget.

        ``classify(result)`` returns ``(status, answer_text)`` for the durable
        record.  Exceptions raised while the caller is still waiting are
        re-raised to it unchanged; later ones are recorded as ``failed``.

        ``body_scope(handle)`` returns a context manager entered on the run's
        own thread around ``call()``: the composition root uses it to re-enter
        the admission-time permission scope and install the approval hook.
        """
        if self._reconcile_due():
            self.reconcile_if_due()
        else:
            self._flush_all_unpersisted()
        run_id = "wr-" + uuid.uuid4().hex
        scope = owner_scope(principal)
        created_wall = time.time()
        deadline_wall = created_wall + self.budget_seconds
        run = _Run(run_id, self._clock() + self.budget_seconds, last_heartbeat_mono=time.monotonic())
        with self._lock:
            if len(self._runs) >= self.max_live:
                raise WorkCapacityExhausted(
                    "%d routed work run(s) are already live (running or awaiting approval)"
                    % len(self._runs)
                )
            held = sum(1 for other in self._runs.values() if not other.parked)
            if held >= self.max_running:
                raise WorkCapacityExhausted(
                    "%d routed work run(s) are already running" % held
                )
            self._runs[run_id] = run
        try:
            self._store.start(
                run_id, owner_scope=scope, process_id=self._process_id,
                deadline_ts=deadline_wall,
            )
        except BaseException:
            with self._lock:
                self._runs.pop(run_id, None)
            raise
        if on_admitted is not None:
            try:
                on_admitted(run_id)
            except BaseException:
                try:
                    self._persist_finish(
                        run_id, scope, "failed",
                        "Acknowledgement could not be recorded; work did not start.",
                        created_ts=created_wall, deadline_ts=deadline_wall,
                    )
                finally:
                    with self._lock:
                        self._runs.pop(run_id, None)
                raise
        fence = self._fence(run)
        waiter = {"attached": True}

        def body():
            status, text = "failed", ""
            token = _CURRENT_RUN.set(run_id)
            stop_heartbeat = self._start_heartbeat_timer(run)
            try:
                lifetime = (self._lifetime() if self._lifetime is not None
                            else contextlib.nullcontext())
                body_ctx = (body_scope(RunHandle(self, run, fence)) if body_scope is not None
                            else contextlib.nullcontext())
                with (
                    lifetime,
                    self._effects.held(fence),
                    body_ctx,
                    foreground_turns.check_scope(lambda: bool(self._effects.reason_lost(fence))),
                ):
                    run.result = call()
                status, text = classify(run.result)
            except BaseException as error:  # recorded, then surfaced if attached
                run.error = error
                _LOG.error("HTTP work run %s raised", run_id, exc_info=not waiter["attached"])
            finally:
                stop_heartbeat()
                _CURRENT_RUN.reset(token)
                lost = self._effects.reason_lost(fence)
                if status not in ("refused",) and lost:
                    status = (
                        "interrupted" if "interrupted" in lost
                        else "cancelled" if "cancelled" in lost
                        else "budget_exceeded"
                    )
                self._persist_finish(
                    run_id, scope, status, text,
                    created_ts=created_wall, deadline_ts=deadline_wall,
                    cancel_requested=(status == "cancelled"),
                )
                with self._lock:
                    self._runs.pop(run_id, None)
                run.done.set()

        target = thread_wrapper(body) if thread_wrapper is not None else body
        context = contextvars.copy_context()

        def start_worker():
            try:
                worker = self._thread_factory(
                    target=context.run, args=(target,), name="sonder-http-work-" + run_id[-8:],
                    daemon=True,
                )
                worker.start()
            except BaseException:
                # body() never ran, so its cleanup did not either: free the slot
                # and terminalize the durable row instead of leaving it running.
                self._persist_finish(
                    run_id, scope, "failed", "",
                    created_ts=created_wall, deadline_ts=deadline_wall,
                )
                with self._lock:
                    self._runs.pop(run_id, None)
                run.done.set()
                raise

        try:
            deferred = bool(defer_start(start_worker)) if defer_start is not None else False
        except BaseException:
            try:
                self._persist_finish(
                    run_id, scope, "failed", "Work could not be queued.",
                    created_ts=created_wall, deadline_ts=deadline_wall,
                )
            finally:
                with self._lock:
                    self._runs.pop(run_id, None)
            raise
        if not deferred:
            start_worker()
        wait_for = self.wait_seconds if wait_seconds is None else max(0.0, min(
            float(self.budget_seconds), float(wait_seconds),
        ))
        # A zero wait is the explicit fire-and-status mode used by narrated
        # HTTP admissions.  Always return the receipt, even if a tiny worker
        # completed during thread startup; its terminal record is available
        # through the status route.
        if wait_for == 0:
            waiter["attached"] = False
            return WorkOutcome(run_id, False)
        if not run.done.wait(wait_for):
            waiter["attached"] = False
            # Close the race with a run that finished just after the wait.
            if not run.done.is_set():
                return WorkOutcome(run_id, False)
        if run.error is not None:
            raise run.error
        return WorkOutcome(run_id, True, run.result)

    # -- caller surface ------------------------------------------------------

    def get(self, run_id: str, principal: str) -> dict | None:
        scope = owner_scope(principal)
        self._try_flush_one(run_id)
        with self._lock:
            fallback = self._unpersisted.get(run_id)
        if fallback is not None:
            if fallback.owner_scope != scope:
                return None
            base = None
            try:
                base = self._store.get(run_id, owner_scope=scope)
            except Exception:
                base = None
            return fallback.to_public(base)
        return self._store.get(run_id, owner_scope=scope)

    def recent(self, principal: str, limit: int = 20) -> list[dict]:
        scope = owner_scope(principal)
        self._flush_all_unpersisted()
        rows = self._store.recent(owner_scope=scope, limit=limit)
        with self._lock:
            fallbacks = {
                rid: entry for rid, entry in self._unpersisted.items()
                if entry.owner_scope == scope
            }
        if not fallbacks:
            return rows
        by_id: dict[str, dict] = {}
        for row in rows:
            rid = str(row.get("id") or "")
            if rid in fallbacks:
                merged = fallbacks.pop(rid).to_public(row)
                merged.pop("output", None)
                by_id[rid] = merged
            elif rid:
                by_id[rid] = row
        for rid, entry in fallbacks.items():
            item = entry.to_public(None)
            item.pop("output", None)
            by_id[rid] = item
        ordered = sorted(by_id.values(), key=lambda r: float(r.get("created_at") or 0.0), reverse=True)
        return ordered[: max(1, min(100, int(limit)))]

    def cancel(self, run_id: str, principal: str) -> dict | None:
        scope = owner_scope(principal)
        self._try_flush_one(run_id)
        with self._lock:
            fallback = self._unpersisted.get(run_id)
        if fallback is not None:
            if fallback.owner_scope != scope:
                return None
            base = None
            try:
                base = self._store.get(run_id, owner_scope=scope)
            except Exception:
                base = None
            return fallback.to_public(base)
        return self._store.request_cancel(run_id, owner_scope=scope)

__all__ = [
    "DEFAULT_BUDGET_SECONDS", "AUTO_MIN_LIVE", "DEFAULT_MAX_LIVE", "DEFAULT_MAX_RUNNING", "DEFAULT_WAIT_SECONDS",
    "FINISH_RETRY_DELAYS", "HEARTBEAT_INTERVAL_SECONDS", "PROCESS_ID", "RECONCILE_INTERVAL_SECONDS", "RunHandle",
    "WorkCapacityExhausted", "current_run_id", "WorkOutcome", "WorkRunner",
    "owner_scope",
]
