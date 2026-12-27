"""Wave-15H tests: zero-VRAM multi-vendor GPU discovery, TaskLedger wiring, and update staging."""
from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path

import pytest

from sonder_runtime.adapters import memory_store
from sonder_runtime.adapters.accelerators import gpu_probe
from sonder_runtime.adapters.accelerators.gpu_probe import (
    GpuDeviceDescriptor,
    discover_gpus,
)
from sonder_runtime.adapters.task_store import LegacyTaskRepository
from sonder_runtime.adapters.updates import service as updates_service
from sonder_runtime.adapters.updates.engine import UpdateManager
from sonder_runtime.application.server_core import workspace_tools
from sonder_runtime.application.tasks.use_cases import TaskService
from sonder_runtime.domain.task_ledger import build_task_ledger

import server
import sonder_doctor

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# 1. Zero-VRAM Linux sysfs & Windows registry multi-vendor GPU discovery
# ---------------------------------------------------------------------------

def _write_node1_sysfs_fixture(root: Path) -> Path:
    """Create a Node1 dual-GPU sysfs fixture (RX 9060 XT + Radeon 780M)."""
    sysfs = root / "sys" / "class"
    # card1: AMD Radeon RX 9060 XT (1002:7550, 16 GiB discrete, gfx1200, 32 CU)
    c1 = sysfs / "drm" / "card1" / "device"
    c1.mkdir(parents=True)
    (c1 / "vendor").write_text("0x1002\n", encoding="utf-8")
    (c1 / "device").write_text("0x7550\n", encoding="utf-8")
    (c1 / "mem_info_vram_total").write_text(f"{16 * 1024**3}\n", encoding="utf-8")
    (c1 / "mem_info_gtt_total").write_text(f"{32 * 1024**3}\n", encoding="utf-8")
    (c1 / "uevent").write_text("DRIVER=amdgpu\nPCI_ID=1002:7550\n", encoding="utf-8")
    (c1 / "drm" / "renderD128").mkdir(parents=True)
    # Connector entry must be ignored.
    (sysfs / "drm" / "card1-DP-1").mkdir(parents=True)

    # card2: AMD Radeon 780M (1002:1900, 2 GiB carveout / 35 GiB GTT, gfx1103, 12 CU)
    c2 = sysfs / "drm" / "card2" / "device"
    c2.mkdir(parents=True)
    (c2 / "vendor").write_text("0x1002\n", encoding="utf-8")
    (c2 / "device").write_text("0x1900\n", encoding="utf-8")
    (c2 / "mem_info_vram_total").write_text(f"{2 * 1024**3}\n", encoding="utf-8")
    (c2 / "mem_info_gtt_total").write_text(f"{35 * 1024**3}\n", encoding="utf-8")
    (c2 / "uevent").write_text("DRIVER=amdgpu\nPCI_ID=1002:1900\n", encoding="utf-8")
    (c2 / "drm" / "renderD129").mkdir(parents=True)

    # KFD topology node 0: CPU-only node (must be ignored).
    n0 = sysfs / "kfd" / "kfd" / "topology" / "nodes" / "0"
    n0.mkdir(parents=True)
    (n0 / "properties").write_text("cpu_cores_count 8\nsimd_count 0\ngfx_target_version 0\n", encoding="utf-8")

    # KFD topology node 1: RX 9060 XT (gfx1200, 64 SIMDs / 2 = 32 CU).
    n1 = sysfs / "kfd" / "kfd" / "topology" / "nodes" / "1"
    (n1 / "mem_banks" / "0").mkdir(parents=True)
    (n1 / "properties").write_text(
        "vendor_id 4098\ndevice_id 30032\ndrm_render_minor 128\n"
        "gfx_target_version 120000\nsimd_count 64\nsimd_per_cu 2\n",
        encoding="utf-8",
    )
    (n1 / "mem_banks" / "0" / "properties").write_text(
        f"heap_type 1\nsize_in_bytes {16 * 1024**3}\n", encoding="utf-8",
    )

    # KFD topology node 2: Radeon 780M (gfx1103, 24 SIMDs / 2 = 12 CU, UMA).
    n2 = sysfs / "kfd" / "kfd" / "topology" / "nodes" / "2"
    (n2 / "mem_banks" / "0").mkdir(parents=True)
    (n2 / "mem_banks" / "1").mkdir(parents=True)
    (n2 / "properties").write_text(
        "vendor_id 4098\ndevice_id 6400\ndrm_render_minor 129\n"
        "gfx_target_version 110003\nsimd_count 24\nsimd_per_cu 2\n",
        encoding="utf-8",
    )
    (n2 / "mem_banks" / "0" / "properties").write_text(
        f"heap_type 1\nsize_in_bytes {2 * 1024**3}\n", encoding="utf-8",
    )
    (n2 / "mem_banks" / "1" / "properties").write_text(
        f"heap_type 0\nsize_in_bytes {35 * 1024**3}\n", encoding="utf-8",
    )
    return sysfs


def test_discover_linux_node1_dual_gpu_topology(tmp_path: Path) -> None:
    sysfs = _write_node1_sysfs_fixture(tmp_path)
    devices = discover_gpus(sysfs_root=sysfs, platform_name="linux")
    assert len(devices) == 2
    by_card = {dev.drm_card: dev for dev in devices}

    dgpu = by_card["card1"]
    assert dgpu.vendor == "amd"
    assert dgpu.pci_id == "1002:7550"
    assert dgpu.driver == "amdgpu"
    assert dgpu.gfx_target == "gfx1200"
    assert dgpu.cu_count == 32
    assert dgpu.is_integrated is False
    assert dgpu.is_discrete is True
    assert dgpu.is_uma is False
    assert dgpu.vram_gb == 16.0
    assert dgpu.render_node == "renderD128"
    assert dgpu.probe == "linux-sysfs"

    igpu = by_card["card2"]
    assert igpu.vendor == "amd"
    assert igpu.pci_id == "1002:1900"
    assert igpu.driver == "amdgpu"
    assert igpu.gfx_target == "gfx1103"
    assert igpu.cu_count == 12
    assert igpu.is_integrated is True
    assert igpu.is_discrete is False
    assert igpu.is_uma is True
    assert igpu.vram_gb == 2.0
    assert igpu.gtt_gb == 35.0
    assert igpu.render_node == "renderD129"
    assert igpu.probe == "linux-sysfs"


def test_linux_sysfs_refuses_oversized_and_escaped_files(tmp_path: Path) -> None:
    sysfs = tmp_path / "sys" / "class"
    c0 = sysfs / "drm" / "card0" / "device"
    c0.mkdir(parents=True)
    # Oversized vendor file (> 64 KiB) must return empty and skip card.
    (c0 / "vendor").write_text("0x1002" + (" " * 70_000), encoding="utf-8")
    (c0 / "device").write_text("0x1900\n", encoding="utf-8")
    assert discover_gpus(sysfs_root=sysfs, platform_name="linux") == ()


def test_linux_sysfs_refuses_symlink_escape(tmp_path: Path) -> None:
    outside = tmp_path / "outside_dev"
    outside.mkdir()
    (outside / "vendor").write_text("0x1002\n", encoding="utf-8")
    (outside / "device").write_text("0x1900\n", encoding="utf-8")
    sysfs = tmp_path / "sys" / "class"
    card = sysfs / "drm" / "card0"
    card.mkdir(parents=True)
    try:
        os.symlink(outside, card / "device", target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable on this host")
    assert discover_gpus(sysfs_root=sysfs, platform_name="linux") == ()


def test_gfx_target_version_decoding() -> None:
    assert gpu_probe._decode_gfx_target_version(110003) == "gfx1103"
    assert gpu_probe._decode_gfx_target_version(120000) == "gfx1200"
    assert gpu_probe._decode_gfx_target_version(100305) == "gfx1035"
    assert gpu_probe._decode_gfx_target_version(90010) == "gfx90a"
    assert gpu_probe._decode_gfx_target_version(90402) == "gfx942"
    assert gpu_probe._decode_gfx_target_version(0) == ""


class _FakeWinReg:
    HKEY_LOCAL_MACHINE = 0x80000002
    KEY_READ = 0x20019
    KEY_WOW64_64KEY = 0x0100

    def __init__(self, subkeys: dict[str, dict[str, object]]) -> None:
        self._subkeys = subkeys

    def OpenKey(self, parent, child, _reserved=0, _access=0):
        if parent is self.HKEY_LOCAL_MACHINE:
            return ("root", child)
        if isinstance(parent, tuple) and parent[0] == "root" and child in self._subkeys:
            return ("child", child)
        raise OSError("missing key")

    def QueryInfoKey(self, handle):
        if handle[0] == "root":
            return (len(self._subkeys), 0, 0)
        return (0, len(self._subkeys[handle[1]]), 0)

    def EnumKey(self, handle, index):
        return list(self._subkeys.keys())[index]

    def EnumValue(self, handle, index):
        items = list(self._subkeys[handle[1]].items())
        key, value = items[index]
        return (key, value, 1)

    def CloseKey(self, _handle):
        return None


def test_discover_windows_main_dual_gpu_topology_zero_subprocess() -> None:
    fake_reg = _FakeWinReg({
        "0000": {
            "DriverDesc": "NVIDIA GeForce RTX 5070 Ti",
            "ProviderName": "NVIDIA",
            "MatchingDeviceId": "PCI\\VEN_10DE&DEV_2C02&SUBSYS_000010DE",
            "HardwareInformation.qwMemorySize": 16 * 1024**3,
        },
        "0001": {
            "DriverDesc": "AMD Radeon(TM) Graphics",
            "ProviderName": "Advanced Micro Devices, Inc.",
            "MatchingDeviceId": "PCI\\VEN_1002&DEV_13C0&SUBSYS_12341002",
            "HardwareInformation.qwMemorySize": (512 * 1024**2).to_bytes(8, "little"),
        },
        "0002": {
            "DriverDesc": "Microsoft Basic Render Driver",
            "ProviderName": "Microsoft",
            "MatchingDeviceId": "PCI\\VEN_1414&DEV_008C",
        },
        "Properties": {
            "DriverDesc": "Should Be Skipped",
        },
        "0003": {
            "DriverDesc": "Intel(R) Arc(TM) A770 Graphics",
            "ProviderName": "Intel Corporation",
            "MatchingDeviceId": "PCI\\VEN_8086&DEV_56A0",
            "HardwareInformation.qwMemorySize": 16 * 1024**3,
        },
        "0004": {
            "DriverDesc": "Intel(R) UHD Graphics 770",
            "ProviderName": "Intel Corporation",
            "MatchingDeviceId": "PCI\\VEN_8086&DEV_A780",
            "HardwareInformation.MemorySize": (128 * 1024**2).to_bytes(4, "little"),
        },
    })
    devices = discover_gpus(registry=fake_reg, platform_name="win32", enrich_nvidia=False)
    assert len(devices) == 4
    by_pci = {dev.pci_id: dev for dev in devices}
    assert "1414:008c" not in by_pci

    rtx = by_pci["10de:2c02"]
    assert rtx.vendor == "nvidia"
    assert rtx.is_integrated is False
    assert rtx.is_uma is False
    assert rtx.vram_gb == 16.0
    assert rtx.probe == "windows-registry"

    rdna2_igpu = by_pci["1002:13c0"]
    assert rdna2_igpu.vendor == "amd"
    assert rdna2_igpu.is_integrated is True
    assert rdna2_igpu.is_uma is True
    assert rdna2_igpu.vram_gb == 0.5

    assert by_pci["8086:56a0"].is_discrete is True
    assert by_pci["8086:a780"].is_integrated is True
    assert by_pci["8086:a780"].is_uma is True


def test_discover_windows_nvidia_enrichment_uses_injectable_runner() -> None:
    fake_reg = _FakeWinReg({
        "0000": {
            "DriverDesc": "NVIDIA Display Adapter",
            "ProviderName": "NVIDIA",
            "MatchingDeviceId": "PCI\\VEN_10DE&DEV_2C02",
            "HardwareInformation.MemorySize": 4 * 1024**3,
        },
    })

    class _FakeRunResult:
        returncode = 0
        stdout = "NVIDIA GeForce RTX 5070 Ti, 0x2C0210DE, 16384\n"

    calls: list[list[str]] = []

    def _runner(argv, **_kwargs):
        calls.append(list(argv))
        return _FakeRunResult()

    devices = discover_gpus(
        registry=fake_reg,
        platform_name="win32",
        enrich_nvidia=True,
        nvidia_runner=_runner,
    )
    assert len(calls) == 1
    assert "--query-gpu=name,pci.device_id,memory.total" in calls[0]
    assert devices[0].name == "NVIDIA GeForce RTX 5070 Ti"
    assert devices[0].vram_gb == 16.0


def test_sonder_doctor_gpu_inventory_scrubs_control_chars_and_renders() -> None:
    dirty_devices = (
        GpuDeviceDescriptor(
            vendor="amd",
            name="AMD Radeon 780M\x1b[31m\u2028INJECT\u2029\u034f",
            pci_id="1002:1900",
            driver="amdgpu",
            gfx_target="gfx1103",
            is_integrated=True,
            is_uma=True,
            vram_bytes=2 * 1024**3,
            gtt_bytes=35 * 1024**3,
            cu_count=12,
            drm_card="card2",
            render_node="renderD129",
            probe="linux-sysfs",
        ),
        GpuDeviceDescriptor(
            vendor="nvidia",
            name="NVIDIA GeForce RTX 5070 Ti",
            pci_id="10de:2c02",
            is_integrated=False,
            is_uma=False,
            vram_bytes=16 * 1024**3,
            probe="windows-registry",
        ),
    )
    payload = sonder_doctor.gpu_inventory_payload(discover_fn=lambda: dirty_devices)
    assert payload["schema"] == "sonder.gpu-inventory.v1"
    assert payload["count"] == 2
    assert payload["discrete_count"] == 1
    assert payload["uma_igpu_count"] == 1
    summary = str(payload["summary"])
    assert "\x1b" not in summary
    assert "\u2028" not in summary
    assert "\u2029" not in summary
    assert "\u034f" not in summary
    assert "UMA iGPU" in summary and "gfx1103" in summary and "12 CU" in summary
    assert "dGPU" in summary and "10de:2c02" in summary

    check = sonder_doctor.check_gpu_inventory(discover_fn=lambda: dirty_devices)
    assert check["status"] == "ok"
    assert check["gpu_inventory"] == payload

    rendered = sonder_doctor.format_gpu_inventory(payload)
    assert "gpu inventory:" in rendered
    assert "1002:1900" in rendered

    empty_check = sonder_doctor.check_gpu_inventory(discover_fn=lambda: ())
    assert empty_check["status"] == "skipped"


def test_sonder_doctor_cli_json_emits_gpu_inventory(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    fake_devices = (
        GpuDeviceDescriptor(
            vendor="amd",
            name="AMD Radeon 780M",
            pci_id="1002:1900",
            gfx_target="gfx1103",
            is_integrated=True,
            is_uma=True,
            vram_bytes=2 * 1024**3,
            gtt_bytes=35 * 1024**3,
            cu_count=12,
        ),
    )
    monkeypatch.setattr(gpu_probe, "discover_gpus", lambda **k: fake_devices)
    monkeypatch.setattr(sonder_doctor, "default_checks", lambda: [("ok_chk", lambda: "ok")])
    rc = sonder_doctor.main(["--json"])
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["overall"] == "ok"
    assert data["gpu_inventory"]["uma_igpu_count"] == 1
    assert data["gpu_inventory"]["devices"][0]["gfx_target"] == "gfx1103"

    rc_text = sonder_doctor.main([])
    assert rc_text == 0
    text_out = capsys.readouterr().out
    assert "sonder doctor: OK" in text_out
    assert "gpu inventory:" in text_out
    assert "UMA iGPU AMD Radeon 780M" in text_out
    assert "gfx1103" in text_out


# ---------------------------------------------------------------------------
# 2. TaskLedger blocked_dependencies & dependency_batches live wiring
# ---------------------------------------------------------------------------

def test_task_ledger_schedule_projection_and_service_snapshot(tmp_path: Path) -> None:
    ledger = build_task_ledger(
        "goal-1",
        [
            {"id": "a", "title": "A", "status": "done"},
            {"id": "b", "title": "B", "status": "pending"},
            {"id": "c", "title": "C", "status": "pending"},
            {"id": "d", "title": "D", "status": "pending"},
        ],
        {"b": ("a",), "c": ("a",), "d": ("b", "c")},
    )
    proj = ledger.schedule_projection(max_fanout=1)
    assert proj["ready_items"] == ["b"]
    assert proj["blocked_dependencies"] == {"d": ["b", "c"]}
    assert proj["dependency_batches"] == [["a"], ["b"], ["c"], ["d"]]

    conn = memory_store.connect(str(tmp_path / "tasks.db"))
    try:
        service = TaskService(LegacyTaskRepository(conn), lambda: None)
        plan = service.plan_tasks("Wave plan", ["step1", "step2", "step3"], sequential=True)
        ids = [item.id for item in plan.items]
        snap = service.task_ledger_snapshot(plan.id, max_fanout=2)
        assert snap["ready_items"] == [ids[0]]
        assert snap["blocked_dependencies"] == {ids[1]: [ids[0]], ids[2]: [ids[1]]}
        assert snap["dependency_batches"] == [[ids[0]], [ids[1]], [ids[2]]]
        assert snap["max_fanout"] == 2
        assert snap["ledger"]["schema"] == "sonder.task-ledger.v1"
        assert snap["digest"]

        scoped = json.loads(
            workspace_tools.dispatch_scoped_task_tool(
                service,
                "task_ledger",
                {"goal_id": plan.id, "max_fanout": 2},
                account_scope=None,
                format_task=lambda t: str(t),
                format_checklist=lambda c: str(c),
                normalize_checklist_items=lambda x: x,
            )
        )
        assert scoped["blocked_dependencies"] == {ids[1]: [ids[0]], ids[2]: [ids[1]]}
        assert scoped["dependency_batches"] == [[ids[0]], [ids[1]], [ids[2]]]
    finally:
        conn.close()


def test_server_task_ledger_mcp_tool_exposes_blocked_and_batches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(server, "_DB_PATH", str(tmp_path / "memory.db"))
    monkeypatch.setattr(server, "_maybe_live_reload", lambda: None)
    server.task_plan("MCP Plan", '["discover", "wire", "verify"]')
    conn = server._open_db()
    try:
        parent = LegacyTaskRepository(conn).latest_checklist()
        assert parent is not None
        goal_id = parent["id"]
        children = LegacyTaskRepository(conn).children(goal_id)
        ids = [row["id"] for row in children]
    finally:
        conn.close()
    payload = json.loads(server.task_ledger(goal_id))
    assert payload["ledger"]["schema"] == "sonder.task-ledger.v1"
    assert payload["ready_items"] == [ids[0]]
    assert payload["blocked_dependencies"] == {ids[1]: [ids[0]], ids[2]: [ids[1]]}
    assert payload["dependency_batches"] == [[ids[0]], [ids[1]], [ids[2]]]


# ---------------------------------------------------------------------------
# 3. Live resumable_download wiring in update staging
# ---------------------------------------------------------------------------

class _FakeResponse:
    def __init__(self, data: bytes, status: int = 200, headers=None):
        self._buf = io.BytesIO(data)
        self.status = status
        self.headers = headers or {}

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _InterruptingResponse(_FakeResponse):
    def __init__(self, first_chunk: bytes, headers=None):
        super().__init__(first_chunk, status=200, headers=headers)
        self._sent = False

    def read(self, n: int = -1) -> bytes:
        if not self._sent:
            self._sent = True
            return super().read(n)
        raise ConnectionResetError("connection dropped mid-stream")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def test_stage_remote_archive_resumes_with_http_206_and_restarts_on_mismatch(
    tmp_path: Path,
) -> None:
    payload = b"sonder-update-bundle-" * 40
    digest = _sha256(payload)
    downloads = tmp_path / "downloads"

    # 1. Interrupted first attempt persists server ETag validator automatically.
    def drop_opener(_url, headers):
        assert "Range" not in headers
        return _InterruptingResponse(payload[:200], headers={"ETag": '"v1"'})

    with pytest.raises(ConnectionResetError):
        updates_service.stage_remote_archive(
            "https://mirror.example/sonder-1.2.3.tar.gz",
            downloads,
            archive_name="sonder-1.2.3.tar.gz",
            expected_length=len(payload),
            expected_sha256=digest,
            opener=drop_opener,
        )
    staged_dir = downloads / ".sonder-update-staging"
    assert (staged_dir / "sonder-1.2.3.tar.gz.partial").stat().st_size == 200
    assert json.loads(
        (staged_dir / "sonder-1.2.3.tar.gz.partial.validators.json").read_text(encoding="utf-8")
    ) == {"etag": '"v1"'}

    # 2. Resume with matching validator sends Range and finishes via HTTP 206.
    seen_headers: list[dict] = []

    def resume_opener(_url, headers):
        seen_headers.append(dict(headers))
        return _FakeResponse(payload[200:], status=206, headers={"ETag": '"v1"'})

    result = updates_service.stage_remote_archive(
        "https://mirror.example/sonder-1.2.3.tar.gz",
        downloads,
        archive_name="sonder-1.2.3.tar.gz",
        expected_length=len(payload),
        expected_sha256=digest,
        validators={"etag": '"v1"'},
        opener=resume_opener,
    )
    assert seen_headers == [{"Range": "bytes=200-"}]
    assert result["resumed"] is True
    assert result["resumed_from"] == 200
    assert (downloads / "sonder-1.2.3.tar.gz").read_bytes() == payload

    # 3. Validator mismatch discards stale partial and restarts cleanly without Range.
    dest2 = downloads / "sonder-1.2.4.tar.gz"
    (staged_dir / "sonder-1.2.4.tar.gz.partial").write_bytes(b"stale-bytes")
    (staged_dir / "sonder-1.2.4.tar.gz.partial.validators.json").write_text(
        json.dumps({"etag": '"old"'}), encoding="utf-8",
    )
    mismatch_headers: list[dict] = []

    def fresh_opener(_url, headers):
        mismatch_headers.append(dict(headers))
        return _FakeResponse(payload, status=200, headers={"ETag": '"new"'})

    result2 = updates_service.stage_remote_archive(
        "https://mirror.example/sonder-1.2.4.tar.gz",
        downloads,
        archive_name="sonder-1.2.4.tar.gz",
        expected_length=len(payload),
        expected_sha256=digest,
        validators={"etag": '"new"'},
        opener=fresh_opener,
    )
    assert mismatch_headers == [{}]
    assert result2["resumed"] is False
    assert dest2.read_bytes() == payload


def test_update_manager_stages_remote_archive_and_enforces_security(
    tmp_path: Path,
) -> None:
    payload = b"verified-release-archive"
    digest = _sha256(payload)
    manager = UpdateManager(
        repository=updates_service.UpdateRepository(str(tmp_path / "updates.db")),
        releases_dir=tmp_path / "releases",
        current_link=tmp_path / "current",
    )

    # Valid staged download via UpdateManager.
    evidence = manager.stage_remote_bundle_archive(
        "https://mirror.example/rel.tar.gz",
        archive_name="rel.tar.gz",
        expected_length=len(payload),
        expected_sha256=digest,
        opener=lambda _u, _h: _FakeResponse(payload),
    )
    assert Path(evidence["path"]).read_bytes() == payload
    assert Path(evidence["path"]).parent == (tmp_path / "releases" / ".downloads").resolve()

    # SHA-256 mismatch rejected and cleaned up.
    with pytest.raises(updates_service.TrustError):
        manager.stage_remote_bundle_archive(
            "https://mirror.example/bad.tar.gz",
            archive_name="bad.tar.gz",
            expected_length=len(payload),
            expected_sha256="00" * 32,
            opener=lambda _u, _h: _FakeResponse(payload),
        )
    assert not (tmp_path / "releases" / ".downloads" / "bad.tar.gz").exists()
    assert not (tmp_path / "releases" / ".downloads" / "bad.tar.gz.partial").exists()

    # SSRF loopback rejected when using default opener.
    with pytest.raises(updates_service.TrustError):
        manager.stage_remote_bundle_archive(
            "http://127.0.0.1:9/evil.tar.gz",
            archive_name="evil.tar.gz",
            expected_length=len(payload),
            expected_sha256=digest,
        )

    # Traversal filename rejected before download.
    with pytest.raises(updates_service.UpdateError):
        manager.stage_remote_bundle_archive(
            "https://mirror.example/esc.tar.gz",
            archive_name="../escape.tar.gz",
            expected_length=len(payload),
            expected_sha256=digest,
            opener=lambda _u, _h: _FakeResponse(payload),
        )

    # URL credentials redacted on opener failure.
    def failing_opener(_u, _h):
        raise OSError("network unreachable for https://alice:top-secret-pw@mirror.example/")

    with pytest.raises(updates_service.UpdateError) as exc_info:
        manager.stage_remote_bundle_archive(
            "https://alice:top-secret-pw@mirror.example/secret.tar.gz?token=xyz",
            archive_name="secret.tar.gz",
            expected_length=len(payload),
            expected_sha256=digest,
            opener=failing_opener,
        )
    msg = str(exc_info.value)
    assert "top-secret-pw" not in msg
    assert "token=xyz" not in msg
    assert "secret.tar.gz" not in msg
    assert "https://mirror.example/<redacted-path>" in msg


def test_r2_symlink_stale_sidecar_redact_url_redos_and_win_dedupe(tmp_path: Path) -> None:
    import time

    # (a) Intra-directory symlink refusal in stage_remote_archive (victim untouched).
    downloads = tmp_path / "dl"
    downloads.mkdir()
    victim = downloads / "victim.tar.gz"
    victim.write_bytes(b"original-victim-bytes")
    link = downloads / "rel.tar.gz"
    symlink_created = False
    try:
        os.symlink(victim, link)
        symlink_created = True
    except OSError:
        pass
    if symlink_created:
        payload = b"attacker-overwrite-data"
        with pytest.raises(updates_service.UpdateError, match="symlink"):
            updates_service.stage_remote_archive(
                "https://mirror.example/rel.tar.gz",
                downloads,
                archive_name="rel.tar.gz",
                expected_length=len(payload),
                expected_sha256=_sha256(payload),
                opener=lambda _u, _h: _FakeResponse(payload),
            )
        assert victim.read_bytes() == b"original-victim-bytes"

    # (b) Stale .partial.validators.json is unlinked when partial is discarded.
    payload = b"fresh-payload-bytes"
    stale_dir = tmp_path / "stale"
    stale_stage = stale_dir / ".sonder-update-staging"
    stale_stage.mkdir(parents=True)
    stale_partial = stale_stage / "pkg.tar.gz.partial"
    stale_sidecar = stale_stage / "pkg.tar.gz.partial.validators.json"
    stale_partial.write_bytes(b"stale")
    stale_sidecar.write_text(json.dumps({"etag": '"old"'}), encoding="utf-8")
    with pytest.raises(ConnectionResetError):
        updates_service.stage_remote_archive(
            "https://mirror.example/pkg.tar.gz",
            stale_dir,
            archive_name="pkg.tar.gz",
            expected_length=len(payload),
            expected_sha256=_sha256(payload),
            validators=None,
            opener=lambda _u, _h: _InterruptingResponse(payload[:5], headers={}),
        )
    assert not stale_sidecar.exists()

    # (c) Malformed port URL in _redact_url returns <invalid-url>; IPv6 bracketed.
    assert updates_service._redact_url("https://user:pw@mirror.example:notaport/a") == "<invalid-url>"
    assert (
        updates_service._redact_url("https://user:pw@[2001:db8::1]:8443/pkg.tar.gz?t=1")
        == "https://[2001:db8::1]:8443/<redacted-path>"
    )

    # (d) Linear-time PCI parsing on adversarial repeated ven_ input (< 50 ms).
    t0 = time.perf_counter()
    assert gpu_probe._parse_pci_ven_dev("ven_1234" * 5000) == ("", "")
    assert (time.perf_counter() - t0) < 0.05

    # (e) Duplicate Windows registry 10de:2c05 subkeys deduplicate to 1 device.
    dup_reg = _FakeWinReg({
        "0000": {
            "DriverDesc": "NVIDIA Display Adapter",
            "ProviderName": "NVIDIA",
            "MatchingDeviceId": "PCI\\VEN_10DE&DEV_2C05",
            "HardwareInformation.MemorySize": 4 * 1024**3,
        },
        "0001": {
            "DriverDesc": "NVIDIA GeForce RTX 5070 Ti",
            "ProviderName": "NVIDIA",
            "MatchingDeviceId": "PCI\\VEN_10DE&DEV_2C05&SUBSYS_000010DE",
            "HardwareInformation.qwMemorySize": 16 * 1024**3,
        },
    })
    deduped = discover_gpus(registry=dup_reg, platform_name="win32", enrich_nvidia=False)
    assert len(deduped) == 1
    assert deduped[0].pci_id == "10de:2c05"
    assert deduped[0].name == "NVIDIA GeForce RTX 5070 Ti"
    assert deduped[0].vram_gb == 16.0


def test_r2_workspace_tools_max_fanout_rejects_invalid_values(tmp_path: Path) -> None:
    from sonder_runtime.domain.common.errors import InvalidInput

    conn = memory_store.connect(str(tmp_path / "fanout.db"))
    try:
        service = TaskService(LegacyTaskRepository(conn), lambda: None)
        plan = service.plan_tasks("Fanout", ["one", "two"], sequential=True)
        for bad in (True, False, 0, -1, "2"):
            with pytest.raises(InvalidInput, match="max_fanout"):
                workspace_tools.dispatch_scoped_task_tool(
                    service,
                    "task_ledger",
                    {"goal_id": plan.id, "max_fanout": bad},
                    account_scope=None,
                    format_task=lambda t: str(t),
                    format_checklist=lambda c: str(c),
                    normalize_checklist_items=lambda x: x,
                )
    finally:
        conn.close()
