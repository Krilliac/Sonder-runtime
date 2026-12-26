"""CPU-only UMA iGPU admission guard (Wave-21 lane08).

All hardware facts are injected or read as bounded sysfs/proc text. Never
opens a GPU device node, starts a child process, or imports a GPU package.
"""
from __future__ import annotations

import json
import os
import re
import stat
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any


class IsolationBlocked(RuntimeError):
    """Admission lacks a complete, current isolation proof."""


_RENDER = re.compile(r"^/dev/dri/renderD[0-9]{1,10}$")
_BDF = re.compile(r"^[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]$")
_PCI_ID = re.compile(r"^0x[0-9a-f]{4}$")
_MANIFEST_NAME = re.compile(r"^[A-Za-z0-9_.-]+\.json$")
_IGPU_IDS = frozenset({"0x1900", "0x13c0"})


def _text(path: Path) -> str:
    with path.open("r", encoding="utf-8") as stream:
        value = stream.read(4097)
    if len(value) > 4096:
        raise ValueError("metadata exceeds bounded text limit")
    return value.strip()


def _device_number(text: str) -> tuple[int, int]:
    if not re.fullmatch(r"[0-9]{1,10}:[0-9]{1,10}", text):
        raise ValueError("invalid device number")
    major, minor = text.split(":")
    return int(major), int(minor)


def _fd_device_number(path: Path) -> tuple[int, int] | None:
    info = path.stat()
    if not stat.S_ISCHR(info.st_mode):
        return None
    rdev = getattr(info, "st_rdev", None)
    major_fn = getattr(os, "major", None)
    minor_fn = getattr(os, "minor", None)
    if rdev is None or not callable(major_fn) or not callable(minor_fn):
        return None
    return int(major_fn(rdev)), int(minor_fn(rdev))


def detect_kfd_shared_render_locks(
    proc_root: str | Path,
    sys_class_drm: str | Path,
    *,
    training_pids: Sequence[int] = (),
    protected_render_nodes: Sequence[str] = ("/dev/dri/renderD129",),
    readlink: Callable[[Path], str] | None = None,
    fd_device_number: Callable[[Path], tuple[int, int] | None] | None = None,
    max_processes: int = 32768,
    max_fds_per_process: int = 32768,
    max_total_fds: int = 262144,
) -> dict[str, Any]:
    """Rescan supplied proc/sys roots without opening GPU device nodes."""
    proc = Path(proc_root)
    drm = Path(sys_class_drm)
    link_reader: Callable[[Path], str] = readlink if readlink is not None else os.readlink
    number_reader: Callable[[Path], tuple[int, int] | None] | None = (
        fd_device_number if fd_device_number is not None else (_fd_device_number if readlink is None else None)
    )
    reasons: set[str] = set()
    uncertainties: set[str] = set()
    devices: dict[str, dict[str, object]] = {}
    holders: list[dict[str, object]] = []
    protected = set(protected_render_nodes)
    number_to_node: dict[tuple[int, int], str] = {}
    drm_majors: set[int] = set()
    training = {int(pid) for pid in training_pids}
    if any(not _RENDER.fullmatch(node) for node in protected):
        raise ValueError("invalid protected render node")
    if not 1 <= max_processes <= 32768 or not 1 <= max_fds_per_process <= 32768:
        raise ValueError("per-process scan limits outside bounded range")
    if not 1 <= max_total_fds <= 262144:
        raise ValueError("total FD scan limit outside bounded range")
    try:
        with os.scandir(drm) as entries:
            for entry in entries:
                node = "/dev/dri/" + entry.name
                if not _RENDER.fullmatch(node):
                    continue
                device_root = Path(entry.path) / "device"
                vendor = _text(device_root / "vendor").lower()
                device = _text(device_root / "device").lower()
                if not _PCI_ID.fullmatch(vendor) or not _PCI_ID.fullmatch(device):
                    raise ValueError("invalid PCI identity")
                uevent = dict(
                    line.split("=", 1)
                    for line in _text(device_root / "uevent").splitlines()
                    if "=" in line
                )
                bdf = uevent.get("PCI_SLOT_NAME", "").lower()
                if not _BDF.fullmatch(bdf):
                    raise ValueError("missing PCI identity")
                is_igpu = vendor == "0x1002" and device in _IGPU_IDS
                devices[node] = {
                    "vendor_id": vendor,
                    "device_id": device,
                    "pci_bdf": bdf,
                    "is_known_igpu": is_igpu,
                }
                if len(devices) > 4096:
                    raise ValueError("DRM inventory limit reached")
                if not is_igpu:
                    protected.add(node)
                if number_reader is not None:
                    number = _device_number(_text(Path(entry.path) / "dev"))
                    if number in number_to_node:
                        raise ValueError("duplicate DRM device number")
                    number_to_node[number] = node
                    drm_majors.add(number[0])
    except (OSError, ValueError):
        uncertainties.add("DRM inventory unreadable or incomplete")
    if not devices:
        uncertainties.add("DRM render inventory empty")
    if number_reader is not None:
        try:
            kfd_root = os.path.normcase(os.path.realpath(str(drm.parent)))
            kfd_pfx = kfd_root.rstrip(os.sep) + os.sep
            kfd_dev = os.path.normcase(os.path.realpath(str(drm.parent / "kfd" / "kfd" / "dev")))
            if not kfd_dev.startswith(kfd_pfx):
                raise ValueError("KFD dev path escapes sysfs parent")
            kfd_info = os.lstat(kfd_dev)
            if stat.S_ISLNK(kfd_info.st_mode) or not stat.S_ISREG(kfd_info.st_mode):
                raise ValueError("KFD dev entry is not a regular file")
            kfd_number = _device_number(_text(Path(kfd_dev)))
            if kfd_number in number_to_node:
                raise ValueError("KFD/DRM device number collision")
            number_to_node[kfd_number] = "/dev/kfd"
        except (OSError, ValueError):
            uncertainties.add("KFD device number unavailable")

    process_count = 0
    fd_count = 0
    try:
        with os.scandir(proc) as entries:
            for entry in entries:
                if not entry.name.isdecimal():
                    continue
                process_count += 1
                if process_count > max_processes:
                    uncertainties.add("process scan limit reached")
                    break
                pid = int(entry.name)
                pid_root = Path(entry.path)
                process_holds: set[str] = set()
                try:
                    with os.scandir(pid_root / "fd") as fds:
                        per_process = 0
                        for fd in fds:
                            per_process += 1
                            fd_count += 1
                            if fd_count > max_total_fds:
                                uncertainties.add("total FD scan limit reached")
                                break
                            if per_process > max_fds_per_process:
                                uncertainties.add("FD scan limit reached")
                                break
                            try:
                                path = Path(fd.path)
                                target = str(link_reader(path))
                                fd_num = number_reader(path) if number_reader is not None else None
                            except FileNotFoundError:
                                if pid_root.exists():
                                    uncertainties.add("FD vanished during active PID scan")
                                continue
                            except OSError:
                                uncertainties.add("FD link inaccessible")
                                continue
                            target = target.removesuffix(" (deleted)")
                            if fd_num is not None:
                                mapped = number_to_node.get(fd_num)
                                if mapped:
                                    process_holds.add(mapped)
                                elif fd_num[0] in drm_majors:
                                    uncertainties.add("unrecognized DRM character device held")
                            if len(target) > 4096:
                                uncertainties.add("FD target text exceeds limit")
                                continue
                            if target == "/dev/kfd" or _RENDER.fullmatch(target):
                                process_holds.add(target)
                except FileNotFoundError:
                    if pid_root.exists():
                        uncertainties.add("active PID FD directory missing")
                    continue
                except OSError:
                    uncertainties.add("PID FD directory inaccessible")
                    continue
                if process_holds:
                    blocked = (
                        "/dev/kfd" in process_holds
                        or bool(process_holds & protected)
                        or pid in training
                        or any(node != "/dev/kfd" and node not in devices for node in process_holds)
                    )
                    holders.append({"pid": pid, "nodes": sorted(process_holds), "blocks": blocked})
                    if blocked:
                        reasons.add("KFD or protected render node held")
                if fd_count > max_total_fds:
                    break
    except OSError:
        uncertainties.add("proc inventory inaccessible")

    return {
        "blocked": bool(reasons or uncertainties),
        "complete": not uncertainties,
        "reasons": sorted(reasons),
        "uncertainties": sorted(uncertainties),
        "holders": holders,
        "devices": devices,
        "processes_scanned": min(process_count, max_processes),
        "fds_scanned": min(fd_count, max_total_fds),
        "snapshot_only": True,
    }


def validate_windows_registry_fixture(
    registry: Mapping[str, object],
    approved_manifest: str,
    expected_device_id: str,
    expected_pci_bdf: str = "",
) -> dict[str, object]:
    """Validate supplied registry export data without accessing the live registry."""
    reasons: list[str] = []
    if not registry.get("complete"):
        reasons.append("registry inventory incomplete")
    raw_adapters = registry.get("adapters", ())
    adapters = raw_adapters if isinstance(raw_adapters, Sequence) and not isinstance(raw_adapters, (str, bytes)) else ()
    matches = [
        item
        for item in adapters
        if isinstance(item, Mapping)
        and str(item.get("vendor_id", "")).lower() == "0x1002"
        and str(item.get("device_id", "")).lower() == expected_device_id
        and item.get("integrated") is True
        and (not expected_pci_bdf or str(item.get("pci_bdf", "")).lower() == expected_pci_bdf)
    ]
    if len(matches) != 1:
        reasons.append("expected integrated PCI adapter is ambiguous")
    raw_drivers = registry.get("drivers", ())
    drivers = raw_drivers if isinstance(raw_drivers, Sequence) and not isinstance(raw_drivers, (str, bytes)) else ()
    enabled = [item for item in drivers if isinstance(item, Mapping) and item.get("enabled") is True]
    approved_key = os.path.normcase(os.path.abspath(approved_manifest))
    matching = [
        item
        for item in enabled
        if os.path.normcase(os.path.abspath(str(item.get("manifest", "")))) == approved_key
        and str(item.get("vendor_id", "")).lower() == "0x1002"
    ]
    if len(matching) != 1:
        reasons.append("approved AMD ICD registry entry missing or ambiguous")
    return {"valid": not reasons, "reasons": reasons, "live_registry_queried": False}


def build_igpu_isolated_env(
    base_env: Mapping[str, str],
    *,
    platform_name: str,
    igpu_index: int,
    manifest_path: str | Path,
    allowed_manifest_paths: Sequence[str | Path],
    allowed_library_paths: Sequence[str | Path],
    expected_device_id: str,
    expected_pci_bdf: str,
    admission: Mapping[str, object],
    scan_result: Mapping[str, Any] | None = None,
    manifest_document: Mapping[str, object] | None = None,
    fixture_mode: bool = False,
    loader_filter_supported: bool = False,
    windows_registry_fixture: Mapping[str, object] | None = None,
    physical_device_scope_proven: bool = False,
) -> dict[str, str]:
    """Construct a child-only Vulkan environment after fail-closed admission."""
    platform_key = platform_name.lower()
    if platform_key not in {"linux", "windows"}:
        raise IsolationBlocked("unsupported platform")
    if type(igpu_index) is not int or igpu_index != 0:
        raise IsolationBlocked("singleton filtered Vulkan device index must be zero")
    eff_device_id = expected_device_id.lower()
    eff_bdf = expected_pci_bdf.lower()
    if eff_device_id not in _IGPU_IDS or not _BDF.fullmatch(eff_bdf):
        raise IsolationBlocked("exact integrated PCI identity required")
    if eff_device_id != {"linux": "0x1900", "windows": "0x13c0"}[platform_key]:
        raise IsolationBlocked("integrated PCI identity does not match the host policy")
    if platform_key == "windows" and fixture_mode is not True:
        raise IsolationBlocked("Windows activation is unavailable in this prototype stage")
    if loader_filter_supported is not True:
        raise IsolationBlocked("loader filtering support must be attested before admission")
    if admission.get("exclusive_lease_held") is not True:
        raise IsolationBlocked("training activation lease required")
    if admission.get("device_acl_enforced") is not True or admission.get("kfd_denied") is not True:
        raise IsolationBlocked("OS device access isolation required")
    if admission.get("fresh_scan_required") is not True:
        raise IsolationBlocked("fresh scan before context creation required")

    manifest = Path(manifest_path).resolve()
    if not _MANIFEST_NAME.fullmatch(manifest.name):
        raise IsolationBlocked("manifest basename contains loader selector syntax")
    manifest_location = str(manifest)[len(manifest.anchor) :]
    if any(ord(char) < 32 or char in ",;:*?[]" for char in manifest_location):
        raise IsolationBlocked("manifest path contains loader list or glob syntax")
    allowed = {Path(item).resolve() for item in allowed_manifest_paths}
    if manifest not in allowed or manifest.suffix.lower() != ".json":
        raise IsolationBlocked("manifest outside explicit allowlist")
    if any(part in manifest.name.lower() for part in ("nvidia", "nvoglv", "intel")):
        raise IsolationBlocked("manifest is not an approved AMD ICD")
    if manifest_document is not None:
        if fixture_mode is not True:
            raise IsolationBlocked("injected manifest requires explicit fixture mode")
        document: object = manifest_document
    else:
        manifest_real = os.path.normcase(os.path.realpath(str(manifest_path)))
        allowed_prefixes = tuple(
            os.path.normcase(os.path.realpath(str(Path(item).resolve().parent))).rstrip(os.sep) + os.sep
            for item in allowed_manifest_paths
        )
        if not allowed_prefixes or not any(manifest_real.startswith(pfx) for pfx in allowed_prefixes):
            raise IsolationBlocked("manifest realpath outside approved directory prefixes")
        flags = (
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_BINARY", 0)
        )
        fd: int | None = None
        try:
            fd = os.open(manifest_real, flags)
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink > 1 or st.st_size > 65536:
                raise ValueError("manifest unsafe or too large")
            chunks: list[bytes] = []
            read_total = 0
            while read_total < 65537:
                chunk = os.read(fd, min(16384, 65537 - read_total))
                if not chunk:
                    break
                chunks.append(chunk)
                read_total += len(chunk)
            raw_manifest = b"".join(chunks)
            if len(raw_manifest) > 65536:
                raise ValueError("manifest too large")
            document = json.loads(raw_manifest.decode("utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            raise IsolationBlocked("manifest unreadable") from None
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
    if not isinstance(document, Mapping) or not isinstance(document.get("ICD"), Mapping):
        raise IsolationBlocked("manifest lacks an ICD object")
    icd_obj = document["ICD"]
    library_text = icd_obj.get("library_path", "")
    if not isinstance(library_text, str):
        raise IsolationBlocked("ICD library path must be text")
    library = Path(library_text)
    if not library_text or not library.is_absolute():
        raise IsolationBlocked("ICD library requires an absolute trusted path")
    if library.resolve() not in {Path(item).resolve() for item in allowed_library_paths}:
        raise IsolationBlocked("ICD library outside explicit allowlist")
    if any(part in library.name.lower() for part in ("nvidia", "nvoglv", "intel", "libglx")):
        raise IsolationBlocked("ICD library is not an approved AMD Vulkan library")

    raw_allowed_nodes = admission.get("allowed_render_nodes", ())
    allowed_nodes = (
        set(raw_allowed_nodes)
        if isinstance(raw_allowed_nodes, Sequence) and not isinstance(raw_allowed_nodes, (str, bytes))
        else set()
    )
    if platform_key == "linux":
        if scan_result is None or scan_result.get("blocked") is not False or scan_result.get("complete") is not True:
            raise IsolationBlocked("KFD/render scan blocks activation")
        scan_devices = scan_result.get("devices", {})
        matches = [
            node
            for node, device in (scan_devices.items() if isinstance(scan_devices, Mapping) else ())
            if isinstance(device, Mapping)
            and device.get("vendor_id") == "0x1002"
            and device.get("device_id") == eff_device_id
            and device.get("pci_bdf") == eff_bdf
            and device.get("is_known_igpu") is True
        ]
        if len(matches) != 1 or allowed_nodes != set(matches):
            raise IsolationBlocked("OS allowlist must contain exactly the expected integrated render node")
    else:
        registry = validate_windows_registry_fixture(
            windows_registry_fixture or {}, str(manifest), eff_device_id, eff_bdf
        )
        if not registry["valid"] or physical_device_scope_proven is not True:
            raise IsolationBlocked("Windows shared-ICD adapter isolation lacks proof")

    unsafe_exact = {
        "LD_PRELOAD",
        "LD_LIBRARY_PATH",
        "DYLD_INSERT_LIBRARIES",
        "DRI_PRIME",
        "AMD_VULKAN_ICD",
        "MESA_VK_DEVICE_SELECT",
        "MESA_VK_DEVICE_SELECT_FORCE_DEFAULT_DEVICE",
        "NODEVICE_SELECT",
        "GGML_BACKEND_DL_PATH",
        "GGML_BACKEND_PATH",
        "SONDER_REQUIRE_IGPU_ISOLATION",
        "PYTHONPATH",
        "PYTHONHOME",
        "PYTHONSTARTUP",
        "PYTHONUSERBASE",
    }
    unsafe_prefixes = (
        "VK_",
        "GGML_VK_",
        "GGML_BACKEND_",
        "CUDA_",
        "HIP_",
        "ROCR_",
        "ROCM_",
        "HSA_",
        "GPU_DEVICE_",
        "OMP_",
        "AMD_",
        "MESA_",
        "RADV_",
        "NVIDIA_",
        "__NV_",
        "__GL_",
        "__EGL_",
        "EGL_",
        "GL_",
        "LIBGL_",
        "LIBVA_",
        "GBM_",
        "GALLIUM_",
        "OPENCL_",
        "OCL_",
        "LD_",
        "DYLD_",
    )
    env = {
        str(key): str(value)
        for key, value in base_env.items()
        if str(key).upper() not in unsafe_exact
        and not str(key).upper().startswith(unsafe_prefixes)
    }
    env.update(
        {
            "CUDA_VISIBLE_DEVICES": "-1",
            "HIP_VISIBLE_DEVICES": "",
            "ROCR_VISIBLE_DEVICES": "",
            "OMP_NUM_THREADS": "2",
            "GGML_VK_VISIBLE_DEVICES": str(igpu_index),
            "VK_DRIVER_FILES": str(manifest),
            "VK_ICD_FILENAMES": str(manifest),
            "VK_LOADER_DRIVERS_SELECT": manifest.name,
            "VK_LOADER_LAYERS_DISABLE": "*",
            "SONDER_REQUIRE_IGPU_ISOLATION": "1",
        }
    )
    return env


__all__ = [
    "IsolationBlocked",
    "build_igpu_isolated_env",
    "detect_kfd_shared_render_locks",
    "validate_windows_registry_fixture",
]
