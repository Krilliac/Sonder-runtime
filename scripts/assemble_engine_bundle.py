"""Assemble a sealed platform runtime + Ollama model bundle.

Windows can derive a lean portable Python runtime from the interpreter running
this script. Linux/macOS should pass a relocatable Python distribution with
``--python-runtime``. Ollama and model files are copied from local installations;
the resulting bundle is verified by :mod:`engine_bundle` before publication.
"""
from __future__ import annotations

import argparse
import importlib.metadata
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path, PurePosixPath

try:
    from packaging.requirements import InvalidRequirement, Requirement
except ImportError:  # pragma: no cover - exercised only by minimal host Python
    InvalidRequirement = ValueError
    Requirement = None


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path[:0] = [str(ROOT), str(ROOT / "runtime"), str(ROOT / "scripts")]

import engine_bundle  # noqa: E402


MODEL_STORE_DEFAULT = Path.home() / ".ollama" / "models"
_REQUIREMENT_NAME = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")
_MODEL_NAME = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9._/-]*(?::[A-Za-z0-9][A-Za-z0-9._-]*)?"
)
_ALLOWED_OUTPUT_PARENTS = (
    Path("app/build/engine-bundles"),
    Path("dist/engine-bundles"),
)
_MCPSERVER_IMPORT_PROBE = (
    "from mcp.server.mcpserver import MCPServer; "
    "from mcp.server.mcpserver.tools import ToolManager; "
    "print(MCPServer.__name__, ToolManager.__name__)"
)


def _is_reparse(path: Path) -> bool:
    if path.is_symlink():
        return True
    try:
        attrs = getattr(path.lstat(), "st_file_attributes", 0)
    except OSError:
        return False
    return bool(attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def _assert_regular_tree(path: Path, label: str) -> None:
    if not path.is_dir() or _is_reparse(path):
        raise ValueError(f"{label} must be a real directory")
    for directory, dirs, files in os.walk(path, followlinks=False):
        current = Path(directory)
        for name in [*dirs, *files]:
            if _is_reparse(current / name):
                raise ValueError(f"{label} contains a symlink or junction: {name}")


def validate_output(path: Path) -> Path:
    identity = engine_bundle.platform_bundle_name()
    raw = path if path.is_absolute() else ROOT / path
    lexical = Path(os.path.abspath(raw))
    allowed = tuple(Path(os.path.abspath(ROOT / parent / identity)) for parent in _ALLOWED_OUTPUT_PARENTS)
    if not any(os.path.normcase(str(lexical)) == os.path.normcase(str(item)) for item in allowed):
        choices = ", ".join((parent / identity).as_posix() for parent in _ALLOWED_OUTPUT_PARENTS)
        raise ValueError(f"--out must be exactly one of: {choices}")
    current = ROOT.resolve()
    try:
        relative = lexical.relative_to(ROOT.resolve())
    except ValueError as exc:
        raise ValueError("--out must stay inside the repository") from exc
    for part in relative.parts:
        current = current / part
        if (current.exists() or current.is_symlink()) and _is_reparse(current):
            raise ValueError("--out may not traverse a symlink or junction")
    return lexical


def _copy_tree(source: Path, target: Path, *, ignore=None) -> None:
    _assert_regular_tree(source, "runtime source")
    for directory, dirs, files in os.walk(source, followlinks=False):
        current = Path(directory)
        relative = current.relative_to(source)
        dirs[:] = [name for name in dirs if not (ignore and ignore(relative / name, True))]
        destination = target / relative
        destination.mkdir(parents=True, exist_ok=True)
        for name in files:
            rel = relative / name
            if ignore and ignore(rel, False):
                continue
            source_file = current / name
            target_file = target / rel
            target_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source_file, target_file)


def _active_runtime_contract_lines() -> list[str]:
    """Return exact pins whose PEP 508 markers apply to this platform."""
    contract = ROOT / "requirements-runtime.txt"
    active: list[str] = []
    for raw in contract.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or line.startswith("-"):
            continue
        pin, separator, marker = line.partition(";")
        pin = pin.strip()
        if separator:
            if Requirement is not None:
                try:
                    parsed = Requirement(line)
                except InvalidRequirement as exc:
                    raise ValueError(f"{contract} contains an invalid platform marker") from exc
                if parsed.marker is None or not parsed.marker.evaluate():
                    continue
            else:
                # Minimal host Python may not have packaging yet.  Keep this
                # fallback deliberately narrow rather than silently including
                # a platform-specific wheel in the wrong sealed runtime.
                normalized = marker.strip().replace("'", '"')
                if normalized != 'sys_platform == "win32"':
                    raise ValueError(f"{contract} contains an unsupported platform marker")
                if sys.platform != "win32":
                    continue
        active.append(pin)
    return active


def _runtime_contract_names() -> list[str]:
    """Top-level distributions pinned by ``requirements-runtime.txt``.

    The sealed package set used to be derived from ``mcp``'s dependency graph
    alone, which cannot see anything Sonder imports directly but MCP does not
    depend on. The runtime contract is the declared truth about what the
    runtime needs, so it seeds the closure alongside ``mcp``.
    """
    names: list[str] = []
    for line in _active_runtime_contract_lines():
        match = _REQUIREMENT_NAME.match(line)
        if match:
            names.append(match.group(1))
    if not names:
        raise ValueError(
            f"{ROOT / 'requirements-runtime.txt'} names no distributions; the sealed runtime would ship "
            "whatever mcp's dependency graph happens to reach"
        )
    return names


def _distribution_closure(
    root_name: str, *extra_roots: str
) -> list[importlib.metadata.Distribution]:
    """Every distribution reachable from the given roots, extras included.

    Extras are carried through the walk rather than discarded. ``mcp`` reaches
    ``cryptography`` only via ``Requires-Dist: pyjwt[crypto]``, and PyJWT gates
    that edge behind ``extra == "crypto"``. Pushing ``parsed.name`` alone threw
    the extras away, so the edge was re-entered with no extra selected, the
    marker evaluated false, and ``cryptography`` never entered the closure --
    while ``mcp.server.mcpserver`` imports it eagerly at module scope
    (``mcp/server/request_state.py``). Every sealed Windows runtime built that
    way fails its own import probe.
    """
    roots = (root_name, *extra_roots)
    pending: list[tuple[str, frozenset[str]]] = [(name, frozenset()) for name in roots]
    visited: set[tuple[str, frozenset[str]]] = set()
    emitted: set[str] = set()
    result = []
    while pending:
        requested, extras = pending.pop()
        key = requested.casefold().replace("_", "-")
        if (key, extras) in visited:
            continue
        visited.add((key, extras))
        try:
            distribution = importlib.metadata.distribution(requested)
        except importlib.metadata.PackageNotFoundError:
            if requested in roots:
                raise ValueError(
                    f"{requested} is not installed in {sys.executable}; run the assembler with the repo venv"
                ) from None
            continue
        if key not in emitted:
            emitted.add(key)
            result.append(distribution)
        # A dependency applies if it is unconditional, or if its marker holds
        # under any extra this edge asked for.
        environments = [{"extra": ""}] + [{"extra": name} for name in sorted(extras)]
        for requirement in distribution.requires or ():
            if Requirement is None:
                dependency, _, marker = requirement.partition(";")
                folded = marker.casefold()
                if "extra" in folded and not any(
                    f'extra == "{name}"' in folded or f"extra == '{name}'" in folded
                    for name in extras
                ):
                    continue
                match = _REQUIREMENT_NAME.match(dependency)
                if match:
                    pending.append((match.group(1), frozenset()))
                continue
            try:
                parsed = Requirement(requirement)
            except InvalidRequirement:
                continue
            if parsed.marker is None or any(
                parsed.marker.evaluate(environment) for environment in environments
            ):
                pending.append((parsed.name, frozenset(parsed.extras)))
    return result


def _copy_distribution(distribution: importlib.metadata.Distribution, destination: Path) -> None:
    for entry in distribution.files or ():
        pure = PurePosixPath(str(entry).replace("\\", "/"))
        if pure.is_absolute() or any(part in ("", ".", "..") for part in pure.parts):
            continue
        if any(part.casefold() in {"test", "tests"} for part in pure.parts):
            continue
        if pure.suffix == ".pyc" or "__pycache__" in pure.parts:
            continue
        source = Path(distribution.locate_file(entry))
        if not source.is_file() or _is_reparse(source):
            continue
        target = destination / Path(*pure.parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)


def _remove_python_bytecode(root: Path) -> None:
    for path in root.rglob("*.pyc"):
        if path.is_file() and not _is_reparse(path):
            path.unlink()
    cache_dirs = sorted(
        (path for path in root.rglob("__pycache__") if path.is_dir()),
        key=lambda item: len(item.parts),
        reverse=True,
    )
    for directory in cache_dirs:
        try:
            directory.rmdir()
        except OSError:
            pass


def _precompile_python_bytecode(python: Path, target: Path) -> None:
    """Seal hash-checked bytecode for every module the runtime ships.

    The bundle is sealed exactly, so any ``__pycache__`` an interpreter writes
    into it makes every later launch refuse the bundle. PYTHONDONTWRITEBYTECODE
    cannot prevent that: the runtime starts many ``python -I`` children, and -I
    ignores every PYTHON* variable. A valid ``checked-hash`` .pyc is loaded and
    never rewritten (its source hash, not an mtime, decides validity), so when
    each module already has one nothing is written whatever the flags.

    Run by the bundled interpreter itself so the cache tag and magic number
    match. ``-s`` strips the staging path from the recorded source paths (the
    loader replaces them with the real path at import time), so the build
    machine's directories do not leak into the bundle. A file compileall cannot
    compile cannot be imported either, so no bytecode is ever written for it;
    those are reported, not fatal.
    """
    result = subprocess.run(
        [
            str(python), "-I", "-B", "-m", "compileall", "-q", "-f",
            "--invalidation-mode", "checked-hash",
            "-s", str(target),
            str(target),
        ],
        capture_output=True,
        text=True,
        timeout=1800,
        check=False,
    )
    if result.returncode not in (0, 1):
        detail = (result.stderr or result.stdout).strip()
        raise ValueError(f"could not precompile the bundled Python runtime: {detail}")
    if result.returncode == 1:
        print(
            "warning: some bundled Python files did not compile and get no "
            "sealed bytecode:\n" + (result.stdout + result.stderr).strip(),
            file=sys.stderr,
        )


def _runtime_contract_pins() -> dict[str, str]:
    """The ``name == version`` pins the runtime contract declares.

    Only exact pins are returned. The contract is required to be exact (a
    floating range would make the bundle's fingerprint meaningless), so a line
    this cannot parse as ``name==version`` is an error rather than something to
    skip quietly.
    """
    contract = ROOT / "requirements-runtime.txt"
    pins: dict[str, str] = {}
    for line in _active_runtime_contract_lines():
        name, separator, version = line.partition("==")
        if not separator or not version.strip():
            raise ValueError(
                f"{contract} must pin exactly; cannot verify a sealed runtime "
                f"against {line!r}"
            )
        pins[name.strip()] = version.strip()
    if not pins:
        raise ValueError(f"{contract} names no pins")
    return pins


def _contract_probe_source(pins: dict[str, str]) -> str:
    """Probe source that checks the MCP API *and* every pinned version.

    Importing `MCPServer` proves the API shape and nothing else. A runtime
    assembled from a stale environment can satisfy that import while carrying a
    different `cryptography` -- and stamping the checkout's fingerprint onto it
    would assert a contract it does not meet, which bootstrap then trusts and
    never repairs. So the same probe that gates assembly also verifies the
    versions the fingerprint is about to claim.
    """
    return (
        _MCPSERVER_IMPORT_PROBE
        + "; import importlib.metadata as _md"
        + "; _pins = %r" % (pins,)
        + "; _bad = []"
        + "; _ = [_bad.append((_n, _v, _md.version(_n))) "
          "for _n, _v in _pins.items() if _md.version(_n) != _v]"
        + "; _ = [print('contract mismatch: %s pinned %s but runtime has %s' % _b) "
          "for _b in _bad]"
        + "; raise SystemExit(1 if _bad else 0)"
    )


def _probe_runtime_contract(python: Path) -> subprocess.CompletedProcess[str]:
    """Run the API + pinned-version probe inside the supplied runtime."""
    return _run_probe(python, _contract_probe_source(_runtime_contract_pins()))


def _probe_mcpserver(python: Path) -> subprocess.CompletedProcess[str]:
    """Run the API-shape probe alone (no version verification)."""
    return _run_probe(python, _MCPSERVER_IMPORT_PROBE)


def _run_probe(python: Path, source: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(python), "-I", "-c", source],
        capture_output=True,
        text=True,
        timeout=60,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
    )


def build_windows_python_runtime(destination: Path) -> Path:
    if os.name != "nt":
        raise ValueError("automatic Python runtime assembly is Windows-only; pass --python-runtime")
    source = Path(sys.base_prefix)
    _assert_regular_tree(source, "Python base runtime")
    destination.mkdir(parents=True, exist_ok=True)
    for pattern in ("python*.exe", "python*.dll", "vcruntime*.dll", "LICENSE.txt"):
        for item in source.glob(pattern):
            if item.is_file() and not _is_reparse(item):
                shutil.copy2(item, destination / item.name)
    _copy_tree(source / "DLLs", destination / "DLLs")

    def ignore_stdlib(relative: Path, is_dir: bool) -> bool:
        parts = {part.casefold() for part in relative.parts}
        excluded = {
            "ensurepip",
            "idlelib",
            "lib2to3",
            "msilib",
            "test",
            "tkinter",
            "turtledemo",
        }
        return (
            "site-packages" in parts
            or "__pycache__" in parts
            or bool(parts & excluded)
            or (not is_dir and relative.suffix == ".pyc")
        )

    _copy_tree(source / "Lib", destination / "Lib", ignore=ignore_stdlib)
    site_packages = destination / "Lib" / "site-packages"
    site_packages.mkdir(parents=True, exist_ok=True)
    for distribution in _distribution_closure("mcp", *_runtime_contract_names()):
        _copy_distribution(distribution, site_packages)
    python = destination / "python.exe"
    if not python.is_file():
        raise ValueError("assembled Python runtime has no python.exe")
    smoke = _probe_runtime_contract(python)
    if smoke.returncode != 0:
        detail = (smoke.stderr or smoke.stdout).strip()
        raise ValueError(
            "assembled Python runtime failed isolated MCPServer compatibility "
            f"import: {detail}"
        )
    return python


def _model_manifest_relative(name: str) -> Path:
    if not _MODEL_NAME.fullmatch(name):
        raise ValueError(f"invalid Ollama model name: {name}")
    slash = name.rfind("/")
    colon = name.rfind(":")
    if colon > slash:
        repository, tag = name[:colon], name[colon + 1 :]
    else:
        repository, tag = name, "latest"
    parts = repository.split("/")
    if len(parts) == 1:
        host, namespace, model = "registry.ollama.ai", "library", parts[0]
    elif "." in parts[0] or ":" in parts[0]:
        if len(parts) < 3:
            raise ValueError(f"fully qualified model name needs host/namespace/model: {name}")
        host, namespace, model = parts[0], "/".join(parts[1:-1]), parts[-1]
    else:
        host, namespace, model = "registry.ollama.ai", "/".join(parts[:-1]), parts[-1]
    return Path("manifests") / host / Path(*namespace.split("/")) / model / tag


def _copy_model(
    source_store: Path,
    destination_store: Path,
    name: str,
) -> Path:
    manifest_relative = _model_manifest_relative(name)
    source_manifest = source_store / manifest_relative
    if not source_manifest.is_file() or _is_reparse(source_manifest):
        raise ValueError(f"Ollama model is not installed: {name} ({source_manifest})")
    try:
        manifest = json.loads(source_manifest.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Ollama model manifest is invalid: {name}") from exc
    objects = [manifest.get("config"), *(manifest.get("layers") or [])]
    if manifest.get("schemaVersion") != 2 or not isinstance(manifest.get("layers"), list):
        raise ValueError(f"Ollama model manifest is incomplete: {name}")
    target_manifest = destination_store / manifest_relative
    target_manifest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source_manifest, target_manifest)
    for item in objects:
        if not isinstance(item, dict) or not isinstance(item.get("digest"), str):
            raise ValueError(f"Ollama model manifest has an invalid object: {name}")
        digest = item["digest"]
        if not digest.startswith("sha256:") or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            raise ValueError(f"Ollama model manifest has an invalid digest: {name}")
        blob_name = digest.replace(":", "-", 1)
        source_blob = source_store / "blobs" / blob_name
        if not source_blob.is_file() or _is_reparse(source_blob):
            raise ValueError(f"Ollama model blob is missing: {blob_name}")
        if type(item.get("size")) is not int or source_blob.stat().st_size != item["size"]:
            raise ValueError(f"Ollama model blob size mismatch: {blob_name}")
        target_blob = destination_store / "blobs" / blob_name
        target_blob.parent.mkdir(parents=True, exist_ok=True)
        if not target_blob.exists():
            shutil.copy2(source_blob, target_blob)
    return Path("models") / manifest_relative


def _copy_ollama_runtime(source: Path, destination: Path) -> Path:
    _assert_regular_tree(source, "Ollama runtime")
    executable_name = "ollama.exe" if os.name == "nt" else "ollama"
    executable = source / executable_name
    if not executable.is_file() or _is_reparse(executable):
        raise ValueError(f"Ollama runtime is missing {executable_name}")
    destination.mkdir(parents=True, exist_ok=True)
    shutil.copy2(executable, destination / executable_name)
    library = source / "lib" / "ollama"
    if library.is_dir():
        _copy_tree(library, destination / "lib" / "ollama")
    return destination / executable_name


def _file_records(root: Path, executables: set[Path]) -> list[dict]:
    records = []
    for path in sorted(root.rglob("*"), key=lambda item: item.as_posix()):
        if not path.is_file() or path.name == engine_bundle.MANIFEST_NAME:
            continue
        relative = path.relative_to(root)
        records.append(
            {
                "path": relative.as_posix(),
                "size": path.stat().st_size,
                "sha256": engine_bundle.sha256_file(path),
                "executable": relative in executables,
            }
        )
    return records


def assemble_bundle(
    output: Path,
    *,
    ollama_runtime: Path,
    model_store: Path,
    base_models: list[tuple[str, float]],
    embedding_model: str,
    python_runtime: Path | None = None,
    validate_runtime: bool = True,
) -> engine_bundle.EngineBundle:
    output = validate_output(output)
    if not base_models:
        raise ValueError("at least one base model is required")
    _assert_regular_tree(model_store, "Ollama model store")
    output.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=f".{output.name}.stage-", dir=str(output.parent)))
    backup = output.with_name(f".{output.name}.backup-{uuid.uuid4().hex}")
    moved_existing = False
    try:
        python_target = stage / "runtime" / "python"
        if python_runtime is None:
            python_executable = build_windows_python_runtime(python_target)
        else:
            _copy_tree(python_runtime, python_target)
            candidates = (
                [python_target / "python.exe"]
                if os.name == "nt"
                else [python_target / "bin" / "python3", python_target / "python3"]
            )
            python_executable = next((item for item in candidates if item.is_file()), None)
            if python_executable is None:
                raise ValueError("provided Python runtime has no canonical executable")
            if validate_runtime:
                smoke = _probe_runtime_contract(python_executable)
                if smoke.returncode != 0:
                    detail = (smoke.stderr or smoke.stdout).strip()
                    raise ValueError(
                        "provided Python runtime cannot import the MCP MCPServer "
                        f"compatibility API in isolated mode: {detail}"
                    )

        _remove_python_bytecode(python_target)
        if python_runtime is None or validate_runtime:
            # After the strip: the probes above ran the runtime without -B.
            _precompile_python_bytecode(python_executable, python_target)

        ollama_executable = _copy_ollama_runtime(
            ollama_runtime,
            stage / "runtime" / "ollama",
        )
        destination_store = stage / "models"
        base_specs = []
        for name, min_ram in base_models:
            manifest = _copy_model(model_store, destination_store, name)
            base_specs.append(
                {"name": name, "manifest": manifest.as_posix(), "min_ram_gb": min_ram}
            )
        embed_manifest = _copy_model(model_store, destination_store, embedding_model)
        python_relative = python_executable.relative_to(stage)
        ollama_relative = ollama_executable.relative_to(stage)
        manifest = {
            # From the constant, not a literal: a hardcoded 1 here silently
            # produced bundles the loader would reject the moment the schema
            # moved.
            "schema": engine_bundle.SCHEMA_VERSION,
            "runtime_contract": engine_bundle.runtime_contract_fingerprint(
                ROOT / "requirements-runtime.txt"
            ),
            "platform": engine_bundle.normalize_platform(),
            "architecture": engine_bundle.normalize_architecture(),
            "runtime": {
                "python": python_relative.as_posix(),
                "ollama": ollama_relative.as_posix(),
            },
            "model_store": "models",
            "base_models": base_specs,
            "embedding_model": {
                "name": embedding_model,
                "manifest": embed_manifest.as_posix(),
            },
            "files": _file_records(stage, {python_relative, ollama_relative}),
        }
        (stage / engine_bundle.MANIFEST_NAME).write_text(
            json.dumps(manifest, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        engine_bundle.load_engine_bundle(stage, verify_hashes=True)
        if output.exists():
            _assert_regular_tree(output, "existing engine bundle")
            output.rename(backup)
            moved_existing = True
        stage.rename(output)
        if moved_existing:
            shutil.rmtree(backup)
        return engine_bundle.load_engine_bundle(output, verify_hashes=True)
    except Exception:
        if stage.exists():
            shutil.rmtree(stage, ignore_errors=True)
        if moved_existing and backup.exists() and not output.exists():
            backup.rename(output)
        raise


def _parse_base_model(value: str) -> tuple[str, float]:
    name, separator, ram = value.rpartition("=")
    if not separator:
        return value, 0.0
    try:
        min_ram = float(ram)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("base model must be NAME or NAME=MIN_RAM_GB") from exc
    if not name or min_ram < 0:
        raise argparse.ArgumentTypeError("base model must be NAME or NAME=MIN_RAM_GB")
    return name, min_ram


def main(argv=None) -> int:
    identity = engine_bundle.platform_bundle_name()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default=f"app/build/engine-bundles/{identity}")
    parser.add_argument(
        "--ollama-runtime",
        default=str(Path(shutil.which("ollama") or "ollama").parent),
        help="directory containing ollama(.exe) and optional lib/ollama",
    )
    parser.add_argument("--model-store", default=str(MODEL_STORE_DEFAULT))
    parser.add_argument("--python-runtime", default="")
    parser.add_argument(
        "--base-model",
        action="append",
        type=_parse_base_model,
        help="repeatable NAME or NAME=MIN_RAM_GB (default qwen2.5-coder:1.5b=0)",
    )
    parser.add_argument("--embedding-model", default="nomic-embed-text:latest")
    args = parser.parse_args(argv)
    try:
        bundle = assemble_bundle(
            Path(args.out),
            ollama_runtime=Path(args.ollama_runtime).expanduser(),
            model_store=Path(args.model_store).expanduser(),
            base_models=args.base_model or [("qwen2.5-coder:1.5b", 0.0)],
            embedding_model=args.embedding_model,
            python_runtime=Path(args.python_runtime).expanduser() if args.python_runtime else None,
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"engine bundle assembly failed: {exc}", file=sys.stderr)
        return 2
    total = sum(record.size for record in bundle.files)
    print(bundle.root)
    print(f"verified {len(bundle.files)} files, {total / (1024 ** 3):.2f} GiB")
    print("base models: " + ", ".join(model.name for model in bundle.base_models))
    print("embedding model: " + bundle.embedding_model.name)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
