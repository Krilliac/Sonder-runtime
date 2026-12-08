"""Create the privacy-safe local-system payload shipped with desktop builds."""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import uuid
import zipfile
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
for _p in (str(ROOT / "scripts"), str(ROOT / "runtime"), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import engine_bundle  # noqa: E402
import sonder_version  # noqa: E402

ALLOWED_DIRS = {
    "contrib",
    "docs",
    "games",
    # Without migration code, fresh desktop stores have no operations/update
    # tables and audit writes disappear while update status fails outright.
    "migrations",
    # Shipped defaults of the editable system/agent prompts. The runtime
    # refuses to run a prompt whose default file is missing rather than fall
    # back to a stale copy, so each one is also a REQUIRED_FILES entry.
    "prompts",
    "proposals",
    "runtime",
    "scripts",
    "seed",
    # The SPEC-3 layered package. Leaving it out produced a bundle whose flat
    # modules were all present and whose server still died on its first
    # import: runtime_policy.py and other entry modules import
    # sonder_runtime.*, so sonder_serve raised ModuleNotFoundError before it
    # ever bound a port. The app surfaced only "cannot reach server", because
    # the crash happens in a detached process whose log the GUI never reads.
    "sonder_runtime",
}
ALLOWED_SUFFIXES = {
    ".cmd",
    ".ini",
    ".md",
    ".ps1",
    ".py",
    ".sh",
    ".toml",
    ".txt",
    ".yaml",
    ".yml",
}
# packaging/ ships only what packaging/install_sonder.sh copies out of the
# verified release directory: the systemd units (packaging/systemd/*.service,
# .timer, .socket, .slice, matched by rule so new runner units ship when they
# land) and the two exact config templates. Without them an install from a
# built payload cannot finish. The installer scripts themselves run from the
# checkout, and the Windows .ps1 and reverse-proxy templates are not used by
# a release install, so none of those ship. The installer's inputs are also
# REQUIRED_FILES entries so an incomplete package fails closed at verification.
PACKAGING_UNIT_DIR = "packaging/systemd"
PACKAGING_UNIT_SUFFIXES = {".service", ".timer", ".socket", ".slice"}
PACKAGING_EXACT_FILES = {
    "packaging/sonder.toml.example",
    "packaging/sonder.env.example",
}
MANIFEST_SIGNATURE_NAME = "PACKAGE-MANIFEST.json.sig"
MAX_MANIFEST_BYTES = 16 * 1024 * 1024
FORBIDDEN_IMPORT_HOOK_NAMES = frozenset({
    "sitecustomize.py",
    "usercustomize.py",
})
BUNDLED_SYSTEM_README_TEXT = (
    "This folder is the bundled Sonder Runtime local system.\n"
    "Run bootstrap-engine.cmd for one-click local model setup on Windows.\n"
    "Run ./bootstrap-engine.sh on Linux or macOS.\n"
    "Run sonder-headless.cmd or ./sonder-headless.sh for the managed server.\n"
    "Run sonder-launcher.cmd or ./sonder-launcher.sh on a powered-on host so\n"
    "authenticated mobile clients can start, stop, or restart that server.\n"
    "If engine/<platform>-<architecture>/ exists, setup verifies and uses its sealed\n"
    "Python, Ollama, and model payload without network access. Code-only packages use\n"
    "host runtimes and may install mcp or pull missing models on first setup.\n"
)
PRIVATE_FILES = {
    "emotion_vectors.json",
    "file_roots.local",
    "generated_tasks.jsonl",
    "lessons.jsonl",
    "memory.db",
    "memory.db-shm",
    "memory.db-wal",
    "permissions.json",
    "system_profile.md",
    "workflows.json",
}
REQUIRED_FILES = {
    "LICENSE",
    "packaging/sonder.toml.example",
    "packaging/systemd/sonder.service",
    "packaging/systemd/sonder-backup.service",
    "packaging/systemd/sonder-backup.timer",
    "packaging/systemd/sonder-restore-smoke.service",
    "packaging/systemd/sonder-restore-smoke.timer",
    "packaging/systemd/sonder-runs.slice",
    "packaging/systemd/sonder-run.socket",
    "packaging/systemd/sonder-run@.service",
    "sonder_build.json",
    "runtime/autopilot_controller.py",
    "runtime/autopilot_store.py",
    "runtime/artifact_grounding.py",
    "sonder_runtime/adapters/artifact_risk.py",
    "runtime/assetgen.py",
    "bootstrap-engine.cmd",
    "bootstrap-engine.sh",
    "scripts/bootstrap_engine.py",
    "sonder_runtime/domain/context/__init__.py",
    "sonder_runtime/domain/context/overflow.py",
    "sonder_runtime/domain/context/compaction.py",
    "sonder_runtime/domain/inference_profiles.py",
    "sonder_runtime/domain/multimodal_scheduler.py",
    "runtime/creative_router.py",
    "runtime/command_recovery.py",
    "runtime/command_catalog.py",
    "runtime/slash_menu.py",
    "runtime/permission_modes.py",
    "runtime/grounded_outcomes.py",
    "runtime/calibration.py",
    "runtime/compiler_cache.py",
    "runtime/engine_bundle.py",
    "endless-train.sh",
    "runtime/game_forge.py",
    "runtime/fleet_provenance.py",
    "runtime/fleet_store.py",
    "runtime/learning_health.py",
    "runtime/sonder_health.py",
    "runtime/harness_tools.py",
    "runtime/media_assets.py",
    "runtime/memory_store.py",
    "runtime/model_assets.py",
    "runtime/ooxml_assets.py",
    "runtime/queued_actions.py",
    "runtime/reloadable_mcp.py",
    "runtime/refinement_transactions.py",
    "requirements-runtime.txt",
    "scripts/benchmark_repository_research.py",
    "runtime/isolated_runner.py",
    "runtime/server.py",
    # sonder_serve imports it at module level for the HTTP authority gates; a
    # payload without it dies before binding a port, in a detached process
    # whose log the GUI never reads.
    "runtime/tool_contract.py",
    "runtime/sonder_hardware.py",
    "sonder_runtime/adapters/backup.py",
    "sonder_runtime/adapters/backup_gateway.py",
    "sonder_runtime/adapters/inspection_executor.py",
    "sonder_runtime/adapters/recall_gateway.py",
    "sonder_runtime/adapters/recall.py",
    "sonder_runtime/adapters/git_discovery.py",
    "sonder_runtime/adapters/preference_adapters.py",
    "sonder_runtime/adapters/preflight_executor.py",
    "sonder_runtime/adapters/preflight.py",
    "sonder_runtime/application/ports/preflight.py",
    "sonder_runtime/application/compaction/__init__.py",
    "sonder_runtime/application/compaction/engine.py",
    "sonder_runtime/application/compaction/legacy.py",
    "sonder_runtime/application/preflight/__init__.py",
    "sonder_runtime/application/preflight/use_cases.py",
    "sonder_runtime/adapters/model_transport.py",
    "sonder_runtime/adapters/runtime_policy.py",
    "sonder_runtime/adapters/inference/ollama_endpoint.py",
    "sonder_runtime/adapters/embedding_cache.py",
    "sonder_runtime/adapters/accelerators/backend_probe.py",
    "sonder_runtime/adapters/accelerators/npu/contract.py",
    "sonder_runtime/adapters/accelerators/npu/manifest.py",
    "sonder_runtime/adapters/accelerators/npu/providers.py",
    "sonder_runtime/adapters/accelerators/npu/npu_broker.py",
    "sonder_runtime/adapters/accelerators/npu/npu_worker.py",
    "sonder_runtime/adapters/accelerators/npu/service.py",
    "sonder_runtime/adapters/persistence/autopilot_store.py",
    "sonder_runtime/adapters/persistence/fleet_store.py",
    "sonder_runtime/adapters/persistence/queued_actions.py",
    "sonder_runtime/adapters/persistence/migrations.py",
    "sonder_runtime/adapters/persistence/operations_store.py",
    "sonder_runtime/adapters/embeddings.py",
    "sonder_runtime/application/inspection/__init__.py",
    "sonder_runtime/application/inspection/use_cases.py",
    "sonder_runtime/application/backup/__init__.py",
    "sonder_runtime/application/backup/use_cases.py",
    "sonder_runtime/application/ports/backup.py",
    "sonder_runtime/application/ports/recall.py",
    "sonder_runtime/application/recall/__init__.py",
    "sonder_runtime/application/recall/use_cases.py",
    "sonder_runtime/application/ports/preferences.py",
    "sonder_runtime/application/preferences/__init__.py",
    "sonder_runtime/application/preferences/use_cases.py",
    "sonder_runtime/adapters/memory_store.py",
    "sonder_runtime/adapters/evaluation_history_store.py",
    "sonder_runtime/adapters/eval_history_reader.py",
    "sonder_runtime/application/evaluation_history/__init__.py",
    "sonder_runtime/application/evaluation_history/use_cases.py",
    "sonder_runtime/application/ports/evaluation_history.py",
    "runtime/tool_capabilities.py",
    "runtime/unsafe_lab.py",
    "scripts/setup_alias.py",
    "sonder-headless.cmd",
    "sonder-headless.sh",
    "runtime/sonder_headless.py",
    "sonder-runtime.cmd",
    "sonder-runtime.sh",
    "runtime/web_intents.py",
    "sonder-serve.cmd",
    "sonder-serve.sh",
    "sonder_runtime/interfaces/http/serve.py",
    "sonder_runtime/interfaces/repl/repl.py",
    "migrations/README.md",
    "prompts/agent_hosted.md",
    "prompts/agent_local.md",
    "prompts/autopilot_planner.md",
    "prompts/autopilot_reviewer.md",
    "prompts/autopilot_system.md",
    "prompts/autopilot_worker.md",
    "prompts/child_lane.md",
    "prompts/claim_reviewer.md",
    "prompts/curriculum_task_generator.md",
    "prompts/execution_router.md",
    "prompts/execution_router_system.md",
    "prompts/grounded_extraction_system.md",
    "prompts/ollama_alias_system.md",
    "prompts/personas/architect.md",
    "prompts/personas/coder.md",
    "prompts/personas/concise.md",
    "prompts/personas/creative.md",
    "prompts/personas/explainer.md",
    "prompts/personas/mathematician.md",
    "prompts/personas/reviewer.md",
    "prompts/personas/security.md",
    "prompts/personas/teacher.md",
    "prompts/reflection_distill.md",
    "prompts/reflection_distill_system.md",
    "prompts/reflection_pitfall.md",
    "prompts/reflection_pitfall_system.md",
    "prompts/runtime_identity.md",
    "prompts/selfmod_editor.md",
    "prompts/trace_instructions.md",
    "prompts/web_research_agent.md",
    "migrations/autopilot/0001_baseline.py",
    "migrations/fleet/0001_baseline.py",
    "migrations/memory/0001_baseline.py",
    "migrations/operations/0001_baseline.py",
    "migrations/queued_actions/0001_baseline.py",
    "migrations/updates/0001_baseline.py",
    "sonder_runtime/adapters/filesystem/workflow_store.py",
    "sonder_runtime/adapters/filesystem/file_ops.py",
    "sonder_runtime/adapters/filesystem/workbench.py",
    "sonder_runtime/adapters/secrets.py",
    "sonder_runtime/adapters/updates/service.py",
    "sonder_runtime/adapters/web/lifecycle.py",
    "sonder_runtime/adapters/updates/engine.py",
    "sonder_runtime/adapters/system_clock.py",
    "sonder_runtime/adapters/logging_event_sink.py",
    "sonder_runtime/adapters/task_store.py",
    "sonder_runtime/application/ports/workflows.py",
    "sonder_runtime/application/workflows/__init__.py",
    "sonder_runtime/application/workflows/loop.py",
    "sonder_runtime/application/workflows/use_cases.py",
    # The model tool policy floor. Without it every tool-using lane refuses
    # every model (fail closed), so a bundle missing it is unusable.
    "sonder_runtime/adapters/data/model_tool_policy.json",
    "sonder_runtime/adapters/data/model_lists.json",
}
# Files install_sonder.sh installs from the staged payload. Their suffixes
# (.example, .service, .timer) are not allowlisted, so they ship by exact
# path; a payload without them fails the install after ``current`` is flipped.
INSTALLER_ASSET_FILES = frozenset({
    "packaging/sonder.toml.example",
    "packaging/systemd/sonder.service",
    "packaging/systemd/sonder-backup.service",
    "packaging/systemd/sonder-backup.timer",
    "packaging/systemd/sonder-restore-smoke.service",
    "packaging/systemd/sonder-restore-smoke.timer",
})
REQUIRED_FILES = REQUIRED_FILES | INSTALLER_ASSET_FILES
# Package data that is JSON. ``_included`` drops every other ``.json`` file,
# because JSON in a checkout is usually private state; these exact tracked
# paths are versioned code data and must ship.
PACKAGE_DATA_FILES = frozenset({
    "sonder_runtime/adapters/data/model_tool_policy.json",
    "sonder_runtime/adapters/data/model_lists.json",
    # Optional presets for opt-in llama.cpp RPC sharding (rpc_cluster.py).
    "sonder_runtime/adapters/data/rpc_sharding_profiles.json",
})
# The worktree may temporarily retain deleted paths in Git's index until the
# migration commit is made. These are reviewed root modules that must not be
# copied into a payload while that staged/deleted boundary is in flight.
RETIRED_ROOT_FILES = frozenset({
    "artifact_fetch.py",
    "artifact_risk.py",
    "pdf_risk.py",
    "process_risk.py",
    "text_patch.py",
})
EXACT_OUTPUTS = (
    Path("app/build/local-system"),
    Path("dist/local-system"),
)
EXACT_ZIP_OUTPUTS = (
    Path("app/assets/local-system.zip"),
    Path("dist/local-system.zip"),
)
SECRET_PATTERNS = (
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{20,}", re.IGNORECASE),
)
HOME_PATH_PATTERNS = (
    re.compile(
        r"(?i)(?<![A-Za-z0-9_])[A-Z]:[\\/]+Users[\\/]+"
        r"[A-Za-z0-9._-]+(?:[\\/]|$)"
    ),
    # Homebrew-on-Linux installs under the linuxbrew system account's fixed
    # ``.linuxbrew`` prefix (not a person's home), and the host tool inventory
    # names it.  Only that exact prefix is exempt.
    re.compile(
        r"(?<![A-Za-z0-9_])/(?:home|Users)/"
        r"(?!linuxbrew/\.linuxbrew(?:/|$))[A-Za-z0-9._-]+(?:/|$)"
    ),
)


def _is_reparse(path: Path) -> bool:
    if path.is_symlink():
        return True
    try:
        attrs = getattr(path.lstat(), "st_file_attributes", 0)
    except OSError:
        return False
    return bool(attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def _same_path(left: Path, right: Path) -> bool:
    return os.path.normcase(os.path.abspath(left)) == os.path.normcase(os.path.abspath(right))


def _assert_no_reparse(path: Path, stop: Path) -> None:
    try:
        relative = path.relative_to(stop)
    except ValueError as exc:
        raise ValueError("package path must stay inside the repository") from exc
    current = stop
    for part in relative.parts:
        current = current / part
        if (current.exists() or current.is_symlink()) and _is_reparse(current):
            raise ValueError("package paths may not traverse symlinks or junctions")


def _assert_no_reparse_tree(path: Path, label: str) -> None:
    if _is_reparse(path):
        raise ValueError(f"{label} may not be a symlink or junction")
    if not path.exists():
        return
    pending = [path]
    while pending:
        current = pending.pop()
        for entry in os.scandir(current):
            child = Path(entry.path)
            if _is_reparse(child):
                raise ValueError(f"{label} contains a symlink or junction: {child.name}")
            if entry.is_dir(follow_symlinks=False):
                pending.append(child)


def _validate_destination(
    path: Path,
    allowed_paths: tuple[Path, ...],
    label: str,
) -> Path:
    root = ROOT.resolve()
    raw = Path(path)
    if ".." in raw.parts:
        raise ValueError(f"{label} may not contain parent traversal")
    if not raw.is_absolute():
        raw = root / raw
    lexical = Path(os.path.abspath(raw))
    allowed = tuple(Path(os.path.abspath(root / relative)) for relative in allowed_paths)
    if not any(_same_path(lexical, candidate) for candidate in allowed):
        names = ", ".join(relative.as_posix() for relative in allowed_paths)
        raise ValueError(f"{label} must be exactly one of: {names}")
    _assert_no_reparse(lexical, root)
    resolved = lexical.resolve(strict=False)
    if not _same_path(resolved, lexical):
        raise ValueError(f"{label} may not traverse a symlink or junction")
    return lexical


def validate_output_path(path: Path) -> Path:
    return _validate_destination(path, EXACT_OUTPUTS, "--out")


def validate_zip_path(path: Path) -> Path:
    return _validate_destination(path, EXACT_ZIP_OUTPUTS, "--zip")


def _included(rel: Path) -> bool:
    parts = rel.parts
    if not parts or any(part.startswith(".") for part in parts):
        return False
    if rel.as_posix() in PACKAGE_DATA_FILES or rel.as_posix() in INSTALLER_ASSET_FILES:
        return True
    name = rel.name.lower()
    if name in FORBIDDEN_IMPORT_HOOK_NAMES or rel.suffix.lower() == ".pth":
        return False
    if name in PRIVATE_FILES or name.startswith("modelfile."):
        return False
    if name.endswith((".db", ".db-wal", ".db-shm", ".local", ".json", ".jsonl")):
        return False
    if len(parts) == 1 and name in ("license", "requirements-runtime.lock"):
        return True
    if len(parts) == 1 and rel.suffix.lower() == ".py":
        return False
    if len(parts) > 1 and parts[0] == "packaging":
        posix = rel.as_posix()
        if posix in PACKAGING_EXACT_FILES:
            return True
        return (
            len(parts) == 3
            and posix.startswith(PACKAGING_UNIT_DIR + "/")
            and rel.suffix.lower() in PACKAGING_UNIT_SUFFIXES
        )
    if rel.suffix.lower() not in ALLOWED_SUFFIXES:
        return False
    return len(parts) == 1 or parts[0] in ALLOWED_DIRS


def _manifest_path_allowed(rel: Path) -> bool:
    parts = rel.parts
    if not parts or any(part.startswith(".") for part in parts):
        return False
    name = rel.name.lower()
    if name in FORBIDDEN_IMPORT_HOOK_NAMES or rel.suffix.lower() == ".pth":
        return False
    posix = rel.as_posix()
    if posix in ("sonder_build.json", "requirements-runtime.lock"):
        return True
    if parts[0] == "engine":
        return len(parts) >= 3
    return _included(rel)


def _raw_tracked_paths() -> list[Path]:
    """Every path Git tracks, before any payload filtering."""
    try:
        result = subprocess.run(
            ["git", "-C", str(ROOT), "ls-files", "-z", "--"],
            check=True,
            capture_output=True,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise RuntimeError("git ls-files is required to build a fail-closed payload") from exc
    return [Path(os.fsdecode(raw)) for raw in result.stdout.split(b"\0") if raw]


def _tracked_files() -> list[Path]:
    paths = []
    for rel in _raw_tracked_paths():
        if not _included(rel):
            continue
        source = ROOT / rel
        _assert_no_reparse(source, ROOT.resolve())
        if not source.exists() or not source.is_file():
            if rel.as_posix() in RETIRED_ROOT_FILES:
                continue
            raise ValueError(f"tracked payload file is missing or not a file: {rel}")
        resolved = source.resolve(strict=True)
        if ROOT.resolve() not in resolved.parents:
            raise ValueError(f"tracked payload file escapes repository: {rel}")
        paths.append(source)
    return sorted(paths, key=lambda item: item.relative_to(ROOT).as_posix())


def _privacy_scan_binary(path: Path) -> None:
    home = str(Path.home())
    needles = []
    if len(home) > 3:
        needles.extend(
            (
                home.encode("utf-8", errors="ignore").lower(),
                home.encode("utf-16-le", errors="ignore").lower(),
            )
        )
    overlap = b""
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            sample = overlap + chunk
            lowered = sample.lower()
            if any(needle and needle in lowered for needle in needles):
                raise ValueError(f"payload binary contains an absolute user-home path: {path.name}")
            overlap = sample[-512:]


def _privacy_scan_bytes(data: bytes, name: str, *, allow_binary: bool = False) -> None:
    if not data:
        return  # empty file: nothing to leak
    if b"\0" in data:
        if allow_binary:
            home = str(Path.home())
            if len(home) > 3:
                lowered = data.lower()
                for needle in (
                    home.encode("utf-8", errors="ignore").lower(),
                    home.encode("utf-16-le", errors="ignore").lower(),
                ):
                    if needle and needle in lowered:
                        raise ValueError(f"payload binary contains an absolute user-home path: {name}")
            return
        raise ValueError(f"payload text contains NUL bytes: {name}")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        if allow_binary:
            home = str(Path.home())
            if len(home) > 3:
                lowered = data.lower()
                for needle in (
                    home.encode("utf-8", errors="ignore").lower(),
                    home.encode("utf-16-le", errors="ignore").lower(),
                ):
                    if needle and needle in lowered:
                        raise ValueError(f"payload binary contains an absolute user-home path: {name}") from None
            return
        raise ValueError(f"payload text is not valid UTF-8: {name}") from exc
    home = str(Path.home())
    home_pattern = re.compile(
        r"(?<![A-Za-z0-9_])" + re.escape(home) + r"(?:[\\/]|$)",
        re.IGNORECASE,
    )
    if len(home) > 3 and home_pattern.search(text):
        raise ValueError(f"payload contains an absolute user-home path: {name}")
    if not allow_binary:
        for pattern in HOME_PATH_PATTERNS:
            if pattern.search(text):
                raise ValueError(f"payload contains an absolute user-home path: {name}")
    for pattern in SECRET_PATTERNS:
        if pattern.search(text):
            raise ValueError(f"payload contains a secret-like value: {name}")


def _privacy_scan(path: Path, *, allow_binary: bool = False) -> None:
    # An empty file and a file too large to read both produce b"" here, but
    # they are opposite situations: the oversized one was never inspected, the
    # empty one has nothing to inspect and is trivially clean. Collapsing them
    # rejected every zero-byte __init__.py -- the ordinary Python package
    # marker -- with "too large to inspect safely", which is the reverse of
    # what was wrong and sent anyone reading it hunting for a huge file.
    oversized = path.stat().st_size > 16 * 1024 * 1024
    if oversized:
        if allow_binary:
            _privacy_scan_binary(path)
            return
        raise ValueError(f"payload text is too large to inspect safely: {path.name}")
    data = path.read_bytes()
    _privacy_scan_bytes(data, path.name, allow_binary=allow_binary)


def _engine_executables(stage: Path) -> set[str]:
    executable_paths = set()
    engine_root = stage / "engine"
    if not engine_root.is_dir():
        return executable_paths
    for manifest_path in engine_root.glob(f"*/{engine_bundle.MANIFEST_NAME}"):
        bundle = engine_bundle.load_engine_bundle(manifest_path.parent, verify_hashes=False)
        prefix = manifest_path.parent.relative_to(stage)
        for record in bundle.files:
            if record.executable:
                executable_paths.add((prefix / record.relative).as_posix())
    return executable_paths


def _write_manifest(stage: Path) -> None:
    engine_executables = _engine_executables(stage)
    files = []
    for path in sorted(stage.rglob("*"), key=lambda item: item.as_posix()):
        if not path.is_file() or path.name == "PACKAGE-MANIFEST.json":
            continue
        relative = path.relative_to(stage)
        allow_binary = bool(relative.parts and relative.parts[0] == "engine")
        _privacy_scan(path, allow_binary=allow_binary)
        mode = 0o755 if relative.suffix == ".sh" or relative.as_posix() in engine_executables else 0o644
        files.append(
            {
                "path": relative.as_posix(),
                "size": path.stat().st_size,
                "sha256": engine_bundle.sha256_file(path),
                "mode": mode,
            }
        )
    manifest = {"schema": 1, "files": files}
    (stage / "PACKAGE-MANIFEST.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _safe_build_field(value: str, label: str, *, maximum: int = 128) -> str:
    value = str(value).strip()
    if not value or len(value) > maximum or any(ord(char) < 32 for char in value):
        raise ValueError(f"{label} is empty, too long, or contains control characters")
    return value


def _build_identity(
    version: str | None = None,
    revision: str | None = None,
) -> dict[str, str]:
    info = sonder_version.build_info()
    build_version = _safe_build_field(
        version or os.environ.get("SONDER_BUILD_VERSION") or info.version,
        "build version",
    )
    build_revision = _safe_build_field(
        revision or os.environ.get("SONDER_BUILD_REVISION") or info.commit_sha,
        "build revision",
    )
    if build_revision != "unknown" and not re.fullmatch(r"[0-9a-fA-F]{40}", build_revision):
        raise ValueError("build revision must be a full 40-character Git commit SHA")
    return {"version": build_version, "commit_sha": build_revision.lower()}


def _copy_engine_bundle(source: Path, stage: Path) -> None:
    bundle = engine_bundle.load_engine_bundle(source, verify_hashes=True)
    target_root = stage / "engine" / bundle.identity
    target_root.mkdir(parents=True, exist_ok=False)
    shutil.copy2(bundle.manifest_path, target_root / engine_bundle.MANIFEST_NAME)
    for record in bundle.files:
        source_path = bundle.root / record.relative
        target = target_root / record.relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source_path, target)


def copy_payload(
    dest: Path,
    engine_bundle_source: Path | None = None,
    *,
    build_version: str | None = None,
    build_revision: str | None = None,
) -> None:
    dest = validate_output_path(dest)
    if dest.exists():
        if not dest.is_dir():
            raise ValueError("existing package destination is not a safe directory")
        _assert_no_reparse_tree(dest, "existing package destination")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest = validate_output_path(dest)
    stage = Path(tempfile.mkdtemp(prefix=f".{dest.name}.stage-", dir=str(dest.parent)))
    backup = dest.with_name(f".{dest.name}.backup-{uuid.uuid4().hex}")
    moved_existing = False
    try:
        source_root = ROOT.resolve()
        stage_root = stage.resolve()
        for path in _tracked_files():
            try:
                rel = path.relative_to(ROOT)
            except ValueError as exc:
                raise ValueError(f"tracked path escapes repository: {path}") from exc
            if rel.is_absolute() or ".." in rel.parts or not _included(rel):
                continue
            if _is_reparse(path):
                raise ValueError(f"tracked payload file is a symlink or junction: {rel}")
            source = path.resolve(strict=True)
            if source_root not in source.parents:
                raise ValueError(f"tracked payload file escapes repository: {rel}")
            target = (stage / rel).resolve(strict=False)
            if stage_root not in target.parents:
                raise ValueError(f"payload destination escapes staging root: {rel}")
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
        if engine_bundle_source is not None:
            _copy_engine_bundle(engine_bundle_source, stage)
        (stage / "BUNDLED_SYSTEM_README.txt").write_text(
            BUNDLED_SYSTEM_README_TEXT,
            encoding="utf-8",
        )
        (stage / "sonder_build.json").write_text(
            json.dumps(
                _build_identity(build_version, build_revision),
                indent=2,
                sort_keys=True,
            ) + "\n",
            encoding="utf-8",
        )
        missing = sorted(name for name in REQUIRED_FILES if not (stage / name).is_file())
        if missing:
            raise RuntimeError("payload is missing required files: " + ", ".join(missing))
        _write_manifest(stage)
        if dest.exists():
            if not dest.is_dir():
                raise ValueError("existing package destination is not a safe directory")
            _assert_no_reparse_tree(dest, "existing package destination")
            dest.rename(backup)
            moved_existing = True
        stage.rename(dest)
        if moved_existing:
            shutil.rmtree(backup)
    except Exception:
        if stage.exists():
            shutil.rmtree(stage, ignore_errors=True)
        if moved_existing and backup.exists() and not dest.exists():
            backup.rename(dest)
        raise


def _manifest_relative(raw: object) -> Path:
    if not isinstance(raw, str) or not raw or "\\" in raw:
        raise ValueError("package manifest contains an unsafe path")
    if any(part in ("", ".", "..") for part in raw.split("/")):
        raise ValueError("package manifest contains an unsafe path")
    pure = PurePosixPath(raw)
    if pure.is_absolute() or ":" in pure.parts[0]:
        raise ValueError("package manifest contains an unsafe path")
    return Path(*pure.parts)


def _open_regular_file_nofollow(root: Path, rel: Path):
    """Open *root / rel* once without following symlinks or non-regular files."""
    target = root / rel
    _assert_no_reparse(target, root)
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    o_dir = getattr(os, "O_DIRECTORY", 0)
    if os.name == "posix" and nofollow and o_dir:
        dir_fd = os.open(root, os.O_RDONLY | o_dir | nofollow)
        try:
            for part in rel.parts[:-1]:
                next_fd = os.open(part, os.O_RDONLY | o_dir | nofollow, dir_fd=dir_fd)
                os.close(dir_fd)
                dir_fd = next_fd
            fd = os.open(rel.parts[-1], flags | nofollow, dir_fd=dir_fd)
        finally:
            os.close(dir_fd)
    else:
        if _is_reparse(target):
            raise ValueError(f"manifest-listed file is missing or unsafe: {rel.as_posix()}")
        fd = os.open(target, flags | nofollow)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"manifest-listed file is missing or unsafe: {rel.as_posix()}")
        return os.fdopen(fd, "rb")
    except Exception:
        os.close(fd)
        raise


def _sha256_stream(stream) -> tuple[int, str]:
    digest = hashlib.sha256()
    total = 0
    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
        total += len(chunk)
        digest.update(chunk)
    return total, digest.hexdigest()


def sign_manifest(
    package_dir: Path,
    private_key_path: Path,
    *,
    signature_path: Path | None = None,
) -> Path:
    """Write a detached Ed25519 signature over PACKAGE-MANIFEST.json."""
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from cryptography.hazmat.primitives.serialization import load_pem_private_key
    except ImportError as exc:
        raise ValueError(
            "cryptography is required to sign a package manifest"
        ) from exc
    package_dir = Path(package_dir).resolve(strict=True)
    with _open_regular_file_nofollow(package_dir, Path("PACKAGE-MANIFEST.json")) as handle:
        manifest_bytes = handle.read(MAX_MANIFEST_BYTES + 1)
    if len(manifest_bytes) > MAX_MANIFEST_BYTES:
        raise ValueError("package manifest exceeds size limit")
    key = load_pem_private_key(Path(private_key_path).read_bytes(), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError("package manifest signing key must be an Ed25519 private key")
    signature = key.sign(manifest_bytes)
    out_path = Path(signature_path) if signature_path is not None else (package_dir / MANIFEST_SIGNATURE_NAME)
    out_path.write_text(base64.b64encode(signature).decode("ascii") + "\n", encoding="ascii")
    return out_path


def verify_manifest_signature(
    manifest_bytes: bytes,
    signature_path: Path,
    public_key_path: Path,
) -> None:
    """Verify a detached Ed25519 signature over *manifest_bytes* (fail closed)."""
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        from cryptography.hazmat.primitives.serialization import load_pem_public_key
    except ImportError as exc:
        raise ValueError(
            "cryptography is required for package manifest signature verification"
        ) from exc
    sig_file = Path(signature_path)
    pub_file = Path(public_key_path)
    if not pub_file.is_file():
        raise ValueError("package manifest public key is missing")
    if not sig_file.is_file():
        raise ValueError("package manifest signature is missing")
    try:
        pub = load_pem_public_key(pub_file.read_bytes())
    except (OSError, ValueError) as exc:
        raise ValueError("package manifest public key is invalid") from exc
    if not isinstance(pub, Ed25519PublicKey):
        raise ValueError("package manifest public key must be an Ed25519 key")
    try:
        raw_sig = sig_file.read_text(encoding="ascii").strip()
        sig_bytes = base64.b64decode(raw_sig, validate=True)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise ValueError("package manifest signature is malformed") from exc
    if len(sig_bytes) != 64:
        raise ValueError("package manifest signature is malformed")
    try:
        pub.verify(sig_bytes, manifest_bytes)
    except InvalidSignature as exc:
        raise ValueError("package manifest signature verification failed") from exc


def _parse_manifest(src: Path) -> tuple[bytes, list[tuple[Path, int, str, int]]]:
    manifest_rel = Path("PACKAGE-MANIFEST.json")
    try:
        with _open_regular_file_nofollow(src, manifest_rel) as handle:
            manifest_bytes = handle.read(MAX_MANIFEST_BYTES + 1)
    except OSError as exc:
        raise ValueError("package manifest is missing or unsafe") from exc
    if len(manifest_bytes) > MAX_MANIFEST_BYTES:
        raise ValueError("payload text is too large to inspect safely: PACKAGE-MANIFEST.json")
    _privacy_scan_bytes(manifest_bytes, "PACKAGE-MANIFEST.json")
    try:
        manifest = json.loads(manifest_bytes.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("package manifest is not valid JSON") from exc
    if not isinstance(manifest, dict) or manifest.get("schema") != 1:
        raise ValueError("package manifest has an unsupported schema")
    records = manifest.get("files")
    if not isinstance(records, list):
        raise ValueError("package manifest files must be a list")

    parsed: list[tuple[Path, int, str, int]] = []
    seen: set[str] = set()
    engine_identities: set[str] = set()
    for record in records:
        if not isinstance(record, dict):
            raise ValueError("package manifest contains an invalid record")
        rel = _manifest_relative(record.get("path"))
        key = rel.as_posix()
        if key == "PACKAGE-MANIFEST.json":
            raise ValueError("package manifest may not list itself")
        if key in seen:
            raise ValueError("package manifest contains duplicate paths")
        if not _manifest_path_allowed(rel):
            raise ValueError(f"package manifest path is not allowed: {key}")
        seen.add(key)
        if rel.parts and rel.parts[0] == "engine":
            engine_identities.add(rel.parts[1])
        expected_size = record.get("size")
        expected_hash = record.get("sha256")
        mode = record.get("mode", 0o644)
        if mode not in (0o644, 0o755):
            raise ValueError(f"manifest mode is invalid: {key}")
        if type(expected_size) is not int or expected_size < 0:
            raise ValueError(f"manifest size mismatch: {key}")
        if not isinstance(expected_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_hash):
            raise ValueError(f"manifest hash mismatch: {key}")
        parsed.append((rel, expected_size, expected_hash, mode))
    for identity in sorted(engine_identities):
        manifest_entry = f"engine/{identity}/{engine_bundle.MANIFEST_NAME}"
        if manifest_entry not in seen:
            raise ValueError(f"package manifest engine bundle is missing {manifest_entry}")
    missing = sorted(REQUIRED_FILES - seen)
    if missing:
        raise ValueError("package manifest is missing required files: " + ", ".join(missing))
    return manifest_bytes, parsed


def _verified_manifest_files(src: Path) -> tuple[bytes, list[tuple[Path, Path, int]]]:
    manifest_bytes, parsed = _parse_manifest(src)
    verified = []
    for rel, expected_size, expected_hash, mode in parsed:
        key = rel.as_posix()
        target = src / rel
        allow_binary = bool(rel.parts and rel.parts[0] == "engine")
        try:
            with _open_regular_file_nofollow(src, rel) as handle:
                actual_size, actual_hash = _sha256_stream(handle)
        except OSError as exc:
            raise ValueError(f"manifest-listed file is missing or unsafe: {key}") from exc
        if actual_size != expected_size:
            raise ValueError(f"manifest size mismatch: {key}")
        if not hmac.compare_digest(actual_hash, expected_hash):
            raise ValueError(f"manifest hash mismatch: {key}")
        _privacy_scan(target, allow_binary=allow_binary)
        verified.append((rel, target, mode))
    return manifest_bytes, verified


def _verify_against_trusted_root(
    rel: Path,
    staged_target: Path,
    staged_sha256: str,
    trusted_root: Path,
) -> None:
    key = rel.as_posix()
    if key == "sonder_build.json":
        try:
            payload = json.loads(staged_target.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("staged sonder_build.json is invalid") from exc
        if not isinstance(payload, dict) or set(payload.keys()) != {"version", "commit_sha"}:
            raise ValueError("staged sonder_build.json has unexpected fields")
        _safe_build_field(payload["version"], "build version")
        revision = _safe_build_field(payload["commit_sha"], "build revision")
        if revision != "unknown" and not re.fullmatch(r"[0-9a-f]{40}", revision):
            raise ValueError("staged sonder_build.json has invalid commit_sha")
        return
    if key == "BUNDLED_SYSTEM_README.txt":
        if staged_target.read_text(encoding="utf-8") != BUNDLED_SYSTEM_README_TEXT:
            raise ValueError("manifest file does not match trusted root: BUNDLED_SYSTEM_README.txt")
        return
    if rel.parts and rel.parts[0] == "engine":
        raise ValueError("engine bundle entries require a signed or pinned package manifest")
    try:
        with _open_regular_file_nofollow(trusted_root, rel) as handle:
            _, trusted_sha256 = _sha256_stream(handle)
    except (OSError, ValueError) as exc:
        raise ValueError(f"manifest file does not match trusted root: {key}") from exc
    if not hmac.compare_digest(trusted_sha256, staged_sha256):
        raise ValueError(f"manifest file does not match trusted root: {key}")


def _mkdir_parents_mode(dest_root: Path, parent: Path) -> None:
    relative = parent.relative_to(dest_root)
    current = dest_root
    for part in relative.parts:
        current = current / part
        if not current.exists():
            current.mkdir(mode=0o755)
            if os.name == "posix":
                os.chmod(current, 0o755)


def _cleanup_destination(dest: Path, *, remove_root: bool) -> None:
    if remove_root:
        shutil.rmtree(dest, ignore_errors=True)
        return
    if not dest.is_dir():
        return
    for entry in list(dest.iterdir()):
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry, ignore_errors=True)
        else:
            try:
                entry.unlink()
            except OSError:
                pass


def copy_verified_payload(
    src: Path,
    dest: Path,
    *,
    trusted_root: Path | None = None,
    manifest_pubkey: Path | None = None,
    manifest_sig: Path | None = None,
    manifest_sha256: str | None = None,
) -> None:
    """Copy only manifest-listed files from an existing package into *dest*.

    Production installation must not fall back to copying an entire checkout:
    a developer tree can contain ignored credentials, model state, personal
    datasets, and unrelated build artifacts.  The package manifest is the
    audited allowlist, authenticated by either an operator-supplied Ed25519
    public key, a pinned manifest SHA-256, or byte-for-byte verification
    against *trusted_root* (defaulting to this verifier's checkout root).
    Each file is opened once without following symlinks and hashed as it is
    streamed into *dest* so an unprivileged source owner cannot swap bytes
    between verification and copy.

    ``dest`` must be a new or empty staging directory.  The caller owns the
    final atomic rename into its release location.
    """
    src = Path(src).resolve(strict=True)
    dest = Path(dest)
    if not src.is_dir():
        raise ValueError("package source must be an existing directory")
    _assert_no_reparse_tree(src, "package source")

    created_dest = False
    if dest.exists():
        if not dest.is_dir() or _is_reparse(dest):
            raise ValueError("package destination must be a safe directory")
        if any(dest.iterdir()):
            raise ValueError("package destination must be empty")
    else:
        dest.mkdir(parents=True)
        if os.name == "posix":
            os.chmod(dest, 0o755)
        created_dest = True
    _assert_no_reparse_tree(dest, "package destination")

    dest_root = dest.resolve(strict=True)
    if dest_root == src or src in dest_root.parents:
        raise ValueError("package destination must be outside the package source")

    try:
        manifest_bytes, parsed = _parse_manifest(src)

        authenticated_by_crypto = False
        if manifest_pubkey is not None:
            pubkey_path = Path(manifest_pubkey).resolve(strict=True)
            if pubkey_path == src or src in pubkey_path.parents:
                raise ValueError("manifest public key must be outside the package source")
            sig_path = Path(manifest_sig) if manifest_sig is not None else (src / MANIFEST_SIGNATURE_NAME)
            sig_resolved = sig_path.resolve(strict=False)
            if sig_resolved == src or src in sig_resolved.parents:
                _assert_no_reparse(sig_path, src)
            verify_manifest_signature(manifest_bytes, sig_path, pubkey_path)
            authenticated_by_crypto = True

        if manifest_sha256 is not None:
            expected_manifest_digest = str(manifest_sha256).strip().lower()
            if not re.fullmatch(r"[0-9a-f]{64}", expected_manifest_digest):
                raise ValueError("package manifest SHA-256 pin must be 64 hex characters")
            actual_manifest_digest = hashlib.sha256(manifest_bytes).hexdigest()
            if not hmac.compare_digest(actual_manifest_digest, expected_manifest_digest):
                raise ValueError("package manifest SHA-256 mismatch")
            authenticated_by_crypto = True

        effective_trusted_root: Path | None = None
        if not authenticated_by_crypto:
            effective_trusted_root = (
                Path(trusted_root) if trusted_root is not None else ROOT
            ).resolve(strict=True)
            if effective_trusted_root == src or src in effective_trusted_root.parents:
                raise ValueError("trusted root must be outside the package source")
            if not effective_trusted_root.is_dir():
                raise ValueError("trusted root must be an existing directory")

        write_flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_BINARY", 0)
        )
        for rel, expected_size, expected_hash, mode in parsed:
            key = rel.as_posix()
            target = dest_root / rel
            target_root = target.resolve(strict=False)
            if dest_root not in target_root.parents:
                raise ValueError(f"package destination escapes staging root: {key}")
            _mkdir_parents_mode(dest_root, target.parent)

            digest = hashlib.sha256()
            written = 0
            try:
                with _open_regular_file_nofollow(src, rel) as incoming:
                    out_fd = os.open(target, write_flags, 0o600)
                    try:
                        outgoing = os.fdopen(out_fd, "wb")
                    except Exception:
                        os.close(out_fd)
                        raise
                    with outgoing:
                        while True:
                            remaining = expected_size - written
                            chunk = incoming.read(min(1024 * 1024, remaining + 1))
                            if not chunk:
                                break
                            written += len(chunk)
                            if written > expected_size:
                                raise ValueError(f"manifest size mismatch: {key}")
                            digest.update(chunk)
                            outgoing.write(chunk)
            except OSError as exc:
                raise ValueError(f"manifest-listed file is missing or unsafe: {key}") from exc

            if written != expected_size:
                raise ValueError(f"manifest size mismatch: {key}")
            actual_hash = digest.hexdigest()
            if not hmac.compare_digest(actual_hash, expected_hash):
                raise ValueError(f"manifest hash mismatch: {key}")

            allow_binary = bool(rel.parts and rel.parts[0] == "engine")
            _privacy_scan(target, allow_binary=allow_binary)
            if effective_trusted_root is not None:
                _verify_against_trusted_root(rel, target, actual_hash, effective_trusted_root)
            os.chmod(target, mode)

        manifest_target = dest_root / "PACKAGE-MANIFEST.json"
        out_fd = os.open(manifest_target, write_flags, 0o644)
        try:
            manifest_handle = os.fdopen(out_fd, "wb")
        except Exception:
            os.close(out_fd)
            raise
        with manifest_handle:
            manifest_handle.write(manifest_bytes)
        os.chmod(manifest_target, 0o644)
    except Exception:
        _cleanup_destination(dest, remove_root=created_dest)
        raise


def zip_payload(src: Path, zip_path: Path) -> None:
    src = validate_output_path(src)
    if not src.is_dir():
        raise ValueError("package source must be an existing exact package output")
    _assert_no_reparse_tree(src, "package source")
    manifest_bytes, parsed = _parse_manifest(src)
    zip_path = validate_zip_path(zip_path)
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    zip_path = validate_zip_path(zip_path)
    fd, temp_name = tempfile.mkstemp(prefix=f".{zip_path.name}.", dir=str(zip_path.parent))
    os.close(fd)
    temp_path = Path(temp_name)
    try:
        with zipfile.ZipFile(temp_path, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
            manifest_info = zipfile.ZipInfo(
                (Path(src.name) / "PACKAGE-MANIFEST.json").as_posix(),
                date_time=(1980, 1, 1, 0, 0, 0),
            )
            manifest_info.compress_type = zipfile.ZIP_DEFLATED
            manifest_info.external_attr = (stat.S_IFREG | 0o644) << 16
            zf.writestr(manifest_info, manifest_bytes)
            for rel, expected_size, expected_hash, mode in sorted(
                parsed, key=lambda item: item[0].as_posix()
            ):
                key = rel.as_posix()
                arcname = (Path(src.name) / rel).as_posix()
                info = zipfile.ZipInfo(arcname, date_time=(1980, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = (stat.S_IFREG | mode) << 16
                allow_binary = bool(rel.parts and rel.parts[0] == "engine")
                digest = hashlib.sha256()
                written = 0
                scan_chunks: list[bytes] = []
                binary_overlap = b""
                home = str(Path.home())
                binary_needles = (
                    (
                        home.encode("utf-8", errors="ignore").lower(),
                        home.encode("utf-16-le", errors="ignore").lower(),
                    )
                    if len(home) > 3
                    else ()
                )
                try:
                    with _open_regular_file_nofollow(src, rel) as incoming, zf.open(info, "w") as outgoing:
                        while True:
                            remaining = expected_size - written
                            chunk = incoming.read(min(1024 * 1024, remaining + 1))
                            if not chunk:
                                break
                            written += len(chunk)
                            if written > expected_size:
                                raise ValueError(f"manifest size mismatch: {key}")
                            if written <= 16 * 1024 * 1024:
                                scan_chunks.append(chunk)
                            elif not allow_binary:
                                raise ValueError(f"payload text is too large to inspect safely: {rel.name}")
                            if allow_binary and binary_needles:
                                sample = (binary_overlap + chunk).lower()
                                if any(needle and needle in sample for needle in binary_needles):
                                    raise ValueError(
                                        f"payload binary contains an absolute user-home path: {rel.name}"
                                    )
                                binary_overlap = (binary_overlap + chunk)[-512:]
                            digest.update(chunk)
                            outgoing.write(chunk)
                except OSError as exc:
                    raise ValueError(f"manifest-listed file is missing or unsafe: {key}") from exc
                if written != expected_size:
                    raise ValueError(f"manifest size mismatch: {key}")
                if not hmac.compare_digest(digest.hexdigest(), expected_hash):
                    raise ValueError(f"manifest hash mismatch: {key}")
                if written <= 16 * 1024 * 1024:
                    _privacy_scan_bytes(b"".join(scan_chunks), rel.name, allow_binary=allow_binary)
        os.replace(temp_path, zip_path)
    finally:
        if temp_path.exists():
            temp_path.unlink()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default="app/build/local-system")
    parser.add_argument("--zip", default="")
    parser.add_argument(
        "--engine-bundle",
        default=os.environ.get("SONDER_ENGINE_BUNDLE_SOURCE", ""),
        help="optional sealed platform engine bundle to include",
    )
    parser.add_argument(
        "--build-version",
        default=os.environ.get("SONDER_BUILD_VERSION", ""),
        help="runtime version to stamp (defaults to sonder_version.VERSION)",
    )
    parser.add_argument(
        "--build-revision",
        default=os.environ.get("SONDER_BUILD_REVISION", ""),
        help="full Git commit SHA to stamp (defaults to the checkout HEAD)",
    )
    parser.add_argument(
        "--sign-key",
        default="",
        help="optional Ed25519 private key PEM used to write PACKAGE-MANIFEST.json.sig",
    )
    args = parser.parse_args()

    if Path(args.out).is_absolute():
        raise SystemExit("--out must be repository-relative")
    try:
        out = validate_output_path(ROOT / args.out)
        bundle_source = Path(args.engine_bundle).expanduser() if args.engine_bundle else None
        copy_payload(
            out,
            bundle_source,
            build_version=args.build_version or None,
            build_revision=args.build_revision or None,
        )
        if args.sign_key:
            sign_manifest(out, Path(args.sign_key).expanduser())
    except (RuntimeError, ValueError) as exc:
        raise SystemExit(str(exc)) from exc
    if args.zip:
        if Path(args.zip).is_absolute():
            raise SystemExit("--zip must be repository-relative")
        try:
            zip_payload(out, ROOT / args.zip)
        except (RuntimeError, ValueError) as exc:
            raise SystemExit(str(exc)) from exc
    print(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
