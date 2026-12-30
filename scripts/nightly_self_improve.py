"""Nightly self-improvement cycle: exercise, learn, and groom the stores.

One bounded pass over everything Sonder's learning loop can do unattended:

1. campaign  — a modest generate/compile/execute/record wave (real outcomes,
               inline lesson distillation, campaign-end deferred-job drain).
2. drain     — retry any deferred lesson distillations left over.
3. backfill  — refresh stale/missing lesson and interaction embeddings.
4. prune     — delete near-duplicate lessons (keeps one representative).
5. health    — learning health + accelerator one-liners for the log.
6. proposals — turn host-observed findings into *proposed* goals. Nothing
               is started or adopted automatically; the queue waits for
               an explicit ``/goal adopt``.
7. winml     — recheck whether the Windows ML catalog now offers the AMD
               VitisAI execution provider for this NPU driver; a flip from
               absent to present is logged loudly (it means real NPU
               execution is one reconnect away).
8. backend-attest — optionally run bounded, local-only backend capability
                    probes. This stage is disabled unless ``--backend-attest``
                    or ``SONDER_NIGHTLY_BACKEND_ATTEST=1`` is set.

``--rounds N`` repeats the exercise-and-groom cycle N times, which is how
this is meant to run overnight: several waves with grooming between them
rather than one wave and eight idle hours. A lock file makes overlapping
invocations exit immediately, so extra scheduled triggers are a redundancy
rather than a collision.

The selfmod stage also creates and tests a candidate in a separate worktree.
Passing candidates are committed to local ``selfmod/<run-id>`` branches for
human review. It never merges, pushes, or installs those changes into the
stable checkout, and never starts an autopilot run with workspace policy.

Every stage is fail-soft and bounded; a down Ollama skips the model-bound
stages and still grooms what it can. Output goes to stdout and to
``<state home>/nightly-logs/YYYY-MM-DD.log``.

Usage (repo root, runtime venv):

    python scripts/nightly_self_improve.py
    python scripts/nightly_self_improve.py --campaign-total 12 --skip-campaign

Windows deployment, account credentials and promotion limits are documented
in ``docs/runbooks/nightly-selfmod-windows.md``. The synchronous scheduled-task
entrypoint is ``scripts/run-nightly.ps1``.
"""
from __future__ import annotations

import argparse
import importlib.util
import io
import json
import os
import socket
import sys
import time
import uuid
from contextlib import redirect_stdout
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
for _candidate in (str(_REPO_ROOT / "runtime"), str(_REPO_ROOT)):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)
_HELD_NIGHTLY_LOCKS = {}

_WORKSPACE_CONFIG_FILES = (
    ("SONDER_EMOTION_VECTORS", "emotion_vectors.json"),
    ("SONDER_SYSTEM_PROFILE", "system_profile.md"),
)


def _bind_workspace_config_paths(root: Path | None = None) -> tuple[str, ...]:
    """Keep nightly mutable workspace files inside its own checkout."""
    workspace = (root or _REPO_ROOT).expanduser().resolve()

    def resolve_inside(candidate: Path) -> Path:
        resolved = candidate.resolve()
        resolved.relative_to(workspace)
        return resolved

    rebound: list[str] = []
    for variable, default_name in _WORKSPACE_CONFIG_FILES:
        raw = os.environ.get(variable, "").strip()
        candidate = Path(raw).expanduser() if raw else workspace / default_name
        if not candidate.is_absolute():
            candidate = workspace / candidate
        try:
            resolved = resolve_inside(candidate)
        except (OSError, RuntimeError, ValueError):
            try:
                resolved = resolve_inside(workspace / default_name)
            except (OSError, RuntimeError, ValueError) as exc:
                raise ValueError("workspace default escapes checkout") from exc
            rebound.append(variable)
        os.environ[variable] = str(resolved)
    return tuple(rebound)


def _bind_ollama_pool_from_config(config_path: Path | None = None) -> tuple[str, ...]:
    """Export configured Ollama workers before ``server`` builds its pool."""
    workers_explicit = bool(os.environ.get("SONDER_OLLAMA_WORKERS", "").strip())
    from sonder_runtime.platform import config as sonder_config
    from sonder_runtime.platform import paths as runtime_paths

    if config_path is not None:
        configured = Path(config_path).expanduser()
    else:
        raw = os.environ.get("SONDER_CONFIG", "").strip()
        configured = (
            Path(raw).expanduser() if raw else runtime_paths.default_home() / "sonder.toml"
        )
    if not configured.is_absolute():
        configured = (_REPO_ROOT / configured).resolve()
    if not configured.is_file():
        return ()
    cfg = sonder_config.load_config(configured)
    bound: list[str] = []
    if cfg.ollama.workers and not workers_explicit:
        os.environ["SONDER_OLLAMA_WORKERS"] = ",".join(cfg.ollama.workers)
        bound.append("SONDER_OLLAMA_WORKERS")
    if not workers_explicit and "SONDER_ALLOW_REMOTE_INFERENCE" not in os.environ:
        os.environ["SONDER_ALLOW_REMOTE_INFERENCE"] = (
            "1" if (cfg.inference.allow_remote or cfg.ollama.allow_remote) else "0"
        )
        bound.append("SONDER_ALLOW_REMOTE_INFERENCE")
    if not workers_explicit and cfg.ollama.trusted_origins and not os.environ.get("SONDER_TRUSTED_ORIGINS", "").strip():
        os.environ["SONDER_TRUSTED_ORIGINS"] = ",".join(cfg.ollama.trusted_origins)
        bound.append("SONDER_TRUSTED_ORIGINS")
    if cfg.ollama.ca_bundle and not os.environ.get("SONDER_OLLAMA_CA_BUNDLE", "").strip():
        os.environ["SONDER_OLLAMA_CA_BUNDLE"] = cfg.ollama.ca_bundle
        bound.append("SONDER_OLLAMA_CA_BUNDLE")
    return tuple(bound)


_REQUIRED_NIGHTLY_MODULES = (
    "sonder_paths",
    "durable_locks",
    "lesson_pruner",
    "server",
    "nightly_selfmod",
)


def _preflight(root: Path | None = None) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Validate and bind nightly checkout settings without opening runtime state."""
    scripts_dir = str(Path(__file__).resolve().parent)
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    missing = [
        name for name in _REQUIRED_NIGHTLY_MODULES
        if importlib.util.find_spec(name) is None
    ]
    if missing:
        raise ModuleNotFoundError(
            "missing required nightly module(s): " + ", ".join(missing)
        )
    rebound = _bind_workspace_config_paths(root or _REPO_ROOT)
    workers_bound = _bind_ollama_pool_from_config()
    return rebound, workers_bound


def _blocking_result(name, result) -> str | None:
    """Return a bounded failure reason for known fail-soft blocking results."""
    text = str(result or "").strip()
    if name == "selfmod" and text.startswith("working tree dirty ("):
        return "working tree dirty"
    if name == "selfmod" and text.startswith("model refused"):
        return text[:300]
    return None


class _CodeModelUnavailable(RuntimeError):
    """The configured local code model failed its bounded readiness check."""


def _local_ollama_json(server, path: str, payload: dict | None, timeout: float):
    base = str(getattr(server, "BASE", "")).rstrip("/")
    endpoint = getattr(server, "ollama_endpoint", None)
    if not base or endpoint is None or not endpoint.is_loopback(base):
        raise _CodeModelUnavailable("local Ollama endpoint is not configured")
    from urllib.request import Request
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    request = Request(
        base + path,
        data=body,
        headers={"Content-Type": "application/json"} if body else {},
        method="POST" if body else "GET",
    )
    with endpoint.open_url(request, timeout=timeout, allow_remote=False) as response:
        raw = response.read(1_048_577)
    if len(raw) > 1_048_576:
        raise _CodeModelUnavailable("local Ollama response exceeded 1 MiB")
    return json.loads(raw.decode("utf-8"))


def _prewarm_code_model(server, timeout_seconds: int = 60) -> str:
    """Exercise the local chat route self-mod actually uses, then confirm residency."""
    provider = getattr(server, "_bridge_provider_for_tier", lambda _tier: None)("code")
    if provider is not None:
        from sonder_runtime.adapters.tier_generation import local_only

        try:
            with local_only():
                response = server._generate_text(
                    "Reply READY.", tier="code", num_predict=32,
                    timeout=max(60, int(timeout_seconds or 60)), text_only=True,
                )
            if not str(response or "").strip():
                raise _CodeModelUnavailable("bound code provider returned no readiness response")
            return "ready provider=%s" % provider
        except Exception as exc:
            raise _CodeModelUnavailable("bound code provider readiness probe failed: %s" % str(exc)[:160]) from exc
    model = str(getattr(server, "TIERS", {}).get("code") or "").strip()
    if not model:
        raise _CodeModelUnavailable("code tier has no configured model")
    if getattr(server, "_is_cloud_model_name", lambda value: False)(model):
        raise _CodeModelUnavailable("code tier resolves to a cloud model")

    deadline = time.monotonic() + max(60, int(timeout_seconds or 60))
    try:
        def resident():
            state = _local_ollama_json(server, "/api/ps", None, 5)
            rows = state.get("models", []) if isinstance(state, dict) else []
            return any(
                str(row.get("name") or row.get("model") or "").strip() == model
                for row in rows if isinstance(row, dict)
            )

        options = {"num_predict": 32}
        num_ctx = int(getattr(server, "SESSION_NUM_CTX", 0) or 0)
        if num_ctx > 0:
            options["num_ctx"] = num_ctx
        response = _local_ollama_json(
            server, "/api/chat",
            {
                "model": model,
                "messages": [{"role": "user", "content": "Reply READY."}],
                "stream": False,
                "keep_alive": "2m",
                "options": options,
            },
            max(60, int(timeout_seconds or 60)),
        )
        if (
            not isinstance(response, dict)
            or response.get("error")
            or response.get("done") is not True
        ):
            raise _CodeModelUnavailable("local code chat probe did not complete")
        if resident():
            return "ready model=%s" % model
        while time.monotonic() < deadline:
            if resident():
                return "ready model=%s" % model
            time.sleep(1.0)
    except _CodeModelUnavailable:
        raise
    except Exception as exc:
        raise _CodeModelUnavailable("readiness probe failed: %s" % str(exc)[:160]) from exc
    raise _CodeModelUnavailable(
        "model did not become resident within %ds" % max(60, int(timeout_seconds or 60))
    )


def _run_campaign(server, args, log=None):
    """Run the campaign with one model request worker during nightly cold load."""
    out = server.campaign_generate_compile_execute_record(
        total=max(1, args.campaign_total), max_workers=1, repair_rounds=1,
        timeout=12, record_failures=True,
    )
    if log is not None:
        for line in str(out or "").splitlines()[1:8]:
            if line.startswith("first pitfall error:"):
                log("[campaign] " + line[:300])
                break
    return _first_line(out)


def _run_code_model_stages(server, args, log, failures) -> bool:
    """Prewarm once, then run model-bound campaign and repair stages."""
    prewarm = _stage(
        log, "code-model-prewarm",
        lambda: _prewarm_code_model(server), failures,
    )
    if prewarm is None:
        log("[campaign] SKIPPED: configured code model is not ready")
        log("[repo-repair] SKIPPED: configured code model is not ready")
        return False
    _stage(log, "campaign", lambda: _run_campaign(server, args, log), failures)

    def repair():
        out = server.campaign_repo_repair(
            total=max(1, args.repair_total), max_workers=2,
            repair_rounds=2, timeout=45,
        )
        return _first_line(out)
    _stage(log, "repo-repair", repair, failures)
    return True


def _stage(log, name, fn, failures=None):
    started = time.time()
    try:
        result = fn()
        blocking = _blocking_result(name, result)
        if blocking:
            if failures is not None:
                failures.append(name)
            log("[%s] FAILED after %.0fs: %s" % (
                name, time.time() - started, blocking))
            return result
        log("[%s] ok in %.0fs%s" % (
            name, time.time() - started,
            (": %s" % result) if isinstance(result, str) and result else "",
        ))
        return result
    except Exception as exc:
        if failures is not None:
            failures.append(name)
        log("[%s] FAILED after %.0fs: %s" % (
            name, time.time() - started, str(exc)[:300]))
        return None


def _first_line(text):
    return str(text or "").strip().splitlines()[0] if text else ""


def _backend_attestation_enabled(args) -> bool:
    """Return whether the operator explicitly enabled nightly attestation."""
    if bool(getattr(args, "backend_attest", False)):
        return True
    return os.environ.get("SONDER_NIGHTLY_BACKEND_ATTEST", "").strip().lower() in {
        "1", "true", "yes", "on",
    }


def _run_backend_attestation(args, sonder_paths):
    """Probe an explicitly local route and persist typed outcomes only."""
    from urllib.parse import urlsplit

    from scripts import backend_attest
    from sonder_runtime.adapters.inference.openai_compat_gateway import (
        OpenAICompatibleConfig,
        OpenAICompatibleGateway,
    )

    base_url = str(
        getattr(args, "backend_attest_base_url", "")
        or os.environ.get("SONDER_OPENAI_BASE_URL", "")
    ).strip()
    model = str(
        getattr(args, "backend_attest_model", "")
        or os.environ.get("SONDER_OPENAI_MODEL", "")
    ).strip()
    if not base_url or not model:
        raise RuntimeError(
            "backend attestation requires SONDER_OPENAI_BASE_URL and "
            "SONDER_OPENAI_MODEL (or nightly CLI overrides)"
        )
    try:
        parsed = urlsplit(base_url)
        host = parsed.hostname
    except ValueError as exc:
        raise RuntimeError("backend attestation endpoint is invalid") from exc
    if (
        parsed.scheme not in {"http", "https"}
        or not host
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or host.lower() not in {"127.0.0.1", "localhost", "::1"}
    ):
        raise RuntimeError("nightly backend attestation requires a loopback HTTP(S) endpoint")
    timeout = float(getattr(args, "backend_attest_timeout", 30.0) or 30.0)
    if not 0.0 < timeout <= 300.0:
        raise RuntimeError("backend attestation timeout must be between 0 and 300 seconds")
    evidence = getattr(args, "backend_attest_evidence", "") or sonder_paths.state_path(
        "backend-capabilities.json"
    )
    result = backend_attest.attest(
        OpenAICompatibleGateway(OpenAICompatibleConfig(
            base_url=base_url,
            api_key=os.environ.get("SONDER_OPENAI_API_KEY", "").strip(),
            model=model,
        )),
        backend="openai-compatible",
        model=model,
        evidence_path=evidence,
        timeout_seconds=timeout,
        cloud_allowed=False,
    )
    failed = result.get("failed") or []
    if failed:
        reasons = result.get("reasons") or {}
        raise RuntimeError(
            "backend capability failure: %s"
            % ", ".join("%s=%s" % (name, reasons.get(name, "failed")) for name in failed)
        )
    passed = result.get("passed") or []
    return "local model=%s passed=%s evidence=%s" % (
        model,
        ",".join(str(value) for value in passed) or "none",
        str(evidence),
    )


def _pid_state(pid: int, expected_identity: str | None = None) -> str:
    """Inspect a lock owner without sending a signal on Windows."""
    from sonder_runtime.adapters.process_liveness import probe_process

    state, _ = probe_process(pid, expected_identity)
    return {"alive": "running", "dead": "gone"}.get(state, "unknown")


def _claim_lock(path, log) -> bool | None:
    """Exclusive-create a lock so overlapping triggers are a no-op.

    A stale lock older than six hours is reclaimed: a killed run must not
    silently disable every later night.
    """
    from durable_locks import exclusive_file_lock, LockTimeout
    from sonder_runtime.adapters.process_liveness import process_identity

    key = str(path.resolve())
    guard = exclusive_file_lock(str(path) + ".guard", timeout=0, purpose="nightly self-improvement")
    held = False
    try:
        guard.__enter__()
        held = True
        if path.exists():
            age = time.time() - path.stat().st_mtime
            try:
                owner = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(owner, int):
                    owner = {"pid": owner}
                owner_pid = int(owner["pid"])
                if owner_pid > 0:
                    if owner.get("host") not in (None, "", socket.gethostname()):
                        log("nightly lock belongs to foreign host; holder=%r" % owner)
                        return False
                    identity = owner.get("process_identity")
                    state = _pid_state(owner_pid, identity) if identity else _pid_state(owner_pid)
                    if state == "unknown":
                        log("nightly lock owner is not inspectable; refusing reclaim; holder=%r" % owner)
                        return False
                    if state == "running":
                        log("nightly lock owner is still alive; refusing reclaim; holder=%r" % owner)
                        return False
            except (OSError, ValueError, KeyError, TypeError):
                if age < 6 * 3600:
                    log("nightly lock has unreadable owner (%.0fm old); refusing reclaim" % (age / 60))
                    return False
            log("reclaiming a stale lock (%.1fh old)" % (age / 3600))
            path.unlink(missing_ok=True)
        owner = {
            "pid": os.getpid(), "host": socket.gethostname(),
            "process_identity": process_identity(os.getpid()),
            "started": time.time(), "purpose": "nightly self-improvement",
            "token": uuid.uuid4().hex,
        }
        with path.open("x", encoding="utf-8") as handle:
            json.dump(owner, handle)
            handle.flush()
            os.fsync(handle.fileno())
        _HELD_NIGHTLY_LOCKS[key] = (guard, owner)
        held = False  # Ownership transfers to _release_lock.
        return True
    except LockTimeout as exc:
        log("another nightly run holds the lock; %s" % exc)
        return False
    except FileExistsError:
        log("another nightly run claimed the lock first; exiting")
        return False
    except OSError as exc:
        log("lock unavailable (%s); refusing nightly run" % str(exc)[:80])
        return None
    finally:
        if held:
            guard.__exit__(None, None, None)


def _release_lock(path):
    claimed = _HELD_NIGHTLY_LOCKS.pop(str(path.resolve()), None)
    if claimed is None:
        return
    guard, owner = claimed
    try:
        try:
            current = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(current, dict) and current.get("token") == owner["token"]:
                path.unlink()
        except (FileNotFoundError, ValueError):
            pass
    finally:
        guard.__exit__(None, None, None)


def _winml_vitisai_check(log):
    """Report whether the Windows ML EP catalog offers VitisAI right now."""
    try:
        from winui3.microsoft.windows.applicationmodel.dynamicdependency \
            import bootstrap
        import winui3.microsoft.windows.ai.machinelearning as winml
    except Exception as exc:
        return "winml projection unavailable (%s)" % str(exc)[:80]
    with bootstrap.initialize(
        options=bootstrap.InitializeOptions.ON_NO_MATCH_SHOW_UI,
    ):
        catalog = winml.ExecutionProviderCatalog.get_default()
        names = [p.name for p in catalog.find_all_providers()]
    if any("VitisAI" in name for name in names):
        log("*** WinML catalog NOW OFFERS VitisAI for this driver — real "
            "NPU execution is available; reprovision with providers "
            "vitisai-first and reconnect Sonder. ***")
        return "VitisAI AVAILABLE"
    return "VitisAI absent (catalog: %s)" % ", ".join(names or ["none"])


def _run_locked(args, log, sonder_paths):
    """Run the stages after the caller has acquired the nightly lock."""
    log("=== nightly self-improvement start ===")
    rebound, workers_bound = _preflight()
    if rebound:
        log("workspace config paths rehomed: %s" % ", ".join(rebound))
    if workers_bound:
        log("ollama pool env bound: %s" % ", ".join(workers_bound))
    import server
    import lesson_pruner
    import sonder_runtime.adapters.memory_store as memory_store

    critical_failures = []
    code_model_ready = True
    rounds = max(1, min(int(args.rounds or 1), 12))
    if args.skip_campaign:
        # Skipping campaign still runs self-mod. Never let that candidate use a
        # code model whose actual chat route has not passed the readiness gate.
        code_model_ready = _stage(
            log, "code-model-prewarm",
            lambda: _prewarm_code_model(server), critical_failures,
        ) is not None
    for round_index in range(rounds):
        if rounds > 1:
            log("--- round %d/%d ---" % (round_index + 1, rounds))

        if not args.skip_campaign:
            code_model_ready = _run_code_model_stages(
                server, args, log, critical_failures,
            )

    def drain():
        result = server._drain_deferred_distillations(limit=32)
        return json.dumps(result)
    _stage(log, "distillation-drain", drain)

    def backfill():
        lessons = _first_line(
            server.memory_embedding_backfill(limit=100, apply=True))
        interactions = _first_line(
            server.memory_interaction_embedding_backfill(
                limit=100, apply=True))
        return "%s | %s" % (lessons, interactions)
    _stage(log, "embedding-backfill", backfill)

    def prune():
        conn = memory_store.connect(sonder_paths.memory_db_path())
        try:
            plan, deleted = lesson_pruner.prune(conn, dry_run=False)
        finally:
            conn.close()
        return "pruned %d duplicate lesson(s) in %d cluster(s)" % (
            deleted, len(plan))
    _stage(log, "lesson-prune", prune)

    def health():
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            summary = server.learning_health_status()
        return _first_line(summary) or _first_line(buffer.getvalue())
    _stage(log, "learning-health", health)

    def goal_proposals():
        result = server.refresh_goal_proposals()
        if result.get("error"):
            return result["error"]
        if result["proposed"]:
            log("%d new goal proposal(s) queued - review with "
                "/goal proposals (nothing runs until you adopt one)"
                % result["proposed"])
        return "proposed=%d skipped=%d" % (
            result["proposed"], result["skipped"])
    _stage(log, "goal-proposals", goal_proposals)

    def selfmod_cycle():
        import nightly_selfmod
        return nightly_selfmod.run(server, log)
    if code_model_ready:
        _stage(log, "selfmod", selfmod_cycle, critical_failures)
    else:
        log("[selfmod] SKIPPED: configured code model is not ready")
    if _backend_attestation_enabled(args):
        _stage(
            log,
            "backend-attestation",
            lambda: _run_backend_attestation(args, sonder_paths),
            critical_failures,
        )
    else:
        log("[backend-attestation] SKIPPED: explicit local opt-in not set")
    _stage(log, "winml-vitisai-check", lambda: _winml_vitisai_check(log))

    if critical_failures:
        log("critical stage failures: %s" % ", ".join(critical_failures))
    log("=== nightly self-improvement done ===")
    return 1 if critical_failures else 0


def main() -> int:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--campaign-total", type=int, default=24)
    parser.add_argument("--repair-total", type=int, default=10)
    parser.add_argument("--rounds", type=int, default=1,
                        help="repeat the exercise-and-groom cycle N times")
    parser.add_argument("--skip-campaign", action="store_true")
    parser.add_argument(
        "--backend-attest", action="store_true",
        help="run bounded capability probes against the configured loopback endpoint",
    )
    parser.add_argument("--backend-attest-base-url", default="")
    parser.add_argument("--backend-attest-model", default="")
    parser.add_argument("--backend-attest-evidence", default="")
    parser.add_argument("--backend-attest-timeout", type=float, default=30.0)
    parser.add_argument("--preflight", action="store_true",
                        help="validate checkout and provider binding without touching state")
    args = parser.parse_args()

    if args.preflight:
        try:
            rebound, workers_bound = _preflight()
        except Exception as exc:
            print("nightly preflight FAILED: %s" % str(exc)[:300])
            return 1
        print("nightly preflight ok%s%s" % (
            ("; workspace paths rehomed: " + ", ".join(rebound)) if rebound else "",
            ("; Ollama env bound: " + ", ".join(workers_bound)) if workers_bound else "",
        ))
        return 0

    import sonder_paths

    log_dir = Path(sonder_paths.state_path("nightly-logs"))
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / (time.strftime("%Y-%m-%d") + ".log")
    sink = log_path.open("a", encoding="utf-8")

    def log(message):
        line = "%s %s" % (time.strftime("%H:%M:%S"), message)
        print(line)
        sink.write(line + "\n")
        sink.flush()

    lock = Path(sonder_paths.state_path("nightly.lock"))
    claimed = _claim_lock(lock, log)
    if not claimed:
        sink.close()
        return 1 if claimed is None else 0

    try:
        result = _run_locked(args, log, sonder_paths)
    except Exception as exc:
        log("nightly run failed: %s" % str(exc)[:300])
        result = 1
    finally:
        try:
            _release_lock(lock)
        except OSError as exc:
            log("nightly lock cleanup failed: %s" % str(exc)[:120])
        sink.close()
    return result

if __name__ == "__main__":
    raise SystemExit(main())
