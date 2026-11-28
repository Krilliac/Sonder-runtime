from __future__ import annotations

from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor
import os
import re
from pathlib import Path
import subprocess
import sys
from threading import Event, Lock

import pytest

import sonder_runtime.application.compute_fabric.jobs as jobs_module
import sonder_runtime.application.compute_fabric.artifact_spool as artifact_spool_module
from sonder_runtime.application.compute_fabric.jobs import (
    ArgumentPolicy,
    ComputeJobWorker,
    DigestBoundInput,
    JobCatalogEntry,
    MAX_COMPUTE_ARTIFACT_BYTES,
    RemoteJobEnvelope,
)
from sonder_runtime.application.compute_fabric.artifact_spool import PrivateDirectoryAnchor
from sonder_runtime.application.execution.process_jobs import ProcessJobStart, ProcessJobWait
from sonder_runtime.application.execution.world_control import (
    OutputEvent,
    OutputPage,
    OutputStream,
    OutputWatermark,
)
from sonder_runtime.application.ports.jobs import JobIdentity, JobRecord, JobStatus
from sonder_runtime.domain.common.errors import Conflict, InvalidInput, NotFound
from sonder_runtime.domain.compute_fabric import WorkloadKind
from sonder_runtime.adapters.execution.process_jobs import SubprocessJobProvider
from sonder_runtime.adapters.extensions.memory_limits import (
    PreparedProcessContainment,
    ProcessContainmentResult,
)
from sonder_runtime.adapters.persistence.sqlite.job_registry import SQLiteDurableJobRegistry
from sonder_runtime.adapters.process_termination import ProcessTreeSupervisor





@pytest.fixture(autouse=True)
def _private_spools(tmp_path, monkeypatch):
    """Keep compute input/artifact spools per test.

    The spools live under the system temp directory; sharing them across runs
    let leftovers from earlier runs trip the spool directory limit.
    """
    import tempfile

    private = tmp_path / "system-temp"
    private.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(private))


def test_stale_input_stages_are_reaped_before_the_spool_limit_is_checked(tmp_path):
    import time

    from sonder_runtime.application.compute_fabric.spool_budget import (
        counted_directories, reap_stale_directories,
    )

    spool = tmp_path / "spool"
    spool.mkdir()
    old = time.time() - 7 * 86400
    for index in range(70):
        stage = spool / f"cf-stale-{index}"
        stage.mkdir()
        os.utime(stage, (old, old))
    fresh = spool / "cf-live"
    fresh.mkdir()

    assert reap_stale_directories(spool, max_age_seconds=2 * 86400) == 70
    assert [path.name for path in counted_directories(spool, max_directories=64)] == ["cf-live"]


@pytest.fixture(autouse=True)
def _isolate_compute_artifact_snapshots(tmp_path: Path, monkeypatch) -> None:
    snapshot_root = tmp_path / ".compute-artifact-snapshots"
    monkeypatch.setattr(
        ComputeJobWorker,
        "_artifact_stage_base",
        staticmethod(lambda: snapshot_root),
    )


def _process_handle_count() -> int:
    if os.name == "nt":
        import ctypes

        count = ctypes.c_ulong()
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        get_current_process = kernel32.GetCurrentProcess
        get_current_process.argtypes = []
        get_current_process.restype = ctypes.c_void_p
        get_handle_count = kernel32.GetProcessHandleCount
        get_handle_count.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
        get_handle_count.restype = ctypes.c_int
        if not get_handle_count(get_current_process(), ctypes.byref(count)):
            raise OSError(ctypes.get_last_error(), "handle count unavailable")
        return int(count.value)
    return len(tuple(Path("/proc/self/fd").iterdir()))


class CapturingProvider:
    def __init__(self) -> None:
        self.request = None
        self.cancelled = None

    def start(self, request):
        self.request = request
        return ProcessJobStart(
            JobRecord(request.identity, status=JobStatus.RUNNING),
            process_id=42,
            process_group_id=42,
        )

    def cancel(self, job_id, reason="cancelled"):
        self.cancelled = (job_id, reason)
        return {"quiescent": True}


class _TestScopeToken:
    """Unit-test containment proof; no claim about the host's systemd state."""

    identity = "test-scope"

    def close(self):
        return None

    def quiesce(self, *, force, exit_grace=0.0):
        return ProcessContainmentResult(True, forced=bool(force))


class _TestScopeLimiter:
    def prepare_process_job(self, job_id, argv, memory_limit_bytes, process_limit):
        return PreparedProcessContainment(
            argv=tuple(argv),
            launch_options={},
            token=_TestScopeToken(),
            metadata=(("test_scope", str(job_id)),),
        )

    def restore_process_job(self, job_id, metadata):
        return _TestScopeToken()

    def apply(self, process, limit_bytes):
        raise AssertionError("scoped jobs must not use fallback memory limiting")


def _entry() -> JobCatalogEntry:
    return JobCatalogEntry(
        entry_id="pytest",
        workload=WorkloadKind.TEST,
        program=sys.executable,
        fixed_args=("-m", "pytest"),
        argument_policy=ArgumentPolicy.RELATIVE_PATHS_AND_TEST_SELECTORS,
        environment_allowlist=frozenset({"PYTEST_ADDOPTS"}),
        workspace_mappings=frozenset({"sonder"}),
        memory_limit_bytes=512 * 1024 * 1024,
    )


def _envelope(**changes) -> RemoteJobEnvelope:
    values = dict(
        controller_job_id="controller-job",
        idempotency_key="idem-1",
        workload=WorkloadKind.TEST,
        catalog_entry_id="pytest",
        workspace_mapping="sonder",
        relative_cwd="tests",
        arguments=("test_api.py",),
        environment=(("PYTEST_ADDOPTS", "-q"),),
        deadline_seconds=60,
        idempotent=True,
    )
    values.update(changes)
    return RemoteJobEnvelope.create(**values)


def test_worker_resolves_catalog_program_and_workspace(tmp_path: Path) -> None:
    provider = CapturingProvider()
    worker = ComputeJobWorker(
        worker_id="worker-1",
        catalog={"pytest": _entry()},
        workspace_mappings={"sonder": tmp_path},
        provider=provider,
    )
    receipt = worker.submit(_envelope())
    assert provider.request.argv == (sys.executable, "-m", "pytest", "test_api.py")
    assert provider.request.cwd == (tmp_path / "tests").resolve()
    assert provider.request.environment == (("PYTEST_ADDOPTS", "-q"),)
    assert provider.request.deadline_seconds == 60
    assert provider.request.memory_limit_bytes == 512 * 1024 * 1024
    assert receipt.worker_id == "worker-1"
    assert receipt.request_sha256 == _envelope().request_sha256
    assert receipt.state == "running"


def test_worker_rejects_unknown_catalog_workspace_and_environment(tmp_path: Path) -> None:
    worker = ComputeJobWorker(
        worker_id="worker-1",
        catalog={"pytest": _entry()},
        workspace_mappings={"sonder": tmp_path},
        provider=CapturingProvider(),
    )
    with pytest.raises(InvalidInput, match="catalog"):
        worker.submit(_envelope(catalog_entry_id="unknown"))
    with pytest.raises(InvalidInput, match="workspace"):
        worker.submit(_envelope(workspace_mapping="other"))
    with pytest.raises(InvalidInput, match="environment"):
        worker.submit(_envelope(environment=(("SECRET", "x"),)))


def test_worker_rejects_unconfigured_options_and_controller_paths(tmp_path: Path) -> None:
    worker = ComputeJobWorker(
        worker_id="worker-1",
        catalog={"pytest": _entry()},
        workspace_mappings={"sonder": tmp_path},
        provider=CapturingProvider(),
    )
    with pytest.raises(InvalidInput, match="option"):
        worker.submit(_envelope(arguments=("--basetemp=C:/Windows/Temp",)))
    with pytest.raises(ValueError, match="workspace"):
        _envelope(arguments=("C:/Windows/Temp",))


def test_worker_accepts_only_explicit_typed_options(tmp_path: Path) -> None:
    entry = replace(
        _entry(),
        allowed_bounded_options=frozenset({"--color"}),
        allowed_relative_path_options=frozenset({"--basetemp"}),
    )
    provider = CapturingProvider()
    worker = ComputeJobWorker(
        worker_id="worker-1",
        catalog={"pytest": entry},
        workspace_mappings={"sonder": tmp_path},
        provider=provider,
    )
    worker.submit(_envelope(arguments=("--color=yes", "--basetemp=.tmp", "test_api.py")))
    assert provider.request.argv[-3:] == (
        "--color=yes", "--basetemp=.tmp", "test_api.py",
    )


def test_worker_rejects_argument_symlink_that_escapes_workspace(tmp_path: Path) -> None:
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    outside.mkdir()
    link = tmp_path / "escape"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"symlinks unavailable: {exc}")
    worker = ComputeJobWorker(
        worker_id="worker-1",
        catalog={"pytest": _entry()},
        workspace_mappings={"sonder": tmp_path},
        provider=CapturingProvider(),
    )
    with pytest.raises(InvalidInput, match="escape"):
        worker.submit(_envelope(relative_cwd=".", arguments=("escape/test_api.py",)))


@pytest.mark.skipif(os.name != "nt", reason="Windows junction regression")
def test_worker_rejects_argument_junction_escape_without_symlink_privilege(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "test_api.py").write_text("pass", encoding="utf-8")
    junction = workspace / "escape"
    created = subprocess.run(
        ["cmd.exe", "/d", "/c", "mklink", "/J", str(junction), str(outside)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert created.returncode == 0, created.stdout + created.stderr
    try:
        worker = ComputeJobWorker(
            worker_id="worker-1",
            catalog={"pytest": _entry()},
            workspace_mappings={"sonder": workspace},
            provider=CapturingProvider(),
        )
        with pytest.raises(InvalidInput, match="escape"):
            worker.submit(_envelope(
                relative_cwd=".",
                arguments=("escape/test_api.py",),
            ))
    finally:
        os.rmdir(junction)


def _bounded_entry() -> JobCatalogEntry:
    return replace(_entry(), entry_id="bounded", argument_policy=ArgumentPolicy.BOUNDED)


def test_worker_contains_bounded_positional_arguments(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    (workspace / "build").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    link = workspace / "escape"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        if os.name != "nt":
            pytest.skip(f"symlinks unavailable: {exc}")
        created = subprocess.run(
            ["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(outside)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert created.returncode == 0, created.stdout + created.stderr
    try:
        provider = CapturingProvider()
        worker = ComputeJobWorker(
            worker_id="worker-1",
            catalog={"bounded": _bounded_entry()},
            workspace_mappings={"sonder": workspace},
            provider=provider,
        )
        for index, argument in enumerate(("escape", "escape/sub")):
            with pytest.raises(InvalidInput, match="escape"):
                worker.submit(_envelope(
                    catalog_entry_id="bounded",
                    idempotency_key=f"idem-escape-{index}",
                    relative_cwd=".",
                    arguments=(argument,),
                ))
        worker.submit(_envelope(catalog_entry_id="bounded", relative_cwd=".",
                                arguments=("build",)))
        assert provider.request.argv[-1] == "build"
    finally:
        if link.is_symlink():
            link.unlink()
        elif link.exists():
            os.rmdir(link)


def test_bounded_catalog_entry_refuses_escaping_positionals_without_the_envelope() -> None:
    entry = _bounded_entry()
    for argument in ("../outside", "/etc/passwd", "C:/Windows", "a/../../b"):
        with pytest.raises(ValueError, match="escape"):
            entry.argv_for((argument,))
    assert entry.argv_for(("build",))[-1] == "build"


def test_worker_idempotency_returns_same_job_and_conflict_rejects(tmp_path: Path) -> None:
    provider = CapturingProvider()
    worker = ComputeJobWorker(
        worker_id="worker-1",
        catalog={"pytest": _entry()},
        workspace_mappings={"sonder": tmp_path},
        provider=provider,
    )
    first = worker.submit(_envelope())
    second = worker.submit(_envelope())
    assert second.remote_job_id == first.remote_job_id
    with pytest.raises(Conflict):
        worker.submit(_envelope(arguments=("different.py",)))


def test_worker_revalidates_envelope_before_returning_cached_receipt(tmp_path: Path) -> None:
    class CountingProvider(CapturingProvider):
        def __init__(self) -> None:
            super().__init__()
            self.starts = 0

        def start(self, request):
            self.starts += 1
            return super().start(request)

    provider = CountingProvider()
    worker = ComputeJobWorker(
        worker_id="worker-1",
        catalog={"pytest": _entry()},
        workspace_mappings={"sonder": tmp_path},
        provider=provider,
    )
    original = _envelope()
    first = worker.submit(original)
    assert worker.submit(_envelope()) is first
    assert provider.starts == 1
    altered = _envelope()
    # Keep the admitted digest/key while changing the canonical request.
    object.__setattr__(altered, "arguments", ("different.py",))
    assert altered.request_sha256 == first.request_sha256
    assert altered.idempotency_key == first.idempotency_key
    with pytest.raises(InvalidInput, match="digest"):
        worker.submit(altered)
    assert worker.submit(_envelope()) is first
    assert provider.starts == 1


def test_worker_revalidates_digest_even_if_constructed_unsafely(tmp_path: Path) -> None:
    worker = ComputeJobWorker(
        worker_id="worker-1",
        catalog={"pytest": _entry()},
        workspace_mappings={"sonder": tmp_path},
        provider=CapturingProvider(),
    )
    envelope = _envelope()
    object.__setattr__(envelope, "request_sha256", "0" * 64)
    with pytest.raises(InvalidInput, match="digest"):
        worker.submit(envelope)


def test_worker_verifies_digest_bound_inputs_before_launch(tmp_path: Path) -> None:
    import hashlib

    tests = tmp_path / "tests"
    tests.mkdir()
    payload = tests / "input.bin"
    payload.write_bytes(b"abc")
    provider = CapturingProvider()
    worker = ComputeJobWorker(
        worker_id="worker-1",
        catalog={"pytest": _entry()},
        workspace_mappings={"sonder": tmp_path},
        provider=provider,
    )
    digest = hashlib.sha256(b"abc").hexdigest()
    worker.submit(_envelope(
        arguments=("input.bin",),
        input_artifacts=(DigestBoundInput("input.bin", 3, digest),),
    ))
    assert provider.request is not None
    staged = Path(provider.request.argv[-1])
    assert staged.is_absolute()
    assert staged.read_bytes() == b"abc"
    payload.write_bytes(b"mutated")
    assert staged.read_bytes() == b"abc"

    with pytest.raises(InvalidInput, match="digest"):
        worker.submit(_envelope(
            idempotency_key="idem-bad-input",
            arguments=("input.bin",),
            input_artifacts=(DigestBoundInput("input.bin", 3, "0" * 64),),
        ))


def test_worker_rejects_staging_over_configured_disk_budget_before_copy(
    tmp_path: Path,
) -> None:
    import hashlib

    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "input.bin").write_bytes(b"abc")
    provider = CapturingProvider()
    worker = ComputeJobWorker(
        worker_id="worker-1",
        catalog={"pytest": _entry()},
        workspace_mappings={"sonder": tmp_path},
        provider=provider,
        max_input_staging_bytes=2,
    )
    with pytest.raises(InvalidInput, match="staging.*limit"):
        worker.submit(_envelope(
            arguments=("input.bin",),
            input_artifacts=(DigestBoundInput(
                "input.bin", 3, hashlib.sha256(b"abc").hexdigest(),
            ),),
        ))
    assert provider.request is None


def test_worker_rejects_staging_when_temp_volume_lacks_headroom(
    tmp_path: Path, monkeypatch,
) -> None:
    import hashlib
    from types import SimpleNamespace

    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "input.bin").write_bytes(b"abc")
    provider = CapturingProvider()
    worker = ComputeJobWorker(
        worker_id="worker-1", catalog={"pytest": _entry()},
        workspace_mappings={"sonder": tmp_path}, provider=provider,
    )
    monkeypatch.setattr(
        jobs_module.shutil, "disk_usage",
        lambda _path: SimpleNamespace(free=3),
    )
    with pytest.raises(InvalidInput, match="staging.*space"):
        worker.submit(_envelope(
            arguments=("input.bin",),
            input_artifacts=(DigestBoundInput(
                "input.bin", 3, hashlib.sha256(b"abc").hexdigest(),
            ),),
        ))
    assert provider.request is None


def test_worker_counts_existing_input_stages_against_aggregate_limit(
    tmp_path: Path, monkeypatch,
) -> None:
    import hashlib

    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "input.bin").write_bytes(b"abc")
    stage_root = tmp_path / "stages"
    with PrivateDirectoryAnchor.open_base(stage_root):
        pass
    monkeypatch.setattr(
        ComputeJobWorker, "_input_stage_base", staticmethod(lambda: stage_root),
    )
    worker = ComputeJobWorker(
        worker_id="worker-1", catalog={"pytest": _entry()},
        workspace_mappings={"sonder": tmp_path}, provider=CapturingProvider(),
        max_input_staging_bytes=3, max_input_spool_bytes=5,
    )
    input_artifacts = (DigestBoundInput(
        "input.bin", 3, hashlib.sha256(b"abc").hexdigest(),
    ),)
    worker.submit(_envelope(arguments=("input.bin",), input_artifacts=input_artifacts))
    with pytest.raises(InvalidInput, match="staging.*aggregate"):
        worker.submit(_envelope(
            idempotency_key="idem-second", arguments=("input.bin",),
            input_artifacts=input_artifacts,
        ))


def test_worker_rejects_linked_input_spool_before_reaping(tmp_path: Path) -> None:
    import hashlib
    import tempfile
    import time

    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "input.bin").write_bytes(b"abc")
    outside = tmp_path / "outside"
    stale = outside / "unrelated"
    stale.mkdir(parents=True)
    sentinel = stale / "keep.txt"
    sentinel.write_text("keep", encoding="utf-8")
    old = time.time() - 7 * 86400
    os.utime(stale, (old, old))
    spool = Path(tempfile.gettempdir()) / "sonder-compute-inputs"
    if os.name == "nt":
        completed = subprocess.run(
            ["cmd.exe", "/d", "/c", "mklink", "/J", str(spool), str(outside)],
            capture_output=True, text=True, check=False,
        )
        if completed.returncode != 0:
            pytest.skip(f"directory junction unavailable: {completed.stderr}")
    else:
        spool.symlink_to(outside, target_is_directory=True)

    provider = CapturingProvider()
    worker = ComputeJobWorker(
        worker_id="worker-1", catalog={"pytest": _entry()},
        workspace_mappings={"sonder": tmp_path}, provider=provider,
        min_disk_headroom_bytes=1,
    )
    try:
        with pytest.raises(InvalidInput, match="input spool|input staging"):
            worker.submit(_envelope(
                arguments=("input.bin",),
                input_artifacts=(DigestBoundInput(
                    "input.bin", 3, hashlib.sha256(b"abc").hexdigest(),
                ),),
            ))
        assert sentinel.read_text(encoding="utf-8") == "keep"
        assert provider.request is None
    finally:
        if os.name == "nt":
            os.rmdir(spool)
        else:
            spool.unlink()


def test_terminal_input_stage_is_released_when_artifact_collection_fails(
    tmp_path: Path, monkeypatch,
) -> None:
    import hashlib

    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "input.bin").write_bytes(b"abc")
    stage_root = tmp_path / "stages"
    with PrivateDirectoryAnchor.open_base(stage_root):
        pass
    monkeypatch.setattr(
        ComputeJobWorker, "_input_stage_base", staticmethod(lambda: stage_root),
    )

    class CompletedProvider(CapturingProvider):
        def wait(self, job_id, *, timeout=None):
            return ProcessJobWait(
                JobRecord(JobIdentity(job_id, "compute-test", "controller-job", "idem-1"),
                          status=JobStatus.SUCCEEDED),
                exit_code=0,
            )

    worker = ComputeJobWorker(
        worker_id="worker-1", catalog={"pytest": _entry()},
        workspace_mappings={"sonder": tmp_path}, provider=CompletedProvider(),
    )
    started = worker.submit(_envelope(
        arguments=("input.bin",),
        input_artifacts=(DigestBoundInput(
            "input.bin", 3, hashlib.sha256(b"abc").hexdigest(),
        ),),
    ))
    assert any(stage_root.iterdir())
    monkeypatch.setattr(worker, "_collect_artifacts", lambda _receipt: (_ for _ in ()).throw(
        InvalidInput("artifact collection failed")
    ))
    receipt = worker.status(started.remote_job_id)
    assert receipt.state == "succeeded"
    assert receipt.artifact_error == "artifact collection failed"
    assert not any(path.is_dir() for path in stage_root.iterdir())


def test_worker_rejects_opened_digest_input_outside_workspace(
    tmp_path: Path, monkeypatch,
) -> None:
    import hashlib

    tests = tmp_path / "tests"
    tests.mkdir()
    payload = tests / "input.bin"
    payload.write_bytes(b"inside")
    outside = tmp_path.parent / f"{tmp_path.name}-outside.bin"
    outside.write_bytes(b"abc")
    original_open_regular = jobs_module._open_regular_file

    def swapped_open(path, refuse):
        return original_open_regular(outside if path == payload else path, refuse)

    monkeypatch.setattr(jobs_module, "_open_regular_file", swapped_open)
    worker = ComputeJobWorker(
        worker_id="worker-1",
        catalog={"pytest": _entry()},
        workspace_mappings={"sonder": tmp_path},
        provider=CapturingProvider(),
    )

    with pytest.raises(InvalidInput, match="outside|escape"):
        worker.submit(_envelope(
            arguments=("input.bin",),
            input_artifacts=(DigestBoundInput(
                "input.bin", 3, hashlib.sha256(b"abc").hexdigest(),
            ),),
        ))


def test_worker_rejects_digest_input_not_consumed_by_catalog_argv(tmp_path: Path) -> None:
    import hashlib

    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "input.bin").write_bytes(b"abc")
    worker = ComputeJobWorker(
        worker_id="worker-1",
        catalog={"pytest": _entry()},
        workspace_mappings={"sonder": tmp_path},
        provider=CapturingProvider(),
    )
    with pytest.raises(InvalidInput, match="explicit catalog argument"):
        worker.submit(_envelope(
            input_artifacts=(DigestBoundInput(
                "input.bin", 3, hashlib.sha256(b"abc").hexdigest()
            ),),
        ))


def test_concurrent_identical_submissions_launch_exactly_once(tmp_path: Path) -> None:
    import time

    class SlowProvider(CapturingProvider):
        def __init__(self) -> None:
            super().__init__()
            self.starts = 0

        def start(self, request):
            self.starts += 1
            time.sleep(0.05)
            return super().start(request)

    (tmp_path / "tests").mkdir()
    provider = SlowProvider()
    worker = ComputeJobWorker(
        worker_id="worker-1",
        catalog={"pytest": _entry()},
        workspace_mappings={"sonder": tmp_path},
        provider=provider,
    )
    envelope = _envelope()
    with ThreadPoolExecutor(max_workers=2) as executor:
        receipts = tuple(executor.map(lambda _index: worker.submit(envelope), range(2)))

    assert provider.starts == 1
    assert receipts[0] == receipts[1]


def test_failed_launch_is_immediately_discoverable_by_idempotency(tmp_path: Path) -> None:
    class Cleanup:
        def cleanup(self, _request):
            raise AssertionError("no process was launched")

    def fail_launch(_argv, **_kwargs):
        raise RuntimeError("launcher unavailable")

    (tmp_path / "tests").mkdir()
    provider = SubprocessJobProvider(
        SQLiteDurableJobRegistry(tmp_path / "launch-failure.db"),
        process_cleanup=Cleanup(),
        launcher=fail_launch,
        platform_name=os.name,
        memory_limiter=_TestScopeLimiter(),
    )
    worker = ComputeJobWorker(
        worker_id="worker-1",
        catalog={"pytest": _entry()},
        workspace_mappings={"sonder": tmp_path},
        provider=provider,
    )
    envelope = _envelope()

    with pytest.raises(RuntimeError, match="launcher unavailable"):
        worker.submit(envelope)

    failed = worker.by_idempotency(envelope.idempotency_key)
    assert failed is not None
    assert failed.state == "failed"
    assert failed.request_sha256 == envelope.request_sha256
    assert worker.status(failed.remote_job_id) == failed
    assert worker.submit(envelope) == failed


def test_incomplete_launch_cleanup_is_discoverable_by_idempotency(tmp_path: Path) -> None:
    class IncompleteLaunchProvider:
        def start(self, _request):
            raise RuntimeError("launch cleanup incomplete")

        def poll(self, job_id):
            return JobRecord(
                JobIdentity(job_id, "compute-test", "controller-job", "idem-1"),
                status=JobStatus.CANCELLATION_REQUESTED,
                error="scope still populated",
            )

    (tmp_path / "tests").mkdir()
    worker = ComputeJobWorker(
        worker_id="worker-1",
        catalog={"pytest": _entry()},
        workspace_mappings={"sonder": tmp_path},
        provider=IncompleteLaunchProvider(),
    )
    envelope = _envelope()

    with pytest.raises(RuntimeError, match="cleanup incomplete"):
        worker.submit(envelope)

    receipt = worker.by_idempotency(envelope.idempotency_key)
    assert receipt is not None
    assert receipt.state == "cancellation_requested"
    assert worker.status(receipt.remote_job_id) == receipt
    assert worker.submit(envelope) == receipt


def test_worker_status_refreshes_terminal_state_and_cancel_reports_cleanup_truth(
    tmp_path: Path,
) -> None:
    class CompletedProvider(CapturingProvider):
        def wait(self, job_id, *, timeout=None):
            assert timeout == 0
            return ProcessJobWait(
                JobRecord(
                    JobIdentity(
                        job_id,
                        kind="compute-test",
                        operation_id="controller-job",
                        idempotency_key="idem-1",
                    ),
                    status=JobStatus.SUCCEEDED,
                ),
                exit_code=0,
            )

    provider = CompletedProvider()
    worker = ComputeJobWorker(
        worker_id="worker-1",
        catalog={"pytest": _entry()},
        workspace_mappings={"sonder": tmp_path},
        provider=provider,
    )
    started = worker.submit(_envelope())
    assert worker.status(started.remote_job_id).state == "succeeded"
    assert worker.cancel(started.remote_job_id, reason="done").state == "succeeded"


def test_worker_status_projects_bounded_output_preview_and_watermark(
    tmp_path: Path,
) -> None:
    class OutputProvider(CapturingProvider):
        def wait(self, job_id, *, timeout=None):
            return ProcessJobWait(
                JobRecord(
                    JobIdentity(
                        job_id,
                        kind="compute-test",
                        operation_id="controller-job",
                        idempotency_key="idem-1",
                    ),
                    status=JobStatus.FAILED,
                ),
                exit_code=1,
            )

        def stream(self, job_id, *, max_events, max_bytes):
            assert max_events == 32
            assert max_bytes == 16 * 1024
            return OutputPage(
                (
                    OutputEvent(
                        OutputWatermark(7),
                        OutputStream.STDERR,
                        "compile failed\n",
                    ),
                ),
                OutputWatermark(7),
                has_more=True,
            )

    (tmp_path / "tests").mkdir()
    worker = ComputeJobWorker(
        worker_id="worker-1",
        catalog={"pytest": _entry()},
        workspace_mappings={"sonder": tmp_path},
        provider=OutputProvider(),
    )
    receipt = worker.status(worker.submit(_envelope()).remote_job_id)
    assert receipt.output_preview == "compile failed\n"
    assert receipt.output_watermark == 7
    assert receipt.output_truncated is True


def test_worker_emits_verified_receipts_for_catalog_artifacts(tmp_path: Path) -> None:
    import hashlib

    tests = tmp_path / "tests"
    tests.mkdir()
    report = tests / "report.json"
    report.write_bytes(b'{"ok":true}')

    class CompletedProvider(CapturingProvider):
        def wait(self, job_id, *, timeout=None):
            return ProcessJobWait(
                JobRecord(
                    JobIdentity(
                        job_id,
                        kind="compute-test",
                        operation_id="controller-job",
                        idempotency_key="idem-1",
                    ),
                    status=JobStatus.SUCCEEDED,
                ),
                exit_code=0,
            )

    worker = ComputeJobWorker(
        worker_id="worker-1",
        catalog={"pytest": replace(_entry(), artifact_paths=("report.json",))},
        workspace_mappings={"sonder": tmp_path},
        provider=CompletedProvider(),
    )
    started = worker.submit(_envelope())
    completed = worker.status(started.remote_job_id)
    assert completed.artifacts[0].name == "report.json"
    assert completed.artifacts[0].size_bytes == len(b'{"ok":true}')
    assert completed.artifacts[0].sha256 == hashlib.sha256(b'{"ok":true}').hexdigest()
    payload = worker.read_artifact(started.remote_job_id, "report.json")
    assert payload.content == b'{"ok":true}'

    report.write_bytes(b'{"ok":false}')
    assert worker.read_artifact(
        started.remote_job_id, "report.json"
    ).content == b'{"ok":true}'

    report.write_bytes(b"x" * (1024 * 1024))
    assert worker.read_artifact(
        started.remote_job_id, "report.json", max_bytes=1024
    ).content == b'{"ok":true}'


def test_artifact_spool_quota_preserves_first_receipt_and_denies_next(
    tmp_path: Path,
) -> None:
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "report.json").write_bytes(b"abcdefgh")

    class CompletedProvider(CapturingProvider):
        def wait(self, job_id, *, timeout=None):
            return ProcessJobWait(
                JobRecord(JobIdentity(job_id, "compute-test", "controller-job", "idem-1"),
                          status=JobStatus.SUCCEEDED),
                exit_code=0,
            )

    worker = ComputeJobWorker(
        worker_id="worker-1",
        catalog={"pytest": replace(_entry(), artifact_paths=("report.json",))},
        workspace_mappings={"sonder": tmp_path},
        provider=CompletedProvider(),
        max_artifact_spool_bytes=8,
    )
    first = worker.submit(_envelope())
    assert worker.status(first.remote_job_id).artifacts[0].size_bytes == 8
    second = worker.submit(_envelope(idempotency_key="idem-2"))
    degraded = worker.status(second.remote_job_id)
    assert degraded.state == "succeeded"
    assert re.search("artifact spool.*limit", degraded.artifact_error)
    assert worker.read_artifact(first.remote_job_id, "report.json").content == b"abcdefgh"


def test_artifact_quota_retry_discards_partial_snapshots(tmp_path: Path) -> None:
    import hashlib

    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "first.json").write_bytes(b"abcd")
    (tests / "second.json").write_bytes(b"efgh")

    class CompletedProvider(CapturingProvider):
        def wait(self, job_id, *, timeout=None):
            return ProcessJobWait(
                JobRecord(JobIdentity(job_id, "compute-test", "controller-job", "idem-1"),
                          status=JobStatus.SUCCEEDED),
                exit_code=0,
            )

    worker = ComputeJobWorker(
        worker_id="worker-1",
        catalog={"pytest": replace(
            _entry(), artifact_paths=("first.json", "second.json"),
        )},
        workspace_mappings={"sonder": tmp_path},
        provider=CompletedProvider(),
        max_artifact_spool_bytes=6,
        min_disk_headroom_bytes=1,
    )
    started = worker.submit(_envelope())
    degraded = worker.status(started.remote_job_id)
    assert degraded.state == "succeeded"
    assert re.search("artifact.*limit", degraded.artifact_error)
    stage = worker._artifact_root.path / hashlib.sha256(
        started.remote_job_id.encode("utf-8")
    ).hexdigest()
    assert not (stage / worker._artifact_snapshot_name(
        started.request_sha256, "first.json",
    )).exists()

    worker._max_artifact_spool_bytes = 8
    completed = worker.status(started.remote_job_id)
    assert [artifact.name for artifact in completed.artifacts] == [
        "first.json", "second.json",
    ]
    assert worker.read_artifact(started.remote_job_id, "first.json").content == b"abcd"
    assert worker.read_artifact(started.remote_job_id, "second.json").content == b"efgh"


def test_artifact_spool_reclaims_expired_receipt_with_snapshot(
    tmp_path: Path,
) -> None:
    import hashlib

    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "report.json").write_bytes(b"abcdefgh")

    class CompletedProvider(CapturingProvider):
        def wait(self, job_id, *, timeout=None):
            return ProcessJobWait(
                JobRecord(JobIdentity(job_id, "compute-test", "controller-job", "idem-1"),
                          status=JobStatus.SUCCEEDED),
                exit_code=0,
            )

    worker = ComputeJobWorker(
        worker_id="worker-1",
        catalog={"pytest": replace(_entry(), artifact_paths=("report.json",))},
        workspace_mappings={"sonder": tmp_path}, provider=CompletedProvider(),
        max_artifact_spool_bytes=8, artifact_retention_seconds=1,
    )
    first = worker.submit(_envelope())
    worker.status(first.remote_job_id)
    first_stage = worker._artifact_root.path / hashlib.sha256(
        first.remote_job_id.encode("utf-8")
    ).hexdigest()
    os.utime(first_stage / "receipt.json", (0, 0))
    second = worker.submit(_envelope(idempotency_key="idem-2"))
    assert worker.status(second.remote_job_id).artifacts[0].size_bytes == 8
    assert not first_stage.exists()
    with pytest.raises(NotFound, match="unavailable"):
        worker.read_artifact(first.remote_job_id, "report.json")
    assert not first_stage.exists()


def test_worker_rejects_preexisting_linked_artifact_spool(tmp_path: Path) -> None:
    snapshot_root = tmp_path / ".compute-artifact-snapshots"
    outside = tmp_path / "outside-snapshots"
    outside.mkdir()
    linked = False
    try:
        if os.name == "nt":
            completed = subprocess.run(
                ["cmd.exe", "/d", "/c", "mklink", "/J", str(snapshot_root), str(outside)],
                capture_output=True,
                text=True,
                check=False,
            )
            if completed.returncode != 0:
                pytest.skip(f"directory junction unavailable: {completed.stderr}")
        else:
            snapshot_root.symlink_to(outside, target_is_directory=True)
        linked = True

        with pytest.raises(InvalidInput, match="symlink|junction|reparse|private"):
            ComputeJobWorker(
                worker_id="worker-1",
                catalog={"pytest": _entry()},
                workspace_mappings={"sonder": tmp_path},
                provider=CapturingProvider(),
            )
    finally:
        if linked:
            if os.name == "nt":
                os.rmdir(snapshot_root)
            else:
                snapshot_root.unlink()


@pytest.mark.skipif(os.name != "nt", reason="Windows ACL regression")
def test_worker_rejects_permissive_preexisting_artifact_spool(tmp_path: Path) -> None:
    snapshot_root = tmp_path / ".compute-artifact-snapshots"
    snapshot_root.mkdir()
    completed = subprocess.run(
        [
            "icacls.exe",
            str(snapshot_root),
            "/inheritance:r",
            "/grant:r",
            "*S-1-1-0:(OI)(CI)F",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        pytest.skip(f"could not construct permissive ACL fixture: {completed.stderr}")

    with pytest.raises(InvalidInput, match="private|permission|owner"):
        ComputeJobWorker(
            worker_id="worker-1",
            catalog={"pytest": _entry()},
            workspace_mappings={"sonder": tmp_path},
            provider=CapturingProvider(),
        )


@pytest.mark.skipif(os.name != "nt", reason="Windows ACL regression")
@pytest.mark.parametrize(
    "grants",
    [
        ("owner-inheritable",),
        ("owner-direct", "system-direct"),
    ],
)
def test_worker_rejects_artifact_spool_without_full_inheritable_system_acl(
    tmp_path: Path,
    grants: tuple[str, ...],
) -> None:
    snapshot_root = tmp_path / ".compute-artifact-snapshots"
    snapshot_root.mkdir()
    owner_sid = artifact_spool_module._windows_current_user_sid_string()
    access = {
        "owner-inheritable": f"*{owner_sid}:(OI)(CI)F",
        "owner-direct": f"*{owner_sid}:F",
        "system-direct": "*S-1-5-18:F",
    }
    completed = subprocess.run(
        [
            "icacls.exe",
            str(snapshot_root),
            "/inheritance:r",
            "/grant:r",
            *(access[name] for name in grants),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        pytest.skip(f"could not construct private ACL fixture: {completed.stderr}")

    with pytest.raises(InvalidInput, match="private|permission|owner|ACL"):
        ComputeJobWorker(
            worker_id="worker-1",
            catalog={"pytest": _entry()},
            workspace_mappings={"sonder": tmp_path},
            provider=CapturingProvider(),
        )


def test_artifact_open_identity_failure_does_not_leak_descriptor(
    tmp_path: Path,
    monkeypatch,
) -> None:
    anchor = PrivateDirectoryAnchor.open_base(tmp_path / "snapshots")
    try:
        anchor.write_json_once("receipt.json", {"ok": True})
        monkeypatch.setattr(
            artifact_spool_module,
            "_opened_fd_path",
            lambda _fd: (_ for _ in ()).throw(OSError("identity unavailable")),
        )
        before = _process_handle_count()
        for _ in range(20):
            with pytest.raises(OSError, match="identity unavailable"):
                anchor.open_read("receipt.json")
        after = _process_handle_count()
    finally:
        anchor.close()

    assert after - before <= 2


@pytest.mark.skipif(os.name != "nt", reason="Windows temporary handle regression")
def test_artifact_temporary_identity_failure_does_not_leak_descriptor(
    tmp_path: Path,
    monkeypatch,
) -> None:
    anchor = PrivateDirectoryAnchor.open_base(tmp_path / "snapshots")
    try:
        monkeypatch.setattr(
            artifact_spool_module,
            "_opened_fd_path",
            lambda _fd: (_ for _ in ()).throw(OSError("identity unavailable")),
        )
        before = _process_handle_count()
        for _ in range(20):
            with pytest.raises(OSError, match="identity unavailable"):
                anchor.create_temporary()
        after = _process_handle_count()
    finally:
        anchor.close()

    assert after - before <= 2


def test_concurrent_terminal_status_publishes_one_artifact_snapshot(
    tmp_path: Path,
    monkeypatch,
) -> None:
    import hashlib

    tests = tmp_path / "tests"
    tests.mkdir()
    report = tests / "report.json"
    report.write_bytes(b'{"source":"original"}')
    source_a = tests / "source-a.json"
    source_b = tests / "source-b.json"
    source_a.write_bytes(b'{"source":"a"}')
    source_b.write_bytes(b'{"source":"b"}')

    class CompletedProvider(CapturingProvider):
        def wait(self, job_id, *, timeout=None):
            return ProcessJobWait(
                JobRecord(
                    JobIdentity(job_id, "compute-test", "controller-job", "idem-1"),
                    status=JobStatus.SUCCEEDED,
                ),
                exit_code=0,
            )

    worker = ComputeJobWorker(
        worker_id="worker-1",
        catalog={"pytest": replace(_entry(), artifact_paths=("report.json",))},
        workspace_mappings={"sonder": tmp_path},
        provider=CompletedProvider(),
    )
    started = worker.submit(_envelope())
    original_open = jobs_module._open_regular_file
    first_opened = Event()
    second_opened = Event()
    release_first = Event()
    counter_lock = Lock()
    calls = 0

    def competing_open(path, refuse):
        nonlocal calls
        if path != report:
            return original_open(path, refuse)
        with counter_lock:
            calls += 1
            call = calls
        if call == 1:
            first_opened.set()
            release_first.wait(timeout=5)
            return original_open(source_a, refuse)
        second_opened.set()
        return original_open(source_b, refuse)

    monkeypatch.setattr(jobs_module, "_open_regular_file", competing_open)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(worker.status, started.remote_job_id)
            assert first_opened.wait(timeout=5)
            second = pool.submit(worker.status, started.remote_job_id)
            second_opened.wait(timeout=0.5)
            release_first.set()
            receipts = (first.result(timeout=5), second.result(timeout=5))
    finally:
        release_first.set()

    assert receipts[0].artifacts == receipts[1].artifacts
    payload = worker.read_artifact(started.remote_job_id, "report.json").content
    assert hashlib.sha256(payload).hexdigest() == receipts[0].artifacts[0].sha256


def test_snapshot_manifest_rejects_reuse_by_a_different_request(tmp_path: Path) -> None:
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "report.json").write_bytes(b'{"request":"first"}')

    class CompletedProvider(CapturingProvider):
        def wait(self, job_id, *, timeout=None):
            return ProcessJobWait(
                JobRecord(
                    JobIdentity(job_id, "compute-test", "controller-job", "idem-1"),
                    status=JobStatus.SUCCEEDED,
                ),
                exit_code=0,
            )

    catalog = {"pytest": replace(_entry(), artifact_paths=("report.json",))}
    first_worker = ComputeJobWorker(
        worker_id="worker-1",
        catalog=catalog,
        workspace_mappings={"sonder": tmp_path},
        provider=CompletedProvider(),
    )
    first = first_worker.submit(_envelope())
    first_worker.status(first.remote_job_id)

    second_worker = ComputeJobWorker(
        worker_id="worker-1",
        catalog=catalog,
        workspace_mappings={"sonder": tmp_path},
        provider=CompletedProvider(),
    )
    second = second_worker.submit(_envelope(arguments=("different-test.py",)))
    assert second.remote_job_id == first.remote_job_id
    assert second.request_sha256 != first.request_sha256

    with pytest.raises(Conflict, match="request"):
        second_worker.status(second.remote_job_id)


def test_completed_artifact_jobs_do_not_retain_one_os_handle_per_job(tmp_path: Path) -> None:
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "report.json").write_bytes(b'{"ok":true}')

    class CompletedProvider(CapturingProvider):
        def wait(self, job_id, *, timeout=None):
            return ProcessJobWait(
                JobRecord(
                    JobIdentity(job_id, "compute-test", "controller-job", "idem-result"),
                    status=JobStatus.SUCCEEDED,
                ),
                exit_code=0,
            )

    worker = ComputeJobWorker(
        worker_id="worker-1",
        catalog={"pytest": replace(_entry(), artifact_paths=("report.json",))},
        workspace_mappings={"sonder": tmp_path},
        provider=CompletedProvider(),
    )
    before = _process_handle_count()
    for index in range(80):
        started = worker.submit(_envelope(idempotency_key=f"idem-handle-{index}"))
        worker.status(started.remote_job_id)
    after = _process_handle_count()

    assert after - before <= 16


def test_artifact_manifest_reopens_at_the_catalog_cardinality_limit(tmp_path: Path) -> None:
    tests = tmp_path / "tests"
    tests.mkdir()
    artifact_names = tuple(f"report-{index:03}.json" for index in range(129))
    for name in artifact_names:
        (tests / name).write_bytes(b"{}")

    class CompletedProvider(CapturingProvider):
        def wait(self, job_id, *, timeout=None):
            return ProcessJobWait(
                JobRecord(
                    JobIdentity(job_id, "compute-test", "controller-job", "idem-1"),
                    status=JobStatus.SUCCEEDED,
                ),
                exit_code=0,
            )

    catalog = {"pytest": replace(_entry(), artifact_paths=artifact_names)}
    first_worker = ComputeJobWorker(
        worker_id="worker-1",
        catalog=catalog,
        workspace_mappings={"sonder": tmp_path},
        provider=CompletedProvider(),
    )
    first = first_worker.submit(_envelope())
    assert len(first_worker.status(first.remote_job_id).artifacts) == 129

    second_worker = ComputeJobWorker(
        worker_id="worker-1",
        catalog=catalog,
        workspace_mappings={"sonder": tmp_path},
        provider=CompletedProvider(),
    )
    second = second_worker.submit(_envelope())
    assert len(second_worker.status(second.remote_job_id).artifacts) == 129


def test_worker_rejects_artifact_handle_opened_outside_workspace_after_path_race(
    tmp_path: Path,
    monkeypatch,
) -> None:
    workspace = tmp_path / "workspace"
    tests = workspace / "tests"
    tests.mkdir(parents=True)
    report = tests / "report.json"
    report.write_bytes(b'{"inside":true}')
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_report = outside / "report.json"
    outside_report.write_bytes(b'{"secret":true}')

    class CompletedProvider(CapturingProvider):
        def wait(self, job_id, *, timeout=None):
            return ProcessJobWait(
                JobRecord(
                    JobIdentity(job_id, "compute-test", "controller-job", "idem-1"),
                    status=JobStatus.SUCCEEDED,
                ),
                exit_code=0,
            )

    worker = ComputeJobWorker(
        worker_id="worker-1",
        catalog={"pytest": replace(_entry(), artifact_paths=("report.json",))},
        workspace_mappings={"sonder": workspace},
        provider=CompletedProvider(),
    )
    started = worker.submit(_envelope())
    original_open = Path.open
    original_stat = Path.stat

    def raced_open(path, *args, **kwargs):
        if path == report:
            return original_open(outside_report, *args, **kwargs)
        return original_open(path, *args, **kwargs)

    def raced_stat(path, *args, **kwargs):
        if path == report:
            return original_stat(outside_report, *args, **kwargs)
        return original_stat(path, *args, **kwargs)

    original_open_regular = jobs_module._open_regular_file

    def raced_open_regular(path, refuse):
        return original_open_regular(outside_report if path == report else path, refuse)

    monkeypatch.setattr(Path, "open", raced_open)
    monkeypatch.setattr(Path, "stat", raced_stat)
    monkeypatch.setattr(jobs_module, "_open_regular_file", raced_open_regular)

    degraded = worker.status(started.remote_job_id)
    assert degraded.state == "succeeded"
    assert re.search("workspace", degraded.artifact_error)
    assert degraded.artifacts == ()


def _completed_provider() -> CapturingProvider:
    class CompletedProvider(CapturingProvider):
        def wait(self, job_id, *, timeout=None):
            return ProcessJobWait(
                JobRecord(
                    JobIdentity(job_id, "compute-test", "controller-job", "idem-1"),
                    status=JobStatus.SUCCEEDED,
                ),
                exit_code=0,
            )

    return CompletedProvider()


def _call_with_fifo_watchdog(fifo: Path, call):
    """Run ``call`` in a thread; fail (and release the reader) if it blocks."""
    import threading

    outcome: dict[str, BaseException | object] = {}

    def run() -> None:
        try:
            outcome["value"] = call()
        except BaseException as exc:  # noqa: BLE001 - reported to the test thread
            outcome["error"] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(10)
    if thread.is_alive():
        # Opening the write side unblocks a reader stuck in open(2).
        writer = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
        os.close(writer)
        thread.join(10)
        pytest.fail("opening the FIFO blocked the worker")
    if "error" in outcome:
        raise outcome["error"]  # type: ignore[misc]
    return outcome.get("value")


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFOs are POSIX-only")
def test_worker_refuses_a_fifo_artifact_without_blocking(tmp_path: Path) -> None:
    tests = tmp_path / "tests"
    tests.mkdir()
    fifo = tests / "report.json"
    os.mkfifo(fifo)
    worker = ComputeJobWorker(
        worker_id="worker-1",
        catalog={"pytest": replace(_entry(), artifact_paths=("report.json",))},
        workspace_mappings={"sonder": tmp_path},
        provider=_completed_provider(),
    )
    started = worker.submit(_envelope())

    # A terminal job keeps its state; the refused FIFO is reported, not raised.
    degraded = _call_with_fifo_watchdog(fifo, lambda: worker.status(started.remote_job_id))
    assert degraded.state == "succeeded"
    assert re.search("regular file", degraded.artifact_error)
    assert degraded.artifacts == ()


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFOs are POSIX-only")
def test_worker_refuses_a_fifo_input_artifact_without_blocking(tmp_path: Path) -> None:
    tests = tmp_path / "tests"
    tests.mkdir()
    fifo = tests / "input.bin"
    os.mkfifo(fifo)
    worker = ComputeJobWorker(
        worker_id="worker-1",
        catalog={"pytest": _entry()},
        workspace_mappings={"sonder": tmp_path},
        provider=CapturingProvider(),
    )

    with pytest.raises(InvalidInput, match="regular file"):
        _call_with_fifo_watchdog(fifo, lambda: worker.submit(_envelope(
            arguments=("input.bin",),
            input_artifacts=(DigestBoundInput("input.bin", 3, "0" * 64),),
        )))


def test_worker_refuses_artifact_larger_than_transport_limit(tmp_path: Path) -> None:
    tests = tmp_path / "tests"
    tests.mkdir()
    report = tests / "report.bin"
    with report.open("wb") as stream:
        stream.truncate(MAX_COMPUTE_ARTIFACT_BYTES + 1)

    class CompletedProvider(CapturingProvider):
        def wait(self, job_id, *, timeout=None):
            return ProcessJobWait(
                JobRecord(
                    JobIdentity(job_id, "compute-test", "controller-job", "idem-1"),
                    status=JobStatus.SUCCEEDED,
                ),
                exit_code=0,
            )

    worker = ComputeJobWorker(
        worker_id="worker-1",
        catalog={"pytest": replace(_entry(), artifact_paths=("report.bin",))},
        workspace_mappings={"sonder": tmp_path},
        provider=CompletedProvider(),
    )
    started = worker.submit(_envelope())

    degraded = worker.status(started.remote_job_id)
    assert degraded.state == "succeeded"
    assert re.search("transport limit", degraded.artifact_error)


def test_worker_never_publishes_digest_from_mutating_artifact(
    tmp_path: Path,
    monkeypatch,
) -> None:
    tests = tmp_path / "tests"
    tests.mkdir()
    report = tests / "report.bin"
    report.write_bytes(b"a" * (2 * 1024 * 1024))

    class CompletedProvider(CapturingProvider):
        def wait(self, job_id, *, timeout=None):
            return ProcessJobWait(
                JobRecord(
                    JobIdentity(job_id, "compute-test", "controller-job", "idem-1"),
                    status=JobStatus.SUCCEEDED,
                ),
                exit_code=0,
            )

    worker = ComputeJobWorker(
        worker_id="worker-1",
        catalog={"pytest": replace(_entry(), artifact_paths=("report.bin",))},
        workspace_mappings={"sonder": tmp_path},
        provider=CompletedProvider(),
    )
    started = worker.submit(_envelope())
    original_sha256 = jobs_module.hashlib.sha256

    class MutatingDigest:
        def __init__(self):
            self._digest = original_sha256()
            self._mutated = False

        def update(self, block):
            self._digest.update(block)
            if not self._mutated:
                self._mutated = True
                with report.open("ab") as stream:
                    stream.write(b"changed")

        def hexdigest(self):
            return self._digest.hexdigest()

    monkeypatch.setattr(jobs_module.hashlib, "sha256", MutatingDigest)

    degraded = worker.status(started.remote_job_id)
    assert degraded.state == "succeeded"
    assert re.search("changed while hashing", degraded.artifact_error)
    assert degraded.artifacts == ()


def test_input_stage_cleanup_uses_python311_compatible_onerror(tmp_path: Path, monkeypatch) -> None:
    base = tmp_path / "stages"
    with PrivateDirectoryAnchor.open_base(base):
        pass
    stage = base / "job-stage"
    stage.mkdir()
    captured = {}

    monkeypatch.setattr(
        ComputeJobWorker,
        "_input_stage_base",
        staticmethod(lambda: base),
    )

    def fake_rmtree(path, **kwargs):
        captured["path"] = path
        captured["kwargs"] = kwargs

    monkeypatch.setattr(jobs_module.shutil, "rmtree", fake_rmtree)

    ComputeJobWorker._remove_input_stage(stage)

    assert captured["path"] == stage.resolve()
    assert "onerror" in captured["kwargs"]
    assert "onexc" not in captured["kwargs"]


def test_worker_rehydrates_digest_bound_receipt_after_restart(tmp_path: Path) -> None:
    (tmp_path / "tests").mkdir()
    database = tmp_path / "compute-restart.db"
    cleanup = ProcessTreeSupervisor(platform_name=os.name, timeout_seconds=5)
    first_provider = SubprocessJobProvider(
        SQLiteDurableJobRegistry(database),
        process_cleanup=cleanup,
        platform_name=os.name,
        memory_limiter=_TestScopeLimiter(),
    )
    entry = replace(_entry(), program=sys.executable)
    first = ComputeJobWorker(
        worker_id="worker-1",
        catalog={"pytest": entry},
        workspace_mappings={"sonder": tmp_path},
        provider=first_provider,
    )
    envelope = _envelope(arguments=("test_api.py",), deadline_seconds=30)
    started = first.submit(envelope)
    try:
        reopened_provider = SubprocessJobProvider(
            SQLiteDurableJobRegistry(database),
            process_cleanup=cleanup,
            platform_name=os.name,
            memory_limiter=_TestScopeLimiter(),
        )
        reopened = ComputeJobWorker(
            worker_id="worker-1",
            catalog={"pytest": entry},
            workspace_mappings={"sonder": tmp_path},
            provider=reopened_provider,
        )

        recovered = reopened.by_idempotency(envelope.idempotency_key)
        assert recovered is not None
        assert recovered.remote_job_id == started.remote_job_id
        assert recovered.controller_job_id == envelope.controller_job_id
        assert recovered.request_sha256 == envelope.request_sha256
        assert reopened.status(started.remote_job_id).state in {"pending", "running"}
    finally:
        first_provider.cancel(started.remote_job_id, reason="test cleanup")


def test_markerless_job_directory_is_reaped_instead_of_wedging_the_scan(tmp_path: Path) -> None:
    import time

    worker = ComputeJobWorker(
        worker_id="worker-1", catalog={"pytest": _entry()},
        workspace_mappings={"sonder": tmp_path}, provider=CapturingProvider(),
        artifact_retention_seconds=60,
    )
    root = worker._artifact_root.path
    stale = root / ("a" * 64)
    fresh = root / ("b" * 64)
    worker._artifact_root.child(stale.name)[0].close()
    worker._artifact_root.child(fresh.name)[0].close()
    old = time.time() - 3600
    os.utime(stale, (old, old))

    total, jobs = worker._artifact_spool_usage_locked(exclude_job="unrelated")

    assert not stale.exists()
    assert fresh.exists()
    assert (total, jobs) == (0, 1)


@pytest.mark.skipif(os.name != "nt", reason="8.3 short names are Windows-only")
def test_anchor_accepts_8dot3_short_name_base(tmp_path: Path) -> None:
    import ctypes

    long_dir = tmp_path / "a long directory name for spool"
    long_dir.mkdir()
    get_short = ctypes.windll.kernel32.GetShortPathNameW
    get_short.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32]
    get_short.restype = ctypes.c_uint32
    buffer = ctypes.create_unicode_buffer(1024)
    if not get_short(str(long_dir), buffer, 1024) or buffer.value.lower() == str(long_dir).lower():
        pytest.skip("8.3 short names are disabled on this volume")

    with PrivateDirectoryAnchor.open_base(Path(buffer.value) / "spool") as anchor:
        anchor.validate()
        child, _ = anchor.child("ab12")
        child.close()
