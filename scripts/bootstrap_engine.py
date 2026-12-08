"""One-click local engine bootstrap for bundled Sonder Runtime installs.

The lightweight path uses host Python and a local Sonder Inference server
(``sonder-infer serve``). A sealed platform engine bundle supplies Python and
model weights for a strictly offline setup. Both paths verify Python runtime
dependencies, Sonder Inference reachability, and served models.
"""
from __future__ import annotations

import sys as _sonder_sys
from pathlib import Path as _SonderPath
_SONDER_REPO_ROOT = _SonderPath(__file__).resolve().parents[1]
for _sonder_p in (str(_SONDER_REPO_ROOT / "scripts"), str(_SONDER_REPO_ROOT / "runtime"), str(_SONDER_REPO_ROOT)):
    if _sonder_p not in _sonder_sys.path:
        _sonder_sys.path.insert(0, _sonder_p)
import argparse
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

import engine_bundle
import adaptive_training
from sonder_runtime.adapters.inference import ollama_endpoint
from sonder_runtime.domain import model_sizing
from sonder_runtime.platform import system_profile

from sonder_runtime.adapters.model_list_consumers import values as _list_values


def _list_value(name):
    value = _list_values()
    for key in _LIST_KEYS[name].split("."):
        value = value[key]
    return value


def __getattr__(name):
    if name not in _LIST_KEYS:
        raise AttributeError(name)
    return _list_value(name)


_LIST_KEYS = {'MODEL_SMALL': 'bootstrap_models.small', 'MODEL_MEDIUM': 'bootstrap_models.medium', 'MODEL_LARGE': 'bootstrap_models.large'}


ROOT = Path(__file__).resolve().parents[1]
RUNTIME_REQUIREMENTS_NAME = "requirements-runtime.txt"
RUNTIME_LOCK_NAME = "requirements-runtime.lock"
REQUIRE_HASHES_ENV = "SONDER_REQUIRE_HASHES"
MCPSERVER_IMPORT_PROBE = (
    "from mcp.server.mcpserver import MCPServer; "
    "from mcp.server.mcpserver.tools import ToolManager; "
    "print(MCPServer.__name__, ToolManager.__name__)"
)


def _runtime_pins(requirements: Path) -> dict[str, str]:
    """Exact ``name==version`` pins in ``requirements`` that apply to this host.

    Markers are evaluated with ``packaging`` when it is importable; without it
    only a ``sys_platform == "win32"`` marker is understood and any other
    marked line is kept (a spurious pin check only forces a repair install,
    whereas dropping a real one would hide drift).
    """
    try:
        from packaging.requirements import InvalidRequirement, Requirement
    except ImportError:  # pragma: no cover - packaging ships with pip
        Requirement = None
    pins: dict[str, str] = {}
    for raw in requirements.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or line.startswith("-"):
            continue
        pin, separator, marker = line.partition(";")
        if separator:
            if Requirement is not None:
                try:
                    parsed = Requirement(line)
                except InvalidRequirement:
                    continue
                if parsed.marker is not None and not parsed.marker.evaluate():
                    continue
            elif 'sys_platform=="win32"' in marker.replace(" ", "").replace("'", '"'):
                if sys.platform != "win32":
                    continue
        name, eq, version = pin.partition("==")
        if eq and name.strip() and version.strip():
            pins[name.strip()] = version.strip()
    return pins


def _pin_probe_source(pins: dict[str, str]) -> str:
    """Probe source that exits non-zero when an installed version differs."""
    return (
        "import importlib.metadata as _md; "
        "_norm = lambda n: n.lower().replace('_', '-').replace('.', '-'); "
        "_have = {_norm(d.metadata['Name']): d.version for d in _md.distributions()}; "
        "_bad = [(n, v, _have.get(_norm(n))) for n, v in %r.items() "
        "if _have.get(_norm(n)) != v]; "
        "[print('pin mismatch: %%s pinned %%s but runtime has %%s' %% b) for b in _bad]; "
        "raise SystemExit(1 if _bad else 0)"
    ) % (pins,)


def _planner_size_for(requested: str) -> tuple[str, float | None]:
    """Map a requested model tag to ``(planner size token, total params)``.

    Uses the domain tag parser, which reads only the tag after ``:`` and
    understands MoE ``<total>b-a<active>b`` tags, so ``27b`` is never planned
    as ``7b`` and an MoE's active count is never mistaken for its size.  An
    alias without a size (``sonder:latest``) plans as ``auto``.
    """
    # Keep tagless model-name compatibility without reading repository tokens
    # when the caller supplied an explicit final tag.
    parse_target = requested if ":" in requested else ":" + requested
    params = model_sizing.params_from_model_tag(parse_target)
    if params is None:
        return "auto", None
    total = params[0]
    return "%gb" % total, total


def _run(cmd, check=False, env=None, cwd=None, **kwargs):
    print("+ " + " ".join(str(item) for item in cmd))
    return subprocess.run(cmd, check=check, env=env, cwd=cwd, **kwargs)


def total_ram_gb():
    override = os.environ.get("SONDER_RAM_GB", "").strip()
    if override:
        try:
            return float(override)
        except ValueError:
            pass
    if os.name == "nt":
        try:
            out = subprocess.check_output(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    "(Get-CimInstance Win32_ComputerSystem).TotalPhysicalMemory",
                ],
                text=True,
                timeout=10,
            ).strip()
            return int(out) / (1024**3)
        except Exception:
            return 0.0
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as stream:
            for line in stream:
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) / (1024**2)
    except OSError:
        pass
    if sys.platform == "darwin":
        try:
            out = subprocess.check_output(
                ["sysctl", "-n", "hw.memsize"],
                text=True,
                timeout=10,
            ).strip()
            return int(out) / (1024**3)
        except Exception:
            return 0.0
    return 0.0


def choose_model(ram_gb=None):
    forced = os.environ.get("SONDER_BASE_MODEL", "").strip()
    if forced:
        return forced
    ram = total_ram_gb() if ram_gb is None else float(ram_gb)
    if ram >= 8:
        return _list_value('MODEL_LARGE')
    if ram >= 4:
        return _list_value('MODEL_MEDIUM')
    return _list_value('MODEL_SMALL')


def _ollama_executable(explicit: str = "") -> str:
    candidate = explicit.strip() or os.environ.get("SONDER_OLLAMA_EXE", "").strip()
    if candidate:
        return candidate
    return shutil.which("ollama") or ""


def ensure_ollama_running(
    ollama: str = "",
    *,
    env: dict[str, str] | None = None,
) -> tuple[bool, str]:
    """Verify Sonder Inference reachability via /v1/sonder/health; never spawns local Ollama."""
    del ollama
    import json
    import urllib.error
    import urllib.request

    process_env = dict(os.environ if env is None else env)
    try:
        client_env = ollama_endpoint.client_environment(process_env)
    except ValueError as exc:
        return False, "Sonder Inference endpoint blocked: %s" % exc
    from sonder_runtime.adapters.inference.sonder_inference_gateway import si_auth_headers
    from sonder_runtime.domain import ollama_policy

    origin = client_env["SONDER_INFERENCE_BASE_URL"].rstrip("/")
    headers: dict[str, str] = {"Accept": "application/json", **si_auth_headers(origin, env=process_env)}
    allow_remote = ollama_policy.remote_allowed(process_env)
    try:
        req = urllib.request.Request(origin + "/v1/sonder/health", headers=headers, method="GET")
        with ollama_endpoint.open_url(req, timeout=5, allow_remote=allow_remote) as resp:
            raw = resp.read(1_048_576)
        payload = json.loads(raw.decode("utf-8"))
        state = str(payload.get("status") or payload.get("state") or "").strip().lower() if isinstance(payload, dict) else ""
        if getattr(resp, "status", 200) == 200 and state == "ready":
            return True, "Sonder Inference is reachable."
    except (OSError, TimeoutError, ValueError, urllib.error.URLError):
        pass
    return False, (
        "Sonder Inference is not reachable at %s; start `sonder-infer serve` "
        "(local Ollama daemon is retired)." % origin
    )


def _served_model_ids(payload: object) -> list[str]:
    if not isinstance(payload, dict):
        return []
    ids: list[str] = []
    for key in ("data", "models"):
        entries = payload.get(key)
        if not isinstance(entries, list):
            continue
        for item in entries:
            if isinstance(item, str) and item.strip():
                ids.append(item.strip())
            elif isinstance(item, dict):
                raw = item.get("id") or item.get("name") or item.get("model")
                if isinstance(raw, str) and raw.strip():
                    ids.append(raw.strip())
    return list(dict.fromkeys(ids))


def check_inference_models(
    model: str,
    *,
    explicit_model: bool = False,
    model_dir: str = "",
    env: dict[str, str] | None = None,
) -> tuple[bool, str]:
    """Verify Sonder Inference's model store and advertised ``/v1/models`` list."""
    import json
    import urllib.error
    import urllib.request

    if model_dir:
        directory = Path(model_dir).expanduser()
        if not directory.is_dir():
            return False, (
                f"Model directory {model_dir!r} does not exist; import models with "
                "`sonder-infer models import-ollama` or pass a valid `--model-dir`."
            )
        has_gguf = any(directory.glob("*.gguf")) or any(directory.glob("*/*.gguf"))
        has_manifests = (directory / "manifests").is_dir()
        if not (has_gguf or has_manifests):
            return False, (
                f"Model directory {model_dir!r} contains no .gguf models or manifests; "
                "import models with `sonder-infer models import-ollama` or point "
                "`--model-dir` at your GGUF directory."
            )

    process_env = dict(os.environ if env is None else env)
    try:
        client_env = ollama_endpoint.client_environment(process_env)
    except ValueError as exc:
        return False, "Sonder Inference endpoint blocked: %s" % exc
    from sonder_runtime.adapters.inference.sonder_inference_gateway import si_auth_headers
    from sonder_runtime.domain import ollama_policy

    origin = client_env["SONDER_INFERENCE_BASE_URL"].rstrip("/")
    headers: dict[str, str] = {"Accept": "application/json", **si_auth_headers(origin, env=process_env)}
    allow_remote = ollama_policy.remote_allowed(process_env)
    try:
        req = urllib.request.Request(origin + "/v1/models", headers=headers, method="GET")
        with ollama_endpoint.open_url(req, timeout=5, allow_remote=allow_remote) as resp:
            raw = resp.read(1_048_576)
        payload = json.loads(raw.decode("utf-8"))
    except (OSError, TimeoutError, ValueError, urllib.error.URLError) as exc:
        return False, (
            f"Could not query Sonder Inference /v1/models at {origin}: {exc}; "
            "verify `sonder-infer serve` is running."
        )

    served = _served_model_ids(payload)
    if not served:
        return False, (
            f"Sonder Inference at {origin} serves no models; register models with "
            "`sonder-infer models import-ollama` or start `sonder-infer serve --model-dir <dir>`."
        )
    if explicit_model and model not in served:
        preview = ", ".join(served[:5])
        return False, (
            f"Requested model {model!r} is not listed by Sonder Inference at {origin} "
            f"(available: {preview}); register it with `sonder-infer models import-ollama` "
            "or start `sonder-infer serve --model-dir <dir>`."
        )
    if model in served:
        return True, f"Sonder Inference at {origin} serves {model!r}."
    preview = ", ".join(served[:5])
    return True, f"Sonder Inference at {origin} serves {len(served)} model(s): {preview}."


def ensure_python_deps(
    python_executable: str | os.PathLike[str] | None = None,
    *,
    offline: bool = False,
    env: dict[str, str] | None = None,
    contract_mismatch: bool = False,
) -> tuple[bool, str]:
    """Make the runtime satisfy the dependency contract, or say why it cannot.

    ``contract_mismatch`` reports that a sealed bundle was built against a
    different contract than this checkout declares. That must force an install
    rather than be reported and ignored: the import probe below only proves the
    two MCP symbols resolve, so a bundle whose only drift is, say, a changed
    ``cryptography`` pin passes it and the runtime then carries on with a
    dependency set the checkout explicitly says it does not support.

    An interpreter inside a sealed engine bundle is never repaired in place:
    the bundle's exact seal would then fail on every launch. The caller is
    told to rebuild the bundle instead.
    """
    executable = str(python_executable or sys.executable)
    process_env = env or os.environ.copy()

    def probe_mcpserver():
        return subprocess.run(
            [executable, "-c", MCPSERVER_IMPORT_PROBE],
            capture_output=True,
            text=True,
            timeout=20,
            env=process_env,
        )

    try:
        probe = probe_mcpserver()
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"Could not execute bundled Python: {exc}"
    requirements = ROOT / RUNTIME_REQUIREMENTS_NAME
    pin_drift = ""
    if probe.returncode == 0 and not contract_mismatch:
        pins = _runtime_pins(requirements) if requirements.is_file() else {}
        if not pins:
            return True, "Python MCP MCPServer compatibility API is already available."
        try:
            pin_probe = subprocess.run(
                [executable, "-c", _pin_probe_source(pins)],
                capture_output=True,
                text=True,
                timeout=20,
                env=process_env,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return False, f"Could not verify pinned runtime versions: {exc}"
        if pin_probe.returncode == 0:
            return True, "Python MCP MCPServer compatibility API is already available."
        pin_drift = (pin_probe.stdout or "").strip() or "pinned versions differ"
        contract_mismatch = True
    sealed_root = engine_bundle.containing_bundle_root(executable)
    if sealed_root is not None:
        # pip would rewrite sealed files, add dist-info and compile bytecode
        # inside the bundle, which is sealed exactly: every launcher would then
        # refuse it (exit 4) with nothing saying why. Refuse here instead.
        drift = f" ({pin_drift})" if pin_drift else ""
        return False, (
            f"The bundled Python in the sealed engine bundle {sealed_root} does "
            f"not satisfy this checkout's {RUNTIME_REQUIREMENTS_NAME}{drift}. "
            "Installing into it would break the bundle's integrity seal and every "
            "launcher would then refuse it. Rebuild the bundle from this checkout "
            "with scripts/assemble_engine_bundle.py, or use the checkout revision "
            "the bundle was built for."
        )
    if offline:
        if contract_mismatch:
            return False, (
                "The sealed runtime was built against a different %s than this "
                "checkout declares%s, and --offline forbids pip. Re-run without "
                "--offline to repair it, or rebuild the engine bundle."
                % (RUNTIME_REQUIREMENTS_NAME, " (%s)" % pin_drift if pin_drift else "")
            )
        return False, (
            "Python MCP MCPServer compatibility API is unavailable and "
            "--offline forbids pip. Re-run without --offline to repair the "
            "runtime from %s, or rebuild the engine bundle."
            % RUNTIME_REQUIREMENTS_NAME
        )
    lock_file = ROOT / RUNTIME_LOCK_NAME
    require_hashes = (process_env.get(REQUIRE_HASHES_ENV) or "").strip() == "1"
    if lock_file.is_file():
        install_spec = lock_file
        pip_args = [
            executable,
            "-m",
            "pip",
            "install",
            "--only-binary=:all:",
            "--require-hashes",
            "-r",
            str(lock_file),
        ]
    elif require_hashes:
        return False, (
            f"{REQUIRE_HASHES_ENV}=1 requires {RUNTIME_LOCK_NAME}, "
            f"but it is missing: {lock_file}"
        )
    else:
        if not requirements.is_file():
            return False, f"Runtime requirements contract is missing: {requirements}"
        install_spec = requirements
        pip_args = [
            executable,
            "-m",
            "pip",
            "install",
            "--only-binary=:all:",
            "-r",
            str(requirements),
        ]
    print(f"Installing Python runtime dependencies from {install_spec.name}")
    try:
        result = subprocess.run(
            pip_args,
            env=process_env,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"Could not launch pip: {exc}"
    if result.returncode != 0:
        return False, f"Could not install {install_spec.name} with pip."
    try:
        probe = probe_mcpserver()
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"Could not verify the installed Python runtime: {exc}"
    if probe.returncode != 0:
        return False, (
            "Installed runtime requirements, but the MCP MCPServer compatibility "
            "API is still unavailable."
        )
    return True, f"Installed Python runtime dependencies from {install_spec.name}."


def _load_bundle(args) -> engine_bundle.EngineBundle | None:
    if args.bundle:
        return engine_bundle.load_engine_bundle(args.bundle, verify_hashes=True)
    return engine_bundle.discover_engine_bundle(ROOT, verify_hashes=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="validate and print choices without installing models or starting runtimes",
    )
    parser.add_argument("--model", default="", help="override the base model")
    parser.add_argument(
        "--allow-cpu-offload",
        action="store_true",
        default=os.environ.get("SONDER_ALLOW_CPU_OFFLOAD") == "1",
    )
    parser.add_argument(
        "--max-vram", type=float,
        default=adaptive_training._env_optional("SONDER_MAX_VRAM_GB"),
    )
    parser.add_argument(
        "--max-system-ram", type=float,
        default=adaptive_training._env_optional("SONDER_MAX_SYSTEM_RAM_GB"),
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="never use pip or an Ollama model registry",
    )
    parser.add_argument(
        "--bundle",
        default="",
        help=f"explicit directory containing {engine_bundle.MANIFEST_NAME}",
    )
    parser.add_argument(
        "--model-dir",
        default="",
        help="local GGUF / Sonder Inference model directory to verify",
    )
    args = parser.parse_args(argv)

    try:
        bundle = _load_bundle(args)
    except ValueError as exc:
        print(f"  bundle: INVALID - {exc}", file=sys.stderr)
        return 4

    hardware = system_profile.detect_hardware()
    offline = args.offline or bundle is not None
    # Models come from the bundle, so model work stays offline. Dependency
    # repair is a different question. A source update can carry the checkout
    # past the runtime pin while the sealed runtime still holds the old
    # dependency set; the compatibility probe then fails and pip is the only
    # thing that can fix it. Treating "a bundle is present" as "never use pip"
    # turned that into a dead end -- the engine failed at startup and this
    # bootstrap exited 3 with no remedy but rebuilding the payload. Only an
    # explicit --offline still forbids pip; the probe short-circuits before pip
    # is reached whenever the sealed runtime is actually fine, so a healthy
    # bundle never touches the network.
    dependency_offline = args.offline
    requested = args.model.strip() or os.environ.get("SONDER_BASE_MODEL", "").strip()
    if requested.lower() == "auto":
        requested = ""
    requested_size, requested_params = _planner_size_for(requested)
    plan = adaptive_training.build_plan(
        hardware,
        adaptive_training.PlanOptions(
            model=requested_size,
            requested_model=requested,
            parameter_billions=requested_params,
            allow_cpu_offload=args.allow_cpu_offload,
            max_vram_gb=args.max_vram,
            max_system_ram_gb=args.max_system_ram,
            context_length=adaptive_training.parse_length(
                os.environ.get("SONDER_CONTEXT_SIZE"), 8192
            ),
        ),
    )
    try:
        model = (
            engine_bundle.select_base_model(
                bundle,
                plan.usable_system_ram_gb,
                requested,
                preferred=plan.inference.model,
            )
            if bundle is not None
            else requested or plan.inference.model
        )
    except ValueError as exc:
        print(f"  model: INVALID - {exc}", file=sys.stderr)
        return 4

    print("Sonder Runtime engine bootstrap")
    print("  system: %s %s" % (platform.system(), platform.machine()))
    print("  detected RAM: %.1f GB total / %.1f GB available" % (
        hardware.system_ram_total_gb, hardware.system_ram_available_gb,
    ))
    print("  detected GPU: %s %s; %.1f/%.1f GB VRAM free/total" % (
        hardware.gpu_vendor, hardware.gpu_name or "(none)",
        hardware.vram_free_gb, hardware.vram_total_gb,
    ))
    print("  selected model: %s" % model)
    print("  inference reason: %s" % plan.inference.reason)
    print("  training recommendation: %s" % (
        "%s %s" % (plan.training.method, plan.training.model_size)
        if plan.training.enabled else "disabled"
    ))
    print("  network policy: %s" % ("offline" if offline else "online fallback allowed"))
    if bundle is not None:
        print("  bundle: %s (%s)" % (bundle.root, bundle.identity))
        print("  bundle integrity: verified")
    else:
        print("  bundle: none; using host runtimes")

    if args.dry_run:
        print()
        print(adaptive_training.format_plan(plan))
        return 0

    process_env = os.environ.copy()
    python_executable = Path(sys.executable)
    ollama = _ollama_executable()
    if bundle is not None:
        try:
            model_store, copied, reused = engine_bundle.install_model_store(bundle)
        except (OSError, ValueError) as exc:
            print(f"  models: Could not install sealed model store: {exc}", file=sys.stderr)
            return 4
        process_env.update(engine_bundle.runtime_environment(bundle, model_store))
        python_executable = bundle.python_executable
        ollama = str(bundle.ollama_executable)
        print(
            "  models: installed %d sealed file(s), reused %d in %s"
            % (copied, reused, model_store)
        )

    try:
        ollama_endpoint.client_environment(process_env)
    except ValueError as exc:
        print("  ollama endpoint: BLOCKED - %s" % exc, file=sys.stderr)
        return 4

    contract_mismatch = False
    if bundle is not None:
        current_contract = engine_bundle.runtime_contract_fingerprint(
            ROOT / RUNTIME_REQUIREMENTS_NAME
        )
        contract_mismatch = bundle.runtime_contract != current_contract
        if contract_mismatch:
            print(
                "  bundle: sealed for a different runtime contract than this "
                f"checkout declares in {RUNTIME_REQUIREMENTS_NAME}"
            )

    ok, msg = ensure_python_deps(
        python_executable,
        offline=dependency_offline,
        contract_mismatch=contract_mismatch,
        env=process_env,
    )
    print("  python: %s" % msg)
    if not ok:
        return 3

    ok, msg = ensure_ollama_running(ollama, env=process_env)
    print("  inference: %s" % msg)
    if not ok:
        return 2

    process_env["SONDER_BASE_MODEL"] = model
    process_env.setdefault("SONDER_NUM_THREAD", str(os.cpu_count() or 4))
    process_env.setdefault("SONDER_NUM_GPU", "999")
    process_env.setdefault("SONDER_NUM_BATCH", "512")
    explicit_model = bool(requested)
    ok, msg = check_inference_models(
        model,
        explicit_model=explicit_model,
        model_dir=args.model_dir.strip(),
        env=process_env,
    )
    print("  models: %s" % msg)
    return 0 if ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
