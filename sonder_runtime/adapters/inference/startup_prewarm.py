"""Load the default chat model as soon as the HTTP listener is bound.

Without this the first chat after ``serve`` starts pays the whole cold load. The
serving entry point calls :func:`start_default_model_prewarm` once, right after
the listener is bound. When prewarm is enabled it starts one daemon thread that
calls the runtime's existing single-flight ``prewarm_model("")`` (the same call
an empty-model chat request makes), so tier resolution, the cloud /
other-provider skip, the prewarm gate and GPU admission are exactly the normal ones: nothing here lifts an
admission floor or loads a model by another route.

``prewarm_model`` only *starts* the weight load on its own worker and returns
(that worker retries SI's start-up 503 / refused window with bounded backoff),
so the load's outcome is reported by that worker through :func:`load_finished`
and :func:`load_failed` (one log line each, admission refusals with their typed
reason).

Threads: the starter thread never raises and never blocks startup; a failure to
create it is logged. Nothing here owns shared state beyond the logger.
"""
from __future__ import annotations

import errno
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.request
from http.client import HTTPMessage
from typing import IO, Any, Callable, TypeVar
from urllib.parse import urlsplit

from sonder_runtime.adapters.inference.gpu_admission import GpuAdmissionRefused
from sonder_runtime.domain.common.errors import Cancelled

logger = logging.getLogger("sonder.prewarm")

_T = TypeVar("_T")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_MAX_REASON_CHARS = 80
_WS_RE = re.compile(r"\s+")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self, req: urllib.request.Request, fp: IO[bytes], code: int, msg: str,
        headers: HTTPMessage, newurl: str,
    ) -> urllib.request.Request | None:
        return None


def _sanitize_reason(raw: object) -> str:
    if not isinstance(raw, str) or not raw:
        return ""
    printable = "".join(ch if (ch.isprintable() and ch not in "\r\n\t") else " " for ch in raw)
    collapsed = _WS_RE.sub(" ", printable).strip()
    return collapsed[:_MAX_REASON_CHARS]


def _describe_prewarm_error(error: BaseException) -> str:
    code = getattr(error, "code", None)
    if isinstance(code, int) and not isinstance(code, bool):
        reason = _sanitize_reason(getattr(error, "reason", None) or getattr(error, "msg", None))
        if reason and reason != str(code):
            return f"{type(error).__name__}: HTTP {code} {reason}"
        return f"{type(error).__name__}: HTTP {code}"
    if isinstance(error, urllib.error.URLError):
        cause = getattr(error, "reason", None)
        if isinstance(cause, BaseException):
            return f"{type(error).__name__}: {type(cause).__name__}"
    return type(error).__name__


_WSAECONNREFUSED = 10061


def _is_connection_refused(cause: object) -> bool:
    if isinstance(cause, ConnectionRefusedError):
        return True
    return isinstance(cause, OSError) and not isinstance(cause, TimeoutError)         and cause.errno in (errno.ECONNREFUSED, _WSAECONNREFUSED)


def is_retryable_prewarm_error(error: BaseException) -> bool:
    """Return ``True`` only for SI's start-up window: HTTP 503 or connection refused.

    A timeout (bare, ``socket.timeout`` or wrapped in ``URLError``) is never
    retried: the request was already sent, so the load is slow, not down, and
    replaying it would hold the prewarm slot. Generic ``OSError`` is not retried.
    """
    code = getattr(error, "code", None)
    if isinstance(code, int) and not isinstance(code, bool):
        return code == 503
    if isinstance(error, urllib.error.URLError):
        return _is_connection_refused(getattr(error, "reason", None))
    return _is_connection_refused(error)


def probe_inference_ready(
    base_url: str,
    *,
    timeout: float = 1.5,
    opener: urllib.request.OpenerDirector | None = None,
) -> str:
    """Probe loopback ``/v1/sonder/health``; return ``'ready'``, ``'starting'``, or ``'other'``."""
    try:
        parsed = urlsplit(str(base_url or "").strip())
    except ValueError:
        return "other"
    host = (parsed.hostname or "").strip().lower()
    if parsed.scheme not in ("http", "https") or host not in _LOOPBACK_HOSTS or not parsed.netloc:
        return "other"
    health_url = f"{parsed.scheme}://{parsed.netloc}/v1/sonder/health"
    active_opener = opener or urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _NoRedirect(),
    )
    req = urllib.request.Request(health_url, headers={"Accept": "application/json"}, method="GET")
    try:
        with active_opener.open(req, timeout=max(0.1, float(timeout))) as resp:
            raw = resp.read(16_384)
        doc = json.loads(raw.decode("utf-8", errors="replace")) if raw else {}
        if isinstance(doc, dict) and str(doc.get("status") or "").strip().lower() in ("starting", "loading"):
            return "starting"
        return "ready"
    except urllib.error.HTTPError as exc:
        try:
            return "starting" if int(exc.code) == 503 else "other"
        finally:
            exc.close()
    except (ConnectionRefusedError, ConnectionResetError, TimeoutError):
        return "starting"
    except urllib.error.URLError as exc:
        if isinstance(getattr(exc, "reason", None), (ConnectionRefusedError, ConnectionResetError, TimeoutError, OSError)):
            return "starting"
        return "other"
    except Exception:
        return "other"


def wait_for_inference_ready(
    probe: Callable[[], str],
    *,
    max_attempts: int = 6,
    initial_backoff: float = 0.25,
    max_backoff: float = 2.0,
    sleep_fn: Callable[[float], None] = time.sleep,
    stopping: Callable[[], bool] | None = None,
) -> bool:
    """Poll ``probe`` with bounded backoff while SI reports ``'starting'``.

    Returns ``False`` without probing again once ``stopping()`` is true.
    """
    attempts = max(1, int(max_attempts))
    base_delay = max(0.0, float(initial_backoff))
    cap_delay = max(base_delay, float(max_backoff))
    for attempt in range(attempts):
        if stopping is not None and stopping():
            return False
        try:
            verdict = probe()
        except Exception:
            verdict = "other"
        if verdict != "starting":
            return True
        if attempt < attempts - 1:
            sleep_fn(min(cap_delay, base_delay * (2**attempt)))
    return False


def run_with_prewarm_retry(
    load_fn: Callable[[], _T],
    *,
    readiness_probe: Callable[[], str] | None = None,
    max_attempts: int = 4,
    initial_backoff: float = 0.25,
    max_backoff: float = 2.0,
    sleep_fn: Callable[[float], None] = time.sleep,
    max_total_seconds: float | None = None,
    clock: Callable[[], float] = time.monotonic,
    stopping: Callable[[], bool] | None = None,
) -> _T:
    """Execute ``load_fn`` with optional SI readiness polling and bounded 503/refused backoff.

    ``max_total_seconds`` caps the whole retry window: a retry whose backoff would
    end at or past that many seconds after the call began re-raises instead.
    Once ``stopping()`` is true (the runtime is shutting down) readiness polling
    ends and the last error is re-raised instead of retried, so the worker does
    not outlive the owner's close deadline. Already stopping before the first
    attempt raises :class:`Cancelled` without calling ``load_fn``: that load could
    otherwise sit in its whole request timeout past the close budget.
    """
    deadline = None if max_total_seconds is None else clock() + max(0.0, float(max_total_seconds))
    attempts = max(1, int(max_attempts))
    base_delay = max(0.0, float(initial_backoff))
    cap_delay = max(base_delay, float(max_backoff))
    if readiness_probe is not None:
        wait_for_inference_ready(
            readiness_probe,
            max_attempts=max(attempts, 4),
            initial_backoff=base_delay,
            max_backoff=cap_delay,
            sleep_fn=sleep_fn,
            stopping=stopping,
        )
    if stopping is not None and stopping():
        raise Cancelled("prewarm not attempted: the runtime is stopping")
    for attempt in range(attempts):
        try:
            return load_fn()
        except Exception as exc:
            if (attempt >= attempts - 1 or not is_retryable_prewarm_error(exc)
                    or (stopping is not None and stopping())):
                raise
            delay = min(cap_delay, base_delay * (2**attempt))
            if deadline is not None and clock() + delay >= deadline:
                raise
            sleep_fn(delay)
            if readiness_probe is not None:
                wait_for_inference_ready(
                    readiness_probe,
                    max_attempts=2,
                    initial_backoff=base_delay,
                    max_backoff=cap_delay,
                    sleep_fn=sleep_fn,
                    stopping=stopping,
                )
            if stopping is not None and stopping():
                raise
    raise AssertionError("unreachable")


_retry_sleep: Callable[[float], None] = time.sleep  # seam: tests replace it so retries do not wait

# The stop event of the serving loop that started (``serve.main`` sets it when it
# stops serving); bound by :func:`start_default_model_prewarm`, replaced by the
# next serve, never cleared, so a load whose worker reaches the retry loop only
# after the stop still sees it. Guarded by ``_serving_stop_lock``.
_serving_stop: threading.Event | None = None
_serving_stop_lock = threading.Lock()


def _wait_for_stop(stop: threading.Event, seconds: float) -> None:
    """A retry backoff while a serving stop is bound: wakes as soon as it is set."""
    stop.wait(seconds)  # seam: tests replace it to observe bound backoffs


def load_with_startup_retry(
    run_as_prewarm: Callable[[Callable[[], _T]], _T],
    post: Callable[[float], _T],
    base_url: str,
    max_total_seconds: float,
) -> _T:
    """Send the prewarm request, retrying SI's start-up 503 / refused window.

    Runs on the prewarm worker thread (never the request path). ``post`` takes the
    request timeout; ``run_as_prewarm`` is the prewarm gate's wrapper. Retries are
    bounded by ``max_total_seconds`` and the error is re-raised once they are spent,
    or as soon as the bound serving stop event is set.
    """
    with _serving_stop_lock:
        stop = _serving_stop
    sleep_fn = _retry_sleep
    stopping: Callable[[], bool] | None = None
    if stop is not None:
        bound = stop

        def sleep_until_stopped(seconds: float) -> None:
            _wait_for_stop(bound, seconds)

        sleep_fn = sleep_until_stopped
        stopping = bound.is_set
    return run_with_prewarm_retry(
        lambda: run_as_prewarm(lambda: post(max_total_seconds)),
        readiness_probe=lambda: probe_inference_ready(base_url),
        sleep_fn=sleep_fn,
        max_total_seconds=max_total_seconds,
        stopping=stopping,
    )


def load_finished(model: str, *, announce: bool = True) -> None:
    """The prewarm worker's load request completed.

    ``announce`` is true for the start-up prewarm (INFO); the per-request
    prewarm of every chat logs at DEBUG so it adds no line per chat.
    """
    logger.log(logging.INFO if announce else logging.DEBUG, "prewarm: %s loaded", model)


def load_failed(model: str, error: BaseException, *, announce: bool = True) -> None:
    """The prewarm worker's load request failed; admission refusals and HTTP statuses say why."""
    level = logging.WARNING if announce else logging.DEBUG
    if isinstance(error, GpuAdmissionRefused):
        logger.log(level, "prewarm: %s refused by GPU admission (%s): %s", model,
                   error.refusal.reason.value, error.refusal.detail)
    else:
        logger.log(level, "prewarm: %s not loaded (%s)", model, _describe_prewarm_error(error))


def run_default_model_prewarm(prewarm: Callable[[str], bool]) -> str:
    """Start the default model's prewarm; return the outcome word that was logged.

    Runs on the starter thread, after :func:`start_default_model_prewarm` has
    already found prewarm enabled. Never raises. ``prewarm`` only hands the load
    to its own worker, which retries SI's 503 / connection-refused start-up
    window itself (see :func:`run_with_prewarm_retry`). ``started`` means the load
    was handed to its worker (its own result is logged later); ``skipped`` means
    there was nothing to load.
    """
    try:
        started = prewarm("")
        if started:
            logger.info("prewarm: default chat model load started")
            return "started"
        logger.info("prewarm: skipped at start (no local default model to load, "
                    "a cloud or other-provider tier, or a load already in flight)")
        return "skipped"
    except Exception as error:
        logger.warning("prewarm: start-up prewarm failed (%s)", _describe_prewarm_error(error),
                       exc_info=True)
        return "failed"


def start_default_model_prewarm(
    *, setting: bool, prewarm: Callable[[str], bool], enabled: Callable[[], bool],
    thread_factory: Callable[..., Any], serving_stop: threading.Event | None = None,
) -> bool:
    """Spawn the starter thread when prewarm is on; ``True`` if it was started.

    ``serving_stop`` (the serve loop's stop event) is bound first, whatever the
    setting, for every prewarm load from now on, start-up or per-request: once it
    is set a load stops retrying and its backoff sleep wakes, so a stopping
    runtime is never held past its owner's close deadline by a prewarm retry.

    ``setting`` is ``[server].prewarm_on_start``; ``enabled`` is the global
    prewarm switch (``sonder_speculation.prewarm_enabled``), which also governs
    per-request prewarm and is off under the test suite. ``enabled`` is read
    here, once, on the caller's thread: read later on the starter thread, an
    in-process ``serve.main`` test could already have restored its
    ``SONDER_PREWARM=0`` override, and the thread would then load a real model
    from the machine's Ollama. Disabled means no thread at all. Never raises.
    """
    global _serving_stop
    if serving_stop is not None:
        with _serving_stop_lock:
            _serving_stop = serving_stop
    if not setting:
        logger.info("prewarm: start-up prewarm is off ([server].prewarm_on_start)")
        return False
    try:
        on = enabled()
    except Exception:
        logger.warning("prewarm: could not read the prewarm switch; start-up prewarm "
                       "skipped", exc_info=True)
        return False
    if not on:
        logger.info("prewarm: skipped at start (prewarm is disabled)")
        return False
    try:
        thread = thread_factory(
            target=run_default_model_prewarm, args=(prewarm,),
            name="sonder-startup-prewarm", daemon=True,
        )
        thread.start()
    except Exception:
        logger.warning("prewarm: could not start the start-up prewarm thread", exc_info=True)
        return False
    return True


__all__ = [
    "is_retryable_prewarm_error",
    "load_failed",
    "load_finished",
    "load_with_startup_retry",
    "probe_inference_ready",
    "run_default_model_prewarm",
    "run_with_prewarm_retry",
    "start_default_model_prewarm",
    "wait_for_inference_ready",
]
