"""Regression tests for M06-04: Python requirements exact pins, hashed lockfiles,
bootstrap_engine --require-hashes enforcement, and CI/self-hosted workflow hash
pinning.
"""
from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import bootstrap_engine
from tests.test_release_artifacts import _job_block

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
HASH_LINE_RE = re.compile(r"^\s*--hash=sha256:[0-9a-f]{64}\s*(?:\\)?$")


def _parse_hashed_lockfile(path: Path) -> dict[str, list[str]]:
    """Parse a pip/uv hashed lockfile into {normalized_pkg_spec: [hashes]}."""
    entries: dict[str, list[str]] = {}
    current_pkg: str | None = None
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("--hash="):
            assert HASH_LINE_RE.match(raw_line), f"malformed hash line in {path.name}: {raw_line!r}"
            assert current_pkg is not None, f"orphan hash line in {path.name}: {raw_line!r}"
            entries[current_pkg].append(stripped.rstrip("\\").strip())
            continue
        spec = stripped.rstrip("\\").strip()
        assert "==" in spec, f"unpinned entry in {path.name}: {spec!r}"
        name = re.split(r"[=;\s\[]", spec, maxsplit=1)[0].lower().replace("_", "-")
        current_pkg = name
        entries.setdefault(name, [])
    assert entries, f"{path.name} is empty"
    for pkg, hashes in entries.items():
        assert hashes, f"{path.name} package {pkg!r} is missing --hash=sha256:..."
    return entries


def test_requirements_dev_uses_exact_pins_not_floating_ranges():
    lines = (ROOT / "requirements-dev.txt").read_text(encoding="utf-8").splitlines()
    reqs = [
        line.split("#", 1)[0].strip()
        for line in lines
        if line.split("#", 1)[0].strip() and not line.strip().startswith("-r ")
    ]
    assert reqs
    for req in reqs:
        spec_part = req.split(";", 1)[0].strip()
        assert "==" in spec_part, f"requirements-dev.txt has non-exact pin: {req!r}"
        assert not any(op in spec_part for op in (">=", "<=", "~=", "!=", ">", "<")), (
            f"requirements-dev.txt has floating range: {req!r}"
        )


def test_hashed_lockfiles_exist_and_cover_every_package_with_sha256_hashes():
    expected_locks = (
        ("requirements-runtime.lock", {"mcp", "cryptography", "pywin32"}),
        ("requirements-dev.lock", {"mcp", "cryptography", "pytest", "pytest-xdist", "ruff", "mypy", "pexpect", "pyte"}),
        ("requirements-update.lock", {"tuf", "cryptography", "securesystemslib"}),
        ("requirements-postgres.lock", {"psycopg", "psycopg-pool"}),
        ("requirements-anthropic.lock", {"anthropic"}),
    )
    for lock_name, required_pkgs in expected_locks:
        lock_path = ROOT / lock_name
        assert lock_path.is_file(), f"missing hashed lockfile: {lock_name}"
        parsed = _parse_hashed_lockfile(lock_path)
        missing = required_pkgs - set(parsed)
        assert not missing, f"{lock_name} missing required packages: {sorted(missing)}"

    dev_pkgs = _parse_hashed_lockfile(ROOT / "requirements-dev.lock")
    assert "tuf" not in dev_pkgs, "requirements-dev.lock must not pull optional tuf"


def test_bootstrap_engine_enforces_require_hashes_when_lockfile_present_or_required(
    monkeypatch, tmp_path
):
    (tmp_path / bootstrap_engine.RUNTIME_REQUIREMENTS_NAME).write_text(
        "mcp==2.2.0\ncryptography==50.0.0\n", encoding="utf-8"
    )
    lock_file = tmp_path / "requirements-runtime.lock"
    lock_file.write_text(
        "mcp==2.2.0 \\\n    --hash=sha256:" + ("a" * 64) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(bootstrap_engine, "ROOT", tmp_path)
    calls = []
    results = iter((1, 0, 0))

    def fake_run(command, **kwargs):
        calls.append(command)
        return SimpleNamespace(returncode=next(results), stdout="MCPServer\n", stderr="")

    monkeypatch.setattr(bootstrap_engine.subprocess, "run", fake_run)

    ok, _msg = bootstrap_engine.ensure_python_deps("python-test")
    assert ok is True
    assert calls[1] == [
        "python-test",
        "-m",
        "pip",
        "install",
        "--only-binary=:all:",
        "--require-hashes",
        "-r",
        str(lock_file),
    ]

    # When SONDER_REQUIRE_HASHES=1 and the lockfile is absent, fail closed without calling pip.
    lock_file.unlink()
    calls.clear()
    monkeypatch.setattr(
        bootstrap_engine.subprocess,
        "run",
        lambda command, **kwargs: calls.append(command)
        or SimpleNamespace(returncode=1, stdout="", stderr="missing"),
    )
    ok_missing, msg_missing = bootstrap_engine.ensure_python_deps(
        "python-test", env={"SONDER_REQUIRE_HASHES": "1"}
    )
    assert ok_missing is False
    assert "requirements-runtime.lock" in msg_missing
    assert not any("pip" in part for cmd in calls for part in cmd)


def test_self_hosted_and_ci_jobs_enforce_require_hashes():
    sh = (WORKFLOWS / "self-hosted.yml").read_text(encoding="utf-8")
    sh_installs = [
        line.strip()
        for line in sh.splitlines()
        if re.search(r'uv(?:\.exe)?"?\s+pip install', line)
    ]
    assert sh_installs
    for line in sh_installs:
        assert "--require-hashes" in line, f"self-hosted.yml install lacks --require-hashes: {line}"
        assert ".lock" in line, f"self-hosted.yml install does not use lockfile: {line}"

    ci = (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")
    for job_name in ("python-3-12-compat", "linux-selfmod-isolation", "windows-focused"):
        block = _job_block(ci, job_name)
        assert "--require-hashes" in block, f"ci.yml {job_name} lacks --require-hashes"
        assert "requirements-dev.lock" in block, f"ci.yml {job_name} lacks requirements-dev.lock"

    pg = (WORKFLOWS / "postgres-child-conformance.yml").read_text(encoding="utf-8")
    assert "--require-hashes" in pg
    assert "requirements-dev.lock" in pg
    assert "requirements-postgres.lock" in pg


def _txt_pins(path: Path, seen: set[Path] | None = None) -> dict[str, str]:
    seen = seen if seen is not None else set()
    if path in seen:
        return {}
    seen.add(path)
    pins: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if line.startswith("-r "):
            pins.update(_txt_pins(path.parent / line[3:].strip(), seen))
            continue
        spec = line.split(";", 1)[0].strip()
        if "==" not in spec:
            continue  # ranges (requirements-anthropic.txt) have no single pin to compare
        name, _, version = spec.partition("==")
        name = name.split("[", 1)[0]
        pins[name.strip().lower().replace("_", "-")] = version.strip()
    return pins


def _lock_versions(path: Path) -> dict[str, str]:
    versions: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip().rstrip("\\").strip()
        if not line or line.startswith(("#", "--hash=")):
            continue
        spec = line.split(";", 1)[0].strip()
        name, _, version = spec.partition("==")
        versions[name.split("[", 1)[0].strip().lower().replace("_", "-")] = version.strip()
    return versions


def test_every_lockfile_pin_matches_its_requirements_txt():
    for txt in sorted(ROOT.glob("requirements-*.txt")):
        lock = txt.with_suffix(".lock")
        if not lock.is_file():
            continue
        locked = _lock_versions(lock)
        for name, version in _txt_pins(txt).items():
            assert locked.get(name) == version, (
                f"{lock.name} is out of step with {txt.name}: {name}=={version} "
                f"vs locked {locked.get(name)!r}; regenerate with uv pip compile "
                "--universal --python-version 3.11 --generate-hashes"
            )


def test_every_ci_and_workflow_install_of_dev_requirements_is_hashed():
    for workflow in sorted(WORKFLOWS.glob("*.yml")):
        for line in workflow.read_text(encoding="utf-8").splitlines():
            if re.search(r"pip install\b", line) and re.search(r"-r\s+requirements-[a-z]+\.txt", line):
                raise AssertionError(f"{workflow.name} installs unhashed requirements: {line.strip()}")
