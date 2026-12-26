"""The nightly stage that actually changes Sonder's own source.

Everything else in the nightly cycle exercises the model and grooms the stores:
it records outcomes, refreshes embeddings, prunes duplicates, queues proposals.
None of it edits a source file, by design. So after seven nights the learning
store had grown by 4213 interactions and the code had not changed by one line.

Meanwhile the machinery to change it already existed and was simply never
called. `selfmod` creates a detached Git worktree, applies a candidate there,
runs real test commands against it, and on deploy copies the files back and
records `git commit -m "selfmod: <objective>"`, with a tamper-evident backup and a
rollback path. Five runs had been created by hand; none ever deployed. One of
them -- "permission_rules.load silently degrades to default rules" -- named a
real defect that a human later fixed independently, which is the clearest
possible evidence the loop was finding things and dropping them on the floor.

This module closes that gap: it drives one full lifecycle per night.

WHAT IT WILL NOT DO
  - It never bypasses the configured mode. The default branch path commits
    passing candidates locally for human review. The non-branch path stops
    at review even under `auto-low-risk`: the medium-integrity regression
    partition is always unevaluated and prevents unattended deployment.
  - It refuses to start on a dirty tree. selfmod's own deploy path declines to
    commit when the run began with uncommitted changes, so a run started dirty
    could only ever produce an uncommitted edit -- worse than nothing, because
    it mutates source with no commit to review or revert to.
  - It never touches a protected path, never merges, and never pushes.

WHY THERE ARE TWO TEST GATES
  Measured 2026-08-08: an agent lane produced four plausible fixes whose tests
  had never been executed, and running them revealed that one broke an
  architecture rule. The regression gate covers the repository suite except
  for a target-specific held-out suite and the tests that cannot run below
  medium integrity. The held-out gate runs a tamper-evident snapshot outside
  the candidate's editable files.

WHAT THE GATES DO AND DO NOT PROVE
  - Every verdict is the exit code of a process that runs candidate code.
    A candidate that controls what pytest imports can influence that exit
    code; the held-out snapshot and the digest manifest make tampering with
    the evaluator's own files evident, not impossible to attempt.
  - On Windows, every candidate check runs through the low-integrity
    supervisor inside a Job. Low integrity bounds WRITES: the candidate cannot
    modify medium-integrity files (the evaluator snapshot, the candidate
    workspace, the selfmod database, the live checkout, .git). It does NOT
    bound reads or network access, so confidentiality of anything the user
    can read is not covered.
  - Tests marked requires_medium_integrity (Git for Windows' MSYS2 cannot
    start below medium integrity) are NOT run against the candidate. They are
    recorded as not evaluated, and a run with unevaluated tests can never be
    approved or deployed unattended; it stops for human review.
  - The parent records SHA-256 digests of every changed file and of the diff
    before the first gate and re-verifies them before review, before the
    branch commit and before deployment. A mismatch rejects the candidate.
  - On Linux, every candidate check runs through the uid-separated
    supervisor (scripts/selfmod_linux_isolation.py) once an operator sets
    SONDER_SELFMOD_CANDIDATE_UID to a dedicated unprivileged uid and runs
    this stage as root. The candidate runs as that uid with no_new_privs and
    rlimits, in a fresh network namespace without an IP route, under a
    seccomp filter that allows only namespace-scoped socket families; it
    cannot write the held-out snapshot, the backup bundle (the rollback
    point), the selfmod database (baseline, tested digests, decisions) or the
    live checkout, and the supervisor re-digests that truth after every
    check. Like low integrity it does not bound reads.
  - The parent-scored gate accepts only the typed isolation attestation of
    the supervisor this host selected ("low" on Windows, "linux-uid" on a
    configured Linux host); neither can vouch for the other.
  - On a Linux host without a configured candidate uid, and on any other
    unsupported host, run() refuses before creating a run and names the
    setting to configure. If no matching held-out suite exists, the evaluator
    is unavailable and the candidate is rejected.
  - Each mutating stage (backup, workspace, begin_testing, every gate,
    review, approve, deploy) is admitted through the bootstrap-composed
    selfmod stage journal, with per-attempt identities for repeatable stages.
  - The public held-out suites and the parent-scored host grade use values
    the candidate can read, so a candidate can forge their frames. When the
    evaluator holds cases for the target function (scripts/selfmod_oracle.py),
    the independent oracle gate sends the candidate only nonce-bound,
    token-labelled inputs, compares its raw outputs in this process with
    expected values the candidate uid was proven unable to read, and records a
    receipt bound to the tested bytes and the baseline. A failing oracle
    rejects the candidate; a missing or non-independent one (every non-Linux
    host) is recorded as not evaluated and blocks unattended promotion.
  - An operator may also configure an evaluator broker
    (SONDER_SELFMOD_EVALUATOR_BROKER and the related variables in
    SELFMOD.md): after every candidate gate passes, the held-out request is
    submitted to a separately deployed evaluator under a distinct OS identity
    and accepted only with an Ed25519-signed receipt bound to this run's
    nonce, the request and manifest digests, and that identity. The broker
    is an additional gate: it replaces none of the gates above, its receipt
    is not an independent-oracle verdict, and it never unlocks unattended
    promotion. A partial broker configuration, or
    SONDER_SELFMOD_EVALUATOR_STRICT=1 without a broker, refuses before any
    run starts.
"""
from __future__ import annotations

import ast
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections import deque
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
for _candidate in (str(REPO / "runtime"), str(REPO)):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)

import code_improve
import selfmod
from scripts import selfmod_host_grader
from scripts import selfmod_linux_isolation
from scripts import selfmod_oracle
from sonder_runtime.adapters.selfmod import feature_refusal as _feature_refusal
from sonder_runtime.adapters.selfmod import store_guard
from sonder_runtime.application.selfmod import independent_oracle
from sonder_runtime.application.selfmod.candidate_isolation import accepted_probe_attestation

# Recorded as selfmod_runs.created_by on every run this loop creates;
# reclaim_orphans() touches only runs carrying it.
LOOP_CREATOR = "nightly-selfmod-loop"

_HELD_OUT_MAX_FILES = 8192
_HELD_OUT_MAX_BYTES = 32 * 1024 * 1024
# This suite is the medium-integrity supervisor's own boundary test. Running
# it inside the low-integrity candidate would recursively ask a low process to
# create a medium-integrity evaluator manifest, which Windows correctly denies.
_LOW_SUPERVISOR_TESTS = ("tests/test_selfmod_low_integrity.py",)
# Opt-in evaluator broker (see _evaluator_broker_gate and SELFMOD.md).
_EVALUATOR_BROKER_ENV = "SONDER_SELFMOD_EVALUATOR_BROKER"
_EVALUATOR_IDENTITY_ENV = "SONDER_SELFMOD_EVALUATOR_IDENTITY"
_EVALUATOR_ISOLATION_ENV = "SONDER_SELFMOD_EVALUATOR_ISOLATION"
_EVALUATOR_PUBLIC_KEY_ENV = "SONDER_SELFMOD_EVALUATOR_PUBLIC_KEY"
_EVALUATOR_PRIVATE_KEY_ENV = "SONDER_SELFMOD_EVALUATOR_PRIVATE_KEY"
_EVALUATOR_STRICT_ENV = "SONDER_SELFMOD_EVALUATOR_STRICT"
_EVALUATOR_ISOLATION = "windows-scheduled-task"
_EVALUATOR_REQUEST_SCHEMA = "sonder.selfmod.evaluator-request/v1"
_EVALUATOR_RECEIPT_SCHEMA = "sonder.selfmod.evaluator-receipt/v1"

# Files the nightly stage may propose changes to. Every entry is a module
# with its own test file, small enough that one function is a meaningful
# fraction of it, and none is a hot path every lane touches -- server.py is
# deliberately absent for that reason.
#
# The list grew from six after the duplicate-objective guard started working:
# with repeats blocked, the model ran out of distinct proposals for six files
# in five passes and every later pass reported "no objective proposed". That
# is the correct outcome for an exhausted file set, and the answer is more
# material rather than a laxer guard.
CANDIDATE_FILES = (
    "runtime/reflection.py",
    "runtime/memory_quality.py",
    "sonder_runtime/domain/memory/rules.py",
    "scripts/promotion_eval.py",
    "runtime/context_policy.py",
    "runtime/summarizer.py",
    "runtime/ruff_verifier.py",
    "runtime/node_verifier.py",
    "runtime/json_schema_verifier.py",
    "runtime/sql_verifier.py",
    "runtime/domain_grounding.py",
    "runtime/preference_learning.py",
    "scripts/seed_merge.py",
    "runtime/store_integrity.py",
    "runtime/creative_router.py",
    "sonder_runtime/adapters/web/live_reload.py",
    "runtime/self_curriculum.py",
    "scripts/eval_retrieval.py",
    "runtime/feedback.py",
    "runtime/emotion_vectors.py",
    "runtime/lesson_decay.py",
    "runtime/lesson_pruner.py",
    "runtime/goal_store.py",
    "runtime/autopilot_store.py",
    "runtime/intents.py",
    "runtime/import_autofix.py",
    "runtime/command_registry.py",
    "scripts/contribute.py",
    "runtime/game_ladder.py",
    "runtime/orchestrator.py",
    "runtime/codegen_loop.py",
    "runtime/grounding.py",
    "runtime/ollama_lifecycle.py",
    "runtime/reloadable_mcp.py",
    "scripts/bootstrap_engine.py",
    "runtime/media_assets.py",
    "runtime/engine_bundle.py",
    "runtime/game_forge.py",
    "scripts/pull_community.py",
    "scripts/tune_min_sim.py",
    "runtime/ooxml_assets.py",
    "scripts/qlora_train.py",
    "runtime/retriever.py",
    "runtime/self_heal.py",
    "runtime/solver.py",
    "runtime/sonder_doctor.py",
    "runtime/system_profile.py",
    "runtime/training_data.py",
    "runtime/training_tasks.py",
    "runtime/verifiers.py",
    # 2026-08-08 widen: the tier-routing / consultation / guarded-improvement /
    # NL-command modules landed this week and have never been through a pass.
    "runtime/code_improve.py",
    "runtime/tier_router.py",
    "runtime/consult.py",
    "runtime/command_router.py",
)

_FENCE = re.compile(r"^\s*```[a-zA-Z0-9_+-]*\s*$", re.M)


def _test_python() -> str:
    """Return the candidate-worktree interpreter, with a portable fallback."""
    # Preserve an active virtualenv interpreter (for example the managed
    # runtime venv) instead of silently downgrading to a stale in-repo venv.
    if sys.prefix != sys.base_prefix and Path(sys.executable).is_file():
        return sys.executable
    venv_python = REPO / "venv" / "Scripts" / "python.exe"
    if venv_python.is_file():
        return str(venv_python)
    # Worktrees do not copy ignored virtualenv directories.  The interpreter
    # that launched this worker is the correct fallback because the runner's
    # dependencies were already importable from it.
    return sys.executable


def _ruff_command(py: str) -> list[str] | None:
    """Return a usable Ruff command, or None when Ruff is not installed.

    The worker is intentionally runnable from a source checkout without its
    ignored virtualenv. Treating an optional formatter/linter as mandatory
    made every otherwise-valid candidate fail with ``No module named ruff``.
    Python compilation remains the required syntax gate; Ruff is an additional
    gate whenever the worker environment provides it.
    """
    interpreter = Path(py)
    candidates = [
        interpreter.with_name("ruff.exe"),
        interpreter.parent / "Scripts" / "ruff.exe",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return [str(candidate)]
    executable = shutil.which("ruff")
    if executable:
        return [executable]
    probe = subprocess.run(
        [py, "-m", "ruff", "--version"],
        capture_output=True,
        stdin=subprocess.DEVNULL,
        check=False,
        text=True,
        timeout=10,
    )
    return [py, "-m", "ruff"] if probe.returncode == 0 else None


def _lint_command(py: str, target: str, workspace: Path) -> list[str] | None:
    """Return a low-integrity-safe lint command, or None when Ruff is absent.

    Runs ``scripts/check_lint_ratchet.py`` when present so pre-existing legacy
    baseline findings do not reject unrelated candidate edits while any new
    blocking or ratchet finding still fails closed.  Otherwise falls back to
    cacheless, isolated Ruff blocking checks on ``target``.
    """
    ruff = _ruff_command(py)
    if not ruff:
        return None
    if (workspace / "scripts" / "check_lint_ratchet.py").is_file():
        return [py, "scripts/check_lint_ratchet.py"]
    return [
        *ruff, "check", "--no-cache", "--isolated",
        "--target-version", "py312",
        "--select", "F821,F822,F811,PLE,B023",
        target,
    ]


# The regression suite is partitioned by marker. Both gated partitions run
# candidate code only at low integrity and are required:
#   regression         low integrity, parallel workers inside one Job
#   regression_heavy   low integrity, one process, larger Job memory limit
# Tests marked requires_medium_integrity are deliberately NOT run against the
# candidate: running candidate code at medium integrity would let it rewrite
# its own tested bytes, the selfmod database, .git hooks or the live
# checkout. They are recorded as not evaluated and block unattended
# promotion (see UNEVALUATED_PARTITION and run()).
_MEDIUM_MARK = "requires_medium_integrity"
_HEAVY_MARK = "heavy_memory"
_REGRESSION_PARTITIONS = (
    ("regression", "not %s and not %s" % (_MEDIUM_MARK, _HEAVY_MARK)),
    ("regression_heavy", "%s and not %s" % (_HEAVY_MARK, _MEDIUM_MARK)),
)
REGRESSION_KINDS = tuple(kind for kind, _ in _REGRESSION_PARTITIONS)
UNEVALUATED_PARTITION = (
    "regression_medium",
    "tests marked %s were not run against the candidate (they need medium "
    "integrity, which would give candidate code write access to the "
    "evaluator); requires human review" % _MEDIUM_MARK,
)
# Every partition is required. A partition whose marked tests are missing
# exits 5 (no tests collected) and rejects the candidate: removing the marked
# tests is not a way to shrink the gate. Tests whose optional dependencies are
# absent are still collected and reported as skips.


_WORKER_COMMIT_MB = 4096  # per-worker Job process limit, see _regression_isolation


def _commit_headroom_mb() -> int | None:
    """Available commit charge in MiB (Windows), or None when unknown."""
    if os.name != "nt":
        return None
    try:
        import ctypes

        class _MemoryStatus(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        status = _MemoryStatus()
        status.dwLength = ctypes.sizeof(_MemoryStatus)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return None
        return int(status.ullAvailPageFile // (1024 * 1024))
    except Exception:
        return None


def _regression_workers() -> int:
    """Parallel workers for the low regression partition (bounded).

    The default is sized from available commit charge, not a fixed count:
    each worker may reach its 4 GiB Job process limit, and a quarter of the
    headroom is reserved for the rest of the host. Unknown headroom falls
    back to two workers.
    """
    raw = os.environ.get("SONDER_SELFMOD_REGRESSION_WORKERS", "").strip()
    if raw.isdigit() and int(raw) > 0:
        return min(int(raw), 12)
    cpu_cap = max(1, min(8, (os.cpu_count() or 2) // 2))
    headroom = _commit_headroom_mb()
    if headroom is None:
        return min(2, cpu_cap)
    return max(1, min(cpu_cap, int(headroom * 0.75) // _WORKER_COMMIT_MB))


def _regression_isolation(kind: str, workers: int) -> dict:
    """Job limits and integrity level for one regression partition."""
    if kind == "regression":
        # A long-lived xdist worker accumulates memory across thousands of
        # tests: in the 2026-09-23 baseline one worker reached the 2 GiB
        # per-process limit at 99% and died ("unable to start watchdog
        # thread"). Give each worker 4 GiB and scale the job budget with the
        # worker count, bounded by the supervisor's ceilings.
        return {"process_memory_mb": 4096,
                "job_memory_mb": min(24576, max(6144, 4096 * workers + 2048)),
                "active_processes": min(128, 32 + 8 * workers)}
    if kind == "regression_heavy":
        return {"process_memory_mb": 6144, "job_memory_mb": 8192}
    return {}


def _regression_command(py: str, *, ignore_paths=(), kind: str = "regression",
                        workers: int | None = None) -> list[str]:
    """Build one partition's pytest command; xdist only for the low partition."""
    marks = dict(_REGRESSION_PARTITIONS)[kind]
    probe = subprocess.run(
        [py, "-c", "import xdist"],
        capture_output=True, stdin=subprocess.DEVNULL, check=False,
        timeout=10,
    )
    # A single failing regression is enough to reject this candidate. Stop
    # promptly instead of spending the entire nightly budget collecting the
    # same infrastructure failure thousands of times.
    # Verbose collection/test progress is intentional: the low-integrity
    # supervisor retains only a bounded tail, and quiet xdist output left a
    # 900-second timeout with no indication whether pytest had started.
    command = [py, "-m", "pytest", "-vv", "--maxfail=1", "-p", "no:cacheprovider",
               "-m", marks]
    workers = _regression_workers() if workers is None else workers
    if kind == "regression" and probe.returncode == 0 and workers > 1:
        command.extend(["-n", str(workers), "--dist", "load"])
    ignored = list(_LOW_SUPERVISOR_TESTS)
    for path in ignore_paths:
        if str(path) not in ignored:
            ignored.append(str(path))
    for path in ignored:
        command.extend(["--ignore", str(path)])
    return command


def _record_candidate_test(run_id, kind, command, *, timeout, protected_paths=(),
                           isolation=None, stages=None):
    """Run one unattended gate with isolation selected explicitly.

    Keeping this choice at the nightly call site prevents the ordinary
    selfmod API from inheriting a process-global security mode.  ``run()``
    always passes its composed stage journal, so each gate is admitted as its
    own per-attempt ``record_test`` effect; ``stages=None`` is only the
    direct seam used by unit tests of this helper.
    """
    protected = tuple(str(path) for path in protected_paths)

    def invoke():
        return selfmod.record_test(
            run_id, kind, command, timeout=timeout,
            protected_paths=protected, low_integrity=True,
            isolation=isolation,
        )

    if stages is None:
        return invoke()
    return stages.journaled_stage(run_id, "record_test", {
        "kind": str(kind), "command": [str(item) for item in command],
        "timeout": timeout, "protected_paths": list(protected),
        "isolation": dict(isolation or {}),
    }, invoke)


def _compose_stage_journal():
    """Return the production selfmod stage journal (fail closed).

    This is the bootstrap-composed ``GuardedLegacySelfmodService``: its
    binding factory is the host's ``_compose_selfmod_binding`` over the
    shared worker-effects journal, so every nightly mutation stage gets the
    same journal identity (and per-attempt numbering for repeatable stages)
    as the typed selfmod service.
    """
    from sonder_runtime.bootstrap.app import default_app

    factory = getattr(default_app(), "selfmod_service", None)
    if not callable(factory):
        raise RuntimeError("the application graph does not compose a selfmod service")
    return factory()


def _evaluator_truth_paths(run_id, held_out, oracle=None) -> tuple[str, ...]:
    """Evaluator truth every candidate gate must leave byte-for-byte untouched.

    The held-out snapshot plus ``selfmod.evaluator_truth_paths``: the rollback
    point (the sealed backup bundle and its manifest, which also records the
    baseline hashes) and, when one is held, the independent oracle's case
    set.  Supervisors refuse to launch when any of these is
    candidate-writable (Linux) and re-digest them after each check.  The
    selfmod ledger is checked for candidate write exposure once per run
    instead (``_isolation_refusal``): the parent writes it between gates, so
    its bytes are not stable.
    """
    paths = list(selfmod.evaluator_truth_paths(run_id, held_out.get("protected_paths", ())))
    if oracle is not None:
        paths.append(str(oracle.path))
    return tuple(dict.fromkeys(paths))


def _isolation_refusal() -> str | None:
    """Why this host cannot isolate unattended candidates, else ``None``.

    ``selfmod.candidate_isolation_refusal``: the selected supervisor's
    preflight and, on a Linux host with the uid supervisor selected, the
    selfmod ledger (baseline, tested digests, decisions) and its directory
    chain closed to the candidate uid before any run starts.  The operator
    ``/selfmod run`` path consults the same function.
    """
    return selfmod.candidate_isolation_refusal()


# The selfmod model sees only the candidate module. These suites are selected
# from the base checkout, copied into a best-effort read-only evaluator root
# outside the candidate, and digest checked before and after pytest. A same-user
# candidate may still be able to alter and restore it, so this is tamper
# evidence rather than a privilege boundary. Output is drained continuously
# while retaining only a bounded tail.
_HELD_OUT_BOOTSTRAP = (
    "import hashlib, json, pathlib, sys\n"
    "_p = json.loads(sys.argv[1])\n"
    "_rp = pathlib.Path(_p['runner_path'])\n"
    "_ok = not _rp.is_symlink() and (not hasattr(_rp, 'is_junction') or not _rp.is_junction()) and _rp.is_file()\n"
    "_src = _rp.read_bytes() if _ok else b''\n"
    "if not _ok or hashlib.sha256(_src).hexdigest() != _p['runner_sha256']:\n"
    "    print('SELFMOD HELD-OUT CANARY FAILED: runner changed (%s)' % _rp)\n"
    "    raise SystemExit(2)\n"
    "exec(compile(_src, str(_rp), 'exec'), {'__name__': '__main__'})\n"
)

_HELD_OUT_RUNNER = r'''
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from collections import deque

payload = json.loads(sys.argv[1])
root = Path(payload["root"]).resolve()

# Do not let the base process's checkout or user-site imports become part of
# the held-out truth source. The candidate root and the worker environment are
# the only project paths allowed into the evaluator interpreter.
for name in ("PYTHONPATH", "PYTHONHOME", "PYTHONUSERBASE"):
    os.environ.pop(name, None)
prefixes = tuple(Path(item).resolve() for item in {sys.prefix, sys.base_prefix})
sys.path[:] = [
    str(root),
    *[
        item for item in sys.path
        if item and any(Path(item).resolve() == prefix or prefix in Path(item).resolve().parents
                        for prefix in prefixes)
    ],
]

def digest(path):
    stream = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            stream.update(chunk)
    return stream.hexdigest()

def _is_link_or_junction(path):
    return path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())

def _is_contained_in_dir(path, base_dir):
    real_base = os.path.realpath(str(base_dir))
    real_path = os.path.realpath(str(path))
    prefix = real_base if real_base.endswith(os.sep) else real_base + os.sep
    return os.path.normcase(real_path).startswith(os.path.normcase(prefix))

def load_manifest_files(label):
    if "manifest_path" in payload:
        mpath = Path(payload["manifest_path"])
        suite_base = payload.get("suite_root")
        if (
            _is_link_or_junction(mpath)
            or not mpath.is_file()
            or (suite_base and not _is_contained_in_dir(mpath, suite_base))
        ):
            print("SELFMOD HELD-OUT CANARY FAILED: %s manifest changed (%s)" % (label, mpath))
            return None
        try:
            raw = mpath.read_bytes()
        except OSError:
            print("SELFMOD HELD-OUT CANARY FAILED: %s manifest unreadable (%s)" % (label, mpath))
            return None
        if hashlib.sha256(raw).hexdigest() != payload.get("manifest_sha256"):
            print("SELFMOD HELD-OUT CANARY FAILED: %s manifest changed (%s)" % (label, mpath))
            return None
        try:
            doc = json.loads(raw.decode("utf-8"))
        except (ValueError, TypeError):
            print("SELFMOD HELD-OUT CANARY FAILED: %s manifest malformed (%s)" % (label, mpath))
            return None
        files = doc.get("files") if isinstance(doc, dict) else None
        if not isinstance(files, list):
            print("SELFMOD HELD-OUT CANARY FAILED: %s manifest malformed (%s)" % (label, mpath))
            return None
        return files
    return payload.get("files") or []

def verify(label):
    suite_base = payload.get("suite_root")
    if "runner_path" in payload:
        rpath = Path(payload["runner_path"])
        if (
            _is_link_or_junction(rpath)
            or not rpath.is_file()
            or (suite_base and not _is_contained_in_dir(rpath, suite_base))
            or digest(rpath) != payload.get("runner_sha256")
        ):
            print("SELFMOD HELD-OUT CANARY FAILED: %s runner changed (%s)" % (label, rpath))
            return False
    manifest_files = load_manifest_files(label)
    if manifest_files is None:
        return False
    for item in manifest_files:
        path = Path(item["path"])
        if _is_link_or_junction(path) or not path.is_file() or digest(path) != item["sha256"]:
            print("SELFMOD HELD-OUT CANARY FAILED: %s changed (%s)" % (label, path))
            return False
    return True

if not verify("before"):
    raise SystemExit(2)
suite_root = Path(payload["suite_root"]).resolve()
if root in suite_root.parents:
    print("SELFMOD HELD-OUT CANARY FAILED: evaluator is inside candidate root")
    raise SystemExit(2)
target_module = payload.get("target_module")
if target_module:
    try:
        sys.path.insert(0, str(root))
        origin = importlib.util.find_spec(target_module).origin
        resolved = Path(origin).resolve() if origin else None
    except BaseException as exc:
        print("SELFMOD HELD-OUT CANARY FAILED: target cannot be resolved: %s" % exc)
        raise SystemExit(2)
    if resolved is None or root not in resolved.parents:
        print("SELFMOD HELD-OUT CANARY FAILED: target resolved outside candidate: %s" % resolved)
        raise SystemExit(2)
environment = os.environ.copy()
candidate = str(root)
environment.pop("PYTHONHOME", None)
environment.pop("PYTHONUSERBASE", None)
environment["PYTHONPATH"] = candidate
environment["PYTHONNOUSERSITE"] = "1"
environment["PYTHONSAFEPATH"] = "1"
tail = deque(maxlen=12000)
captured = [0]
def drain(stream):
    while True:
        chunk = stream.read(8192)
        if not chunk:
            return
        captured[0] += len(chunk)
        tail.extend(chunk.decode("utf-8", "replace")[-12000:])
def output():
    return "".join(tail)

def terminate_tree(pid, job=None, root_creation_time=None, root_handle=None):
    if os.name == "nt":
        job_empty = False
        if job is not None:
            terminated = job.terminate()
            if terminated:
                active_fn = getattr(job, "active_processes", None)
                if callable(active_fn):
                    wait_until = time.monotonic() + 5.0
                    while True:
                        count = active_fn()
                        if count == 0:
                            job_empty = True
                            break
                        if count is None or time.monotonic() >= wait_until:
                            break
                        time.sleep(0.02)
                else:
                    job_empty = True
            job.close()
        if job_empty:
            return True
        pid_still_pinned = True
        if root_handle is not None:
            pinned_pid = _handle_process_id(root_handle)
            pid_still_pinned = pinned_pid == int(pid)
        elif root_creation_time is not None:
            cur_ctime = _pid_creation_time(pid)
            pid_still_pinned = cur_ctime == root_creation_time
        if pid_still_pinned:
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, timeout=10, check=False,
                )
            except (OSError, subprocess.SubprocessError):
                pass
            reap_ok = _reap_windows_descendants(pid, root_creation_time=root_creation_time)
            return bool(reap_ok)
        return False
    else:
        try:
            os.killpg(pid, 9)
        except ProcessLookupError:
            return True
        except (OSError, AttributeError):
            return False
        wait_until = time.monotonic() + 2.0
        while time.monotonic() < wait_until:
            try:
                os.killpg(pid, 0)
            except ProcessLookupError:
                return True
            except PermissionError:
                return False
            except OSError:
                return True
            time.sleep(0.02)
        return False

_CREATE_SUSPENDED = 0x00000004
_STILL_ACTIVE = 259

def _win_kernel32():
    k32 = getattr(_win_kernel32, "_cached", None)
    if k32 is None:
        import ctypes
        import ctypes.wintypes as wt
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateJobObjectW.argtypes = [wt.LPVOID, wt.LPCWSTR]
        k32.CreateJobObjectW.restype = wt.HANDLE
        k32.SetInformationJobObject.argtypes = [wt.HANDLE, wt.DWORD, wt.LPVOID, wt.DWORD]
        k32.SetInformationJobObject.restype = wt.BOOL
        k32.QueryInformationJobObject.argtypes = [wt.HANDLE, wt.DWORD, wt.LPVOID, wt.DWORD, wt.LPVOID]
        k32.QueryInformationJobObject.restype = wt.BOOL
        k32.AssignProcessToJobObject.argtypes = [wt.HANDLE, wt.HANDLE]
        k32.AssignProcessToJobObject.restype = wt.BOOL
        k32.TerminateJobObject.argtypes = [wt.HANDLE, wt.UINT]
        k32.TerminateJobObject.restype = wt.BOOL
        k32.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
        k32.CreateToolhelp32Snapshot.restype = wt.HANDLE
        k32.Process32FirstW.argtypes = [wt.HANDLE, wt.LPVOID]
        k32.Process32FirstW.restype = wt.BOOL
        k32.Process32NextW.argtypes = [wt.HANDLE, wt.LPVOID]
        k32.Process32NextW.restype = wt.BOOL
        k32.Thread32First.argtypes = [wt.HANDLE, wt.LPVOID]
        k32.Thread32First.restype = wt.BOOL
        k32.Thread32Next.argtypes = [wt.HANDLE, wt.LPVOID]
        k32.Thread32Next.restype = wt.BOOL
        k32.OpenThread.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
        k32.OpenThread.restype = wt.HANDLE
        k32.ResumeThread.argtypes = [wt.HANDLE]
        k32.ResumeThread.restype = wt.DWORD
        k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
        k32.OpenProcess.restype = wt.HANDLE
        k32.TerminateProcess.argtypes = [wt.HANDLE, wt.UINT]
        k32.TerminateProcess.restype = wt.BOOL
        k32.GetProcessTimes.argtypes = [wt.HANDLE, wt.LPVOID, wt.LPVOID, wt.LPVOID, wt.LPVOID]
        k32.GetProcessTimes.restype = wt.BOOL
        k32.GetExitCodeProcess.argtypes = [wt.HANDLE, wt.LPVOID]
        k32.GetExitCodeProcess.restype = wt.BOOL
        k32.GetProcessId.argtypes = [wt.HANDLE]
        k32.GetProcessId.restype = wt.DWORD
        k32.CloseHandle.argtypes = [wt.HANDLE]
        k32.CloseHandle.restype = wt.BOOL
        _win_kernel32._cached = k32
    return k32

def _handle_creation_time(handle):
    if not handle:
        return None
    try:
        import ctypes
        import ctypes.wintypes as wt

        class FileTime(ctypes.Structure):
            _fields_ = [("dwLowDateTime", wt.DWORD), ("dwHighDateTime", wt.DWORD)]

        c_ft, e_ft, k_ft, u_ft = FileTime(), FileTime(), FileTime(), FileTime()
        if not _win_kernel32().GetProcessTimes(
            int(handle), ctypes.byref(c_ft), ctypes.byref(e_ft), ctypes.byref(k_ft), ctypes.byref(u_ft),
        ):
            return None
        return (int(c_ft.dwHighDateTime) << 32) | int(c_ft.dwLowDateTime)
    except Exception:
        return None

def _handle_process_id(handle):
    if not handle:
        return None
    try:
        pid = int(_win_kernel32().GetProcessId(int(handle)))
        return pid if pid > 0 else None
    except Exception:
        return None

def _handle_is_alive(handle):
    if not handle:
        return False
    try:
        import ctypes
        import ctypes.wintypes as wt
        code = wt.DWORD(0)
        if not _win_kernel32().GetExitCodeProcess(int(handle), ctypes.byref(code)):
            return False
        return int(code.value) == 259  # STILL_ACTIVE
    except Exception:
        return False

def _pid_creation_time(pid):
    try:
        k32 = _win_kernel32()
        handle = k32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return None
        try:
            return _handle_creation_time(handle)
        finally:
            k32.CloseHandle(handle)
    except Exception:
        return None

class _WindowsJob:
    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
    _ACCOUNTING_CLASS = 1
    _EXTENDED_LIMIT_CLASS = 9

    def __init__(self, handle):
        self._handle = handle
        self._lock = threading.Lock()

    @classmethod
    def create_for(cls, proc):
        if os.name != "nt":
            return None
        process_handle = getattr(proc, "_handle", None)
        if process_handle is None:
            return None
        try:
            import ctypes
            import ctypes.wintypes as wt

            class BasicLimit(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_longlong),
                    ("PerJobUserTimeLimit", ctypes.c_longlong),
                    ("LimitFlags", wt.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wt.DWORD),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", wt.DWORD),
                    ("SchedulingClass", wt.DWORD),
                ]

            class IoCounters(ctypes.Structure):
                _fields_ = [(name, ctypes.c_ulonglong) for name in (
                    "ReadOperationCount", "WriteOperationCount",
                    "OtherOperationCount", "ReadTransferCount",
                    "WriteTransferCount", "OtherTransferCount",
                )]

            class ExtendedLimit(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", BasicLimit),
                    ("IoInfo", IoCounters),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            k32 = _win_kernel32()
            job = k32.CreateJobObjectW(None, None)
            if not job:
                return None
            adopted = False
            try:
                info = ExtendedLimit()
                info.BasicLimitInformation.LimitFlags = cls._JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
                if not k32.SetInformationJobObject(
                    job, cls._EXTENDED_LIMIT_CLASS, ctypes.byref(info), ctypes.sizeof(info),
                ):
                    return None
                if not k32.AssignProcessToJobObject(job, int(process_handle)):
                    return None
                wrapped = cls(int(job))
                adopted = True
                return wrapped
            finally:
                if not adopted:
                    try:
                        k32.CloseHandle(job)
                    except Exception:
                        pass
        except Exception:
            return None

    def active_processes(self):
        with self._lock:
            if self._handle is None:
                return 0
            try:
                import ctypes
                import ctypes.wintypes as wt

                class Accounting(ctypes.Structure):
                    _fields_ = [
                        ("TotalUserTime", ctypes.c_longlong),
                        ("TotalKernelTime", ctypes.c_longlong),
                        ("ThisPeriodTotalUserTime", ctypes.c_longlong),
                        ("ThisPeriodTotalKernelTime", ctypes.c_longlong),
                        ("TotalPageFaultCount", wt.DWORD),
                        ("TotalProcesses", wt.DWORD),
                        ("ActiveProcesses", wt.DWORD),
                        ("TotalTerminatedProcesses", wt.DWORD),
                    ]

                info = Accounting()
                if not _win_kernel32().QueryInformationJobObject(
                    self._handle, self._ACCOUNTING_CLASS,
                    ctypes.byref(info), ctypes.sizeof(info), None,
                ):
                    return None
                return int(info.ActiveProcesses)
            except Exception:
                return None

    def terminate(self):
        with self._lock:
            if self._handle is None:
                return True
            try:
                return bool(_win_kernel32().TerminateJobObject(self._handle, 1))
            except Exception:
                return False

    def close(self):
        with self._lock:
            handle, self._handle = self._handle, None
        if handle is None:
            return
        try:
            _win_kernel32().CloseHandle(handle)
        except Exception:
            pass

def _resume_windows_process(proc):
    import ctypes
    import ctypes.wintypes as wt

    class ThreadEntry(ctypes.Structure):
        _fields_ = [
            ("dwSize", wt.DWORD),
            ("cntUsage", wt.DWORD),
            ("th32ThreadID", wt.DWORD),
            ("th32OwnerProcessID", wt.DWORD),
            ("tpBasePri", wt.LONG),
            ("tpDeltaPri", wt.LONG),
            ("dwFlags", wt.DWORD),
        ]

    k32 = _win_kernel32()
    snapshot = k32.CreateToolhelp32Snapshot(0x00000004, 0)
    if not snapshot or snapshot == ctypes.c_void_p(-1).value:
        raise OSError("could not snapshot suspended process threads")
    try:
        entry = ThreadEntry()
        entry.dwSize = ctypes.sizeof(ThreadEntry)
        found = k32.Thread32First(snapshot, ctypes.byref(entry))
        while found:
            if int(entry.th32OwnerProcessID) == int(proc.pid):
                thread = k32.OpenThread(0x0002, False, entry.th32ThreadID)
                if not thread:
                    break
                try:
                    if k32.ResumeThread(thread) == 0xFFFFFFFF:
                        raise OSError("could not resume suspended process thread")
                    return
                finally:
                    k32.CloseHandle(thread)
            found = k32.Thread32Next(snapshot, ctypes.byref(entry))
        raise OSError("could not locate suspended process thread")
    finally:
        k32.CloseHandle(snapshot)

def _snapshot_parent_map(k32, process_entry_cls):
    import ctypes
    snapshot = k32.CreateToolhelp32Snapshot(0x00000002, 0)
    if not snapshot or snapshot == ctypes.c_void_p(-1).value:
        return None
    try:
        parent_of = {}
        entry = process_entry_cls()
        entry.dwSize = ctypes.sizeof(process_entry_cls)
        if k32.Process32FirstW(snapshot, ctypes.byref(entry)):
            while True:
                parent_of[int(entry.th32ProcessID)] = int(entry.th32ParentProcessID)
                if not k32.Process32NextW(snapshot, ctypes.byref(entry)):
                    break
        return parent_of
    finally:
        k32.CloseHandle(snapshot)

def _reap_windows_descendants(root_pid, root_creation_time=None):
    retained = {}
    try:
        import ctypes
        import ctypes.wintypes as wt

        class ProcessEntry(ctypes.Structure):
            _fields_ = [
                ("dwSize", wt.DWORD),
                ("cntUsage", wt.DWORD),
                ("th32ProcessID", wt.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t),
                ("th32ModuleID", wt.DWORD),
                ("cntThreads", wt.DWORD),
                ("th32ParentProcessID", wt.DWORD),
                ("pcPriClassBase", wt.LONG),
                ("dwFlags", wt.DWORD),
                ("szExeFile", wt.WCHAR * 260),
            ]

        k32 = _win_kernel32()
        root_pid = int(root_pid)
        if root_creation_time is None:
            root_handle = k32.OpenProcess(0x1001, False, root_pid)
            if not root_handle:
                root_handle = k32.OpenProcess(0x1000, False, root_pid)
            if not root_handle:
                return False
            root_creation_time = _handle_creation_time(root_handle)
            if root_creation_time is None:
                k32.CloseHandle(root_handle)
                return False
            retained[root_pid] = (root_handle, root_creation_time)
        else:
            root_handle = k32.OpenProcess(0x1001, False, root_pid)
            if root_handle:
                if _handle_creation_time(root_handle) == root_creation_time:
                    retained[root_pid] = (root_handle, root_creation_time)
                else:
                    k32.CloseHandle(root_handle)

        verified_ctime = {root_pid: int(root_creation_time)}
        unreaped_survivor = False

        for _pass in range(2):
            parent_of = _snapshot_parent_map(k32, ProcessEntry)
            if parent_of is None:
                return False
            children = {}
            for cpid, ppid in parent_of.items():
                children.setdefault(ppid, []).append(cpid)

            queue = list(verified_ctime.keys())
            candidates = []
            seen = set(queue)
            while queue:
                cur = queue.pop(0)
                for cpid in children.get(cur, ()):
                    if cpid in seen or cpid <= 0:
                        continue
                    seen.add(cpid)
                    candidates.append((cpid, cur))
                    queue.append(cpid)

            newly_opened = {}
            try:
                for cpid, expected_ppid in candidates:
                    if cpid in retained:
                        continue
                    handle = k32.OpenProcess(0x1001, False, cpid)
                    if not handle:
                        ro_handle = k32.OpenProcess(0x1000, False, cpid)
                        if ro_handle:
                            try:
                                c_time = _handle_creation_time(ro_handle)
                                p_time = verified_ctime.get(expected_ppid)
                                if c_time is not None and p_time is not None and c_time >= p_time and _handle_is_alive(ro_handle):
                                    unreaped_survivor = True
                            finally:
                                k32.CloseHandle(ro_handle)
                        continue
                    c_time = _handle_creation_time(handle)
                    if c_time is None:
                        k32.CloseHandle(handle)
                        continue
                    newly_opened[cpid] = (handle, c_time)

                # While every newly_opened handle is held open, the NT kernel cannot
                # reuse any of their PIDs. Re-snapshot parent edges so we prove each
                # open handle's exact process instance belongs to verified_ctime.
                if newly_opened:
                    confirm_parents = _snapshot_parent_map(k32, ProcessEntry)
                    if confirm_parents is None:
                        unreaped_survivor = True
                    else:
                        progressed = True
                        while progressed:
                            progressed = False
                            for cpid, (handle, c_time) in list(newly_opened.items()):
                                ppid = confirm_parents.get(cpid)
                                p_time = verified_ctime.get(ppid) if ppid is not None else None
                                if p_time is not None and c_time >= p_time:
                                    retained[cpid] = (handle, c_time)
                                    verified_ctime[cpid] = c_time
                                    del newly_opened[cpid]
                                    progressed = True
            finally:
                for _cpid, (unverified_handle, _ctime) in newly_opened.items():
                    try:
                        k32.CloseHandle(unverified_handle)
                    except Exception:
                        pass

            for tpid, (handle, _ctime) in list(retained.items()):
                if _handle_is_alive(handle):
                    if not k32.TerminateProcess(handle, 1) and _handle_is_alive(handle):
                        unreaped_survivor = True

        wait_until = time.monotonic() + 2.0
        for _tpid, (handle, _ctime) in retained.items():
            while _handle_is_alive(handle) and time.monotonic() < wait_until:
                time.sleep(0.02)
            if _handle_is_alive(handle):
                unreaped_survivor = True
        return not unreaped_survivor
    except (AttributeError, OSError, TypeError, ValueError):
        return False
    finally:
        for _tpid, (handle, _ctime) in retained.items():
            try:
                _win_kernel32().CloseHandle(handle)
            except Exception:
                pass

job = None
root_creation_time = None
try:
    process = subprocess.Popen(
        [sys.executable, "-m", "pytest", "-q", "-s", "-p", "no:cacheprovider",
         "--rootdir", str(suite_root),
         *[item["path"] for item in payload["suites"]]],
        cwd=candidate, env=environment, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
        creationflags=(
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | (_CREATE_SUSPENDED if os.name == "nt" else 0)
        ),
        start_new_session=(os.name != "nt"),
    )
except OSError as exc:
    print("SELFMOD HELD-OUT FAILED: evaluator could not start: %s" % exc)
    raise SystemExit(2)
teardown_ok = True
try:
    if os.name == "nt":
        root_creation_time = _handle_creation_time(getattr(process, "_handle", None))
        job = _WindowsJob.create_for(process)
        if job is None:
            process.kill()
            process.wait()
            print("SELFMOD HELD-OUT FAILED: Windows Job Object containment unavailable")
            raise SystemExit(2)
        try:
            _resume_windows_process(process)
        except OSError as exc:
            terminate_tree(
                process.pid, job,
                root_creation_time=root_creation_time,
                root_handle=getattr(process, "_handle", None),
            )
            job = None
            process.kill()
            process.wait()
            print("SELFMOD HELD-OUT FAILED: evaluator could not resume: %s" % exc)
            raise SystemExit(2)
    reader = threading.Thread(target=drain, args=(process.stdout,), daemon=True)
    reader.start()
    deadline = time.monotonic() + int(payload["timeout"])
    while process.poll() is None:
        if time.monotonic() >= deadline:
            terminate_tree(
                process.pid, job,
                root_creation_time=root_creation_time,
                root_handle=getattr(process, "_handle", None),
            )
            job = None
            process.kill()
            process.wait()
            reader.join(timeout=2)
            print(output())
            print("SELFMOD HELD-OUT FAILED: evaluator timed out")
            raise SystemExit(124)
        time.sleep(0.05)
    teardown_ok = terminate_tree(
        process.pid, job,
        root_creation_time=root_creation_time,
        root_handle=getattr(process, "_handle", None),
    )
    job = None
    reader.join(timeout=2)
finally:
    if job is not None:
        job.close()
print(output())
if captured[0] > len(output().encode("utf-8")):
    print("SELFMOD HELD-OUT OUTPUT TRUNCATED: retained last 12000 characters")
if not teardown_ok:
    print("SELFMOD HELD-OUT FAILED: incomplete process-tree teardown")
    raise SystemExit(2)
if "no tests ran" in output().lower():
    print("SELFMOD HELD-OUT FAILED: evaluator collected no tests")
    raise SystemExit(3)
if not verify("after"):
    raise SystemExit(2)
if process.returncode:
    raise SystemExit(process.returncode)
print("SELFMOD HELD-OUT CANARY PASSED: tamper-evident snapshot and candidate-root imports")
'''


def _held_out_suite_paths(target: str) -> tuple[str, ...]:
    """Return a bounded, base-checkout suite for one candidate module.

    A missing mapping is intentionally not replaced with a generic smoke
    command.  A held-out gate that does not exercise a real suite is an
    unavailable evaluator and must reject the candidate.
    """
    stem = Path(str(target).replace("\\", "/")).stem
    test_root = REPO / "tests"
    exact = test_root / ("test_%s.py" % stem)
    candidates = [exact] if exact.is_file() else []
    candidates.extend(sorted(test_root.glob("test_%s_*.py" % stem)))
    selected = []
    for path in candidates:
        relative = path.relative_to(REPO).as_posix()
        if relative not in selected:
            selected.append(relative)
        if len(selected) == 2:
            break
    return tuple(selected)


def _prepare_held_out(target: str, workspace: Path, timeout: int,
                      function_name: str | None = None):
    """Snapshot and prepare the best-effort tamper-evident held-out command."""
    suites = _held_out_suite_paths(target)
    copied = []
    selected_source_paths = []
    if not suites:
        return {
            "command": [
                _test_python(), "-c",
                "raise SystemExit('held-out evaluator unavailable for candidate')",
            ],
            "source_paths": (),
            "cleanup": None,
        }
    base_root = REPO.resolve()
    if base_root == workspace.resolve():
        return {
            "command": [
                _test_python(), "-c",
                "raise SystemExit('held-out evaluator must be outside candidate')",
            ],
            "source_paths": (),
            "cleanup": None,
        }
    snapshot = tempfile.TemporaryDirectory(prefix="sonder-heldout-")
    suite_root = Path(snapshot.name).resolve()
    # Snapshot the whole test tree, including fixtures and data files that a
    # selected suite may import indirectly. Stop discovery at the configured
    # bounds so a pathological tree cannot consume memory before rejection.
    snapshot_files = []
    total_bytes = 0
    limit_error = None
    for path in (REPO / "tests").rglob("*"):
        if path.is_symlink():
            limit_error = "held-out evaluator snapshot contains a symlink"
            break
        if not path.is_file() or "__pycache__" in path.parts:
            continue
        if len(snapshot_files) >= _HELD_OUT_MAX_FILES:
            limit_error = "held-out evaluator snapshot exceeds file limit"
            break
        size = path.stat().st_size
        if total_bytes + size > _HELD_OUT_MAX_BYTES:
            limit_error = "held-out evaluator snapshot exceeds byte limit"
            break
        snapshot_files.append(path)
        total_bytes += size
    if limit_error:
        snapshot.cleanup()
        return {
            "command": [_test_python(), "-c", "raise SystemExit(%r)" % limit_error],
            "source_paths": tuple(suites),
            "cleanup": None,
        }
    for source in snapshot_files:
        relative = source.relative_to(REPO).as_posix()
        destination = suite_root / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)
        destination.chmod(0o444)
        digest = hashlib.sha256(destination.read_bytes()).hexdigest()
        copied.append({"path": str(destination), "sha256": digest})
        if relative in suites:
            selected_source_paths.append(relative)
    manifest_path = suite_root / ".held_out_manifest.json"
    manifest_bytes = json.dumps(
        {"files": copied}, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")
    manifest_path.write_bytes(manifest_bytes)
    manifest_path.chmod(0o444)
    manifest_sha256 = hashlib.sha256(manifest_bytes).hexdigest()

    runner_path = suite_root / ".held_out_runner.py"
    runner_bytes = _HELD_OUT_RUNNER.encode("utf-8")
    runner_path.write_bytes(runner_bytes)
    runner_path.chmod(0o444)
    runner_sha256 = hashlib.sha256(runner_bytes).hexdigest()

    for directory in sorted(
        (path for path in suite_root.rglob("*") if path.is_dir()),
        key=lambda path: len(path.parts), reverse=True,
    ):
        directory.chmod(0o555)
    # The root itself (0700 from mkdtemp) must be readable by a candidate
    # that runs as a distinct uid on Linux; it stays unwritable by it.
    suite_root.chmod(0o555)
    payload = {
        "root": str(workspace),
        "suite_root": str(suite_root),
        "target_module": _module_name_for_target(target),
        "suites": [{"path": str(suite_root / item)} for item in suites],
        "manifest_path": str(manifest_path),
        "manifest_sha256": manifest_sha256,
        "runner_path": str(runner_path),
        "runner_sha256": runner_sha256,
        "timeout": max(1, min(int(timeout), 900)),
    }
    command = [_test_python(), "-c", _HELD_OUT_BOOTSTRAP, json.dumps(payload, sort_keys=True)]
    return {
        "command": command, "source_paths": tuple(selected_source_paths),
        "protected_paths": (
            *(item["path"] for item in copied),
            str(manifest_path),
            str(runner_path),
        ),
        "host_cases": selfmod_host_grader.extract_cases(
            [suite_root / item for item in suites],
            _module_name_for_target(target) or "", function_name or "",
        ),
        "cleanup": snapshot,
        # The same snapshot, for an optional evaluator broker request.
        "suite_root": str(suite_root),
        "suites": tuple(suites),
        "files": copied,
        "manifest_path": str(manifest_path),
        "manifest_sha256": manifest_sha256,
    }


def _broker_command() -> tuple[str, ...] | None:
    """Return the configured evaluator broker command, or ``None``.

    A broker is deliberately an operator-supplied executable whose argv is a
    JSON list.  The nightly worker never turns a same-user subprocess into a
    security boundary by itself: the command must submit to an evaluator
    that runs under a dedicated, pre-existing identity (on Windows, a
    Scheduled Task; ``scripts/selfmod_evaluator_client.py``).  ``None``
    unless the command, identity, public key and the scheduled-task
    isolation label are all set.
    """
    raw = str(os.environ.get(_EVALUATOR_BROKER_ENV, "")).strip()
    expected = str(os.environ.get(_EVALUATOR_IDENTITY_ENV, "")).strip()
    public_key = str(os.environ.get(_EVALUATOR_PUBLIC_KEY_ENV, "")).strip()
    isolation = str(os.environ.get(_EVALUATOR_ISOLATION_ENV, "")).strip()
    if not raw or not expected or not public_key or isolation != _EVALUATOR_ISOLATION:
        return None
    try:
        command = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(command, list) or not command or any(
        not isinstance(item, str) or not item.strip() for item in command
    ):
        return None
    return tuple(item.strip() for item in command)


def _evaluator_strict() -> bool:
    return os.environ.get(_EVALUATOR_STRICT_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def _worker_identity() -> str:
    """The account this worker runs as, compared with the evaluator's."""
    import getpass
    if sys.platform == "win32":
        try:
            result = subprocess.run(
                ["whoami", "/user", "/fo", "csv", "/nh"],
                capture_output=True, text=True, check=False, timeout=5,
                stdin=subprocess.DEVNULL,
            )
            line = (result.stdout or "").strip().splitlines()[0]
            fields = [item.strip().strip('"') for item in line.split(",")]
            if fields and fields[0]:
                return fields[0]
        except (OSError, IndexError, AttributeError, subprocess.SubprocessError):
            pass
    return "%s:%s" % (getpass.getuser(), getattr(os, "getuid", lambda: "none")())


def _evaluator_broker_refusal() -> str | None:
    """Why the evaluator broker configuration forbids a run, else ``None``.

    With no broker variable set and strict mode off, the broker gate is
    simply absent and the lane behaves exactly as without this feature.  A
    partial or malformed configuration refuses rather than silently dropping
    a gate the operator meant to add; strict mode refuses without a broker.
    """
    names = (_EVALUATOR_BROKER_ENV, _EVALUATOR_IDENTITY_ENV,
             _EVALUATOR_ISOLATION_ENV, _EVALUATOR_PUBLIC_KEY_ENV)
    if _broker_command() is None:
        partial = any(str(os.environ.get(name, "")).strip() for name in names)
        if not partial and not _evaluator_strict():
            return None
        return ("%s needs %s (a JSON argv list), %s, %s=%s and %s" % (
            "strict evaluator mode" if _evaluator_strict() else "the evaluator broker",
            _EVALUATOR_BROKER_ENV, _EVALUATOR_IDENTITY_ENV,
            _EVALUATOR_ISOLATION_ENV, _EVALUATOR_ISOLATION, _EVALUATOR_PUBLIC_KEY_ENV))
    if str(os.environ.get(_EVALUATOR_PRIVATE_KEY_ENV, "")).strip():
        return ("%s is set for the nightly worker; only the evaluator account may "
                "hold the receipt signing key" % _EVALUATOR_PRIVATE_KEY_ENV)
    if not Path(str(os.environ.get(_EVALUATOR_PUBLIC_KEY_ENV, "")).strip()).is_file():
        return "%s does not name a provisioned public key file" % _EVALUATOR_PUBLIC_KEY_ENV
    if str(os.environ.get(_EVALUATOR_IDENTITY_ENV, "")).strip() == _worker_identity():
        return "%s names this worker's own identity" % _EVALUATOR_IDENTITY_ENV
    return None


def _canonical_json(payload: dict) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def _file_sha(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _prepare_broker_request(target: str, workspace: Path, held_out: dict, timeout: int) -> dict:
    """Write one nonce-bound evaluator request for the prepared held-out snapshot.

    The request lives in its own temporary directory (never inside the
    evaluator truth snapshot).  Returns the request path, its cleanup, the
    nonce and the request and manifest digests a receipt must echo, or
    ``{"error": reason}``.  ``scripts/selfmod_evaluator_broker.py``
    recomputes both digests from the same fields.
    """
    suite_root = held_out.get("suite_root")
    suites = held_out.get("suites")
    files = held_out.get("files")
    if not suite_root or not suites or not files:
        return {"error": "held-out snapshot unavailable for the broker"}
    target_path = workspace / target
    if target_path.is_symlink() or not target_path.is_file():
        return {"error": "candidate target is not a regular file"}
    suite_paths = [str(Path(suite_root) / item) for item in suites]
    target_sha = _file_sha(target_path)
    manifest = {
        "target_path": target, "target_sha256": target_sha,
        "suites": suite_paths, "files": list(files),
    }
    bounded = max(1, min(int(timeout), 900))
    payload = {
        "schema": _EVALUATOR_REQUEST_SCHEMA,
        "nonce": uuid.uuid4().hex,
        "root": str(workspace),
        "suite_root": str(suite_root),
        "target_path": target,
        "target_sha256": target_sha,
        "suites": [{"path": path} for path in suite_paths],
        "files": list(files),
        "timeout": bounded,
        "worker_identity": _worker_identity(),
        "expected_evaluator_identity": str(os.environ.get(_EVALUATOR_IDENTITY_ENV, "")).strip(),
        "isolation": _EVALUATOR_ISOLATION,
        "manifest_digest": hashlib.sha256(_canonical_json(manifest)).hexdigest(),
    }
    payload["request_digest"] = hashlib.sha256(_canonical_json(payload)).hexdigest()
    directory = tempfile.TemporaryDirectory(prefix="sonder-evaluator-request-")
    path = Path(directory.name) / "request.json"
    path.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
    path.chmod(0o400)
    return {
        "path": path, "cleanup": directory, "timeout": bounded,
        "receipt_nonce": payload["nonce"],
        "request_digest": payload["request_digest"],
        "manifest_digest": payload["manifest_digest"],
    }


def _validate_evaluator_receipt(outcome, request: dict) -> tuple[bool, str]:
    """Accept only a signed receipt bound to this request and the configured identity."""
    if not isinstance(outcome, dict) or not outcome.get("passed"):
        return False, "broker command failed"
    output = str(outcome.get("output") or "")[-100_000:]
    receipt = None
    for line in reversed(output.splitlines()):
        try:
            candidate = json.loads(line)
        except ValueError:
            continue
        if isinstance(candidate, dict) and candidate.get("schema") == _EVALUATOR_RECEIPT_SCHEMA:
            receipt = candidate
            break
    expected_identity = str(os.environ.get(_EVALUATOR_IDENTITY_ENV, "")).strip()
    if not receipt or not isinstance(receipt.get("payload"), dict):
        return False, "broker returned no signed evaluator receipt"
    signed = receipt["payload"]
    if signed.get("schema") != _EVALUATOR_RECEIPT_SCHEMA:
        return False, "broker receipt schema mismatch"
    if not request.get("receipt_nonce") or signed.get("nonce") != request.get("receipt_nonce"):
        return False, "broker receipt nonce mismatch"
    if signed.get("request_digest") != request.get("request_digest"):
        return False, "broker request digest mismatch"
    if signed.get("manifest_digest") != request.get("manifest_digest"):
        return False, "broker manifest digest mismatch"
    if not expected_identity or signed.get("identity") != expected_identity:
        return False, "broker evaluator identity mismatch"
    if signed.get("identity") == _worker_identity():
        return False, "broker evaluator identity is the worker identity"
    if signed.get("isolation") != _EVALUATOR_ISOLATION:
        return False, "broker isolation attestation mismatch"
    if signed.get("passed") is not True:
        return False, "broker evaluator did not pass"
    try:
        from sonder_runtime.adapters.inference.external_membership import verify_ed25519_payload
        verify_ed25519_payload(
            signed, str(receipt.get("signature") or ""),
            os.environ[_EVALUATOR_PUBLIC_KEY_ENV],
        )
    except Exception:
        return False, "broker evaluator receipt signature invalid"
    return True, "broker evaluator receipt accepted"


def _evaluator_broker_gate(target: str, workspace: Path, held_out: dict, timeout: int,
                           broker: tuple[str, ...]) -> tuple[bool, str]:
    """Submit the held-out request to the configured broker and check its receipt.

    The broker command is operator-deployed and runs no candidate code, so it
    runs from this process rather than under the candidate supervisor (a
    low-integrity or candidate-uid process could not write the evaluator
    inbox).  Every failure -- no request, no start, timeout, non-zero exit,
    missing or forged receipt -- is a refusal.
    """
    request = _prepare_broker_request(target, workspace, held_out, timeout)
    if "error" in request:
        return False, str(request["error"])
    try:
        try:
            completed = subprocess.run(
                [*broker, str(request["path"])],
                stdin=subprocess.DEVNULL, capture_output=True, text=True,
                encoding="utf-8", errors="replace", check=False,
                timeout=int(request["timeout"]) + 60,
            )
        except subprocess.TimeoutExpired:
            return False, "broker timed out"
        except OSError as exc:
            return False, "broker could not start (%s)" % type(exc).__name__
        outcome = {"passed": completed.returncode == 0, "output": completed.stdout or ""}
        return _validate_evaluator_receipt(outcome, request)
    finally:
        request["cleanup"].cleanup()


def _module_name_for_target(target: str) -> str | None:
    """Return the import name used by the held-out candidate-root canary."""
    parts = tuple(Path(str(target).replace("\\", "/")).with_suffix("").parts)
    if not parts or any(not item.isidentifier() for item in parts):
        return None
    return ".".join(parts)


_NON_EXECUTABLE_OBJECTIVE = re.compile(
    r"\b(?:add|improve|fix|clarify|update|document)\b[^\n]{0,40}\b"
    r"(?:docstring|comment|comments|formatting|style|whitespace)\b|"
    r"\b(?:docstring|comments?|formatting|whitespace)\s+(?:only|change|update|improvement)\b",
    re.I,
)


def _objective_is_actionable(objective: str) -> bool:
    """Reject proposals that cannot change executable behavior."""
    text = str(objective or "").strip()
    if not text or _NON_EXECUTABLE_OBJECTIVE.search(text):
        return False
    return not text.lower().startswith(("add a docstring", "update the docstring", "fix the comment"))


def _objective_target_function(objective: str, rationale: str, source: str) -> str | None:
    """Require an objective to name evidence and one rewritable function.

    The proposal model can invent a defect from a plausible description. A
    concrete duplicate claim therefore needs a quoted/path-like anchor that
    occurs at least twice in the actual module. Any proposal also needs one
    top-level function that can receive the single-function rewrite contract;
    declarative-only modules and ambiguous multi-function targets are skipped.
    """
    claim = "%s\n%s" % (objective or "", rationale or "")
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    functions = [
        node for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]
    if not functions:
        return None
    anchors = [match.group(1) or match.group(2) or match.group(3)
               for match in re.finditer(r"`([^`]+)`|'([^']+)'|\"([^\"]+)\"", claim)]
    anchors = [anchor.strip() for anchor in anchors if anchor and len(anchor.strip()) > 1]
    if re.search(r"\bduplicates?\b|\bduplicated\b", claim, re.I):
        if not anchors or any(source.count(anchor) < 2 for anchor in anchors):
            return None
    if len(functions) == 1:
        return functions[0].name
    named = [
        node for node in functions
        if re.search(rf"(?<![A-Za-z0-9_]){re.escape(node.name)}(?![A-Za-z0-9_])", claim)
    ]
    if len(named) == 1:
        return named[0].name
    if len(named) > 1:
        return None
    distinctive = _distinctive(claim)
    matches = []
    for node in functions:
        segment = ast.get_source_segment(source, node) or ""
        lowered = segment.casefold()
        if any(token.casefold() in lowered for token in distinctive):
            matches.append(node)
    return matches[0].name if len(matches) == 1 else None


def _proposal_function_inventory(source: str) -> str:
    """Return compact top-level function names for the proposal prompt.

    Proposal failures were often caused by asking a small local model to find
    a target in a large module without giving it a stable target vocabulary.
    This is only guidance: the existing source-grounding and splice checks
    remain authoritative.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return "(module has no parseable top-level functions)"
    names = [node.name for node in tree.body
             if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
    return ", ".join(names) or "(module has no top-level functions)"


def _objective_is_grounded(objective: str, rationale: str, source: str) -> bool:
    """Compatibility predicate for callers that only need a yes/no answer."""
    return _objective_target_function(objective, rationale, source) is not None


def _eligible_candidate_files() -> tuple[str, ...]:
    """Return existing, ordinary-scope candidate modules only."""
    return tuple(
        name for name in CANDIDATE_FILES
        if (REPO / name).is_file() and not selfmod.is_protected_path(name)
    )


def _local_catalog_model(server, selected: str) -> str | None:
    """Resolve an exact model name from the loopback Ollama catalog only."""
    base = str(getattr(server, "BASE", "")).rstrip("/")
    endpoint = getattr(server, "ollama_endpoint", None)
    if not base or endpoint is None or not endpoint.is_loopback(base):
        return None
    from urllib.request import Request
    request = Request(base + "/api/tags")
    with endpoint.open_url(request, timeout=10, allow_remote=False) as response:
        raw = response.read(1_048_577)
    if len(raw) > 1_048_576:
        raise RuntimeError("model catalog exceeded 1 MiB")
    payload = json.loads(raw.decode("utf-8"))
    rows = payload.get("models", []) if isinstance(payload, dict) else []
    wanted = selected.casefold()
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = str(row.get("name") or row.get("model") or "").strip()
        if name.casefold() == wanted:
            return name
    return None


class ModelRefused(RuntimeError):
    """The model this job would ask is blocked from code-writing lanes; nothing was asked."""


def _model_refusal(server, model="") -> str:
    """Why the model behind this job may not write code, or ``""`` when it may.

    This job splices the reply into source and runs it, so it is a lane that
    applies model output: an explicit model is judged by name, and an
    unpinned run by the ``code`` tier, including the model a non-Ollama
    provider serves for that tier.  An unreadable policy refuses a named model.
    """
    from sonder_runtime.adapters import tool_lane_guard

    policy = getattr(server, "_RUNTIME_POLICY", None)
    selected = str(model or "").strip()
    if selected:
        if tool_lane_guard.denied(selected, "model:", policy):
            return tool_lane_guard.refusal(selected, policy)
        return ""
    return tool_lane_guard.selector_refusal("code", getattr(server, "TIERS", {}), policy)


def _ask(server, prompt, num_predict=1200, model="", num_ctx=0, timeout=60, mode="code"):
    # A blocked model is refused before the catalog probe or any model call.
    refusal = _model_refusal(server, model)
    if refusal:
        raise ModelRefused(f"model refused: {refusal}")
    # An explicit model is a catalog selector, not a temporary tier mutation.
    # The server refreshes its persisted runtime policy at every request, so
    # changing ``server.TIERS['code']`` in a caller is overwritten before the
    # request is resolved.  An exact installed model goes through the local
    # generation factory; the unpinned path retains the configured code tier.
    selected = str(model or "").strip()
    if selected:
        is_cloud = getattr(server, "_is_cloud_model_name", lambda value: False)
        if is_cloud(selected):
            raise RuntimeError("model unavailable: explicit selfmod model is cloud-backed")
        try:
            resolved = _local_catalog_model(server, selected)
        except Exception as exc:
            raise RuntimeError("model unavailable: local catalog probe failed: %s" % str(exc)[:160]) from exc
        if not resolved or str(resolved).casefold() != selected.casefold():
            raise RuntimeError("model unavailable: explicit local model is not installed")
        factory = getattr(server, "_make_generate", None)
        if not callable(factory):
            raise RuntimeError("model unavailable: local model gateway is unavailable")
        reply = factory(
            resolved, "", 0.2, num_predict, num_ctx,
            cloud=False, timeout=timeout,
        )(prompt)
    else:
        kwargs = {
            "tiers": "code",
            "num_predict": num_predict,
            "mode": mode,
        }
        if int(num_ctx or 0) > 0:
            kwargs["num_ctx"] = int(num_ctx)
        reply = server.ensemble_answer(prompt, **kwargs)
    text = (reply or "").strip()
    # ensemble_answer reports failure by RETURNING prose rather than raising.
    # Splicing that into a source file is how a dead backend becomes a code
    # change, so it is an abort condition, not a candidate.
    if text.startswith("ERROR:") or "no model produced an answer" in text[:200]:
        raise RuntimeError("model unavailable: %s" % text[:160])
    return _FENCE.sub("", text).strip()


def _splice_function(original: str, reply: str, expected_name: str | None = None):
    """Replace one top-level function in `original` with the model's version.

    Returns the new module text, or None when the reply is not a single
    function that already exists at module level -- a reply naming a function
    the file does not have is an invention, and inserting it would add code
    nobody asked for rather than change the code that was targeted.

    AST validation is deliberate: a malformed function should be rejected
    before it creates a candidate workspace and spends the full-suite budget.
    The AST also gives us exact source spans, so a multiline signature or an
    ``async def`` cannot leave half of the old function behind.
    """
    cleaned = _FENCE.sub("", str(reply or "")).strip()
    try:
        candidate_tree = ast.parse(cleaned)
        original_tree = ast.parse(original)
    except SyntaxError:
        return None

    functions = [
        node for node in candidate_tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]
    if len(candidate_tree.body) != 1 or len(functions) != 1:
        return None
    candidate = functions[0]
    if expected_name is not None and candidate.name != expected_name:
        return None
    originals = {
        node.name: node for node in original_tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    original_function = originals.get(candidate.name)
    if original_function is None:
        return None

    # The worker may add a guard, but it must not silently alter the callable
    # contract or decorators used by the rest of the repository.
    def dump_node(node):
        if node is None:
            return None
        if isinstance(node, list):
            return [ast.dump(item, include_attributes=False) for item in node]
        return ast.dump(node, include_attributes=False)

    def signature(node):
        return (
            isinstance(node, ast.AsyncFunctionDef),
            dump_node(node.args),
            dump_node(node.returns),
            dump_node(node.decorator_list),
        )

    if signature(candidate) != signature(original_function):
        return None
    candidate_lines = code_improve._split_lines(cleaned)
    candidate_first = min(
        [candidate.lineno]
        + [decorator.lineno for decorator in candidate.decorator_list]
    )
    candidate_last = candidate.end_lineno
    if candidate_last is None or candidate_first < 1 or candidate_last > len(candidate_lines):
        return None
    body = "".join(candidate_lines[candidate_first - 1:candidate_last])

    # Split the way `ast` counts lines (form feed and U+2028 are not line
    # breaks to it), and end the spliced block the way the block it replaces
    # ended, so an unchanged reply reproduces the source byte for byte.
    lines = code_improve._split_lines(original)
    first = min(
        [original_function.lineno]
        + [decorator.lineno for decorator in original_function.decorator_list]
    ) - 1
    last = original_function.end_lineno
    if last is None or first < 0 or last > len(lines):
        return None
    newline = "\r\n" if "\r\n" in original else "\n"
    last_line = lines[last - 1]
    ending = last_line[len(last_line.rstrip("\r\n")):]
    new_body = body.rstrip().replace("\r\n", "\n").replace("\n", newline) + ending
    spliced = "".join(lines[:first]) + new_body + "".join(lines[last:])
    try:
        ast.parse(spliced)
    except SyntaxError:
        return None
    return spliced


def _rewrite_reply_objection(reply: str) -> str | None:
    """Classify non-executable rewrite replies before AST splicing.

    A model can satisfy the rewrite prompt syntactically while returning only
    comments or ``NONE``.  These are explicit no-change outcomes, never
    candidate source.  Classifying them before workspace testing keeps the
    rejection reason deterministic and prevents future parser changes from
    treating commentary as an executable edit.
    """
    cleaned = _FENCE.sub("", str(reply or "")).strip()
    if not cleaned:
        return "empty rewrite reply"
    if cleaned.casefold() == "none":
        return "model reported no executable change"
    code_lines = [
        line for line in cleaned.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    if not code_lines:
        return "comment-only rewrite reply"
    return None


def _rewrite_prompt(objective: str, target: str, function_name: str, source: str) -> str:
    """Build the selected-function rewrite prompt without positional drift."""
    return (
        "Rewrite ONE function from this Python module so that it accomplishes\n"
        "the objective in the selected function `%s` and no other function:\n"
        "exactly this objective, and nothing else:\n\n    %s\n\n"
        "Rules:\n"
        "- If the function already meets the objective, output exactly NONE.\n"
        "  Otherwise output ONLY that single function, complete, from its\n"
        "  `def` line to its last line. No preface, suffix, or fence.\n"
        "- Keep its name, signature and indentation exactly as they are.\n"
        "- Change executable behavior; a comment-only edit is invalid.\n\n"
        "=== %s (selected function: %s) ===\n%s"
        % (function_name, objective, target, function_name, source)
    )


def _diff_objection(original: str, edited: str):
    """Why this candidate should be thrown away, or None to keep it.

    Judged on the DIFF rather than the objective, because the objective is the
    model's own words and it grades itself generously against them. Measured
    over the first 13 committed candidates, only 2 were worth keeping.

    Two rules, both from a specific failure in that batch:

    1. A change that only adds comments did not do the work. Three candidates
       appended a trailing comment to a line that already existed and stopped
       there -- and one of those comments was wrong, claiming to check `value`
       on a line testing `text`.

    2. A change that REWRITES an existing return or raise is a contract change,
       not a check. Two candidates turned `return int(default)` into
       `return None` and into `raise ValueError(...)`, either of which breaks
       every caller expecting an int. Both passed the full regression suite,
       so the tests cannot be relied on to catch this class; adding a guard is
       welcome, altering what a function already promised is not.
    """
    import difflib

    def code_only(text):
        """Statements with comments and blank lines removed.

        Docstrings survive, deliberately: a docstring is the function's stated
        contract and improving one is real work, while `# Added check` appended
        to a line that already existed is not.
        """
        out = []
        for line in text.splitlines():
            body = line.split("#", 1)[0].rstrip()
            if body.strip():
                out.append(body)
        return out

    before, after = code_only(original), code_only(edited)
    if before == after:
        # Asking "was any statement added" is not enough: three candidates
        # appended a trailing comment to a line that already existed, so the
        # added line still CONTAINED a statement -- the same one. Comparing the
        # comment-stripped files is what actually detects "nothing happened".
        return "comment-only change (the code is unchanged)"

    # Strip the diff marker BEFORE stripping whitespace: a removed line arrives
    # as "-        return int(default)", so matching on the raw string never
    # sees `return` at the start and the check silently passes everything.
    removed = []
    for line in difflib.unified_diff(before, after, lineterm="", n=0):
        if line.startswith("---"):
            continue
        if line.startswith("-"):
            removed.append(line[1:].strip())
    added = []
    for line in difflib.unified_diff(before, after, lineterm="", n=0):
        if line.startswith("+++"):
            continue
        if line.startswith("+"):
            added.append(line[1:].strip())

    # A net-new print() is rejected. This is server/library code with a real
    # logging path; a print goes nowhere useful and in an MCP server can corrupt
    # a stdio protocol stream. It is also the tell for the fail-open handler
    # that slipped through once: a candidate wrapped a DB call in
    # `try/except Exception as e: print(...); return []`, swallowing a real
    # error and reporting nothing. Rejecting the print rejects that whole shape.
    if any("print(" in ln for ln in added) and not any("print(" in ln for ln in removed):
        return "adds a print() -- library code logs, it does not print"

    for line in removed:
        if re.match(r"^(return|raise)\b", line):
            return ("rewrites an existing `%s` -- that is a contract change, "
                    "not a check" % line.split()[0])

    # An ADDED raise whose condition tests a hardcoded numeric range is an
    # invented restriction, not a check. Two candidates added
    # `if not (0.01 <= abs(step) <= 0.25): raise` and `if assert_count < 2:
    # raise`, both restricting previously-valid inputs to a threshold with no
    # basis in the code. The existing return/raise guard misses these because
    # the raise is ADDED, not a rewrite. A raise on truthiness (`if not x:`)
    # is spared -- that is ordinary None/empty defence -- but a raise gated by
    # a numeric comparison against a literal is rejected.
    _NUMERIC_GATE = re.compile(r"[<>]=?\s*-?\d|\d\s*[<>]=?")
    added_raise = any(re.match(r"^raise\b", ln) for ln in added)
    if added_raise:
        gated_by_number = any(
            _NUMERIC_GATE.search(ln) and re.search(r"\b(if|while|assert)\b", ln)
            for ln in added
        )
        if gated_by_number:
            return ("adds a raise gated by a hardcoded numeric threshold -- "
                    "an invented restriction on previously-valid input, not a check")

    # A defaulted lookup turned strict is the SAME class as a rewritten return,
    # just spelled differently, and it slipped past the check above. A run
    # rewrote `schema.get("type", "any")` -- a documented permissive default --
    # into `if "type" not in schema: error; schema["type"]`, changing a
    # type-less schema from "accept anything" to a hard failure. Tests passed.
    # If a removed line accessed a key WITH a default and no added line keeps a
    # defaulted access, the permissive path was deleted; reject it. Over-
    # rejecting a legitimate refactor is the tolerable direction here.
    _DEFAULTED_GET = re.compile(r"\.get\(\s*[^,()]+,\s*[^)]+\)")
    if any(_DEFAULTED_GET.search(line) for line in removed):
        if not any(_DEFAULTED_GET.search(line) for line in added):
            return ("removes a defaulted lookup (.get(k, default)) -- that "
                    "turns a permissive default into a strict path, a contract "
                    "change, not a check")
    return None


def _recent_objectives(limit=40):
    """Objectives from recent runs, for de-duplication.

    The proposer re-derives the same handful every pass because nothing tells
    it what has already been tried: of 13 commits, three attacked
    `exact_duplicate_plan`, four the same empty-string check and two the same
    docstring.
    """
    out = []
    try:
        for run in (selfmod.list_runs(limit) or []):
            text = (run.get("objective") or "").strip().lower()
            if text:
                out.append(text)
    except Exception:
        pass
    return out


def _objective_key(text) -> str:
    """The comparable part of an objective.

    Stored objectives carry the model's rationale appended as "OBJ (WHY...)",
    while a fresh proposal is compared before that suffix exists. Left
    unnormalised, SequenceMatcher divides by TOTAL length, so an exact restated
    objective scored about 0.59 against its own stored form and every duplicate
    sailed through -- the loop committed the same change twice in consecutive
    passes with the guard active.
    """
    head = str(text or "").split(" (", 1)[0]
    return " ".join(re.sub(r"[^a-z0-9 ]+", " ", head.lower()).split())


# Words shared by so many objectives that overlap on them alone means nothing.
# Two proposals that both "add a guard to catch and report exceptions" are the
# same SHAPE, not the same work -- what distinguishes them is the identifier
# they name. Comparing on distinctive tokens stops the guard collapsing every
# exception-guard objective into one and skipping real work on files it has not
# touched.
_OBJECTIVE_STOPWORDS = frozenset("""
a an the to in of on for and or that this it its is are be add ensure handle
check guard catch report raise return value function method case where when
does not no non empty string text input correctly properly current
implementation code line so which can could lead unexpected behaviour behavior
""".split())


def _distinctive(text) -> set:
    return {w for w in _objective_key(text).split()
            if w not in _OBJECTIVE_STOPWORDS and len(w) > 2}


def _too_similar(objective, previous) -> bool:
    """Whether this objective restates one already attempted.

    Compares on DISTINCTIVE tokens (identifiers, not boilerplate). An objective
    that shares no distinctive token with any prior one is new work even if its
    verb phrase is identical -- "guard exceptions in check_bad_embeddings" and
    "guard exceptions in run_ruff" are different, and an earlier version wrongly
    merged them because the shared "add a guard to catch and report exceptions
    in" dominated a raw token overlap.
    """
    import difflib

    candidate = _objective_key(objective)
    if not candidate:
        return False
    cand_tokens = _distinctive(objective)
    for earlier in previous:
        key = _objective_key(earlier)
        if not key:
            continue
        # A near-identical string is a repeat regardless of tokens.
        if candidate in key or key in candidate:
            return True
        if difflib.SequenceMatcher(None, candidate, key).ratio() >= 0.85:
            return True
        # Otherwise it is a repeat only when the DISTINCTIVE tokens overlap --
        # same identifiers, not merely the same boilerplate verb.
        prev_tokens = _distinctive(earlier)
        if cand_tokens and prev_tokens:
            overlap = len(cand_tokens & prev_tokens) / float(len(cand_tokens | prev_tokens))
            if overlap >= 0.60:
                return True
    return False


def reclaim_orphans(log) -> int:
    """Reclaim runs stuck in an active phase by a previously killed loop.

    A run this loop starts is never claim()ed, so its owner_id is NULL, and
    selfmod.reconcile_interrupted only touches rows WHERE owner_id IS NOT NULL;
    prune_workspaces skips active phases entirely. So a loop killed mid-pass --
    which is how every run of this loop has ended so far -- leaves its run in
    editing/testing, its ~100 MB worktree, and its branch behind forever,
    invisible to both cleanup paths and inflating the 'active' count.

    Called once at loop start: an active-phase run with no owner that this
    loop created (created_by == LOOP_CREATOR) predates this process and cannot
    belong to a live loop (only one runs at a time), so it is safe to cancel
    and discard. A NULL owner alone proves nothing: an operator-driven run
    holds owner_id only while a stage executes, so a run without the loop's
    tag is never reclaimed here.
    """
    reclaimed = 0
    try:
        runs = selfmod.list_runs(200) or []
    except Exception:
        return 0
    for run in runs:
        if run.get("phase") not in ("editing", "testing", "backed_up", "proposed"):
            continue
        if run.get("owner_id"):
            continue
        if run.get("created_by") != LOOP_CREATOR:
            continue
        rid = run.get("id")
        try:
            selfmod.cancel(rid)
        except Exception:
            pass
        _discard_workspace(rid)
        reclaimed += 1
    if reclaimed:
        log("  reclaimed %d orphaned run(s) from a previous killed loop" % reclaimed)
    return reclaimed


def _discard_workspace(run_id) -> None:
    """Remove a rejected run's worktree and branch.

    Neither cancel() nor reject() reclaims them, and prune_workspaces() is
    retention-based (30 days by default) -- fine for a handful of human-driven
    runs, useless for a loop that starts one every ninety seconds. Measured:
    two killed loops left 26 worktrees and 26 branches behind, 237 MB, and a
    branch list that no longer fit on a screen.

    Only ever called for a run that did NOT produce a keeper. Best-effort by
    design: failing to reclaim a workspace must not fail the pass.
    """
    try:
        workspace = selfmod.candidate_path(run_id)
        if workspace.exists():
            selfmod._git(REPO, "worktree", "remove", "--force", str(workspace))
        selfmod._git(REPO, "worktree", "prune")
        selfmod._git(REPO, "branch", "-D", "selfmod/%s" % run_id)
    except Exception:
        pass


def _cancel_and_discard(run_id) -> bool:
    """Cancel one failed plan and report whether cleanup left residue."""
    cleanup_failed = False
    try:
        selfmod.cancel(run_id)
    except BaseException:
        cleanup_failed = True
    try:
        _discard_workspace(run_id)
    except BaseException:
        cleanup_failed = True
    try:
        cleanup_failed = bool(selfmod.candidate_path(run_id).exists()) or cleanup_failed
    except BaseException:
        cleanup_failed = True
    return cleanup_failed


def propose_objective(
    server, log, model="", num_ctx=0, *, deadline=None, return_function=False,
) -> tuple[str, str] | tuple[str, str, str] | None:
    """Ask the local model for ONE small, concrete improvement.

    Grounded in a real file's real contents, never from memory: asked to
    improve code it cannot see, this model class invents plausible defects in
    functions that do not exist. The file is chosen by rotation rather than by
    the model, so a single unlucky answer cannot steer every future night at
    the same target.
    """
    import random

    seen_before = _recent_objectives()

    candidates = _eligible_candidate_files()
    for name in random.sample(candidates, k=len(candidates)):
        remaining = None if deadline is None else deadline - time.monotonic()
        if remaining is not None and remaining <= 0:
            log("  objective proposal deadline reached")
            return None
        path = REPO / name
        source = path.read_text(encoding="utf-8", errors="replace")
        if len(source) > 60_000:
            continue
        visible_source = source[:60_000]
        answer = _ask(server, (
            "Here is one Python module from a local AI runtime.\n\n"
            "Find ONE small, concrete defect or clear improvement in it. Good\n"
            "candidates: a guard that silently swallows a failure, a count that\n"
            "is reported as a total when it is really a bounded window, a\n"
            "a missing edge case. Do not propose docstrings, comments, formatting,\n"
            "imports, or style-only changes; the proposal must alter executable behavior.\n\n"
            "The replaceable top-level functions are:\n"
            "%s\n"
            "Choose one function from that list and mention its exact name in\n"
            "the OBJECTIVE or WHY line. Reply with exactly two lines and\n"
            "nothing else:\n"
            "OBJECTIVE: <one sentence, imperative>\n"
            "WHY: <one sentence naming the concrete wrong behaviour>\n\n"
            "If the module has no such defect, reply exactly: NONE\n\n"
            "=== %s ===\n%s" % (_proposal_function_inventory(visible_source), name, visible_source)
        ), num_predict=300, model=model, num_ctx=num_ctx,
            timeout=min(60, max(1, int(remaining))) if remaining is not None else 60,
            mode="prose")
        if answer.strip().upper().startswith("NONE"):
            log("  %s: model reports no defect" % name)
            continue
        objective = why = ""
        for raw_line in answer.splitlines():
            if raw_line.strip().startswith("=== ENSEMBLE"):
                break
            line = re.sub(r"^\s*(?:[-*]\s+|\*\*|__)+", "", raw_line).strip()
            upper = line.upper()
            if upper.startswith("OBJECTIVE:") and not objective:
                objective = line.split(":", 1)[1].strip().strip("*").strip()
            elif upper.startswith("WHY:") and not why:
                why = line.split(":", 1)[1].strip().strip("*").strip()
        if not objective:
            log("  %s: reply had no OBJECTIVE line, skipping" % name)
            continue
        if objective:
            if not _objective_is_actionable(objective):
                log("  %s: non-executable objective, skipping" % name)
                continue
            function_name = _objective_target_function(objective, why, source)
            if function_name is None:
                log("  %s: objective is not grounded in one replaceable function, skipping" % name)
                continue
            if _too_similar(objective, seen_before):
                log("  %s: objective restates a previous run, skipping" % name)
                continue
            result = name, "%s (%s)" % (objective, why or "no rationale given")
            return (*result, function_name) if return_function else result
    return None


def _candidate_binding(workspace: Path, changed_files, diff_text: str) -> dict:
    """SHA-256 of every changed candidate file and of the diff text."""
    files = {}
    for rel in sorted(str(item) for item in changed_files):
        path = Path(workspace) / rel
        files[rel] = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
    return {
        "files": files,
        "diff_sha256": hashlib.sha256(str(diff_text).encode("utf-8", "surrogatepass")).hexdigest(),
    }


def _binding_mismatch(run_id, workspace: Path, binding: dict) -> str | None:
    """Re-derive the binding from disk; describe any difference."""
    try:
        diff = selfmod.inspect_diff(run_id)
        current = _candidate_binding(workspace, diff.get("changed_files") or (), diff.get("diff") or "")
    except Exception as exc:
        return "binding could not be re-derived (%s)" % type(exc).__name__
    if current == binding:
        return None
    changed = sorted(
        rel for rel in set(current["files"]) | set(binding["files"])
        if current["files"].get(rel) != binding["files"].get(rel)
    )
    if changed:
        return "tested bytes changed for %s" % ", ".join(changed)
    return "diff changed after testing"


def _parent_scored_gate(run_id: str, workspace: Path, target: str,
                        function_name: str, held_out: dict, timeout: int,
                        *, stages=None, protected_paths=None) -> dict:
    """Score an isolated candidate probe against assertions retained by the host.

    The probe must carry the typed attestation of the supervisor this host
    selected: ``low`` from the Windows low-integrity Job, or ``linux-uid``
    from the Linux uid-separated supervisor.  Neither supervisor can vouch
    for the other, and an unattested probe never reaches the grader.
    """
    cases = held_out["host_cases"]
    command, nonce = selfmod_host_grader.challenge(
        workspace, _module_name_for_target(target) or "", function_name,
        cases, python=_test_python(),
    )
    if protected_paths is None:
        protected_paths = held_out.get("protected_paths", ())
    probe = _record_candidate_test(
        run_id, "host_probe", command, timeout=timeout,
        protected_paths=protected_paths, stages=stages,
    )
    _runner, selected_kind = selfmod_linux_isolation.candidate_supervisor()
    if (not isinstance(probe, dict) or not probe.get("test_id")
            or accepted_probe_attestation(probe, selected_kind=selected_kind) is None):
        return {"passed": False,
                "detail": f"parent challenge lacked an attested {selected_kind} probe"}
    passed, detail = selfmod_host_grader.grade(probe.get("output", ""), nonce, cases)
    if passed:
        try:
            run = selfmod.get_run(run_id)
            bound = selfmod.tested_digests(run_id)
            clean_passed, clean_detail = selfmod_host_grader.clean_replay(
                REPO, workspace, selfmod.state_root(), run["starting_commit"],
                bound["files"] if bound else {},
                _module_name_for_target(target) or "", function_name, cases,
                # The replay runs the same candidate bytes, so it must leave
                # the same evaluator truth untouched as the probe did.
                timeout, tuple(protected_paths), python=_test_python(),
            )
        except (OSError, RuntimeError, ValueError) as exc:
            clean_passed, clean_detail = False, f"clean replay unavailable ({type(exc).__name__})"
        passed = clean_passed
        detail += "; clean checkout: " + clean_detail
    return selfmod.record_host_grade(
        run_id, probe["test_id"], passed=passed, detail=detail,
    )


def _load_oracle(target: str, function_name: str):
    """The evaluator-held case set for the target function, and why not.

    Loaded by the parent before any candidate process runs, so later gates
    re-digest the exact bytes the oracle will grade against.
    """
    module = _module_name_for_target(target)
    if not module:
        return None, "target has no importable module name"
    try:
        loaded = selfmod_oracle.load_case_set(module, function_name)
    except (selfmod_oracle.OracleUnavailable, independent_oracle.OracleError) as exc:
        return None, "held case set unusable (%s)" % str(exc)[:200]
    if loaded is None:
        # Name the directory actually searched: an operator who provisioned
        # into another home sees the mismatch here.
        return None, "no evaluator-held cases for %s.%s in %s" % (
            module, function_name, selfmod_oracle.oracle_home())
    return loaded, ""


def _independent_oracle_gate(run_id: str, workspace: Path, loaded, timeout: int,
                             *, stages=None, protected_paths=()) -> dict:
    """Grade the candidate against expected values it cannot read.

    The candidate probe receives only this run's nonce and token-labelled
    inputs in a random order; ``selfmod.record_oracle_grade`` compares its raw
    outputs with the held outcomes in this process and records a receipt bound
    to the tested candidate bytes and the baseline.  The receipt is
    independent only when the Linux uid supervisor ran the probe and the
    candidate uid was refused the case set at the OS boundary.
    """
    try:
        return _grade_independent_oracle(run_id, workspace, loaded, timeout,
                                          stages=stages, protected_paths=protected_paths)
    except (independent_oracle.OracleError, selfmod_oracle.OracleUnavailable,
            RuntimeError, PermissionError) as exc:
        # Fail closed without crashing the nightly: a challenge that cannot
        # be built, a case set re-provisioned mid-run, changed tested bytes
        # or an unbound probe row all leave no verdict, so the caller
        # rejects and discards the run instead of stranding it in testing.
        return {"passed": False, "independent": False,
                "detail": "oracle could not grade the candidate (%s: %s)" % (
                    type(exc).__name__, str(exc)[:200])}


def _grade_independent_oracle(run_id: str, workspace: Path, loaded, timeout: int,
                              *, stages=None, protected_paths=()) -> dict:
    confidential, why = selfmod_oracle.confidentiality(loaded.path)
    if confidential:
        read_denied, seal = selfmod_oracle.prove_read_denied(
            loaded.path, workspace, timeout, python=_test_python())
    else:
        read_denied, seal = False, why
    challenge = independent_oracle.new_challenge(len(loaded.case_set.cases))
    command = selfmod_oracle.challenge_command(
        workspace, challenge, loaded.case_set, python=_test_python())
    probe = _record_candidate_test(
        run_id, independent_oracle.ORACLE_PROBE_KIND, command, timeout=timeout,
        protected_paths=tuple(dict.fromkeys((*protected_paths, str(loaded.path)))),
        stages=stages,
    )
    _runner, selected_kind = selfmod_linux_isolation.candidate_supervisor()
    typed = (accepted_probe_attestation(probe, selected_kind=selected_kind)
             if isinstance(probe, dict) else None)
    if typed is None or not probe.get("test_id"):
        return {"passed": False, "independent": False,
                "detail": f"oracle challenge lacked an attested {selected_kind} probe"}
    graded = selfmod.record_oracle_grade(
        run_id, probe, challenge=challenge, loaded=loaded,
        attestation=typed, confidential=confidential, read_denied=read_denied,
    )
    return {**graded, "detail": "%s; %s" % (graded.get("detail", ""), seal)}


def _committed_digests(workspace: Path, expected_files: dict) -> dict:
    """SHA-256 of each bound file as recorded in the candidate's HEAD commit."""
    result = {}
    for rel in expected_files:
        completed = subprocess.run(
            ["git", "show", "HEAD:%s" % rel], cwd=str(workspace),
            capture_output=True, stdin=subprocess.DEVNULL, check=False, timeout=30,
        )
        result[rel] = hashlib.sha256(completed.stdout).hexdigest() if completed.returncode == 0 else None
    return result


def _reject_unbound(run_id, stage: str, mismatch: str) -> str:
    """Fail closed when promoted bytes are not the tested bytes."""
    try:
        selfmod.reject(run_id, reason="binding mismatch %s: %s" % (stage, mismatch))
    finally:
        _discard_workspace(run_id)
    return "candidate rejected: %s (%s)" % (mismatch, stage)


def run(server, log, *, test_timeout=1800, branch=True, model="", num_ctx=0,
        stages=None):
    """Drive one selfmod lifecycle.

    branch=True commits a verified candidate to its own selfmod/<run-id>
    branch from inside the worktree and never writes the main tree; that
    is the continuous-run mode. branch=False leaves the candidate ready for
    human review. The unevaluated medium-integrity partition blocks automatic
    approval and deployment under every configured mode.

    ``stages`` is the selfmod stage journal (a ``GuardedLegacySelfmodService``
    with a composed effect binding).  When omitted the production graph's
    service is composed; a host that cannot compose it refuses to start a
    run rather than mutate unjournaled.
    """
    settings = selfmod.settings()
    if not settings.get("enabled"):
        return "selfmod disabled in settings"
    mode = settings.get("mode") or "propose"
    if mode == "observe":
        return "mode=observe (observation only, no candidate created)"

    # Consent switch first: no model call, run or workspace for a refused lane.
    gate = _feature_refusal.refusal("unattended self-modification run")
    if gate:
        return gate

    # The model that would write the candidate is checked before anything
    # else: a blocked one must not start a run, a backup or a workspace.
    refusal = _model_refusal(server, model)
    if refusal:
        return f"model refused, no run started: {refusal}"

    # Every candidate check runs under an OS-enforced supervisor.  Refuse
    # before any run, backup or workspace exists when this host cannot
    # provide one (on Linux: no dedicated candidate uid configured).
    refusal = _isolation_refusal()
    if refusal:
        return "candidate isolation unavailable, no run started: %s" % refusal
    # The optional evaluator broker is all-or-nothing: absent, or fully and
    # coherently configured (and required under strict mode).
    refusal = _evaluator_broker_refusal()
    if refusal:
        return "isolated evaluator broker unavailable, no run started: %s" % refusal
    broker = _broker_command()

    # A dirty tree cannot produce a committed improvement -- selfmod's deploy
    # refuses to commit when the run started with uncommitted changes -- so
    # starting one would at best mutate source with nothing to review.
    ok, _commit, status = selfmod._git_info(REPO)
    if not ok:
        return "not a Git work tree; refusing to self-modify without a rollback point"
    if status.strip():
        return ("working tree dirty (%d path(s)); a run started here could not "
                "be committed, so none was started" % len(status.splitlines()))

    if stages is None:
        try:
            stages = _compose_stage_journal()
        except Exception as error:
            return ("selfmod stage journal unavailable (%s); refusing to mutate "
                    "without journaled effects" % type(error).__name__)

    proposal_deadline = time.monotonic() + min(300.0, max(60.0, float(test_timeout)))
    proposed = propose_objective(
        server, log, model=model, num_ctx=num_ctx, deadline=proposal_deadline,
        return_function=True,
    )
    if not proposed:
        return "no objective proposed"
    target, objective, function_name = proposed
    log("  objective: %s" % objective[:160])

    run_id = selfmod.create_plan(
        objective, str(REPO),
        problem=objective,
        # create_plan refuses a proposal with no evidence, and rightly:
        # an objective with nothing behind it is exactly the plausible-
        # sounding invention this model class produces when asked to
        # improve code from memory. The evidence is the model's own
        # rationale plus the file it was actually shown.
        evidence=[
            objective,
            "proposed by the local model against the current contents of %s"
            % target,
        ],
        files=[target],
        criteria=["the full test suite passes", "Python syntax compiles"],
        risk="low",
        expected_benefit="nightly autonomous improvement",
        rollback_plan="selfmod rollback restores the best-effort backup",
        created_by=LOOP_CREATOR,
    )
    run_id = run_id["id"] if isinstance(run_id, dict) else run_id
    log("  run: %s  target: %s" % (run_id, target))

    # The lifecycle refuses a workspace without a verified backup, which is
    # the whole basis of rollback: no restore point, no isolated edit.
    stages.journaled_stage(run_id, "create_backup", {},
                           lambda: selfmod.create_backup(run_id))
    selfmod.verify_backup(run_id)
    stages.journaled_stage(run_id, "prepare_workspace", {},
                           lambda: selfmod.prepare_workspace(run_id))
    workspace = selfmod.candidate_path(run_id)
    original = (workspace / target).read_text(encoding="utf-8", errors="replace")

    try:
        edited = _ask(
            server,
            _rewrite_prompt(objective, target, function_name, original),
            num_predict=2000, model=model, num_ctx=num_ctx,
        )
    except Exception as error:
        cleanup_failed = _cancel_and_discard(run_id)
        suffix = "; cleanup failed" if cleanup_failed else ""
        return "candidate rejected: rewrite request failed (%s)%s" % (
            type(error).__name__, suffix,
        )

    reply_objection = _rewrite_reply_objection(edited)
    if reply_objection:
        cleanup_failed = _cancel_and_discard(run_id)
        suffix = "; cleanup failed" if cleanup_failed else ""
        return "candidate rejected: %s%s" % (reply_objection, suffix)

    # Splice one function back rather than accepting a whole-file rewrite.
    #
    # Asking for the whole module converges on deletion: the model reproduces
    # the parts it is thinking about and drops the rest. Measured on this loop
    # at 49% and 50% of the original file returned on consecutive passes with a
    # 14B, and previously at 44% and 13% with a 7B -- the deletion guard caught
    # every one, which means every pass was wasted.
    #
    # The fix is the one the codegen work arrived at independently: never ask a
    # model to reproduce structure it does not need to touch. It writes one
    # function; the harness owns the file.
    edited = _splice_function(original, edited, expected_name=function_name)
    if edited is None:
        selfmod.cancel(run_id)
        _discard_workspace(run_id)
        return "candidate rejected: reply was not a single replaceable function"

    # The shrink floor still applies to the SPLICED file, not the reply. A
    # function-level edit that shrinks the module by a quarter has deleted
    # something it was not asked to touch.
    if len(edited) < 0.75 * len(original):
        selfmod.cancel(run_id)
        _discard_workspace(run_id)
        return ("candidate rejected: returned %d%% of the original file "
                "(deletion guard)" % (100 * len(edited) // max(1, len(original))))

    objection = _diff_objection(original, edited)
    if objection:
        selfmod.cancel(run_id)
        _discard_workspace(run_id)
        return "candidate rejected: %s" % objection

    selfmod.apply_candidate_changes(run_id, {target: edited})
    diff = selfmod.inspect_diff(run_id)
    if not diff.get("changed_files"):
        selfmod.cancel(run_id)
        _discard_workspace(run_id)
        return "candidate made no change"

    stages.journaled_stage(run_id, "begin_testing", {},
                           lambda: selfmod.begin_testing(run_id))
    # Bind the bytes that will be tested to the bytes that may be promoted.
    # Computed here, in the parent, before any candidate process runs.
    binding = _candidate_binding(workspace, diff.get("changed_files") or (), diff.get("diff") or "")
    py = _test_python()
    results = []
    # The required kinds are "syntax" and "regression" for this unattended
    # lane. An optional lint result is recorded separately, so a missing Ruff
    # install cannot masquerade as a syntax failure.
    checks = [("syntax", [py, "-m", "py_compile", target])]
    lint_cmd = _lint_command(py, target, workspace)
    if lint_cmd:
        checks.append(("lint", lint_cmd))
        log("  lint: Ruff available")
    else:
        log("  lint: Ruff unavailable; Python compilation is the syntax gate")
    held_out = _prepare_held_out(target, workspace, test_timeout, function_name)
    oracle, oracle_note = _load_oracle(target, function_name)
    oracle_independent = False
    truth = _evaluator_truth_paths(run_id, held_out, oracle)
    workers = _regression_workers()
    for kind in REGRESSION_KINDS:
        checks.append((kind, _regression_command(
            py, ignore_paths=held_out["source_paths"], kind=kind, workers=workers)))
    checks.append(("held_out", held_out["command"]))
    unevaluated_kind, unevaluated_reason = UNEVALUATED_PARTITION
    log("  %s: NOT EVALUATED -- %s" % (unevaluated_kind, unevaluated_reason))
    if not held_out.get("host_cases"):
        log("  host_grade: NOT EVALUATED -- no safe literal assertion for selected function")
    if oracle is None:
        log("  oracle_grade: NOT EVALUATED -- %s" % oracle_note)
    else:
        log("  oracle_grade: held cases %s (sha256 %s)" % (oracle.path, oracle.sha256[:12]))
    try:
        for kind, command in checks:
            # cwd is deliberately NOT passed: the default is the candidate
            # workspace, which keeps imports and pytest collection grounded in
            # the isolated checkout.
            outcome = _record_candidate_test(
                run_id, kind, command, timeout=test_timeout,
                protected_paths=truth,
                isolation=_regression_isolation(kind, workers) if kind in REGRESSION_KINDS else None,
                stages=stages,
            )
            passed = bool(outcome.get("passed")) if isinstance(outcome, dict) else bool(outcome)
            results.append((kind, passed))
            log("  %s: %s" % (kind, "pass" if passed else "FAIL"))
            if not passed:
                selfmod.reject(run_id, reason="%s failed" % kind)
                _discard_workspace(run_id)
                return "candidate rejected: %s failed (run %s kept for inspection)" % (kind, run_id)
        if held_out.get("host_cases"):
            outcome = _parent_scored_gate(
                run_id, workspace, target, function_name, held_out, test_timeout,
                stages=stages, protected_paths=truth,
            )
            passed = bool(outcome.get("passed"))
            results.append(("host_grade", passed))
            log(f"  host_grade: {'pass' if passed else 'FAIL'}")
            if not passed:
                selfmod.reject(run_id, reason="parent-scored host grade failed")
                _discard_workspace(run_id)
                return "candidate rejected: parent-scored host grade failed"
        if oracle is not None:
            outcome = _independent_oracle_gate(
                run_id, workspace, oracle, test_timeout, stages=stages, protected_paths=truth,
            )
            passed = bool(outcome.get("passed"))
            oracle_independent = passed and bool(outcome.get("independent"))
            results.append(("oracle_grade", passed))
            log("  oracle_grade: %s (independent=%s)" % (
                "pass" if passed else "FAIL", "yes" if oracle_independent else "no"))
            if not passed:
                # The detail names the refusal (never an input or expected value).
                log("  oracle_grade detail: %s" % str(outcome.get("detail", ""))[:300])
                selfmod.reject(run_id, reason="independent oracle failed")
                _discard_workspace(run_id)
                return "candidate rejected: independent oracle failed"
            if not oracle_independent:
                oracle_note = "verdict is not independent: %s" % str(outcome.get("detail", ""))[:300]
        if broker is not None:
            # Runs last, while the held-out snapshot still exists; in addition to,
            # never instead of, the supervised held_out, host_grade and oracle gates.
            passed, broker_detail = _evaluator_broker_gate(
                target, workspace, held_out, test_timeout, broker)
            results.append(("evaluator_broker", passed))
            log("  evaluator_broker: %s -- %s" % ("pass" if passed else "FAIL", broker_detail))
            if not passed:
                selfmod.reject(run_id, reason="isolated evaluator broker refused: %s" % broker_detail)
                _discard_workspace(run_id)
                return "candidate rejected: isolated evaluator broker refused (%s)" % broker_detail
    finally:
        cleanup = held_out.get("cleanup")
        if cleanup is not None:
            cleanup.cleanup()

    # Only the kinds this stage actually records; the default set includes
    # reproducer/targeted/smoke phases that belong to a human-driven run.
    #
    # HONOUR THE VERDICT. review() reports rejection by moving the run to
    # `rejected` and returning that row -- it does not raise. The first version
    # discarded the return and committed regardless, so every branch was
    # advertised "COMMITTED ... -- review: git log -p" while its ledger row read
    # phase=rejected: the scope-escape, protected-file and weakened-tests checks
    # were dead code for the branch deliverable. (They fired on nothing real
    # only because two of review's checks were also structurally unsatisfiable,
    # both fixed in selfmod.py alongside this.)
    mismatch = _binding_mismatch(run_id, workspace, binding)
    if mismatch:
        return _reject_unbound(run_id, "before review", mismatch)
    require_kinds = {"syntax", "held_out", *REGRESSION_KINDS}
    unevaluated = ("%s: %s" % UNEVALUATED_PARTITION,) + (
        (f"host_grade: no safe parent-scored assertion for {function_name}",)
        if not held_out.get("host_cases") else ()
    ) + ((f"oracle_grade: {oracle_note}",) if not oracle_independent else ())
    reviewed = stages.journaled_stage(
        run_id, "review",
        {"require_kinds": sorted(require_kinds), "unevaluated": list(unevaluated)},
        lambda: selfmod.review(run_id, require_kinds=require_kinds, unevaluated=unevaluated),
    )
    # A PASS lands on reviewing and may auto-advance to approved under
    # auto-low-risk; a FAIL lands on rejected/restored with last_error set.
    # Key on the failure states, not one success phase -- an earlier version
    # checked `phase == "reviewing"` and would have discarded a passing run
    # that auto-advanced.
    phase = reviewed.get("phase") if isinstance(reviewed, dict) else None
    if phase in (None, "rejected", "restored"):
        reason = (reviewed or {}).get("last_error") if isinstance(reviewed, dict) else None
        _discard_workspace(run_id)
        return "candidate rejected by review: %s" % (reason or "unspecified")[:160]

    if branch:
        # Commit INSIDE the worktree, onto its own branch. Strictly safer than
        # deploying: the main working tree is never written, so a live session
        # keeps its checkout and its uncommitted work, and every candidate is
        # an independent branch off HEAD that can be read, cherry-picked or
        # deleted without touching anything. `deploy` remains the path that
        # actually installs a change; this path only makes one reviewable.
        name = "selfmod/%s" % run_id
        mismatch = _binding_mismatch(run_id, workspace, binding)
        if mismatch:
            return _reject_unbound(run_id, "before commit", mismatch)
        code, out = selfmod._git(workspace, "checkout", "-B", name)
        if code:
            return "candidate tested but branch checkout failed: %s" % out[:160]
        code, out = selfmod._git(workspace, "add", "--", *diff["changed_files"])
        if code:
            return "candidate tested but staging failed: %s" % out[:160]
        code, out = selfmod._git(
            workspace, "commit", "-m", "selfmod: %s" % objective[:100])
        if code:
            return "candidate tested but commit failed: %s" % out[:160]
        committed = _committed_digests(workspace, binding["files"])
        if committed != binding["files"]:
            # Never leave a branch whose bytes were not the tested bytes.
            selfmod._git(workspace, "checkout", "--detach")
            selfmod._git(workspace, "branch", "-D", name)
            return _reject_unbound(
                run_id, "after commit",
                "committed bytes differ from tested bytes on %s (branch deleted)" % name)
        _, sha = selfmod._git(workspace, "rev-parse", "--short", "HEAD")
        return ("COMMITTED %s to %s (%s) -- %s NOT EVALUATED, human review "
                "required: git log -p %s" % (sha.strip(), name, target,
                                             unevaluated_kind, name))

    # Unattended promotion requires every partition to have been evaluated
    # and an independent oracle verdict.  The medium-integrity partition
    # never is evaluated, so this stage stops for a human regardless of mode.
    if mode != "auto-low-risk" or unevaluated_kind or not oracle_independent:
        return ("candidate READY for review: %s -- %s | %s NOT EVALUATED | "
                "approve with /selfmod approve %s" % (
                    run_id, target, unevaluated_kind, run_id))

    mismatch = _binding_mismatch(run_id, workspace, binding)
    if mismatch:
        return _reject_unbound(run_id, "before deploy", mismatch)
    stages.journaled_stage(run_id, "approve", {"approver": "nightly"},
                           lambda: selfmod.approve(run_id, approver="nightly"))
    stages.journaled_stage(run_id, "deploy", {"expected_digests": dict(binding["files"])},
                           lambda: selfmod.deploy(run_id, expected_digests=binding["files"]))
    run = selfmod.get_run(run_id)
    return "DEPLOYED %s to %s (commit %s)" % (
        run_id, target, (run.get("deployed_commit") or "")[:10] or "none")


def main() -> int:
    import server
    from sonder_runtime.domain.security.redaction import redact_text
    def log(message):
        print(redact_text(message), flush=True)
    try:
        log(json.dumps(selfmod.settings()))
    except store_guard.SelfmodStoreCollision as exc:
        print(f"selfmod nightly refused: {exc}", file=sys.stderr, flush=True)
        return 2
    log(run(server, log))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
