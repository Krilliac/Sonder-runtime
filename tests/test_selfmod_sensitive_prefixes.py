"""Protection coverage and drift checks for selfmod SENSITIVE_PREFIXES (M03-02)."""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

import selfmod
from scripts import nightly_selfmod

REPO_ROOT = Path(__file__).resolve().parents[1]


def _resolve_repo_imports(rel_path: str) -> set[str]:
    source_path = REPO_ROOT / rel_path
    tree = ast.parse(source_path.read_text(encoding="utf-8"), filename=rel_path)
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                modules.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                modules.add(node.module)
                for alias in node.names:
                    modules.add(f"{node.module}.{alias.name}")
            elif node.level > 0:
                parts = list(Path(rel_path).with_suffix("").parts)
                if parts and parts[-1] == "__init__":
                    parts = parts[:-1]
                base = parts[: -node.level]
                if node.module:
                    base += node.module.split(".")
                if base:
                    modules.add(".".join(base))
                    for alias in node.names:
                        modules.add(".".join([*base, alias.name]))
    files: set[str] = set()
    for module in modules:
        rel_mod = module.replace(".", "/")
        for candidate in (
            REPO_ROOT / f"{rel_mod}.py",
            REPO_ROOT / rel_mod / "__init__.py",
            REPO_ROOT / "runtime" / f"{rel_mod}.py",
        ):
            if candidate.is_file():
                files.add(candidate.relative_to(REPO_ROOT).as_posix())
    return files


def test_extracted_selfmod_and_control_plane_modules_are_protected():
    required_protected = (
        "sonder_runtime/adapters/selfmod/__init__.py",
        "sonder_runtime/adapters/selfmod/backup_restore.py",
        "sonder_runtime/adapters/selfmod/verification.py",
        "sonder_runtime/adapters/selfmod/workspace.py",
        "sonder_runtime/adapters/selfmod/store_guard.py",
        "sonder_runtime/adapters/selfmod/feature_refusal.py",
        "sonder_runtime/adapters/persistence/sqlite/selfmod.py",
        "sonder_runtime/domain/selfmod/models.py",
        "sonder_runtime/domain/automation/selfmod_test_commands.py",
        "sonder_runtime/platform/feature_gates.py",
        "sonder_runtime/platform/private_files.py",
        "sonder_runtime/platform/paths.py",
        "sonder_runtime/platform/logging.py",
        "runtime/permission_modes.py",
        "runtime/sonder_logging.py",
        "sonder_runtime/interfaces/http/serve.py",
        "sonder_runtime/interfaces/http/authority_contract.py",
        "sonder_runtime/interfaces/http/facades/request_security.py",
        "sonder_runtime/adapters/security/permission_policy.py",
        "sonder_runtime/adapters/security/role_tool_policy.py",
        "sonder_runtime/adapters/security/control_plane_paths.py",
        "sonder_runtime/adapters/filesystem/file_ops.py",
        "sonder_runtime/adapters/process_liveness.py",
        "sonder_runtime/adapters/inference/ollama_endpoint.py",
        "sonder_runtime/adapters/command_catalog.py",
        "runtime/command_catalog.py",
        "sonder_runtime/adapters/tool_lane_guard.py",
        "sonder_runtime/adapters/model_tool_grants.py",
        "sonder_runtime/adapters/updates/service.py",
        "sonder_runtime/adapters/updates/engine.py",
        "sonder_runtime/adapters/web/live_reload.py",
        "runtime/engine_bundle.py",
        "runtime/self_heal.py",
        "scripts/bootstrap_engine.py",
        "scripts/package_local_system.py",
        "scripts/assemble_engine_bundle.py",
        "scripts/selfmod_forever.py",
        "scripts/start-selfmod.ps1",
        "packaging/install_sonder.sh",
        "packaging/systemd/sonder.service",
        "sonder-serve.sh",
        "sonder-safe-update.cmd",
        "sonder.cmd",
        "bootstrap-engine.sh",
        "bootstrap-engine.cmd",
    )
    unprotected = [path for path in required_protected if not selfmod.is_protected_path(path)]
    assert unprotected == [], f"unprotected control-plane paths: {unprotected}"
    assert not selfmod.is_protected_path("runtime/reflection.py")
    assert not selfmod.is_protected_path("calc.py")


@pytest.mark.parametrize("target_rel", [
    "sonder_runtime/adapters/selfmod/verification.py",
    "sonder_runtime/adapters/selfmod/workspace.py",
    "sonder_runtime/interfaces/http/authority_contract.py",
    "sonder_runtime/platform/feature_gates.py",
    "runtime/permission_modes.py",
    "packaging/install_sonder.sh",
])
def test_create_plan_rejects_extracted_control_plane_paths_without_maintenance(
    monkeypatch, tmp_path, target_rel,
):
    state = tmp_path / "state"
    repo = tmp_path / "repo"
    target = repo / target_rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("# fixture\n", encoding="utf-8")
    monkeypatch.setenv("SONDER_SELFMOD_HOME", str(state))
    monkeypatch.setenv("SONDER_SELFMOD_DB", str(state / "selfmod.db"))
    selfmod.set_mode("auto-low-risk")

    with pytest.raises(PermissionError, match="maintenance"):
        selfmod.create_plan(
            "touch control plane",
            repo,
            evidence=["synthetic test evidence"],
            files=[target_rel],
            criteria=["synthetic criterion"],
            risk="low",
            maintenance_authorized=False,
        )

    approved = selfmod.create_plan(
        "authorized maintenance change",
        repo,
        evidence=["synthetic test evidence"],
        files=[target_rel],
        criteria=["synthetic criterion"],
        risk="low",
        maintenance_authorized=True,
    )
    assert approved["risk"] == "critical"
    assert approved["approval_required"] is True
    assert approved["maintenance_authorized"] is True


def test_nightly_eligible_candidates_exclude_protected_control_plane_files():
    eligible = set(nightly_selfmod._eligible_candidate_files())
    forbidden = {
        "runtime/engine_bundle.py",
        "scripts/bootstrap_engine.py",
        "runtime/self_heal.py",
        "sonder_runtime/adapters/web/live_reload.py",
    }
    assert not (eligible & forbidden), f"control-plane files exposed to nightly selfmod: {sorted(eligible & forbidden)}"


def test_drift_every_module_imported_by_selfmod_and_http_control_plane_is_protected():
    # Every repo-local module imported by runtime/selfmod.py and the extracted
    # selfmod adapter/application modules must remain protected.
    selfmod_roots = [
        "runtime/selfmod.py",
        *(p.relative_to(REPO_ROOT).as_posix() for p in (REPO_ROOT / "sonder_runtime/adapters/selfmod").glob("*.py")),
        *(p.relative_to(REPO_ROOT).as_posix() for p in (REPO_ROOT / "sonder_runtime/application/selfmod").glob("*.py")),
    ]
    selfmod_imports: set[str] = set()
    for rel in selfmod_roots:
        selfmod_imports.add(rel)
        selfmod_imports.update(_resolve_repo_imports(rel))
    unprotected_selfmod = sorted(path for path in selfmod_imports if not selfmod.is_protected_path(path))
    assert unprotected_selfmod == [], f"selfmod import graph drift (unprotected): {unprotected_selfmod}"

    # Every security/control-plane module imported by sonder_runtime/interfaces/http/serve.py
    # under HTTP, security, platform, updates, or core dispatch guards must remain protected.
    control_plane_prefixes = (
        "sonder_runtime/interfaces/http/",
        "sonder_runtime/adapters/security/",
        "sonder_runtime/adapters/updates/",
        "sonder_runtime/platform/",
    )
    serve_imports = _resolve_repo_imports("sonder_runtime/interfaces/http/serve.py")
    serve_control = {
        path for path in serve_imports
        if path.startswith(control_plane_prefixes)
        or path in {
            "sonder_runtime/adapters/command_catalog.py",
            "sonder_runtime/adapters/tool_lane_guard.py",
            "sonder_runtime/adapters/web/live_reload.py",
            "sonder_runtime/adapters/web/login_throttle_http.py",
            "sonder_runtime/adapters/execution/effect_fence.py",
            "sonder_runtime/adapters/model_transport.py",
            "sonder_runtime/adapters/secrets.py",
        }
    }
    assert serve_control, "expected serve.py control-plane imports"
    unprotected_serve = sorted(path for path in serve_control if not selfmod.is_protected_path(path))
    assert unprotected_serve == [], f"serve.py control-plane drift (unprotected): {unprotected_serve}"

    # All root launchers and packaging files must remain protected.
    launchers_and_packaging = [
        *(p.relative_to(REPO_ROOT).as_posix() for p in REPO_ROOT.glob("sonder-*.cmd")),
        *(p.relative_to(REPO_ROOT).as_posix() for p in REPO_ROOT.glob("sonder-*.sh")),
        *(p.relative_to(REPO_ROOT).as_posix() for p in REPO_ROOT.glob("bootstrap-engine.*")),
        *(p.relative_to(REPO_ROOT).as_posix() for p in (REPO_ROOT / "packaging").rglob("*") if p.is_file()),
    ]
    if (REPO_ROOT / "sonder.cmd").is_file():
        launchers_and_packaging.append("sonder.cmd")
    unprotected_pkg = sorted(path for path in launchers_and_packaging if not selfmod.is_protected_path(path))
    assert unprotected_pkg == [], f"launchers/packaging drift (unprotected): {unprotected_pkg}"
