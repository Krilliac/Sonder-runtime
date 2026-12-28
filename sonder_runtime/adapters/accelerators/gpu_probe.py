"""Zero-VRAM multi-vendor GPU discovery and process-backed probes."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import math
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from typing import Any

_GIB = 1024 ** 3
_MAX_SYSFS_READ_BYTES = 65_536
_WIN_DISPLAY_CLASS_PATH = (
    "SYSTEM\\CurrentControlSet\\Control\\Class\\"
    "{4d36e968-e325-11ce-bfc1-08002be10318}"
)
_CARD_RE = re.compile(r"^card[0-9]+$")
_RENDER_RE = re.compile(r"^renderD([0-9]+)$")
_WIN_SUBKEY_RE = re.compile(r"^[0-9]{4}$")
_PCI_VEN_RE = re.compile(r"ven_([0-9a-f]{4})", re.IGNORECASE)
_PCI_DEV_RE = re.compile(r"dev_([0-9a-f]{4})", re.IGNORECASE)

_PCI_VENDOR_NAMES: dict[str, str] = {
    "10de": "nvidia",
    "1002": "amd",
    "8086": "intel",
}

_AMD_IGPU_DEVICE_IDS: frozenset[str] = frozenset({
    "1114",  # Strix Halo RDNA 3.5
    "13c0",  # Granite Ridge (Ryzen 9000, e.g. 9900X3D) RDNA 2 iGPU
    "1506",  # Mendocino RDNA 2
    "150e",  # Strix Point RDNA 3.5
    "1586",  # Strix Halo / Krackan variant
    "15bf",  # Phoenix RDNA 3 (Radeon 780M/760M/740M)
    "15c8",  # Phoenix2 / Hawk Point RDNA 3
    "164e",  # Raphael (Ryzen 7000) RDNA 2 iGPU
    "1681",  # Rembrandt RDNA 2 (Radeon 680M/660M)
    "1900",  # Hawk Point / Phoenix RDNA 3 (Radeon 780M)
})

_KNOWN_DEVICE_NAMES: dict[str, str] = {
    "1002:13c0": "AMD Radeon Graphics (RDNA 2 iGPU)",
    "1002:164e": "AMD Radeon Graphics (RDNA 2 iGPU)",
    "1002:1900": "AMD Radeon 780M",
    "1002:15bf": "AMD Radeon 780M/760M",
    "1002:15c8": "AMD Radeon 740M/760M",
    "1002:1681": "AMD Radeon 680M/660M",
    "1002:7550": "AMD Radeon RX 9060 XT",
}

_VIRTUAL_VENDOR_IDS: frozenset[str] = frozenset({
    "1414",  # Microsoft Basic Render Driver
    "15ad",  # VMware
    "1af4",  # VirtIO
    "1b36",  # Red Hat QXL
    "1234",  # Bochs/QEMU
    "1a03",  # ASPEED BMC
    "102b",  # Matrox BMC
})

_VIRTUAL_NAME_MARKERS: tuple[str, ...] = (
    "microsoft basic render",
    "basic display adapter",
    "remote desktop",
    "hyper-v",
    "vmware",
    "virtualbox",
    "virtual display",
    "virtio",
    "qxl",
    "bochs",
    "parsec",
    "indirect display",
)

_AMD_IGPU_MARKERS: tuple[str, ...] = (
    "radeon graphics",
    "780m",
    "760m",
    "740m",
    "680m",
    "660m",
    "890m",
    "880m",
    "8060s",
    "8050s",
    "igpu",
    "apu",
)

_AMD_DGPU_MARKERS: tuple[str, ...] = (
    "radeon rx",
    "radeon pro",
    "instinct",
)

_INTEL_DGPU_MARKERS: tuple[str, ...] = (
    "arc a",
    "arc b",
    "arc pro",
    "data center gpu",
    "flex ",
    "max ",
)


@dataclass(frozen=True, slots=True)
class GpuDeviceDescriptor:
    """Immutable descriptor for a discrete or integrated/UMA GPU."""

    vendor: str
    name: str
    pci_id: str = ""
    driver: str = ""
    gfx_target: str = ""
    is_integrated: bool = False
    is_uma: bool = False
    vram_bytes: int | None = None
    gtt_bytes: int | None = None
    cu_count: int | None = None
    drm_card: str = ""
    render_node: str = ""
    probe: str = ""

    @property
    def vram_gb(self) -> float | None:
        if self.vram_bytes is None or self.vram_bytes <= 0:
            return None
        return round(self.vram_bytes / _GIB, 2)

    @property
    def gtt_gb(self) -> float | None:
        if self.gtt_bytes is None or self.gtt_bytes <= 0:
            return None
        return round(self.gtt_bytes / _GIB, 2)

    @property
    def is_discrete(self) -> bool:
        return not self.is_integrated

    def to_dict(self) -> dict[str, object]:
        return {
            "vendor": self.vendor,
            "name": self.name,
            "pci_id": self.pci_id,
            "driver": self.driver,
            "gfx_target": self.gfx_target,
            "is_integrated": self.is_integrated,
            "is_uma": self.is_uma,
            "vram_bytes": self.vram_bytes,
            "vram_gb": self.vram_gb,
            "gtt_bytes": self.gtt_bytes,
            "gtt_gb": self.gtt_gb,
            "cu_count": self.cu_count,
            "drm_card": self.drm_card,
            "render_node": self.render_node,
            "probe": self.probe,
        }


def _decode_gfx_target_version(raw: int | str) -> str:
    """Decode KFD ``gfx_target_version`` (e.g. ``110003`` -> ``gfx1103``)."""
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return ""
    if value <= 0:
        return ""
    major = value // 10_000
    minor = (value // 100) % 100
    stepping = value % 100
    return f"gfx{major}{minor:x}{stepping:x}"


def _parse_pci_ven_dev(raw: str) -> tuple[str, str]:
    """Extract ``(ven_hex, dev_hex)`` in strictly linear time per line."""
    for line in raw.splitlines():
        m_ven = _PCI_VEN_RE.search(line)
        if m_ven is None:
            continue
        m_dev = _PCI_DEV_RE.search(line, m_ven.end())
        if m_dev is not None:
            return m_ven.group(1).lower(), m_dev.group(1).lower()
    return "", ""


def _read_bounded_file(
    path: Path,
    allowed_roots: tuple[Path, ...],
    *,
    max_bytes: int = _MAX_SYSFS_READ_BYTES,
) -> str:
    """Read a regular sysfs file with symlink refusal, confinement, and byte cap."""
    allowed_prefixes = tuple(
        os.path.realpath(os.fspath(r)).rstrip(os.sep) + os.sep for r in allowed_roots
    )
    cand_str = os.fspath(path)
    try:
        if os.path.islink(cand_str):
            return ""
        resolved_str = os.path.realpath(cand_str)
        if not resolved_str.startswith(allowed_prefixes):
            return ""
        flags = (
            os.O_RDONLY
            | getattr(os, "O_BINARY", 0)
            | getattr(os, "O_NONBLOCK", 0)
            | getattr(os, "O_NOFOLLOW", 0)
        )
        fd = os.open(resolved_str, flags)
    except OSError:
        return ""
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return ""
        chunks: list[bytes] = []
        total = 0
        while total <= max_bytes:
            chunk = os.read(fd, min(8192, max_bytes + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > max_bytes:
            return ""
    except OSError:
        return ""
    finally:
        os.close(fd)
    return b"".join(chunks).decode("utf-8", errors="replace").strip()


def _parse_hex_id(raw: str) -> str:
    text = raw.strip().lower()
    if text.startswith("0x"):
        text = text[2:]
    if not text or not all(ch in "0123456789abcdef" for ch in text):
        return ""
    return text.zfill(4) if len(text) <= 4 else text


def _parse_int(raw: str) -> int | None:
    text = raw.strip()
    if not text:
        return None
    try:
        value = int(text, 0)
    except ValueError:
        return None
    return value if value >= 0 else None


def _parse_uevent(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in text.splitlines():
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key:
            out[key] = value.strip()
    return out


def _parse_kfd_properties(text: str) -> dict[str, int]:
    props: dict[str, int] = {}
    for line in text.splitlines():
        parts = line.strip().split()
        if len(parts) != 2:
            continue
        key, raw_val = parts
        try:
            props[key] = int(raw_val, 0)
        except ValueError:
            continue
    return props


def _is_virtual_adapter(vendor_hex: str, name: str, driver: str = "") -> bool:
    if vendor_hex.lower() in _VIRTUAL_VENDOR_IDS:
        return True
    haystack = f"{name} {driver}".lower()
    return any(marker in haystack for marker in _VIRTUAL_NAME_MARKERS)


def _classify_gpu(
    vendor_hex: str,
    device_hex: str,
    name: str,
    *,
    vram_bytes: int | None,
    gtt_bytes: int | None,
    kfd_uma_hint: bool = False,
) -> tuple[str, bool, bool]:
    """Return ``(vendor, is_integrated, is_uma)``."""
    vhex = vendor_hex.lower()
    dhex = device_hex.lower()
    lowered = name.lower()
    vendor = _PCI_VENDOR_NAMES.get(vhex, "other")
    if vendor == "other":
        if "nvidia" in lowered:
            vendor = "nvidia"
        elif "amd" in lowered or "radeon" in lowered or "advanced micro devices" in lowered:
            vendor = "amd"
        elif "intel" in lowered:
            vendor = "intel"

    if vendor == "nvidia":
        return vendor, False, False

    if vendor == "amd":
        if dhex in _AMD_IGPU_DEVICE_IDS:
            return vendor, True, True
        if any(marker in lowered for marker in _AMD_DGPU_MARKERS):
            return vendor, False, False
        if any(marker in lowered for marker in _AMD_IGPU_MARKERS):
            return vendor, True, True
        if kfd_uma_hint:
            return vendor, True, True
        if (
            vram_bytes is not None
            and 0 < vram_bytes <= 2 * _GIB
            and (gtt_bytes is None or gtt_bytes > vram_bytes)
        ):
            return vendor, True, True
        return vendor, False, False

    if vendor == "intel":
        if any(marker in lowered for marker in _INTEL_DGPU_MARKERS):
            return vendor, False, False
        if vram_bytes is not None and vram_bytes >= 4 * _GIB:
            return vendor, False, False
        return vendor, True, True

    return vendor, False, False


def _read_kfd_nodes(
    sysfs_base: Path,
    allowed_roots: tuple[Path, ...],
) -> list[dict[str, object]]:
    nodes_dir = sysfs_base / "kfd" / "kfd" / "topology" / "nodes"
    if not nodes_dir.is_dir() or nodes_dir.is_symlink():
        return []
    nodes: list[dict[str, object]] = []
    try:
        entries = sorted(nodes_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return []
    for node_dir in entries:
        if node_dir.is_symlink() or not node_dir.is_dir():
            continue
        raw_props = _read_bounded_file(node_dir / "properties", allowed_roots)
        if not raw_props:
            continue
        props = _parse_kfd_properties(raw_props)
        gfx_ver = props.get("gfx_target_version", 0)
        simd_count = props.get("simd_count", 0)
        if gfx_ver <= 0 and simd_count <= 0:
            continue
        simd_per_cu = props.get("simd_per_cu", 0)
        cu_count = (
            simd_count // simd_per_cu
            if simd_count > 0 and simd_per_cu > 0
            else (simd_count // 2 if simd_count > 0 else None)
        )
        vendor_id = props.get("vendor_id", 0)
        device_id = props.get("device_id", 0)
        render_minor = props.get("drm_render_minor", 0)
        local_vram = 0
        system_bank = False
        mem_banks_dir = node_dir / "mem_banks"
        if mem_banks_dir.is_dir() and not mem_banks_dir.is_symlink():
            try:
                bank_dirs = sorted(mem_banks_dir.iterdir(), key=lambda p: p.name)
            except OSError:
                bank_dirs = []
            for bank in bank_dirs:
                if bank.is_symlink() or not bank.is_dir():
                    continue
                bank_raw = _read_bounded_file(bank / "properties", allowed_roots)
                if not bank_raw:
                    continue
                bank_props = _parse_kfd_properties(bank_raw)
                heap_type = bank_props.get("heap_type", 0)
                size = bank_props.get("size_in_bytes", 0)
                if heap_type in (1, 2) and size > 0:
                    local_vram += size
                elif heap_type == 0 and size > 0:
                    system_bank = True
        nodes.append({
            "vendor_hex": f"{vendor_id:04x}" if vendor_id > 0 else "",
            "device_hex": f"{device_id:04x}" if device_id > 0 else "",
            "drm_render_minor": render_minor if render_minor > 0 else None,
            "gfx_target": _decode_gfx_target_version(gfx_ver),
            "cu_count": cu_count,
            "local_vram_bytes": local_vram if local_vram > 0 else None,
            "uma_hint": bool(system_bank and local_vram <= 2 * _GIB),
        })
    return nodes


def _discover_linux_gpus(
    sysfs_root: Path = Path("/sys/class"),
) -> tuple[GpuDeviceDescriptor, ...]:
    """Zero-VRAM Linux GPU discovery from ``sysfs`` DRM + KFD topology."""
    try:
        base = sysfs_root.resolve(strict=True)
    except OSError:
        return ()
    if not base.is_dir():
        return ()
    is_real_sysfs = str(base) == "/sys/class"
    allowed_roots: tuple[Path, ...] = (
        (base, Path("/sys/devices")) if is_real_sysfs else (base,)
    )
    drm_dir = base / "drm"
    if not drm_dir.is_dir() or drm_dir.is_symlink():
        return ()

    kfd_nodes = _read_kfd_nodes(base, allowed_roots)
    matched_kfd_indices: set[int] = set()
    try:
        drm_entries = sorted(drm_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return ()

    allowed_prefixes = tuple(
        os.path.realpath(os.fspath(r)).rstrip(os.sep) + os.sep for r in allowed_roots
    )
    devices: list[GpuDeviceDescriptor] = []
    seen_identities: set[str] = set()
    for card in drm_entries:
        if not _CARD_RE.match(card.name):
            continue
        device_dir = card / "device"
        device_dir_str = os.fspath(device_dir)
        if os.path.islink(device_dir_str) and not is_real_sysfs:
            # Fixtures must remain strictly inside sysfs_root without symlink escapes.
            continue
        resolved_dev_str = os.path.realpath(device_dir_str)
        if not resolved_dev_str.startswith(allowed_prefixes) or not os.path.isdir(resolved_dev_str):
            continue
        resolved_dev = Path(resolved_dev_str)
        identity = os.path.normcase(resolved_dev_str)
        if identity in seen_identities:
            continue
        seen_identities.add(identity)

        vendor_hex = _parse_hex_id(_read_bounded_file(resolved_dev / "vendor", allowed_roots))
        device_hex = _parse_hex_id(_read_bounded_file(resolved_dev / "device", allowed_roots))
        uevent = _parse_uevent(_read_bounded_file(resolved_dev / "uevent", allowed_roots))
        pci_id_uevent = uevent.get("PCI_ID", "")
        if (not vendor_hex or not device_hex) and ":" in pci_id_uevent:
            u_ven, u_dev = pci_id_uevent.split(":", 1)
            vendor_hex = vendor_hex or _parse_hex_id(u_ven)
            device_hex = device_hex or _parse_hex_id(u_dev)
        if not vendor_hex:
            continue

        driver = uevent.get("DRIVER", "")
        if not driver:
            driver_link_str = os.fspath(resolved_dev / "driver")
            try:
                if os.path.islink(driver_link_str) and is_real_sysfs:
                    driver_real_str = os.path.realpath(driver_link_str)
                    if driver_real_str.startswith(allowed_prefixes):
                        driver = os.path.basename(driver_real_str)
            except OSError:
                driver = ""

        render_node = ""
        render_minor: int | None = None
        dev_drm = resolved_dev / "drm"
        if dev_drm.is_dir() and not dev_drm.is_symlink():
            try:
                for entry in sorted(dev_drm.iterdir(), key=lambda p: p.name):
                    match = _RENDER_RE.match(entry.name)
                    if match:
                        render_node = entry.name
                        render_minor = int(match.group(1))
                        break
            except OSError:
                pass

        kfd_match: dict[str, object] | None = None
        if render_minor is not None:
            for idx, node in enumerate(kfd_nodes):
                if idx in matched_kfd_indices:
                    continue
                if node.get("drm_render_minor") == render_minor:
                    kfd_match = node
                    matched_kfd_indices.add(idx)
                    break
        if kfd_match is None and vendor_hex and device_hex:
            for idx, node in enumerate(kfd_nodes):
                if idx in matched_kfd_indices:
                    continue
                if (
                    node.get("vendor_hex") == vendor_hex
                    and node.get("device_hex") == device_hex
                ):
                    kfd_match = node
                    matched_kfd_indices.add(idx)
                    break

        vram_bytes = _parse_int(_read_bounded_file(resolved_dev / "mem_info_vram_total", allowed_roots))
        if vram_bytes is None and kfd_match is not None:
            raw_local = kfd_match.get("local_vram_bytes")
            if isinstance(raw_local, int):
                vram_bytes = raw_local
        gtt_bytes = _parse_int(_read_bounded_file(resolved_dev / "mem_info_gtt_total", allowed_roots))

        label = (
            _read_bounded_file(resolved_dev / "product_name", allowed_roots)
            or _read_bounded_file(resolved_dev / "label", allowed_roots)
        )
        pci_id = f"{vendor_hex}:{device_hex}" if vendor_hex and device_hex else vendor_hex
        name = label or _KNOWN_DEVICE_NAMES.get(pci_id, "")
        if _is_virtual_adapter(vendor_hex, name, driver):
            continue

        kfd_uma_hint = bool(kfd_match.get("uma_hint")) if kfd_match is not None else False
        vendor, is_integrated, is_uma = _classify_gpu(
            vendor_hex,
            device_hex,
            name,
            vram_bytes=vram_bytes,
            gtt_bytes=gtt_bytes,
            kfd_uma_hint=kfd_uma_hint,
        )
        if not name:
            role = "iGPU" if is_integrated else "GPU"
            name = f"{vendor.upper()} {role} ({pci_id})" if pci_id else f"{vendor.upper()} {role}"

        gfx_target = str(kfd_match.get("gfx_target") or "") if kfd_match is not None else ""
        raw_cu = kfd_match.get("cu_count") if kfd_match is not None else None
        cu_count = raw_cu if isinstance(raw_cu, int) and raw_cu > 0 else None
        devices.append(
            GpuDeviceDescriptor(
                vendor=vendor,
                name=name,
                pci_id=pci_id,
                driver=driver,
                gfx_target=gfx_target,
                is_integrated=is_integrated,
                is_uma=is_uma,
                vram_bytes=vram_bytes,
                gtt_bytes=gtt_bytes,
                cu_count=cu_count,
                drm_card=card.name,
                render_node=render_node,
                probe="linux-sysfs",
            )
        )
    return tuple(devices)


def _decode_win_memory_bytes(raw: object) -> int | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    if isinstance(raw, (bytes, bytearray)) and len(raw) in (4, 8):
        value = int.from_bytes(bytes(raw), byteorder="little", signed=False)
        return value if value > 0 else None
    return None


def _decode_win_text(raw: object) -> str:
    if raw is None:
        return ""
    if isinstance(raw, (bytes, bytearray)):
        text = bytes(raw).decode("utf-16le", errors="ignore")
        if not text.strip("\x00 "):
            text = bytes(raw).decode("utf-8", errors="ignore")
        return text.replace("\x00", "").strip()
    if isinstance(raw, list):
        return " ".join(str(item) for item in raw if item).replace("\x00", "").strip()
    return str(raw).replace("\x00", "").strip()


def _query_nvidia_smi_rows(
    runner: Callable[..., Any] | None = None,
) -> list[dict[str, object]]:
    run_fn = runner or subprocess.run
    out = None
    for timeout_s in (8.0, 8.0):
        try:
            out = run_fn(
                [
                    "nvidia-smi",
                    "--query-gpu=name,pci.device_id,memory.total",
                    "--format=csv,noheader,nounits",
                ],
                capture_output=True,
                text=True,
                timeout=timeout_s,
            )
            break
        except subprocess.TimeoutExpired:
            continue
        except Exception:
            return []
    if out is None or out.returncode != 0:
        return []
    rows: list[dict[str, object]] = []
    for line in str(out.stdout).splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) < 3:
            continue
        name = ",".join(parts[:-2]).strip()
        raw_pci, raw_mem = parts[-2], parts[-1]
        pci_id = ""
        cleaned_pci = raw_pci.lower().removeprefix("0x")
        if len(cleaned_pci) >= 8 and all(ch in "0123456789abcdef" for ch in cleaned_pci[:8]):
            dev_hex = cleaned_pci[:4]
            ven_hex = cleaned_pci[4:8]
            pci_id = f"{ven_hex}:{dev_hex}"
        try:
            mem_mib = float(raw_mem)
            vram_bytes = int(round(mem_mib * 1024 * 1024)) if math.isfinite(mem_mib) and mem_mib > 0 else 0
        except (ValueError, OverflowError):
            vram_bytes = 0
        rows.append({
            "name": name or "NVIDIA GPU",
            "pci_id": pci_id,
            "vram_bytes": vram_bytes if vram_bytes > 0 else None,
        })
    return rows


def _discover_windows_gpus(
    *,
    registry: Any = None,
    enrich_nvidia: bool = True,
    nvidia_runner: Callable[..., Any] | None = None,
) -> tuple[GpuDeviceDescriptor, ...]:
    """Zero-VRAM Windows GPU discovery from Display class registry keys."""
    if registry is None:
        if sys.platform != "win32":
            return ()
        try:
            import winreg

            registry = winreg
        except Exception:
            return ()

    access = int(getattr(registry, "KEY_READ", 0)) | int(
        getattr(registry, "KEY_WOW64_64KEY", 0)
    )

    def _open_key(parent: Any, subkey: str) -> Any:
        try:
            return registry.OpenKey(parent, subkey, 0, access)
        except TypeError:
            return registry.OpenKey(parent, subkey)

    try:
        root = _open_key(registry.HKEY_LOCAL_MACHINE, _WIN_DISPLAY_CLASS_PATH)
    except OSError:
        return ()

    devices: list[GpuDeviceDescriptor] = []
    seen_by_pci: dict[tuple[str, str], int] = {}
    seen_by_name: set[tuple[str, str]] = set()
    try:
        subkey_count = int(registry.QueryInfoKey(root)[0])
        for index in range(subkey_count):
            try:
                child_name = str(registry.EnumKey(root, index))
            except OSError:
                continue
            if not _WIN_SUBKEY_RE.match(child_name):
                continue
            try:
                child = _open_key(root, child_name)
            except OSError:
                continue
            try:
                values: dict[str, object] = {}
                value_count = int(registry.QueryInfoKey(child)[1])
                for value_index in range(value_count):
                    try:
                        key, value, _kind = registry.EnumValue(child, value_index)
                        values[str(key)] = value
                    except OSError:
                        continue
            finally:
                registry.CloseKey(child)

            driver_desc = _decode_win_text(values.get("DriverDesc"))
            adapter_str = _decode_win_text(values.get("HardwareInformation.AdapterString"))
            name = driver_desc or adapter_str
            matching_id = _decode_win_text(values.get("MatchingDeviceId"))
            provider = _decode_win_text(values.get("ProviderName"))
            vendor_hex, device_hex = _parse_pci_ven_dev(matching_id)
            if not name and not vendor_hex:
                continue
            if _is_virtual_adapter(vendor_hex, f"{name} {adapter_str} {provider}"):
                continue

            vram_bytes = _decode_win_memory_bytes(values.get("HardwareInformation.qwMemorySize"))
            if vram_bytes is None:
                vram_bytes = _decode_win_memory_bytes(values.get("HardwareInformation.MemorySize"))
            pci_id = f"{vendor_hex}:{device_hex}" if vendor_hex and device_hex else ""
            vendor, is_integrated, is_uma = _classify_gpu(
                vendor_hex,
                device_hex,
                f"{name} {provider}",
                vram_bytes=vram_bytes,
                gtt_bytes=None,
            )
            if not name:
                name = _KNOWN_DEVICE_NAMES.get(pci_id, f"{vendor.upper()} GPU ({pci_id})")
            candidate = GpuDeviceDescriptor(
                vendor=vendor,
                name=name,
                pci_id=pci_id,
                driver=provider,
                is_integrated=is_integrated,
                is_uma=is_uma,
                vram_bytes=vram_bytes,
                drm_card=child_name,
                probe="windows-registry",
            )
            if pci_id:
                pci_key = (vendor, pci_id)
                existing_idx = seen_by_pci.get(pci_key)
                if existing_idx is not None:
                    prev = devices[existing_idx]
                    prev_score = (prev.vram_bytes or 0, 0 if "display adapter" in prev.name.lower() else len(prev.name))
                    cand_score = (candidate.vram_bytes or 0, 0 if "display adapter" in candidate.name.lower() else len(candidate.name))
                    if cand_score > prev_score:
                        devices[existing_idx] = candidate
                    continue
                seen_by_pci[pci_key] = len(devices)
            else:
                name_key = (vendor, name.lower())
                if name_key in seen_by_name:
                    continue
                seen_by_name.add(name_key)
            devices.append(candidate)
    finally:
        registry.CloseKey(root)

    if enrich_nvidia and any(dev.vendor == "nvidia" and dev.is_discrete for dev in devices):
        smi_rows = _query_nvidia_smi_rows(runner=nvidia_runner)
        if smi_rows:
            smi_by_pci = {
                str(row["pci_id"]).lower(): row
                for row in smi_rows
                if row.get("pci_id")
            }
            enriched: list[GpuDeviceDescriptor] = []
            for dev in devices:
                if dev.vendor != "nvidia" or not dev.is_discrete:
                    enriched.append(dev)
                    continue
                row = smi_by_pci.get(dev.pci_id.lower())
                if row is None and len(smi_rows) == 1 and sum(1 for d in devices if d.vendor == "nvidia" and d.is_discrete) == 1:
                    row = smi_rows[0]
                if row is None:
                    enriched.append(dev)
                    continue
                raw_vram = row.get("vram_bytes")
                new_vram = (
                    raw_vram
                    if isinstance(raw_vram, int) and raw_vram > 0
                    else dev.vram_bytes
                )
                new_name = str(row.get("name") or dev.name)
                enriched.append(
                    GpuDeviceDescriptor(
                        vendor=dev.vendor,
                        name=new_name,
                        pci_id=dev.pci_id or str(row.get("pci_id") or ""),
                        driver=dev.driver,
                        gfx_target=dev.gfx_target,
                        is_integrated=False,
                        is_uma=False,
                        vram_bytes=new_vram,
                        gtt_bytes=dev.gtt_bytes,
                        cu_count=dev.cu_count,
                        drm_card=dev.drm_card,
                        render_node=dev.render_node,
                        probe=dev.probe,
                    )
                )
            return tuple(enriched)
    return tuple(devices)


def discover_gpus(
    *,
    sysfs_root: Path = Path("/sys/class"),
    registry: Any = None,
    platform_name: str | None = None,
    enrich_nvidia: bool = True,
    nvidia_runner: Callable[..., Any] | None = None,
) -> tuple[GpuDeviceDescriptor, ...]:
    """Discover discrete and integrated/UMA GPUs with zero GPU context init."""
    plat = (platform_name or sys.platform).lower()
    if registry is not None or plat.startswith("win"):
        return _discover_windows_gpus(
            registry=registry,
            enrich_nvidia=enrich_nvidia,
            nvidia_runner=nvidia_runner,
        )
    if plat.startswith("linux"):
        return _discover_linux_gpus(sysfs_root=sysfs_root)
    return ()


def probe_nvidia_gpu() -> tuple[bool, float | None]:
    """Return ``(gpu_present, vram_gb)`` from a bounded NVIDIA probe."""
    out = None
    for timeout_s in (8.0, 8.0):
        try:
            out = subprocess.run(
                [
                    "nvidia-smi",
                    "--query-gpu=memory.total",
                    "--format=csv,noheader,nounits",
                ],
                capture_output=True,
                text=True,
                timeout=timeout_s,
            )
            break
        except subprocess.TimeoutExpired:
            continue
        except Exception:
            return (False, None)
    if out is None or out.returncode != 0:
        return (False, None)
    best_mib = 0.0
    for line in out.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            best_mib = max(best_mib, float(line))
        except ValueError:
            continue
    if best_mib <= 0:
        return (False, None)
    return (True, round(best_mib / 1024.0, 1))


__all__ = ["GpuDeviceDescriptor", "discover_gpus", "probe_nvidia_gpu"]
