"""Offline, fail-closed 6-gate iGPU admission preflight using caller-owned mappings.

No OS discovery, device access, driver loading, child creation, GPU calls, or
network I/O occurs here. ``live_start_authorized`` is strictly ``False`` in
every receipt, including ``READY_DRY_RUN``.
"""
from __future__ import annotations

import copy
import hashlib
import io
import json
import math
import re
from typing import BinaryIO

GATE_NAMES: tuple[str, ...] = (
    "training_lease_free",
    "zero_kfd_holders",
    "vulkan_icd_sha256_pinned",
    "luid_pci_bdf_singleton_match",
    "uma_budget_headroom",
    "cpu_parity_cosine",
)
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_BDF = re.compile(r"[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]\Z")
_HEX_UUID = re.compile(r"[0-9a-f]{32}\Z")
_LUID = re.compile(r"[0-9a-f]{16}\Z")
MAX_FIXTURE_BYTES = 8 * 1024 * 1024


def _integer(value: object, minimum: int = 0) -> bool:
    return type(value) is int and value >= minimum


def _digest(value: object) -> bool:
    return isinstance(value, str) and _SHA256.fullmatch(value) is not None


def load_fixture(stream: BinaryIO, max_bytes: int = MAX_FIXTURE_BYTES) -> object:
    """Borrow a binary stream and read at most ``max_bytes + 1`` bytes."""
    if not _integer(max_bytes, 1) or max_bytes > MAX_FIXTURE_BYTES:
        raise ValueError("invalid fixture byte limit")
    payload = stream.read(max_bytes + 1)
    if len(payload) > max_bytes:
        raise ValueError("fixture exceeds byte limit")
    return json.loads(payload)


def _fresh(policy: dict[str, object], snapshot: dict[str, object], now_ns: object) -> bool:
    age = policy.get("max_snapshot_age_ns")
    observed = snapshot.get("observed_at_ns")
    host_id = policy.get("host_id")
    if not isinstance(now_ns, int) or isinstance(now_ns, bool) or now_ns < 0:
        return False
    if not isinstance(age, int) or isinstance(age, bool) or age < 1:
        return False
    if not isinstance(observed, int) or isinstance(observed, bool) or observed < 0:
        return False
    return (
        0 <= now_ns - observed <= age
        and isinstance(host_id, str)
        and bool(host_id)
        and snapshot.get("host_id") == host_id
        and snapshot.get("schema_version") == 1
        and type(snapshot.get("schema_version")) is int
    )


def _lease(policy: dict[str, object], snapshot: dict[str, object]) -> bool:
    lease = snapshot.get("lease")
    expected_epoch = policy.get("lease_epoch")
    broker_owner = policy.get("broker_owner")
    if not isinstance(lease, dict):
        return False
    return (
        lease.get("training_active") is False
        and lease.get("all_trainers_cooperate") is True
        and lease.get("exclusive_broker_lease_held") is True
        and _integer(expected_epoch, 1)
        and lease.get("epoch") == expected_epoch
        and type(lease.get("epoch")) is int
        and isinstance(broker_owner, str)
        and bool(broker_owner)
        and lease.get("owner") == broker_owner
    )


def _holders(policy: dict[str, object], snapshot: dict[str, object]) -> bool:
    scan = snapshot.get("process_scan")
    sysfs = snapshot.get("sysfs")
    if not isinstance(scan, dict) or scan.get("complete_host_pid_namespace") is not True:
        return False
    processes = scan.get("processes")
    if not isinstance(processes, list):
        return False
    expected_device = policy.get("expected_device")
    if not isinstance(expected_device, dict):
        return False
    platform = expected_device.get("platform")
    blocked: set[tuple[int, int]] = set()
    if platform == "linux":
        if not isinstance(sysfs, dict) or sysfs.get("identity_complete") is not True:
            return False
        nodes = sysfs.get("blocked_character_devices")
        if not isinstance(nodes, list) or not nodes:
            return False
        kfd_count = 0
        render_count = 0
        for node in nodes:
            if not isinstance(node, dict) or node.get("kind") not in ("kfd", "render"):
                return False
            major = node.get("major")
            minor = node.get("minor")
            if not isinstance(major, int) or isinstance(major, bool) or major < 1:
                return False
            if not isinstance(minor, int) or isinstance(minor, bool) or minor < 0:
                return False
            blocked.add((major, minor))
            kfd_count += 1 if node["kind"] == "kfd" else 0
            render_count += 1 if node["kind"] == "render" else 0
        if kfd_count != 1 or render_count < 1:
            return False
        if nodes != policy.get("blocked_character_devices"):
            return False
        if (expected_device.get("render_major"), expected_device.get("render_minor")) not in blocked:
            return False
    elif platform == "windows":
        scope = snapshot.get("physical_scope")
        if not isinstance(scope, dict):
            return False
        if not all(
            scope.get(key) is True
            for key in (
                "complete",
                "device_confinement_verified",
                "gpu_handle_transfer_denied",
                "zero_protected_adapter_allocations",
                "zero_unexpected_adapter_opens",
            )
        ):
            return False
        trace_sha = policy.get("physical_scope_trace_sha256")
        if not _digest(trace_sha) or scope.get("trace_sha256") != trace_sha:
            return False
        if scope.get("enrolled_device") != expected_device:
            return False
    else:
        return False
    seen_pids: set[int] = set()
    for process in processes:
        if not isinstance(process, dict):
            return False
        pid = process.get("pid")
        if not isinstance(pid, int) or isinstance(pid, bool) or pid < 1:
            return False
        if pid in seen_pids or process.get("fd_visibility_complete") is not True:
            return False
        seen_pids.add(pid)
        if platform == "windows" and process.get("gpu_handles") != []:
            return False
        fds = process.get("character_fds")
        if not isinstance(fds, list):
            return False
        for fd in fds:
            if not isinstance(fd, dict):
                return False
            major = fd.get("major")
            minor = fd.get("minor")
            if not isinstance(major, int) or isinstance(major, bool) or major < 1:
                return False
            if not isinstance(minor, int) or isinstance(minor, bool) or minor < 0:
                return False
            if (major, minor) in blocked:
                return False
    return True


def _pins(policy: dict[str, object], snapshot: dict[str, object]) -> bool:
    expected = policy.get("pinned_sha256")
    observed = snapshot.get("artifact_sha256")
    if not isinstance(expected, dict) or not isinstance(observed, dict):
        return False
    return all(
        _digest(expected.get(key)) and observed.get(key) == expected[key]
        for key in ("manifest", "loader", "driver", "worker")
    )


def _identity(policy: dict[str, object], snapshot: dict[str, object]) -> bool:
    expected = policy.get("expected_device")
    devices = snapshot.get("devices")
    if not isinstance(expected, dict) or not isinstance(devices, list) or len(devices) != 1:
        return False
    device = devices[0]
    if not isinstance(device, dict) or device != expected:
        return False
    vendor_id = expected.get("vendor_id")
    device_id = expected.get("device_id")
    uuid_val = expected.get("uuid")
    pci_bdf = expected.get("pci_bdf")
    if type(vendor_id) is not int or vendor_id != 0x1002:
        return False
    if not isinstance(device_id, int) or isinstance(device_id, bool) or not 1 <= device_id <= 0xFFFF:
        return False
    if not isinstance(uuid_val, str) or not _HEX_UUID.fullmatch(uuid_val) or int(uuid_val, 16) == 0:
        return False
    if not isinstance(pci_bdf, str) or not _BDF.fullmatch(pci_bdf):
        return False
    if int(pci_bdf.split(":")[2].split(".")[0], 16) > 31:
        return False
    platform = expected.get("platform")
    if platform == "windows":
        luid = expected.get("luid")
        return (
            expected.get("luid_valid") is True
            and isinstance(luid, str)
            and _LUID.fullmatch(luid) is not None
            and int(luid, 16) != 0
        )
    if platform == "linux":
        return _integer(expected.get("render_major"), 1) and _integer(expected.get("render_minor"))
    return False


def _budget(policy: dict[str, object], snapshot: dict[str, object]) -> bool:
    budget = snapshot.get("uma")
    if not isinstance(budget, dict):
        return False
    available = budget.get("available_bytes")
    requested = budget.get("requested_bytes")
    reserve = policy.get("uma_reserve_bytes")
    maximum = policy.get("uma_max_request_bytes")
    if not (
        isinstance(available, int) and not isinstance(available, bool) and available >= 0
        and isinstance(requested, int) and not isinstance(requested, bool) and requested >= 0
        and isinstance(reserve, int) and not isinstance(reserve, bool) and reserve >= 0
        and isinstance(maximum, int) and not isinstance(maximum, bool) and maximum >= 0
    ):
        return False
    return requested > 0 and requested <= maximum and available >= requested + reserve


def _parity(policy: dict[str, object], snapshot: dict[str, object]) -> tuple[bool, float | None]:
    parity = snapshot.get("parity")
    if not isinstance(parity, dict):
        return False, None
    reference = parity.get("cpu_vector")
    candidate = parity.get("candidate_vector")
    if not isinstance(reference, list) or not isinstance(candidate, list):
        return False, None
    dimensions = policy.get("parity_output_dimensions")
    if not isinstance(dimensions, int) or isinstance(dimensions, bool) or not 1 <= dimensions <= 4096:
        return False, None
    if len(reference) != dimensions or len(candidate) != dimensions:
        return False, None
    input_sha = policy.get("parity_input_sha256")
    if not _digest(input_sha) or parity.get("input_sha256") != input_sha:
        return False, None
    model_rev = policy.get("model_revision")
    if not isinstance(model_rev, str) or not model_rev or parity.get("model_revision") != model_rev:
        return False, None
    ref_vals: list[float] = []
    cand_vals: list[float] = []
    for raw in reference:
        if type(raw) not in (int, float) or not math.isfinite(float(raw)):
            return False, None
        ref_vals.append(float(raw))
    for raw in candidate:
        if type(raw) not in (int, float) or not math.isfinite(float(raw)):
            return False, None
        cand_vals.append(float(raw))
    scale_a = max(abs(value) for value in ref_vals)
    scale_b = max(abs(value) for value in cand_vals)
    if scale_a == 0.0 or scale_b == 0.0:
        return False, None
    a = [value / scale_a for value in ref_vals]
    b = [value / scale_b for value in cand_vals]
    denom = math.sqrt(math.fsum(x * x for x in a) * math.fsum(y * y for y in b))
    if denom == 0.0:
        return False, None
    cosine = math.fsum(x * y for x, y in zip(a, b, strict=True)) / denom
    cosine = min(1.0, max(-1.0, cosine))
    return cosine >= 0.9995, cosine


def evaluate_preflight(
    policy: object,
    snapshot: object,
    *,
    now_ns: object,
) -> dict[str, object]:
    """Evaluate all 6 offline iGPU canary admission gates fail-closed."""
    pol = policy if isinstance(policy, dict) else {}
    snap = snapshot if isinstance(snapshot, dict) else {}
    fresh = _fresh(pol, snap, now_ns)
    try:
        parity_ok, cosine = _parity(pol, snap)
        raw = (
            _lease(pol, snap),
            _holders(pol, snap),
            _pins(pol, snap),
            _identity(pol, snap),
            _budget(pol, snap),
            parity_ok,
        )
    except (TypeError, ValueError, OverflowError, AttributeError):
        raw = (False, False, False, False, False, False)
        cosine = None
    gates = {name: bool(fresh and ok) for name, ok in zip(GATE_NAMES, raw, strict=True)}
    trace = ["UNASSESSED"]
    for name in GATE_NAMES:
        if not gates[name]:
            trace.append("BLOCKED")
            break
        trace.append(name + "_PASS")
    ready = all(gates.values())
    if ready:
        trace.append("READY_DRY_RUN")
    return {
        "schema_version": 1,
        "state": "READY_DRY_RUN" if ready else "BLOCKED",
        "dry_run": True,
        "live_start_authorized": False,
        "evidence_fresh": fresh,
        "gates": gates,
        "failed_gates": [name for name in GATE_NAMES if not gates[name]],
        "cpu_parity_cosine": cosine,
        "state_trace": trace,
        "gpu_calls": 0,
    }


def sample_fixture(platform: str = "linux") -> tuple[dict[str, object], dict[str, object], int]:
    """Return fresh synthetic enrollment, snapshot, and clock for offline tests."""
    now = 10_000_000_000
    hashes = {
        key: hashlib.sha256(("synthetic-" + key).encode("ascii")).hexdigest()
        for key in ("manifest", "loader", "driver", "worker")
    }
    blocked = [
        {"kind": "kfd", "major": 240, "minor": 0},
        {"kind": "render", "major": 226, "minor": 128},
    ]
    device: dict[str, object] = {
        "platform": platform,
        "vendor_id": 0x1002,
        "device_id": 0x164E,
        "uuid": "11112222333344445555666677778888",
        "pci_bdf": "0000:0d:00.0",
    }
    if platform == "windows":
        device.update(luid="0102030405060708", luid_valid=True)
    else:
        device.update(render_major=226, render_minor=128)
    input_hash = hashlib.sha256(b"synthetic-input-fixture-v1").hexdigest()
    trace_hash = hashlib.sha256(b"synthetic-physical-scope-trace-v1").hexdigest()
    policy: dict[str, object] = {
        "host_id": "synthetic-host",
        "broker_owner": "synthetic-broker",
        "lease_epoch": 7,
        "max_snapshot_age_ns": 5_000_000_000,
        "pinned_sha256": hashes,
        "expected_device": device,
        "blocked_character_devices": blocked,
        "uma_reserve_bytes": 256 * 1024 * 1024,
        "uma_max_request_bytes": 128 * 1024 * 1024,
        "model_revision": "synthetic-model-v1",
        "parity_input_sha256": input_hash,
        "parity_output_dimensions": 3,
        "physical_scope_trace_sha256": trace_hash,
    }
    snapshot: dict[str, object] = {
        "schema_version": 1,
        "host_id": "synthetic-host",
        "observed_at_ns": now,
        "lease": {
            "training_active": False,
            "all_trainers_cooperate": True,
            "exclusive_broker_lease_held": True,
            "epoch": 7,
            "owner": "synthetic-broker",
        },
        "process_scan": {
            "complete_host_pid_namespace": True,
            "processes": [
                {
                    "pid": 123,
                    "fd_visibility_complete": True,
                    "character_fds": [],
                    "gpu_handles": [],
                }
            ],
        },
        "sysfs": {"identity_complete": True, "blocked_character_devices": copy.deepcopy(blocked)},
        "artifact_sha256": copy.deepcopy(hashes),
        "devices": [copy.deepcopy(device)],
        "uma": {"available_bytes": 1024 * 1024 * 1024, "requested_bytes": 64 * 1024 * 1024},
        "parity": {
            "model_revision": "synthetic-model-v1",
            "cpu_vector": [1.0, 2.0, 3.0],
            "candidate_vector": [1.0, 2.0, 3.0],
            "input_sha256": input_hash,
        },
    }
    if platform == "windows":
        snapshot.pop("sysfs")
        snapshot["physical_scope"] = {
            "complete": True,
            "device_confinement_verified": True,
            "gpu_handle_transfer_denied": True,
            "zero_protected_adapter_allocations": True,
            "zero_unexpected_adapter_opens": True,
            "trace_sha256": trace_hash,
            "enrolled_device": copy.deepcopy(device),
        }
    return policy, snapshot, now


def self_test() -> dict[str, object]:
    """Run deterministic offline self-test exercising all 6 gates."""
    policy, snapshot, now = sample_fixture()
    receipt = evaluate_preflight(policy, snapshot, now_ns=now)
    assert receipt["state"] == "READY_DRY_RUN"
    assert receipt["live_start_authorized"] is False
    assert receipt["gpu_calls"] == 0
    assert load_fixture(io.BytesIO(b"{}"), max_bytes=2) == {}
    return {
        "passed": True,
        "state": receipt["state"],
        "gpu_calls": 0,
        "live_start_authorized": False,
    }


__all__ = [
    "GATE_NAMES",
    "MAX_FIXTURE_BYTES",
    "evaluate_preflight",
    "load_fixture",
    "sample_fixture",
    "self_test",
]
