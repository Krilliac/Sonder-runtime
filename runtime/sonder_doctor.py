"""Consolidated, read-only health report for the Sonder runtime ("sonder doctor").

This module does not perform any health work of its own. It aggregates signals
that already exist elsewhere in the runtime -- config/preflight, self-heal,
memory quality, runtime policy, and Ollama reachability -- into one structured
report plus a plain-text renderer.

Design constraints that this module deliberately honours:

* **Read-only.** ``run_doctor`` never mutates state, applies repairs, writes
  files, or opens sockets on its own. It only calls the check callables it is
  handed and normalizes what they return. The bundled default checks are chosen
  to be read-only too (they inspect, they do not repair), and each guards its
  own imports/probes so a missing collaborator degrades to ``skipped`` rather
  than crashing.
* **Injectable collaborators.** Every check is a callable supplied through the
  ``checks`` registry. Tests inject fakes for full offline determinism; the
  real wiring is layered on later by whichever CLI/server surface calls
  ``run_doctor``. When ``checks`` is ``None`` we fall back to
  ``default_checks()``.
* **Import-safe.** Importing this module opens no DB, starts no thread, reads no
  mutable env, and needs no live model or network. All heavy imports and probes
  live inside the default-check bodies, which only run when ``run_doctor`` is
  actually invoked.

A single check contributes one entry to the report::

    {"name": "ollama", "status": "ok", "detail": "127.0.0.1: 3 models"}

and the report rolls those up::

    {"overall": "ok" | "warn" | "fail", "checks": [ ...entries... ]}
"""
from __future__ import annotations

import sys as _sonder_sys
from pathlib import Path as _SonderPath
_SONDER_REPO_ROOT = _SonderPath(__file__).resolve().parents[1]
for _sonder_p in (str(_SONDER_REPO_ROOT / "scripts"), str(_SONDER_REPO_ROOT / "runtime"), str(_SONDER_REPO_ROOT)):
    if _sonder_p not in _sonder_sys.path:
        _sonder_sys.path.insert(0, _sonder_p)
import os as _doctor_os
import threading as _doctor_threading
import time as _doctor_time
from collections import OrderedDict as _DoctorOrderedDict
from typing import Any, Iterable, Mapping, Sequence

from sonder_runtime.adapters.config_validation import (
    validated_config_check as _validated_config_check,
)
from sonder_runtime.domain.inference_profiles import CATALOG_OK
from sonder_runtime.domain.doctor_result import normalize_result as _normalize_result
from sonder_runtime.domain.doctor_result import skipped as _skipped_result
from sonder_runtime.domain.doctor_status import coerce_status as _coerce_status
from sonder_runtime.bootstrap.doctor_formatting import (
    STATUS_FAIL,
    STATUS_OK,
    STATUS_SKIPPED,
    STATUS_WARN,
    _SEVERITY,
    _SEVERITY_TO_STATUS,
    render_report,
    rollup_status,
)
from sonder_runtime.domain.doctor_specs import (
    CheckCallable,
    iter_specs as _iter_specs,
)
from sonder_runtime.bootstrap.config_loading import (
    check_config as _check_config_impl,
    load_config_or_none as _load_config_or_none_impl,
)
from sonder_runtime.bootstrap.doctor_checks import (
    bounded_join as _bounded_join,
    summarize_memory_quality as _summarize_memory_quality,
    summarize_self_heal as _summarize_self_heal,
    summarize_worker_probe as _summarize_worker_probe,
)

# A check spec is anything ``_iter_specs`` can turn into a ``(name, callable)``
# pair. A check callable takes no required arguments and returns one of:
#   * a status string ("ok" / "warn" / "fail" / "skipped")
#   * a (status, detail) tuple
#   * a mapping with at least "status" and optionally "name"/"detail"
# or it may raise -- a raised exception is captured as a ``fail`` entry.
def run_doctor(
    checks: Mapping[str, CheckCallable] | Iterable[Any] | None = None,
) -> dict:
    """Run every check and return one structured, read-only health report.

    Parameters
    ----------
    checks:
        The check registry (see :data:`CheckCallable`). ``None`` uses
        :func:`default_checks`. Order is preserved: the ``checks`` list in the
        report follows the order of the registry.

    Returns
    -------
    dict
        ``{"overall": "ok"|"warn"|"fail", "checks": [{name, status, detail}]}``.

    Each check is executed inside its own ``try``/``except``. A check that
    raises becomes a captured ``fail`` entry whose ``detail`` names the
    exception -- one broken collaborator never aborts the whole report.
    """
    registry = default_checks() if checks is None else checks
    specs = _iter_specs(registry)

    entries: list[dict] = []
    for name, fn in specs:
        try:
            raw = fn()
            entry = _normalize_result(name, raw)
        except Exception as exc:  # noqa: BLE001 - one failure must not abort
            entry = {
                "name": str(name),
                "status": STATUS_FAIL,
                "detail": "%s: %s" % (exc.__class__.__name__, exc),
            }
        entries.append(entry)

    return {"overall": rollup_status(entries), "checks": entries}


# ---------------------------------------------------------------------------
# Default (production) checks.
#
# These are the read-only checks wired in when no registry is injected. Each is
# fully self-contained: it imports its collaborator lazily, guards every probe,
# and returns a ``skipped`` verdict (never raises) when a collaborator or its
# inputs are unavailable. Tests do not exercise these -- they inject fakes -- so
# these bodies favour defensiveness over precision.
# ---------------------------------------------------------------------------


def _skip(reason: str) -> dict:
    return _skipped_result(reason)


def _load_config_or_none():
    """Compatibility delegate for the packaged bootstrap config boundary."""
    return _load_config_or_none_impl()


def _check_config() -> dict:
    """Compatibility wrapper for the packaged read-only config check."""
    return _check_config_impl()()


def validated_config_check(config):
    """Compatibility alias for the packaged config-check adapter."""
    return _validated_config_check(config)


def _memory_db_target(config=None) -> tuple[str | None, str]:
    """Resolve the memory database doctor inspects, without touching it.

    ``SONDER_DB`` is the explicit override every runtime surface honours. When
    it is unset the database is ``<state home>/memory.db`` -- the same file the
    REPL and server use -- taken from the operator-selected configuration so
    ``--config``/``--set`` select the same home the other checks inspect.
    Unlike ``paths.memory_db_path`` this never creates the home or performs the
    one-time legacy-database migration: doctor is read-only.
    """
    import os
    from pathlib import Path

    override = os.environ.get("SONDER_DB", "").strip()
    if override:
        return str(Path(override).expanduser()), "SONDER_DB"
    cfg = config if config is not None else _load_config_or_none()
    home = getattr(getattr(cfg, "state", None), "home", None) if cfg else None
    if not home:
        return None, "config unavailable to locate the state home"
    return str(Path(home).expanduser() / "memory.db"), "state home"


def _existing_memory_db(config=None) -> tuple[str | None, dict | None]:
    """Return ``(path, None)`` for an existing DB, else ``(None, skip)``."""
    import os

    db_path, source = _memory_db_target(config)
    if db_path is None:
        return None, _skip(source)
    if not os.path.isfile(db_path):
        # Opening it would create an empty store; report instead of writing.
        return None, _skip("no memory database yet (%s)" % source)
    try:
        import sonder_runtime.adapters.memory_store as memory_store

        conn = memory_store.connect_read_only(db_path)
        try:
            initialized = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='lessons'"
            ).fetchone() is not None
        finally:
            conn.close()
    except Exception as exc:
        return None, _skip(
            "memory database unreadable (%s)" % exc.__class__.__name__
        )
    if not initialized:
        # A store the runtime has not initialized yet has nothing to audit;
        # initializing it here would break doctor's read-only contract.
        return None, _skip("memory database not initialized yet (%s)" % source)
    return db_path, None


def _check_self_heal(config=None) -> dict:
    """Summarize self-heal findings without applying any repair (read-only)."""
    try:
        import self_heal
        import sonder_runtime.adapters.memory_store as memory_store
    except Exception as exc:
        return _skip("self_heal unavailable (%s)" % exc)

    db_path, skipped = _existing_memory_db(config)
    if skipped is not None:
        return skipped

    def inspect(path):
        return self_heal.check(path, connect=memory_store.connect_read_only)

    return _summarize_self_heal(inspect, db_path)


def _check_memory_quality(config=None) -> dict:
    """Compatibility delegate for the packaged memory-quality policy."""
    db_path, skipped = _existing_memory_db(config)
    if skipped is not None:
        return skipped
    try:
        import memory_quality
        import sonder_runtime.adapters.memory_store as memory_store
    except Exception as exc:
        return _skip("memory quality surfaces unavailable (%s)" % exc)
    return _summarize_memory_quality(
        memory_store.connect_read_only, memory_quality.audit, db_path
    )


def memory_checks(config) -> list[tuple[str, CheckCallable]]:
    """Bind the memory-store checks to one already-validated configuration."""
    return [
        ("self_heal", lambda: _check_self_heal(config)),
        ("memory_quality", lambda: _check_memory_quality(config)),
    ]


def schema_epoch_check(config=None):
    """Bind a read-only check that ``serve`` would pass its epoch-2 gate.

    ``serve`` refuses to start until ``migrate --adopt-epoch2`` has stamped
    every SPEC-5 domain database at schema epoch 2, so an un-adopted home is a
    FAIL here: a doctor that says WARN/rc 0 while serve refuses is lying about
    whether the runtime can start. A home with no databases at all is not
    refused by serve: its startup calls ``stamp_fresh_home`` to create a fresh
    home at epoch 2 before the gate. This read-only check does not stamp, so
    it still reports such a home as un-adopted (FAIL).
    """
    def check():
        try:
            from pathlib import Path

            from sonder_runtime.adapters.persistence.sqlite.bridge_migration import (
                EPOCH,
                EPOCH2_DATABASES,
                check_epoch,
            )

            cfg = config if config is not None else _load_config_or_none()
            if cfg is None:
                return _skip("config unavailable for schema-epoch inspection")
            home = Path(cfg.state.home).expanduser()
            # check_epoch returns None for a missing file without creating it.
            epochs = {name: check_epoch(home / name) for name in EPOCH2_DATABASES}
        except Exception as exc:
            return {
                "status": STATUS_FAIL,
                "detail": "schema epoch inspection failed (%s)"
                % exc.__class__.__name__,
            }
        future = sorted(
            name for name, epoch in epochs.items()
            if epoch is not None and epoch > EPOCH
        )
        if future:
            return {
                "status": STATUS_FAIL,
                "detail": "future schema epoch in %s; this build cannot run it"
                % ", ".join(future),
                "hint": "upgrade sonder-runtime to match the database schema epoch",
            }
        missing = sorted(name for name, epoch in epochs.items() if epoch != EPOCH)
        if missing:
            return {
                "status": STATUS_FAIL,
                "detail": (
                    "schema epoch %d not adopted (%s); serve will refuse to "
                    "start -- run `python -m sonder_runtime migrate "
                    "--adopt-epoch2`" % (EPOCH, ", ".join(missing))
                ),
                "hint": "python -m sonder_runtime migrate --adopt-epoch2",
            }
        return {
            "status": STATUS_OK,
            "detail": "schema epoch %d adopted (%d databases)"
            % (EPOCH, len(epochs)),
        }

    return check


def _check_runtime_policy() -> dict:
    """Report runtime-policy load status without creating the file."""
    try:
        import sonder_runtime.adapters.runtime_policy as runtime_policy
    except Exception as exc:
        return _skip("runtime_policy unavailable (%s)" % exc)
    try:
        policy = runtime_policy.load(create=False)
    except Exception as exc:
        return _skip("policy load failed (%s)" % exc)
    if policy.get("error"):
        return {
            "status": STATUS_WARN,
            "detail": "policy error, safe defaults active: %s"
            % policy["error"],
            "hint": "inspect runtime_policy.json syntax and schema",
        }
    return {
        "status": STATUS_OK,
        "detail": "revision=%s source=%s"
        % (policy.get("revision", "?"), policy.get("source", "")),
    }


def schema_check(config=None):
    """Bind a non-mutating, non-disclosing migration-health check."""
    def check():
        try:
            import sonder_runtime.adapters.persistence.migrations as sonder_migrations

            cfg = config if config is not None else _load_config_or_none()
            if cfg is None:
                return _skip("config unavailable for schema inspection")
            statuses = sonder_migrations.status_all_read_only(cfg.state.home)
        except Exception as exc:
            return {
                "status": STATUS_FAIL,
                "detail": (
                    "schema inspection failed (%s)" % exc.__class__.__name__
                ),
            }

        records = tuple(statuses.values())
        modified = sum(len(record.checksum_mismatches) for record in records)
        future = sum(len(record.unknown) for record in records)
        pending = sum(len(record.pending) for record in records)
        applied = sum(len(record.applied) for record in records)
        if modified or future:
            return {
                "status": STATUS_FAIL,
                "detail": (
                    "%d store(s); unhealthy history: modified=%d future=%d; "
                    "pending=%d"
                ) % (len(records), modified, future, pending),
            }
        if pending:
            return {
                "status": STATUS_WARN,
                "detail": "%d store(s); pending migrations=%d" % (
                    len(records), pending
                ),
                "hint": "python -m sonder_runtime migrate",
            }
        return {
            "status": STATUS_OK,
            "detail": "%d store(s) current; applied migrations=%d" % (
                len(records), applied
            ),
        }

    return check


def backup_check(config=None, *, max_age_hours: float = 48.0):
    """Bind a non-mutating check reporting the most recent backup outcome.

    Reads ``operations.db`` directly in ``mode=ro`` rather than opening an
    :class:`OperationsStore`, whose constructor auto-migrates the database on
    open -- a write side effect this read-only surface must not have.
    """
    def check():
        cfg = config if config is not None else _load_config_or_none()
        if cfg is None:
            return _skip("config unavailable for backup inspection")
        if not cfg.backup.enabled:
            return {"status": STATUS_OK, "detail": "backups disabled by configuration"}
        try:
            import sqlite3
            from pathlib import Path

            db_path = Path(cfg.state.home).expanduser() / "operations.db"
            if not db_path.is_file():
                row = None
            else:
                uri = db_path.resolve(strict=True).as_uri() + "?mode=ro"
                conn = sqlite3.connect(uri, uri=True)
                try:
                    has_table = conn.execute(
                        "SELECT 1 FROM sqlite_master "
                        "WHERE type='table' AND name='backup_run'"
                    ).fetchone()
                    row = (
                        conn.execute(
                            "SELECT backup_id, completed_at_utc, status, error_code"
                            " FROM backup_run ORDER BY started_at_utc DESC LIMIT 1"
                        ).fetchone()
                        if has_table
                        else None
                    )
                finally:
                    conn.close()
        except Exception as exc:
            return _skip("backup history unavailable (%s)" % exc.__class__.__name__)

        if row is None:
            return {
                "status": STATUS_WARN,
                "detail": "no backups have been created yet",
                "hint": "python -m sonder_runtime backup create",
            }
        backup_id, completed_at_utc, run_status, error_code = row
        if run_status == "running":
            return {
                "status": STATUS_WARN,
                "detail": "backup %s has not finished (status=running)" % backup_id,
            }
        if run_status != "verified":
            detail = "latest backup %s: %s" % (backup_id, run_status)
            if error_code:
                detail += " (%s)" % error_code
            return {
                "status": STATUS_FAIL,
                "detail": detail,
                "hint": "python -m sonder_runtime backup list",
            }
        try:
            import calendar
            import time

            completed_epoch = calendar.timegm(
                time.strptime(completed_at_utc, "%Y-%m-%dT%H:%M:%SZ")
            )
            age_hours = (time.time() - completed_epoch) / 3600.0
        except (TypeError, ValueError):
            return {
                "status": STATUS_OK,
                "detail": "latest backup %s verified" % backup_id,
            }
        if age_hours > max_age_hours:
            return {
                "status": STATUS_WARN,
                "detail": "latest verified backup is %.1fh old (limit %.0fh)"
                % (age_hours, max_age_hours),
                "hint": "python -m sonder_runtime backup create",
            }
        return {
            "status": STATUS_OK,
            "detail": "latest backup verified %.1fh ago" % age_hours,
        }

    return check


def _bind_ollama_ca_bundle(config, ollama_endpoint) -> str | None:
    """Bind ``[inference].ca_bundle`` / ``[ollama].ca_bundle`` as runtime composition does; return any error."""
    bundle = (
        getattr(getattr(config, "inference", None), "ca_bundle", None)
        or getattr(getattr(config, "ollama", None), "ca_bundle", None)
    )
    try:
        ollama_endpoint.configure_typed_ca_bundle(bundle)
    except ValueError as exc:
        return "[ollama].ca_bundle: %s" % exc
    return None


def _si_url_from_config(config) -> str:
    import os

    inf = getattr(config, "inference", None)
    url = str(getattr(inf, "url", "") or "").strip()
    if not url:
        url = os.environ.get("SONDER_INFERENCE_BASE_URL", "").strip()
    return url or "http://127.0.0.1:11437"


def _check_ollama(*, timeout: float = 5.0, config=None) -> dict:
    """Probe Sonder Inference reachability read-only via GET /v1/sonder/health."""
    config = config if config is not None else _load_config_or_none()
    if config is None:
        return _skip("config unavailable for Sonder Inference endpoint")
    if getattr(getattr(config, "membership", None), "mode", None) == "external":
        return _skip("deferred: external membership requires explicit typed pool refresh")
    url = _si_url_from_config(config)
    try:
        import json
        import urllib.error
        import urllib.request
        from urllib.parse import urlsplit
        from sonder_runtime.adapters.inference import ollama_endpoint
    except Exception as exc:  # pragma: no cover - import guard
        return _skip("Sonder Inference transport unavailable (%s)" % exc)
    host = urlsplit(url).hostname or ""
    bundle_error = _bind_ollama_ca_bundle(config, ollama_endpoint)
    if bundle_error is not None and urlsplit(url).scheme == "https":
        return {
            "status": STATUS_FAIL,
            "detail": "%s: %s" % (host, bundle_error),
            "hint": "verify [inference].ca_bundle points to a readable PEM file",
        }
    health_url = url.rstrip("/") + "/v1/sonder/health"
    try:
        from sonder_runtime.adapters.inference.sonder_inference_gateway import (
            si_auth_headers,
        )
        request = urllib.request.Request(
            health_url, headers=si_auth_headers(url, configured_origin=url), method="GET",
        )
        allow_remote = (
            getattr(getattr(config, "inference", None), "allow_remote", False) is True
            or getattr(getattr(config, "ollama", None), "allow_remote", False) is True
        )
        with ollama_endpoint.open_url(
            request, timeout=timeout, allow_remote=allow_remote,
        ) as response:
            payload = json.loads(response.read(1_048_576).decode("utf-8"))
            state = str(payload.get("status") or payload.get("state") or "").strip().lower() if isinstance(payload, dict) else ""
            models = len(payload.get("models") or []) if isinstance(payload, dict) else 0
            if response.status != 200 or state != "ready":
                return {
                    "status": STATUS_FAIL,
                    "detail": "%s: HTTP %s state=%s" % (host, response.status, state or "unknown"),
                    "hint": "inspect sonder-infer health and auth configuration",
                }
            if not models:
                return {
                    "status": STATUS_WARN,
                    "detail": "%s: Sonder Inference ready, no models registered" % host,
                    "hint": "load or register a model in sonder-infer before sending requests",
                }
            return {
                "status": STATUS_OK,
                "detail": "%s: Sonder Inference ready (%d models)" % (host, models),
            }
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return {
            "status": STATUS_FAIL,
            "detail": "%s: %s" % (host, exc),
            "hint": "start `sonder-infer serve` or check [inference].url",
        }


def _check_ollama_workers(*, timeout: float = 5.0, config=None) -> dict:
    """Report Sonder Inference private worker and static pool worker readiness."""
    cfg = config if config is not None else _load_config_or_none()
    if cfg is None:
        return _skip("config unavailable for Sonder Inference worker endpoints")
    if getattr(getattr(cfg, "membership", None), "mode", None) == "external":
        return _skip("deferred: external membership requires explicit typed pool refresh")
    static_workers = tuple(getattr(getattr(cfg, "ollama", None), "workers", ()) or ())
    if static_workers:
        try:
            import json
            import urllib.error
            import urllib.request
            from urllib.parse import urlsplit
            from sonder_runtime.adapters.inference import ollama_endpoint
            from sonder_runtime.adapters.inference.sonder_inference_gateway import (
                si_auth_headers,
            )
        except Exception as exc:  # pragma: no cover - import guard
            return _skip("Sonder Inference transport unavailable (%s)" % exc)
        bundle_error = _bind_ollama_ca_bundle(cfg, ollama_endpoint)
        allow_remote = (
            getattr(getattr(cfg, "inference", None), "allow_remote", False) is True
            or getattr(getattr(cfg, "ollama", None), "allow_remote", False) is True
        )
        up: list[str] = []
        down: list[str] = []
        for origin in static_workers:
            host = urlsplit(origin).hostname or origin
            if bundle_error is not None:
                down.append("%s (%s)" % (host, bundle_error))
                continue
            try:
                request = urllib.request.Request(
                    origin.rstrip("/") + "/v1/sonder/health",
                    headers=si_auth_headers(origin, configured_origin=_si_url_from_config(cfg)),
                    method="GET",
                )
                with ollama_endpoint.open_url(
                    request, timeout=timeout, allow_remote=allow_remote,
                ) as response:
                    if response.status != 200:
                        down.append("%s (HTTP %s)" % (host, response.status))
                        continue
                    payload = json.loads(response.read(1_048_576).decode("utf-8"))
                    models = len(payload.get("models") or []) if isinstance(payload, dict) else 0
                    up.append("%s: %d models" % (host, models))
            except (urllib.error.URLError, OSError, ValueError) as exc:
                down.append("%s (%s)" % (host, exc))
        res = _summarize_worker_probe(up, down, len(static_workers))
        if res.get("status") in (STATUS_FAIL, STATUS_WARN) and "hint" not in res:
            res = {
                **res,
                "hint": "check unreachable worker endpoint(s) and start unavailable sonder-infer workers",
            }
        return res
    try:
        from sonder_runtime.adapters.inference.sonder_inference_gateway import (
            SonderInferenceGateway,
        )
        status = SonderInferenceGateway().provider_status().get("sonder_inference", {})
        workers = status.get("workers") or []
    except Exception as exc:
        return _skip("Sonder Inference worker status unavailable (%s)" % exc)
    if not workers:
        return _skip("no worker endpoints configured (single-endpoint deployment)")
    up = [
        "%s (%s)" % (w.get("base_url") or "?", w.get("state") or "ready")
        for w in workers if isinstance(w, dict) and w.get("state") == "ready"
    ]
    down = [
        "%s (%s)" % (w.get("base_url") or "?", w.get("state") or "unavailable")
        for w in workers if isinstance(w, dict) and w.get("state") != "ready"
    ]
    res = _summarize_worker_probe(up, down, len(workers))
    if res.get("status") in (STATUS_FAIL, STATUS_WARN) and "hint" not in res:
        res = {
            **res,
            "hint": "check unreachable worker endpoint(s) and start unavailable sonder-infer workers",
        }
    return res


def _check_ollama_residency(*, timeout: float = 5.0, config=None) -> dict:
    """Inspect Sonder Inference model residency from GET /v1/sonder/health."""
    config = config if config is not None else _load_config_or_none()
    if config is None:
        return _skip("config unavailable for Sonder Inference residency check")
    if getattr(getattr(config, "membership", None), "mode", None) == "external":
        return _skip("deferred: external membership requires explicit typed pool refresh")
    url = _si_url_from_config(config)
    try:
        import json
        import urllib.error
        import urllib.request
        from urllib.parse import urlsplit
        from sonder_runtime.adapters.inference import ollama_endpoint
    except Exception as exc:  # pragma: no cover - import guard
        return _skip("Sonder Inference transport unavailable (%s)" % exc)

    host = urlsplit(url).hostname or ""
    health_url = url.rstrip("/") + "/v1/sonder/health"
    try:
        from sonder_runtime.adapters.inference.sonder_inference_gateway import (
            si_auth_headers,
        )
        request = urllib.request.Request(
            health_url, headers=si_auth_headers(url, configured_origin=url), method="GET",
        )
        allow_remote = (
            getattr(getattr(config, "inference", None), "allow_remote", False) is True
            or getattr(getattr(config, "ollama", None), "allow_remote", False) is True
        )
        with ollama_endpoint.open_url(
            request, timeout=timeout, allow_remote=allow_remote,
        ) as response:
            if response.status != 200:
                return _skip("%s: /v1/sonder/health returned HTTP %s" % (host, response.status))
            payload = json.loads(response.read(1_048_576).decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return _skip("%s: /v1/sonder/health unreachable (%s)" % (host, exc))

    models = payload.get("models") or [] if isinstance(payload, dict) else []
    resident_rows = [
        m for m in models
        if isinstance(m, dict)
        and (m.get("state") == "resident" or ("state" not in m and (m.get("id") or m.get("name") or m.get("model"))))
    ]
    if not resident_rows:
        return {"status": STATUS_OK, "detail": "%s: no models resident" % host}
    import datetime

    now_utc = datetime.datetime.now(datetime.timezone.utc)
    expired: list[str] = []
    has_expiry = False
    for row in resident_rows:
        raw_exp = row.get("expires_at")
        if not isinstance(raw_exp, str) or not raw_exp.strip():
            continue
        try:
            exp = datetime.datetime.fromisoformat(raw_exp.strip().replace("Z", "+00:00"))
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=datetime.timezone.utc)
            has_expiry = True
            if exp < now_utc:
                expired.append(str(row.get("id") or row.get("name") or row.get("model") or "?"))
        except ValueError:
            continue
    if expired:
        return {
            "status": STATUS_WARN,
            "detail": "%s: %d/%d resident model(s) past keep_alive expiry: %s" % (
                host, len(expired), len(resident_rows), _bounded_join(expired),
            ),
        }
    resident = [str(m.get("id") or m.get("name") or m.get("model") or "?") for m in resident_rows]
    if has_expiry:
        return {
            "status": STATUS_OK,
            "detail": "%s: %d model(s) resident, all within keep_alive (%s)" % (
                host, len(resident), _bounded_join(resident),
            ),
        }
    return {
        "status": STATUS_OK,
        "detail": "%s: %d model(s) resident: %s" % (host, len(resident), _bounded_join(resident)),
    }


def _check_embeddings(*, timeout: float = 5.0, config=None) -> dict:
    """Verify the embedding model is listed by Sonder Inference /v1/models."""
    config = config if config is not None else _load_config_or_none()
    if config is None:
        return _skip("config unavailable for the embedding endpoint")
    try:
        import json
        import urllib.error
        import urllib.request
        from urllib.parse import urlsplit
        from sonder_runtime.adapters import embeddings
        from sonder_runtime.adapters.inference import ollama_endpoint
    except Exception as exc:  # pragma: no cover - import guard
        return _skip("embedding transport unavailable (%s)" % exc)
    primary = _si_url_from_config(config)
    try:
        route = embeddings.embedding_route(primary)
    except ValueError as exc:
        return {
            "status": STATUS_FAIL,
            "detail": "embedding endpoint invalid: %s" % exc,
            "hint": "fix SONDER_EMBED_BASE_URL or [inference].url",
        }
    model = route["model"]

    def installed(origin: str) -> tuple[bool | None, str]:
        host = urlsplit(origin).hostname or origin
        try:
            request = urllib.request.Request(origin.rstrip("/") + "/v1/models", method="GET")
            with ollama_endpoint.open_url(request, timeout=timeout) as response:
                payload = json.loads(response.read(1_048_576).decode("utf-8"))
        except (urllib.error.URLError, OSError, ValueError) as exc:
            return None, "%s unreachable (%s)" % (host, exc)
        rows = payload.get("data") or payload.get("models") or [] if isinstance(payload, dict) else []
        names = {
            embeddings.canonical_model_name(item.get("id") or item.get("name") or item.get("model"))
            for item in rows if isinstance(item, dict)
        }
        if model in names:
            return True, host
        return False, "%s lacks %s" % (host, model)

    where = "dedicated" if route["dedicated"] else "primary"
    ok, detail = installed(route["origin"])
    if not ok:
        return {
            "status": STATUS_WARN,
            "detail": "embeddings (%s): %s; memory recall degrades to lexical" % (where, detail),
            "hint": "load %s on the %s embedding endpoint or set SONDER_EMBED_MODEL" % (model, where),
        }
    return {
        "status": STATUS_OK,
        "detail": "embeddings -> %s (%s): %s present" % (detail, where, model),
    }


def _inference_binding(env=None):
    """Return ``(bindings, None)`` or ``(None, fail entry)``; never raises."""
    from sonder_runtime.adapters.provider_bindings import provider_bindings_from_env

    try:
        return provider_bindings_from_env(env), None
    except ValueError as exc:
        return None, {
            "status": STATUS_FAIL,
            "detail": "invalid provider bindings: %s" % exc,
            "hint": "fix SONDER_MODEL_BACKEND, SONDER_EMBEDDING_PROVIDER, SONDER_<TIER>_PROVIDER, or SONDER_INFERENCE_FALLBACK and re-run `python -m sonder_runtime doctor`",
        }


def _inference_tier_context_summary(gateway) -> str:
    """``; tier context: code=100096 (profile) ...`` from ``/v1/models`` launch profiles.

    Empty when the gateway has no profile support or the server publishes no
    context lengths (an older Inference), so doctor output is then unchanged.
    """
    reader = getattr(gateway, "tier_context", None)
    if not callable(reader):
        return ""
    try:
        document = reader()
    except Exception:
        return ""
    if not isinstance(document, dict) or document.get("state") != "ok":
        return ""
    tiers = document.get("tiers")
    if not isinstance(tiers, dict):
        return ""
    known = []
    for tier, entry in tiers.items():
        if isinstance(entry, dict) and entry.get("context_length"):
            caps = entry.get("capabilities")
            known.append("%s=%d (%s%s)" % (
                tier, entry["context_length"], entry.get("profile") or entry.get("model"),
                "; " + ",".join(caps) if caps else "",
            ))
    if not known:
        return ""
    return "; tier context: " + ", ".join(known)


def _inference_node_gpu_summary(gateway, *, env=None) -> str:
    """``; gpu pool: ...`` from ``/v1/sonder/node`` (primary + private workers).

    Empty when the endpoint does not publish ``sonder.inference.node/1`` GPU
    pool metadata (an older Inference or a mock without ``/v1/sonder/node``),
    so existing doctor output stays unchanged.
    """
    try:
        from sonder_runtime.adapters.inference import gpu_residency

        report = gpu_residency.inspect_inference_nodes(gateway=gateway, env=env)
    except Exception:  # noqa: BLE001 - optional diagnostics never break doctor
        return ""
    summary = str(report.get("summary") or "").strip()
    return "; " + summary if summary else ""


_PLAN_TEXT_MAX_CHARS = 200


def _plan_text(value) -> str:
    """Coerce a pass-through plan field to a length-limited string."""
    if value is None:
        return ""
    return str(value)[:_PLAN_TEXT_MAX_CHARS]


def _plan_basename(value) -> str:
    """Last path component of a GGUF path (never an absolute local path)."""
    text = str(value or "").replace("\\", "/").rstrip("/")
    return text.rsplit("/", 1)[-1][:_PLAN_TEXT_MAX_CHARS]


def _summarize_placement_plan(plan: dict) -> dict:
    """Extract a bounded summary from a ``/v1/sonder/plan`` response.

    No prompt content is carried.  ``model`` is reduced to the file basename
    because Inference reports the GGUF path there, and every free-text field is
    length-limited.
    """
    profile = plan.get("profile") if isinstance(plan.get("profile"), dict) else {}
    estimate = plan.get("estimate") if isinstance(plan.get("estimate"), dict) else {}
    summary: dict = {
        "schema": str(plan.get("schema") or ""),
        "profile": str(profile.get("name") or ""),
        "model": _plan_basename(profile.get("model")),
        "fits_in_vram": bool(plan.get("fits_in_vram")),
        "fits_in_host_ram": bool(plan.get("fits_in_host_ram")),
        "budget_mib": plan.get("budget_mib"),
        "combined_gpu_vram_mib": plan.get("combined_gpu_vram_mib"),
        "uma_mode": bool(plan.get("uma_mode")),
        "zero_cpu_spill": bool(plan.get("zero_cpu_spill")),
        "selected_vendor": _plan_text(plan.get("selected_vendor")),
        "recommended_backend_hint": _plan_text(plan.get("recommended_backend_hint")),
        "recommended_devices": [_plan_text(d) for d in list(plan.get("recommended_devices") or ())[:8]],
        "estimate": {
            "total_mib": estimate.get("total_mib"),
            "max_gpu_mib": estimate.get("max_gpu_mib"),
            "gpu_layers": estimate.get("gpu_layers"),
            "context": estimate.get("context"),
            "sequences": estimate.get("sequences"),
        },
        "warnings": [_plan_text(w) for w in list(plan.get("warnings") or ())[:8]],
        "reasons": [_plan_text(r) for r in list(plan.get("reasons") or ())[:8]],
    }
    routed = plan.get("routed_experts")
    if isinstance(routed, dict):
        total, active = routed.get("total"), routed.get("active")
        if type(total) is int and type(active) is int and 1 <= active <= total <= 0xFFFFFFFF:
            summary["routed_experts"] = {"total": total, "active": active}
    return summary


def summarize_orrery_8x1_offline_launch(
    *,
    num_ctx: int,
    gpu_free_bytes: int,
    host,
    backbones,
    gpu_index: int = 0,
    tensor_device: str = "CUDA0",
) -> dict[str, object] | None:
    """Return a bounded offline doctor summary for provisioned Orrery-MoE-8x1 backbones."""
    from sonder_runtime.adapters.inference.orrery_8x1_launch import plan_orrery_8x1_launch

    planned = plan_orrery_8x1_launch(
        num_ctx=num_ctx,
        gpu_free_bytes=gpu_free_bytes,
        host=host,
        backbones=backbones,
        gpu_index=gpu_index,
        tensor_device=tensor_device,
    )
    if planned is None:
        return None
    p = planned.placement
    return {
        "tier": p.tier.value,
        "num_ctx": p.num_ctx,
        "vram_bytes": p.vram_bytes,
        "cold_host_bytes": p.cold_host_bytes,
        "offload_experts": p.offload_experts,
        "expert_cache_mib": p.expert_cache_mib,
        "no_mmap": "--no-mmap" in planned.argv,
        "argv": list(planned.argv),
    }


def _resolve_doctor_plan_target(gw, *, refresh: bool = False) -> tuple[str | None, str | None]:
    """Resolve ``(profile, model)`` for ``POST /v1/sonder/plan``.

    Prefers the launch profile name published by ``/v1/models``
    (``sonder.profile.name`` via ``gw.model_profiles()``), because a served
    model id is not necessarily a profile name.  When ``/v1/models`` is absent
    or omits ``profile``, falls back to a ``.gguf`` model basename or the
    configured/default model id as a best-effort profile name (an HTTP 404
    degrades cleanly to ``None``).
    """
    settings_fn = getattr(gw, "settings", None)
    settings = settings_fn() if callable(settings_fn) else None
    configured = str(getattr(settings, "model", "") or "").strip()

    try:
        catalog = gw.model_profiles(refresh=refresh)
    except Exception:  # noqa: BLE001 - optional metadata lookup
        catalog = None
    if catalog is not None and getattr(catalog, "state", None) == CATALOG_OK:
        lookup_fn = getattr(catalog, "lookup", None)
        found = lookup_fn(configured or "default") if callable(lookup_fn) else None
        profile_name = getattr(found, "profile", None) if found is not None else None
        if isinstance(profile_name, str) and profile_name.strip():
            return profile_name.strip(), None

    if not configured or configured == "default":
        health_fn = getattr(gw, "health", None)
        snap = health_fn(settings=settings) if callable(health_fn) and settings is not None else None
        doc = getattr(snap, "document", None) if snap is not None else None
        models = doc.get("models") if isinstance(doc, dict) else None
        if isinstance(models, list):
            for row in models:
                if isinstance(row, dict) and row.get("default") is True and isinstance(row.get("id"), str):
                    configured = row["id"].strip()
                    break
            if (not configured or configured == "default") and models and isinstance(models[0], dict):
                first_id = models[0].get("id")
                if isinstance(first_id, str) and first_id.strip():
                    configured = first_id.strip()
    if not configured:
        return None, None
    if configured.lower().endswith(".gguf"):
        return None, configured
    return configured, None


ENV_DOCTOR_PLAN = "SONDER_DOCTOR_PLAN"
_DOCTOR_PLAN_OFF_VALUES = frozenset({"0", "false", "no", "off", "disabled"})
DOCTOR_PLAN_TTL_SECONDS = 60.0
DOCTOR_PLAN_FAILURE_TTL_SECONDS = 15.0
_DOCTOR_PLAN_CACHE_MAX_ENTRIES = 64

_DOCTOR_PLAN_CACHE_LOCK = _doctor_threading.Lock()
_DOCTOR_PLAN_CACHE: _DoctorOrderedDict[tuple[str, int, str, str], tuple[float, dict | None]] = (
    _DoctorOrderedDict()
)


def _doctor_plan_enabled(env=None) -> bool:
    """False when ``SONDER_DOCTOR_PLAN`` is set to an off value (default on)."""
    source = _doctor_os.environ if env is None else env
    return str(source.get(ENV_DOCTOR_PLAN, "1") or "1").strip().lower() not in _DOCTOR_PLAN_OFF_VALUES


def clear_inference_plan_cache() -> None:
    """Clear the cached ``/v1/sonder/plan`` doctor summaries."""
    with _DOCTOR_PLAN_CACHE_LOCK:
        _DOCTOR_PLAN_CACHE.clear()


def _doctor_plan_cache_get(key: tuple[str, int, str, str]) -> tuple[bool, dict | None]:
    now = _doctor_time.monotonic()
    with _DOCTOR_PLAN_CACHE_LOCK:
        entry = _DOCTOR_PLAN_CACHE.get(key)
        if entry is None:
            return False, None
        expires_at, value = entry
        if now >= expires_at:
            del _DOCTOR_PLAN_CACHE[key]
            return False, None
        _DOCTOR_PLAN_CACHE.move_to_end(key)
        return True, (dict(value) if value is not None else None)


def _doctor_plan_cache_put(key: tuple[str, int, str, str], value: dict | None, ttl: float) -> None:
    expires_at = _doctor_time.monotonic() + ttl
    stored = dict(value) if value is not None else None
    with _DOCTOR_PLAN_CACHE_LOCK:
        _DOCTOR_PLAN_CACHE[key] = (expires_at, stored)
        _DOCTOR_PLAN_CACHE.move_to_end(key)
        while len(_DOCTOR_PLAN_CACHE) > _DOCTOR_PLAN_CACHE_MAX_ENTRIES:
            _DOCTOR_PLAN_CACHE.popitem(last=False)


def _inference_node_placement_plan(
    report: dict,
    *,
    gateway=None,
    env=None,
    refresh: bool = False,
    plan_profile: str | None = None,
    plan_model: str | None = None,
) -> dict | None:
    """Query ``POST /v1/sonder/plan`` for the node report; cached and degrades cleanly to None."""
    primary = report.get("primary") if isinstance(report, dict) else None
    primary_map = primary if isinstance(primary, dict) else {}
    explicit = plan_profile is not None or plan_model is not None
    if not explicit:
        if not _doctor_plan_enabled(env):
            return None
        caps = primary_map.get("capabilities")
        if primary_map.get("state") != "ok" or not isinstance(caps, dict) or caps.get("placement_planner") is not True:
            return None
    cache_key: tuple[str, int, str, str] | None = None
    try:
        from sonder_runtime.adapters.inference import gpu_residency
        from sonder_runtime.adapters.inference.sonder_inference_gateway import (
            SonderInferenceGateway,
        )

        gw = gateway if gateway is not None else SonderInferenceGateway(env=env)
        planner = getattr(gw, "plan_model", None)
        if not callable(planner):
            return None
        target_profile = plan_profile
        target_model = plan_model
        if not explicit:
            target_profile, target_model = _resolve_doctor_plan_target(gw, refresh=refresh)
            if not target_profile and not target_model:
                return None
        settings_fn = getattr(gw, "settings", None)
        settings = settings_fn() if callable(settings_fn) else None
        base_url = str(getattr(settings, "base_url", "") or primary_map.get("base_url") or "")
        cache_key = (
            base_url,
            id(getattr(gw, "_transport", None)),
            target_profile or "",
            target_model or "",
        )
        if not refresh:
            hit, cached = _doctor_plan_cache_get(cache_key)
            if hit:
                return cached
        plan = planner(
            profile=target_profile,
            model=target_model,
            timeout=gpu_residency.NODE_PROBE_TIMEOUT_SECONDS,
        )
        if not isinstance(plan, dict):
            _doctor_plan_cache_put(cache_key, None, DOCTOR_PLAN_FAILURE_TTL_SECONDS)
            return None
        summary = _summarize_placement_plan(plan)
        _doctor_plan_cache_put(cache_key, summary, DOCTOR_PLAN_TTL_SECONDS)
        return summary
    except Exception:  # noqa: BLE001 - optional placement plan never breaks doctor
        if cache_key is not None:
            _doctor_plan_cache_put(cache_key, None, DOCTOR_PLAN_FAILURE_TTL_SECONDS)
        return None


def sonder_inference_node_report(
    *,
    env=None,
    gateway=None,
    refresh: bool = False,
    plan_profile: str | None = None,
    plan_model: str | None = None,
) -> dict:
    """Structured content-free ``/v1/sonder/node`` GPU pool report + doctor verdict."""
    from sonder_runtime.adapters.inference import gpu_residency
    from sonder_runtime.bootstrap.doctor_checks import summarize_inference_node_diagnostics

    report = gpu_residency.inspect_inference_nodes(
        gateway=gateway, env=env, refresh=refresh,
    )
    placement_plan = _inference_node_placement_plan(
        report,
        gateway=gateway,
        env=env,
        refresh=refresh,
        plan_profile=plan_profile,
        plan_model=plan_model,
    )
    return {
        **report,
        "placement_plan": placement_plan,
        "verdict": summarize_inference_node_diagnostics(report),
    }


def inference_node_payload(
    *,
    env=None,
    gateway=None,
    plan_profile: str | None = None,
    plan_model: str | None = None,
) -> dict | None:
    """``inference_node`` payload for ``doctor --json``, or None when not applicable.

    Applicable when Sonder Inference is a bound provider (the same bindings
    ``_check_sonder_inference`` counts, ``bound_providers``). Returns None
    when it is not bound, the bindings are invalid, or building the report
    raises unexpectedly. An unreachable endpoint is not None: the report
    itself carries the error state (``inspect_inference_nodes`` never raises).
    Optional diagnostics never break doctor.
    """
    try:
        bindings, failure = _inference_binding(env)
        if failure is not None or "sonder_inference" not in bindings.bound_providers:
            return None
        return sonder_inference_node_report(
            env=env,
            gateway=gateway,
            plan_profile=plan_profile,
            plan_model=plan_model,
        )
    except Exception:  # noqa: BLE001 - optional diagnostics never break doctor
        return None


def _check_sonder_inference(*, env=None, gateway=None) -> dict:
    """Probe the Sonder Inference provider when any binding uses it.

    Read-only: one cached GET of ``/v1/sonder/health`` bounded to 2 seconds
    of wall-clock time, and, once the server is ready, one TTL-cached GET of
    ``/v1/models`` (2 seconds) for the launch-profile context lengths it
    appends.  It never generates.  The verdict follows what a
    request would meet right now (``SonderInferenceGateway.readiness``):

    * skipped -- no tier, default or embedding binding names sonder_inference;
    * ok      -- the server is ready and speaks API version 1;
    * warn    -- the mock backend is served (synthetic output); the server is
                 at its connection limit (transient); or it is unreachable or
                 not ready and ``SONDER_INFERENCE_FALLBACK=ollama`` will carry
                 the requests it never received;
    * fail    -- unreachable without a fallback, or anything no fallback can
                 help: invalid configuration, a remote endpoint without
                 consent, rejected credentials or Host, or an API version
                 mismatch (from health or from the ready file).
    """
    bindings, failure = _inference_binding(env)
    if failure is not None:
        return failure
    if "sonder_inference" not in bindings.bound_providers:
        return _skip("not configured (no provider binding uses sonder_inference)")
    try:
        from sonder_runtime.adapters.inference.sonder_inference_gateway import (
            SonderInferenceGateway,
        )
    except Exception as exc:  # pragma: no cover - import guard
        return _skip("Sonder Inference adapter unavailable (%s)" % exc)
    gateway = gateway if gateway is not None else SonderInferenceGateway(env=env)
    readiness = gateway.readiness()
    fallback = bindings.fallbacks.get("sonder_inference")
    detail = readiness.detail
    if readiness.kind == "ready":
        detail += _inference_tier_context_summary(gateway)
        detail += _inference_node_gpu_summary(gateway, env=env)
        if readiness.synthetic:
            return {
                "status": STATUS_WARN,
                "detail": detail + " -- MOCK backend: synthetic output, not a "
                "quality or performance signal",
                "hint": "configure a real backend in sonder-infer for non-mock output",
            }
        return {"status": STATUS_OK, "detail": detail}
    if readiness.kind == "overloaded":
        return {
            "status": STATUS_WARN,
            "detail": detail + " -- requests are refused as over capacity "
            "until load drops",
            "hint": "wait for active requests to drain or inspect sonder-infer load",
        }
    if readiness.kind == "unreachable":
        if fallback is not None:
            return {
                "status": STATUS_WARN,
                "detail": detail + " -- requests it never receives fall back to %s"
                % fallback,
                "hint": "sonder-infer serve",
            }
        return {
            "status": STATUS_FAIL,
            "detail": detail + " -- start `sonder-infer serve`",
            "hint": "sonder-infer serve",
        }
    return {
        "status": STATUS_FAIL,
        "detail": detail + " -- every request fails until this is fixed; "
        "the fallback does not apply",
        "hint": "python -m sonder_runtime config",
    }


def _check_sonder_inference_scope(*, env=None) -> dict:
    """Report the tier-bound generation surfaces using Sonder Inference."""
    bindings, failure = _inference_binding(env)
    if failure is not None:
        return failure
    if "sonder_inference" not in bindings.bound_providers:
        return _skip("not configured (no provider binding uses sonder_inference)")
    return {
        "status": STATUS_OK,
        "detail": (
            "tier-bound REPL, MCP, agents, workbench, autopilot, fleet, "
            "ensembles, web research, embeddings, strict aliases, and "
            "Ollama Cloud models route through sonder_inference"
        ),
    }


def _check_sonder_inference_gpu(*, env=None) -> dict:
    """Warn when another local model would share the GPU with Inference.

    Configuration only (no I/O): a tier bound to a loopback Sonder Inference
    plus a tier bound to local Ollama, or an Ollama embedder not kept on the
    CPU, means two runtimes load onto one card and the Inference server's
    weights or KV spill into shared memory (decode 2-15x slower, no error).
    Also warns when ``SONDER_KEEP_PRIMARY_RESIDENT=1`` pins a model while
    other local Ollama models can load.  An embedder sent to another host
    (``SONDER_EMBED_BASE_URL``) never loads here, and with
    ``OLLAMA_LLM_LIBRARY=cpu`` the local daemon finds no GPU at all, so the
    check reports ok and names what it would otherwise have flagged.
    Nothing is changed.
    """
    import os

    from sonder_runtime.adapters.inference import gpu_residency

    bindings, failure = _inference_binding(env)
    if failure is not None:
        return failure
    source = os.environ if env is None else env
    local = False
    if "sonder_inference" in bindings.tier_providers.values():
        try:
            from sonder_runtime.adapters.inference.sonder_inference_gateway import (
                config_from_env,
            )

            local = config_from_env(source).loopback
        except Exception:  # noqa: BLE001 - the sonder_inference check reports config errors
            local = False
    elif not gpu_residency.keep_primary_resident(source):
        return _skip("no tier is bound to sonder_inference")
    report = gpu_residency.gpu_sharing_report(source, bindings, inference_local=local)
    if report["findings"]:
        return {
            "status": STATUS_WARN,
            "detail": "; ".join(report["findings"]),
            "hint": "set OLLAMA_LLM_LIBRARY=cpu or move embeddings to SONDER_EMBED_BASE_URL",
        }
    if report["note"]:
        return {"status": STATUS_OK, "detail": report["note"]}
    return {"status": STATUS_OK, "detail": "no other local model is configured to share the GPU"}


def sonder_inference_checks(env=None) -> list[tuple[str, CheckCallable]]:
    """Bind the Sonder Inference checks to one environment snapshot."""
    return [
        ("sonder_inference", lambda: _check_sonder_inference(env=env)),
        ("sonder_inference_scope", lambda: _check_sonder_inference_scope(env=env)),
        ("sonder_inference_gpu", lambda: _check_sonder_inference_gpu(env=env)),
    ]


def storage_checks(
    config=None, *, throughput: bool = False, discover_models: bool = True,
):
    """Build storage checks for a validated config without running them yet.

    ``discover_models`` lets ``storage_models`` ask a loopback Ollama daemon
    which model root it really uses (read-only ``/api/tags`` + ``/api/show``).
    ``OLLAMA_MODELS`` is the daemon's setting; this process's copy of it is
    often absent or different, so without discovery the reported root is an
    assumption and is labelled as one.
    """
    def loaded_config():
        if config is not None:
            return config
        loaded = _load_config_or_none()
        if loaded is None:
            raise RuntimeError("configuration unavailable")
        return loaded

    def state_check():
        from sonder_runtime.adapters import storage as sonder_storage

        cfg = loaded_config()
        record = sonder_storage.inspect_root(
            cfg.state.home,
            minimum_free_bytes=cfg.state.minimum_free_disk_bytes,
            role="state",
        )
        status = STATUS_WARN if record["warnings"] else STATUS_OK
        detail = sonder_storage.summarize(record)
        if throughput:
            probe = sonder_storage.throughput_probe(record["path"])
            detail += "; explicit probe write=%.1f MiB/s read=%.1f MiB/s" % (
                probe["write_mib_s"], probe["read_mib_s"]
            )
        return {"status": status, "detail": detail}

    def models_check():
        from sonder_runtime.adapters import storage as sonder_storage

        import os

        cfg = loaded_config()
        process_root = os.environ.get("OLLAMA_MODELS", "").strip()
        discovered = None
        if discover_models and getattr(
            getattr(cfg, "membership", None), "mode", "static"
        ) != "external":
            import sonder_runtime.adapters.inference.ollama_model_root as ollama_model_root

            discovered = ollama_model_root.discover_daemon_model_root(
                getattr(cfg.ollama, "url", ""),
                allow_remote=getattr(cfg.ollama, "allow_remote", False) is True,
            )
        notes: list[str] = []
        if discovered:
            roots = (discovered,)
            notes.append("reported by the local Ollama daemon")
            if process_root and (
                os.path.normcase(os.path.abspath(os.path.expanduser(process_root)))
                != os.path.normcase(os.path.abspath(discovered))
            ):
                notes.append(
                    "OLLAMA_MODELS in this process (%s) differs from the "
                    "daemon's root" % process_root
                )
        else:
            roots = sonder_storage.model_roots()
            notes.append(
                "from OLLAMA_MODELS in this process; daemon root not verified"
                if process_root else
                "assumed Ollama default: OLLAMA_MODELS is unset in this process "
                "and the daemon's root was not discovered"
            )
        records = [
            sonder_storage.inspect_root(
                root,
                minimum_free_bytes=cfg.state.minimum_free_disk_bytes,
                role="models",
            )
            for root in roots
        ]
        mismatch = len(notes) > 1
        status = (
            STATUS_WARN
            if mismatch or any(r["warnings"] for r in records)
            else STATUS_OK
        )
        result = {
            "status": status,
            "detail": "%s [%s]" % (
                " | ".join(sonder_storage.summarize(r) for r in records),
                "; ".join(notes),
            ),
        }
        if mismatch:
            result["hint"] = "align OLLAMA_MODELS with the daemon model root"
        return result

    return [("storage_state", state_check), ("storage_models", models_check)]


def ollama_checks(config) -> list[tuple[str, CheckCallable]]:
    """Bind the Ollama probes to one already-validated configuration.

    The unbound defaults reload configuration from the environment, which
    ignores ``--config``/``--set`` and probes a different endpoint than the
    one the ``config`` line of the same report names.
    """
    return [
        ("ollama", lambda: _check_ollama(config=config)),
        ("ollama_workers", lambda: _check_ollama_workers(config=config)),
        ("ollama_residency", lambda: _check_ollama_residency(config=config)),
        ("embeddings", lambda: _check_embeddings(config=config)),
    ]


def check_cplm_sidecar(*, config=None, env=None, redactor=None) -> dict[str, str]:
    """Read-only header-only Orrery/CPLM sidecar readiness check."""
    from sonder_runtime.adapters.inference.cplm_sidecar import (
        check_cplm_sidecar as _check_cplm_sidecar_impl,
    )

    return _check_cplm_sidecar_impl(config=config, env=env, redactor=redactor)


def cplm_sidecar_check(config=None, *, env=None, redactor=None):
    """Bind the read-only CPLM sidecar check to one config/env/redactor."""
    return lambda: check_cplm_sidecar(config=config, env=env, redactor=redactor)


def check_durable_repair(*, config=None) -> dict[str, object]:
    """Read-only projection of unsettled durable jobs awaiting operator review."""
    from pathlib import Path

    from sonder_runtime.bootstrap.operator_ux import (
        OperatorError,
        read_quiescent_recovery_observations,
    )
    from sonder_runtime.platform import paths as runtime_paths

    home = Path(config.state.home) if config is not None and getattr(getattr(config, "state", None), "home", None) else runtime_paths.default_home()
    try:
        decisions, truncated = read_quiescent_recovery_observations(home)
    except OperatorError as exc:
        return {
            "status": STATUS_WARN,
            "summary": f"durable repair preview unavailable ({exc.code})",
            "pending_count": 0,
            "truncated": False,
        }
    actionable = [
        item for item in decisions
        if item.action.value not in {"keep", "skip"}
    ]
    status = STATUS_WARN if actionable else STATUS_OK
    summary = (
        f"{len(actionable)} record(s) awaiting recovery review"
        if actionable
        else "no durable repairs pending"
    )
    return {
        "status": status,
        "summary": summary,
        "pending_count": len(actionable),
        "truncated": truncated,
    }


def durable_repair_check(config=None) -> CheckCallable:
    """Bind the read-only durable repair preview check to one config."""
    return lambda: check_durable_repair(config=config)


def _check_external_mcp(*, config=None, opt_in: bool = False, raw_servers=None) -> dict:
    """Opt-in external MCP manifest inspection exposing only ``safe_manifest()``."""
    cfg = config if config is not None else _load_config_or_none()
    effective_opt_in = bool(opt_in)
    servers = raw_servers
    if cfg is not None:
        mcp_cfg = getattr(cfg, "external_mcp", None)
        if mcp_cfg is not None:
            if not effective_opt_in and getattr(mcp_cfg, "enabled", False) is True:
                effective_opt_in = True
            if servers is None:
                servers = getattr(mcp_cfg, "servers", None)
    if not effective_opt_in:
        return _skip("external MCP discovery disabled (opt-in required)")
    try:
        from sonder_runtime.adapters.external_mcp import inspect_external_mcp_manifests
        report = inspect_external_mcp_manifests(servers, opt_in=True)
    except Exception as exc:
        return _skip("external MCP discovery unavailable (%s)" % type(exc).__name__)
    server_count = len(report.get("servers") or ())
    tool_count = sum(len(s.get("tools") or ()) for s in (report.get("servers") or ()))
    rejected = int(report.get("rejected_count") or 0)
    if rejected:
        return {
            "status": STATUS_WARN,
            "detail": (
                "%d approved server(s) (%d tool(s)); %d unapproved/invalid entry(s) rejected"
                % (server_count, tool_count, rejected)
            ),
        }
    return {
        "status": STATUS_OK,
        "detail": "%d approved server(s), %d tool(s) (safe_manifest only)" % (server_count, tool_count),
    }


def external_mcp_check(config=None, *, opt_in: bool = False, raw_servers=None) -> CheckCallable:
    return lambda: _check_external_mcp(config=config, opt_in=opt_in, raw_servers=raw_servers)


def _scrub_control_chars(value: object) -> str:
    """Remove control, format, and Unicode line/paragraph separator chars (F09)."""
    import unicodedata

    text = str(value if value is not None else "")
    if text.isascii() and text.isprintable():
        return text
    return "".join(
        ch
        for ch in text
        if ch != "\u034f" and unicodedata.category(ch) not in ("Cc", "Cf", "Zl", "Zp")
    )


def _format_gpu_entry(device: Mapping[str, object]) -> str:
    """Format one discovered discrete or UMA iGPU entry for human output."""
    role = "UMA iGPU" if device.get("is_uma") or device.get("is_integrated") else "dGPU"
    name = _scrub_control_chars(device.get("name") or "GPU")
    tags: list[str] = []
    pci_id = _scrub_control_chars(device.get("pci_id") or "")
    if pci_id:
        tags.append(pci_id)
    gfx_target = _scrub_control_chars(device.get("gfx_target") or "")
    if gfx_target:
        tags.append(gfx_target)
    cu_count = device.get("cu_count")
    if isinstance(cu_count, int) and not isinstance(cu_count, bool) and cu_count > 0:
        tags.append(f"{cu_count} CU")
    vram_gb = device.get("vram_gb")
    gtt_gb = device.get("gtt_gb")
    has_vram = isinstance(vram_gb, (int, float)) and not isinstance(vram_gb, bool)
    has_gtt = isinstance(gtt_gb, (int, float)) and not isinstance(gtt_gb, bool)
    if device.get("is_uma") or device.get("is_integrated"):
        if has_vram and has_gtt:
            tags.append(f"{vram_gb:.1f} GiB carveout / {gtt_gb:.1f} GiB GTT")
        elif has_vram:
            tags.append(f"{vram_gb:.1f} GiB carveout")
        elif has_gtt:
            tags.append(f"{gtt_gb:.1f} GiB GTT")
    elif has_vram:
        tags.append(f"{vram_gb:.1f} GiB VRAM")
    suffix = f" [{', '.join(tags)}]" if tags else ""
    return f"{role} {name}{suffix}"


def gpu_inventory_payload(*, discover_fn=None) -> dict[str, object]:
    """Return passive GPU inventory. Worker admission is broker-owned."""
    if discover_fn is None:
        from sonder_runtime.adapters.accelerators.gpu_probe import discover_gpus

        raw_devices = tuple(discover_gpus(enrich_nvidia=False) or ())
    else:
        raw_devices = tuple(discover_fn() or ())
    devices: list[dict[str, object]] = []
    for raw in raw_devices:
        mapping = raw.to_dict() if hasattr(raw, "to_dict") else dict(raw)
        devices.append({
            "vendor": _scrub_control_chars(mapping.get("vendor") or "other"),
            "name": _scrub_control_chars(mapping.get("name") or "GPU"),
            "pci_id": _scrub_control_chars(mapping.get("pci_id") or ""),
            "driver": _scrub_control_chars(mapping.get("driver") or ""),
            "gfx_target": _scrub_control_chars(mapping.get("gfx_target") or ""),
            "is_integrated": bool(mapping.get("is_integrated")),
            "is_uma": bool(mapping.get("is_uma")),
            "vram_bytes": mapping.get("vram_bytes"),
            "vram_gb": mapping.get("vram_gb"),
            "gtt_bytes": mapping.get("gtt_bytes"),
            "gtt_gb": mapping.get("gtt_gb"),
            "cu_count": mapping.get("cu_count"),
            "drm_card": _scrub_control_chars(mapping.get("drm_card") or ""),
            "render_node": _scrub_control_chars(mapping.get("render_node") or ""),
            "probe": _scrub_control_chars(mapping.get("probe") or ""),
        })
    discrete_count = sum(1 for d in devices if not d["is_integrated"])
    uma_count = sum(1 for d in devices if d["is_integrated"] or d["is_uma"])
    if devices:
        summary = f"{len(devices)} GPU(s): " + "; ".join(
            _format_gpu_entry(d) for d in devices
        )
    else:
        summary = "no discrete or integrated GPUs detected (CPU-only host)"
    import os

    igpu_activation: dict[str, object] = {"admitted": False, "reason": "inventory_only"}
    if uma_count > 0 and os.name == "posix" and os.path.isdir("/sys/class/drm") and os.path.isdir("/proc"):
        try:
            from sonder_runtime.adapters.accelerators.igpu_isolation_guard import (
                detect_kfd_shared_render_locks,
            )

            lock_scan = detect_kfd_shared_render_locks("/proc", "/sys/class/drm")
            igpu_activation = {
                "admitted": False,
                "kfd_training_lock_active": bool(lock_scan.get("blocked")),
                "reason": "kfd_or_render_lock_active" if lock_scan.get("blocked") else "inventory_only",
            }
        except Exception:  # noqa: BLE001 - doctor remains passive on unexpected scan error
            igpu_activation = {"admitted": False, "reason": "scan_unavailable"}
    return {
        "schema": "sonder.gpu-inventory.v1",
        "count": len(devices),
        "discrete_count": discrete_count,
        "uma_igpu_count": uma_count,
        "igpu_activation": igpu_activation,
        "devices": devices,
        "summary": _scrub_control_chars(summary),
    }


def format_gpu_inventory(payload: Mapping[str, object]) -> str:
    """Render a zero-VRAM GPU inventory payload as plain scrubbed lines."""
    summary = _scrub_control_chars(payload.get("summary") or "no GPU data")
    lines = [f"gpu inventory: {summary}"]
    devices = payload.get("devices")
    if isinstance(devices, list):
        for device in devices:
            if isinstance(device, Mapping):
                lines.append("  - " + _format_gpu_entry(device))
    return "\n".join(lines)


def check_gpu_inventory(*, discover_fn=None) -> dict[str, object]:
    """Read-only zero-VRAM check surfacing discrete and UMA iGPU capacity."""
    try:
        payload = gpu_inventory_payload(discover_fn=discover_fn)
    except Exception as exc:  # noqa: BLE001 - optional diagnostics never break doctor
        return _skip(f"gpu inventory unavailable ({exc.__class__.__name__})")
    status = STATUS_OK if int(payload["count"]) > 0 else STATUS_SKIPPED
    return {
        "status": status,
        "detail": str(payload["summary"]),
        "gpu_inventory": payload,
    }


def gpu_inventory_check(*, discover_fn=None) -> CheckCallable:
    """Bind the read-only zero-VRAM GPU inventory check."""
    return lambda: check_gpu_inventory(discover_fn=discover_fn)


def ollama_pool_operator_summary(
    pool,
    *,
    config=None,
    refresh_inventory: bool = False,
    timeout: float = 3.0,
) -> dict:
    """Render ``OllamaWorkerPool.operator_status_lines()`` with opt-in inventory refresh."""
    cfg = config if config is not None else _load_config_or_none()
    from sonder_runtime.bootstrap.operator_surfaces import default_scrubber, scrub_refresh_results
    scrub = default_scrubber(config=cfg)
    refresh_results: dict | None = None
    refresh_error = ""
    if refresh_inventory:
        try:
            import json
            from sonder_runtime.adapters.inference import ollama_pool
            bounded_timeout = max(0.5, min(float(timeout or 3.0), 10.0))

            def _fetch_tags(origin: str):
                with ollama_pool.admitted_get(
                    pool, origin, "/v1/models", timeout=bounded_timeout,
                ) as resp:
                    return json.loads(resp.read(1_048_576).decode("utf-8"))

            refresh_results = scrub_refresh_results(
                pool.refresh_inventory(_fetch_tags), config=cfg,
            )
        except Exception as exc:
            refresh_error = scrub(type(exc).__name__)
    lines = tuple(scrub(line) for line in pool.operator_status_lines())
    return {
        "lines": lines,
        "refresh_results": refresh_results,
        "refresh_error": refresh_error,
    }


def npu_diagnostics_summary(*, state=None) -> str:
    """Return a bounded, non-probing NPU diagnostics line (Wave-11 Orphan #1)."""
    from sonder_runtime.bootstrap.acceleration_status import build_npu_diagnostics_line

    return build_npu_diagnostics_line(state)


def protected_roots_summary() -> dict[str, object]:
    """Return a content-free protected project-root count summary (Wave-12 Orphan #3)."""
    from sonder_runtime.adapters.filesystem.file_ops import protected_roots_status

    return protected_roots_status()


def _check_protected_roots() -> dict[str, object]:
    summary = protected_roots_summary()
    return {
        "status": STATUS_OK,
        "detail": f"{summary['protected_root_count']} protected project root(s) configured",
        "protected_root_count": summary["protected_root_count"],
        "configured": summary["configured"],
    }


def acceleration_status_summary(
    *,
    reprompt_service=None,
    authorized_scope=None,
    prepacker=None,
    scheduler=None,
    health_snapshot=None,
    gateway=None,
    pool=None,
    npu_state=None,
    training_active=None,
) -> dict[str, object]:
    """Build a strictly non-probing, content-free acceleration status report."""
    from sonder_runtime.bootstrap.acceleration_status import collect_acceleration_status

    return collect_acceleration_status(
        reprompt_service=reprompt_service,
        authorized_scope=authorized_scope,
        prepacker=prepacker,
        scheduler=scheduler,
        health_snapshot=health_snapshot,
        gateway=gateway,
        pool=pool,
        npu_state=npu_state,
        training_active=training_active,
    )


def prediction_reprompt_status_summary(
    *,
    reprompt_service=None,
    authorized_scope=None,
    next_prompt_service=None,
    calibration_gate=None,
    gateway=None,
    sidecar_meta=None,
    sidecar_path=None,
    allowed_root=None,
    igpu_available=False,
    training_active=True,
    observatory_producer=None,
) -> dict[str, object]:
    """Build a strictly non-probing, content-free prediction/RePrompt status report."""
    from sonder_runtime.bootstrap.prediction_reprompt_status import (
        collect_prediction_reprompt_status,
    )

    return collect_prediction_reprompt_status(
        reprompt_service=reprompt_service,
        authorized_scope=authorized_scope,
        next_prompt_service=next_prompt_service,
        calibration_gate=calibration_gate,
        gateway=gateway,
        sidecar_meta=sidecar_meta,
        sidecar_path=sidecar_path,
        allowed_root=allowed_root,
        igpu_available=igpu_available,
        training_active=training_active,
        observatory_producer=observatory_producer,
    )


def reprompt_prediction_doctor_summary(
    *,
    reprompt_service=None,
    authorized_scope=None,
    next_prompt_service=None,
    calibration_gate=None,
    gateway=None,
    owner=None,
    sidecar_meta=None,
    sidecar_path=None,
    allowed_root=None,
    igpu_available=False,
    training_active=True,
    kv_hint_inspect=None,
    w2_tier_plan=None,
) -> dict[str, object]:
    """Build a unified read-only, content-free RePrompt/Prediction doctor summary."""
    from sonder_runtime.bootstrap.doctor_checks import (
        reprompt_prediction_doctor_summary as _build_doctor_summary,
    )

    return _build_doctor_summary(
        reprompt_service=reprompt_service,
        authorized_scope=authorized_scope,
        next_prompt_service=next_prompt_service,
        calibration_gate=calibration_gate,
        gateway=gateway,
        owner=owner,
        sidecar_meta=sidecar_meta,
        sidecar_path=sidecar_path,
        allowed_root=allowed_root,
        igpu_available=igpu_available,
        training_active=training_active,
        kv_hint_inspect=kv_hint_inspect,
        w2_tier_plan=w2_tier_plan,
    )


def build_grant_coverage_summary(
    grants,
    token: str,
    principal_id: str,
    build_plan,
) -> dict[str, object]:
    """Read-only preflight check reporting whether ``build_plan`` is covered by ``grants``."""
    from sonder_runtime.bootstrap.build_tools import check_child_build_plan_coverage

    covered = check_child_build_plan_coverage(grants, token, principal_id, build_plan)
    return {
        "covered": covered,
        "has_grant_registry": grants is not None,
    }


def default_checks() -> list[tuple[str, CheckCallable]]:
    """The ordered, read-only checks used when no registry is injected.

    Returned as ``(name, callable)`` pairs so ordering in the report is stable
    and callers can inspect or subset the registry before handing it back to
    :func:`run_doctor`.
    """
    return [
        ("config", _check_config),
        *storage_checks(),
        ("schemas", schema_check()),
        ("schema_epoch", schema_epoch_check()),
        ("backup", backup_check()),
        ("durable_repair", durable_repair_check()),
        ("self_heal", _check_self_heal),
        ("memory_quality", _check_memory_quality),
        ("runtime_policy", _check_runtime_policy),
        ("ollama", _check_ollama),
        ("ollama_workers", _check_ollama_workers),
        ("ollama_residency", _check_ollama_residency),
        ("embeddings", _check_embeddings),
        ("cplm_sidecar", cplm_sidecar_check()),
        ("external_mcp", external_mcp_check()),
        ("sonder_inference", _check_sonder_inference),
        ("sonder_inference_scope", _check_sonder_inference_scope),
        ("sonder_inference_gpu", _check_sonder_inference_gpu),
    ]


def main(argv: Sequence[str] | None = None) -> int:
    """Thin read-only CLI entry point for ``python runtime/sonder_doctor.py``."""
    import argparse
    import json

    parser = argparse.ArgumentParser(description="Read-only Sonder runtime health report")
    parser.add_argument("--json", action="store_true", help="Emit structured JSON report")
    args = parser.parse_args(argv)
    report = run_doctor()
    try:
        roots_sum = protected_roots_summary()
    except Exception:  # noqa: BLE001 - optional diagnostics never break doctor
        roots_sum = None
    if roots_sum is not None:
        report = {**report, "protected_roots": roots_sum}
    try:
        gpu_inv = gpu_inventory_payload()
    except Exception:  # noqa: BLE001 - optional diagnostics never break doctor
        gpu_inv = None
    if gpu_inv is not None:
        report = {**report, "gpu_inventory": gpu_inv}
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True, ensure_ascii=True))
    else:
        print(render_report(report))
        if gpu_inv is not None:
            print(format_gpu_inventory(gpu_inv))
    # Exit non-zero when the consolidated health is failing so scripts and
    # CI can gate on it; a warn state is informational and still exits 0.
    return 1 if report.get("overall") == STATUS_FAIL else 0


if __name__ == "__main__":  # pragma: no cover - thin CLI wrapper
    import sys

    sys.exit(main())
