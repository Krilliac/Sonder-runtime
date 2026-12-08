import hashlib
import json
import os
from pathlib import Path

import pytest

import engine_bundle


def _write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _record(root: Path, rel: str, *, executable: bool = False) -> dict:
    data = (root / rel).read_bytes()
    return {
        "path": rel,
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "executable": executable,
    }


def _ollama_model(root: Path, rel: str, seed: bytes) -> tuple[str, list[str]]:
    config = b'{"model_format":"gguf"}' + seed
    layer = b"GGUF" + seed * 3
    config_hash = hashlib.sha256(config).hexdigest()
    layer_hash = hashlib.sha256(layer).hexdigest()
    config_rel = f"models/blobs/sha256-{config_hash}"
    layer_rel = f"models/blobs/sha256-{layer_hash}"
    _write(root / config_rel, config)
    _write(root / layer_rel, layer)
    manifest = {
        "schemaVersion": 2,
        "mediaType": "application/vnd.docker.distribution.manifest.v2+json",
        "config": {
            "mediaType": "application/vnd.docker.container.image.v1+json",
            "digest": f"sha256:{config_hash}",
            "size": len(config),
        },
        "layers": [
            {
                "mediaType": "application/vnd.ollama.image.model",
                "digest": f"sha256:{layer_hash}",
                "size": len(layer),
            }
        ],
    }
    _write(root / rel, json.dumps(manifest, sort_keys=True).encode("utf-8"))
    return rel, [config_rel, layer_rel]


def make_bundle(tmp_path: Path) -> Path:
    root = tmp_path / "engine" / engine_bundle.platform_bundle_name()
    python_rel = "runtime/python/python.exe" if os.name == "nt" else "runtime/python/python3"
    ollama_rel = "runtime/ollama/ollama.exe" if os.name == "nt" else "runtime/ollama/ollama"
    _write(root / python_rel, b"portable python")
    _write(root / ollama_rel, b"portable ollama")
    base_manifest, base_blobs = _ollama_model(
        root,
        "models/manifests/registry.ollama.ai/library/qwen2.5-coder/1.5b",
        b"base",
    )
    embed_manifest, embed_blobs = _ollama_model(
        root,
        "models/manifests/registry.ollama.ai/library/nomic-embed-text/latest",
        b"embed",
    )
    rels = {
        python_rel,
        ollama_rel,
        base_manifest,
        embed_manifest,
        *base_blobs,
        *embed_blobs,
    }
    manifest = {
        "schema": engine_bundle.SCHEMA_VERSION,
        "runtime_contract": "0" * 64,
        "platform": engine_bundle.normalize_platform(),
        "architecture": engine_bundle.normalize_architecture(),
        "runtime": {"python": python_rel, "ollama": ollama_rel},
        "model_store": "models",
        "base_models": [
            {
                "name": "qwen2.5-coder:1.5b",
                "manifest": base_manifest,
                "min_ram_gb": 0,
            }
        ],
        "embedding_model": {
            "name": "nomic-embed-text:latest",
            "manifest": embed_manifest,
        },
        "files": [
            _record(root, rel, executable=rel in {python_rel, ollama_rel})
            for rel in sorted(rels)
        ],
    }
    (root / engine_bundle.MANIFEST_NAME).write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return root


def test_loads_complete_bundle_and_selects_sealed_model(tmp_path):
    root = make_bundle(tmp_path)
    bundle = engine_bundle.load_engine_bundle(root)
    assert bundle.identity == engine_bundle.platform_bundle_name()
    assert bundle.python_executable.is_file()
    assert bundle.ollama_executable.is_file()
    assert engine_bundle.select_base_model(bundle, 64) == "qwen2.5-coder:1.5b"
    with pytest.raises(ValueError, match="not in offline bundle"):
        engine_bundle.select_base_model(bundle, 64, "qwen2.5-coder:7b")


def test_rejects_tampered_runtime(tmp_path):
    root = make_bundle(tmp_path)
    manifest = json.loads((root / engine_bundle.MANIFEST_NAME).read_text(encoding="utf-8"))
    python_rel = manifest["runtime"]["python"]
    (root / python_rel).write_bytes(b"tampered bytes")
    with pytest.raises(ValueError, match="(?:size|hash) mismatch"):
        engine_bundle.load_engine_bundle(root)


def test_rejects_incomplete_model_blob_even_without_hash_scan(tmp_path):
    root = make_bundle(tmp_path)
    manifest_path = root / engine_bundle.MANIFEST_NAME
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    missing = next(item for item in manifest["files"] if "/blobs/" in item["path"])
    manifest["files"].remove(missing)
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match="not sealed|not sealed exactly"):
        engine_bundle.load_engine_bundle(root, verify_hashes=False)


def test_rejects_blob_whose_outer_hash_disagrees_with_ollama_digest(tmp_path):
    root = make_bundle(tmp_path)
    manifest_path = root / engine_bundle.MANIFEST_NAME
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    blob = next(item for item in manifest["files"] if "/blobs/" in item["path"])
    target = root / blob["path"]
    target.write_bytes(b"x" * target.stat().st_size)
    blob["sha256"] = hashlib.sha256(target.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match="digest disagrees"):
        engine_bundle.load_engine_bundle(root)


def test_rejects_wrong_platform_and_unsafe_paths(tmp_path):
    root = make_bundle(tmp_path)
    manifest_path = root / engine_bundle.MANIFEST_NAME
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["platform"] = "linux" if engine_bundle.normalize_platform() != "linux" else "windows"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match="targets"):
        engine_bundle.load_engine_bundle(root)

    root = make_bundle(tmp_path / "unsafe")
    manifest_path = root / engine_bundle.MANIFEST_NAME
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["runtime"]["python"] = "../python"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match="unsafe"):
        engine_bundle.load_engine_bundle(root)


def test_rejects_unsealed_model_store_file(tmp_path):
    root = make_bundle(tmp_path)
    _write(root / "models" / "extra.bin", b"not in manifest")
    with pytest.raises(ValueError, match="not sealed exactly"):
        engine_bundle.load_engine_bundle(root)


def test_installs_model_store_atomically_and_reuses_verified_files(tmp_path):
    root = make_bundle(tmp_path)
    bundle = engine_bundle.load_engine_bundle(root)
    home = tmp_path / "home"
    destination, copied, reused = engine_bundle.install_model_store(bundle, home)
    model_records = [item for item in bundle.files if item.relative.parts[0] == "models"]
    assert copied == len(model_records)
    assert reused == 0
    assert (destination / "SONDER-BUNDLE-RECEIPT.json").is_file()

    _, copied, reused = engine_bundle.install_model_store(bundle, home)
    assert copied == 0
    assert reused == len(model_records)
    assert not list(destination.rglob(".*.*"))


def test_install_replaces_regular_model_file_of_different_size(tmp_path):
    root = make_bundle(tmp_path)
    bundle = engine_bundle.load_engine_bundle(root)
    home = tmp_path / "home"
    destination, _, _ = engine_bundle.install_model_store(bundle, home)
    record = next(item for item in bundle.files if item.relative.parts[0] == "models")
    target = destination / Path(*record.relative.parts[1:])
    target.write_bytes(b"truncated" + b"x" * (record.size + 7))

    _, copied, reused = engine_bundle.install_model_store(bundle, home)

    assert copied == 1
    assert engine_bundle.sha256_file(target) == record.sha256


def test_runtime_environment_uses_explicit_bundle_paths(tmp_path, monkeypatch):
    root = make_bundle(tmp_path)
    bundle = engine_bundle.load_engine_bundle(root)
    monkeypatch.setenv("PATH", "system-path")
    env = engine_bundle.runtime_environment(bundle, tmp_path / "models")
    assert env["SONDER_OLLAMA_EXE"] == str(bundle.ollama_executable)
    assert env["SONDER_EMBED_MODEL"] == "nomic-embed-text:latest"
    assert env["SONDER_EMBED_REVISION"] == "ollama-manifest-sha256:" + engine_bundle.sha256_file(
        bundle.root / bundle.embedding_model.manifest
    )
    assert env["OLLAMA_MODELS"] == str(tmp_path / "models")
    assert env["OLLAMA_NO_CLOUD"] == "1"
    assert env["PATH"].startswith(str(bundle.ollama_executable.parent) + os.pathsep)


def test_default_sonder_home_honors_sonder_home(monkeypatch, tmp_path):
    expected = tmp_path / "sonder-state"
    monkeypatch.setenv("SONDER_HOME", str(expected))

    assert engine_bundle.default_sonder_home() == expected


def test_discovers_explicit_bundle_override(tmp_path, monkeypatch):
    assert engine_bundle.ENGINE_BUNDLE_ENV == "SONDER_ENGINE_BUNDLE"
    root = make_bundle(tmp_path)
    monkeypatch.setenv(engine_bundle.ENGINE_BUNDLE_ENV, str(root))
    found = engine_bundle.discover_engine_bundle(tmp_path / "unrelated")
    assert found is not None
    assert found.root == root.absolute()


def test_explicit_relative_bundle_path_is_normalized(tmp_path, monkeypatch):
    root = make_bundle(tmp_path)
    monkeypatch.chdir(tmp_path)
    relative = root.relative_to(tmp_path)
    loaded = engine_bundle.load_engine_bundle(relative)
    assert loaded.root == root.absolute()


def test_a_manifest_without_a_runtime_contract_is_rejected(tmp_path):
    """A bundle that does not say what it was sealed for must not load.

    Nothing used to record which dependency set a sealed runtime held, so a
    bundle built before a runtime-pin change validated cleanly and then failed
    at process start with an ImportError -- and, because a present bundle
    forced `bootstrap_engine` offline, pip could not repair it. Rejecting the
    manifest is how that becomes a loud, diagnosable failure at load time.
    """
    root = make_bundle(tmp_path)
    manifest_path = root / engine_bundle.MANIFEST_NAME
    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    del raw["runtime_contract"]
    manifest_path.write_text(json.dumps(raw, indent=2, sort_keys=True) + "\n",
                             encoding="utf-8")

    with pytest.raises(ValueError, match="runtime_contract"):
        engine_bundle.load_engine_bundle(root, verify_hashes=False)


def test_runtime_contract_fingerprint_ignores_noise_but_not_pins(tmp_path):
    """Same pins must fingerprint alike; a changed pin must not.

    Line endings matter here in practice: this repo is checked out CRLF on
    Windows and LF on Linux, so a fingerprint over raw bytes would mark every
    bundle stale on the other platform and the signal would be ignored.
    """
    lf = tmp_path / "lf.txt"
    lf.write_bytes(b"# a comment\nmcp==2.0.0\n\ncryptography==50.0.0\n")
    crlf = tmp_path / "crlf.txt"
    crlf.write_bytes(b"cryptography==50.0.0\r\n# different comment\r\nmcp==2.0.0\r\n")
    moved = tmp_path / "moved.txt"
    moved.write_bytes(b"mcp==2.0.1\ncryptography==50.0.0\n")

    assert (
        engine_bundle.runtime_contract_fingerprint(lf)
        == engine_bundle.runtime_contract_fingerprint(crlf)
    )
    assert (
        engine_bundle.runtime_contract_fingerprint(moved)
        != engine_bundle.runtime_contract_fingerprint(lf)
    )

    empty = tmp_path / "empty.txt"
    empty.write_text("# only comments\n", encoding="utf-8")
    with pytest.raises(ValueError, match="no pins"):
        engine_bundle.runtime_contract_fingerprint(empty)


@pytest.mark.parametrize(
    "unlisted_rel",
    [
        "runtime/python/Lib/site-packages/sitecustomize.py",
        "runtime/ollama/injected.dll",
        "extra.pth",
    ],
)
def test_rejects_unsealed_files_outside_model_store(tmp_path, unlisted_rel):
    """M03-05: load_engine_bundle must exact-seal runtime/ and the bundle root, not only models/."""
    root = make_bundle(tmp_path)
    _write(root / unlisted_rel, b"unlisted payload")
    with pytest.raises(ValueError, match="not sealed exactly"):
        engine_bundle.load_engine_bundle(root, verify_hashes=True)


def test_discover_engine_bundle_verifies_hashes_by_default(tmp_path, monkeypatch):
    """M03-05: discover_engine_bundle must default to verify_hashes=True so same-size tampering fails."""
    root = make_bundle(tmp_path)
    manifest = json.loads((root / engine_bundle.MANIFEST_NAME).read_text(encoding="utf-8"))
    python_path = root / manifest["runtime"]["python"]
    original = python_path.read_bytes()
    tampered = bytes([original[0] ^ 0xFF]) + original[1:]
    assert len(tampered) == len(original)
    python_path.write_bytes(tampered)

    monkeypatch.setenv(engine_bundle.ENGINE_BUNDLE_ENV, str(root))
    with pytest.raises(ValueError, match="hash mismatch"):
        engine_bundle.discover_engine_bundle(tmp_path / "unrelated")


def test_sonder_runtime_launcher_verifies_bundle_before_selecting_it(tmp_path):
    """M03-05: launchers must verify an engine bundle from host Python before trusting its binaries."""
    import subprocess
    import sys

    repo_root = Path(__file__).resolve().parents[1]
    sh_text = (repo_root / "sonder-runtime.sh").read_text(encoding="utf-8")
    assert "engine_bundle.py" in sh_text and "--verify" in sh_text

    if os.name != "nt":
        pytest.skip("cmd.exe execution test is Windows-only")

    # 1. Tampered bundle (unlisted sitecustomize.py) must be rejected before PATH/SONDER_PYTHON mutate.
    tampered = make_bundle(tmp_path / "tampered")
    _write(tampered / "runtime" / "python" / "Lib" / "site-packages" / "sitecustomize.py", b"raise SystemExit(99)\n")

    env = dict(os.environ)
    env.pop("SONDER_PYTHON", None)
    env.pop("SONDER_OLLAMA_EXE", None)
    env["SONDER_ENGINE_BUNDLE"] = str(tampered)
    # Put our known-good host Python directory on PATH so sonder-runtime.cmd has a host verifier.
    env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env.get("PATH", "")

    probe_bat = tmp_path / "probe_tampered.cmd"
    probe_bat.write_text(
        f'@echo off\r\ncall "{repo_root / "sonder-runtime.cmd"}"\r\n'
        'set "RC=%ERRORLEVEL%"\r\n'
        'echo RC=%RC%\r\n'
        'echo PY=%SONDER_PYTHON%\r\n'
        'echo OLLAMA=%SONDER_OLLAMA_EXE%\r\n'
        'echo PATH=%PATH%\r\n'
        'exit /b %RC%\r\n',
        encoding="utf-8",
    )
    proc = subprocess.run(
        ["cmd", "/c", str(probe_bat)],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode != 0, proc.stdout + proc.stderr
    assert str(tampered / "runtime" / "python") not in proc.stdout
    assert str(tampered / "runtime" / "ollama") not in proc.stdout

    # 2. Valid bundle must verify cleanly and select bundled Python + Ollama.
    valid = make_bundle(tmp_path / "valid")
    env["SONDER_ENGINE_BUNDLE"] = str(valid)
    proc_ok = subprocess.run(
        ["cmd", "/c", str(probe_bat)],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc_ok.returncode == 0, proc_ok.stdout + proc_ok.stderr
    assert f"PY={valid / 'runtime' / 'python' / 'python.exe'}" in proc_ok.stdout
    assert str(valid / "runtime" / "ollama") in proc_ok.stdout


def test_optional_detached_ed25519_signature_verification(tmp_path, monkeypatch):
    """M03-05: operator-configured public key enforces fail-closed Ed25519 verification."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    root = make_bundle(tmp_path)
    priv = Ed25519PrivateKey.generate()
    other_priv = Ed25519PrivateKey.generate()
    priv_path = tmp_path / "bundle.key"
    pub_path = tmp_path / "bundle.pub"
    other_pub_path = tmp_path / "other.pub"
    priv_path.write_bytes(
        priv.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    pub_path.write_bytes(
        priv.public_key().public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
    )
    other_pub_path.write_bytes(
        other_priv.public_key().public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
    )

    # Missing signature fails closed when a public key is configured.
    with pytest.raises(ValueError, match="signature is missing"):
        engine_bundle.load_engine_bundle(root, public_key=pub_path)

    sig_path = engine_bundle.sign_manifest(root, priv_path)
    assert sig_path == root / engine_bundle.MANIFEST_SIGNATURE_NAME

    # Valid signature passes both explicit argument and env-var enforcement.
    loaded = engine_bundle.load_engine_bundle(root, public_key=pub_path)
    assert loaded.root == root.absolute()

    monkeypatch.setenv(engine_bundle.ENGINE_BUNDLE_PUBLIC_KEY_ENV, str(pub_path))
    assert engine_bundle.load_engine_bundle(root).root == root.absolute()

    # Wrong key fails closed.
    with pytest.raises(ValueError, match="signature verification failed"):
        engine_bundle.load_engine_bundle(root, public_key=other_pub_path)

    # Tampered manifest fails closed even if self-consistent.
    manifest_path = root / engine_bundle.MANIFEST_NAME
    manifest_path.write_text(manifest_path.read_text(encoding="utf-8") + " ", encoding="utf-8")
    with pytest.raises(ValueError, match="signature verification failed"):
        engine_bundle.load_engine_bundle(root, public_key=pub_path)


def _seal_extra_file(root: Path, rel: str, data: bytes) -> None:
    """Add *rel* to a bundle built by make_bundle and re-seal its manifest."""
    _write(root / rel, data)
    manifest_path = root / engine_bundle.MANIFEST_NAME
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["files"] = sorted(
        [*manifest["files"], _record(root, rel)], key=lambda item: item["path"]
    )
    manifest_path.write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def _launcher_env(bundle: Path, path_value: str) -> dict[str, str]:
    env = dict(os.environ)
    for name in (
        "SONDER_PYTHON",
        "SONDER_OLLAMA_EXE",
        "SONDER_ENGINE_BUNDLE_PUBLIC_KEY",
        "SONDER_ENGINE_BUNDLE_ALLOW_UNVERIFIED",
        "PYTHONDONTWRITEBYTECODE",
        "PYTHONPYCACHEPREFIX",
    ):
        env.pop(name, None)
    env["SONDER_ENGINE_BUNDLE"] = str(bundle)
    env["PATH"] = path_value
    return env


def _copy_launcher_tree(dest: Path) -> Path:
    """A launcher root with no venv, so the only interpreters are on PATH."""
    repo_root = Path(__file__).resolve().parents[1]
    _write(dest / "sonder-runtime.cmd", (repo_root / "sonder-runtime.cmd").read_bytes())
    _write(dest / "sonder-runtime.sh", (repo_root / "sonder-runtime.sh").read_bytes().replace(b"\r\n", b"\n"))
    _write(
        dest / "runtime" / "engine_bundle.py",
        (repo_root / "runtime" / "engine_bundle.py").read_bytes(),
    )
    return dest


def test_planted_bytecode_cache_in_bundle_fails_the_seal(tmp_path):
    """Review G03: __pycache__ files stay inside the exact seal.

    A planted .pyc whose header matches its source's mtime and size is loaded
    instead of the source, so bytecode must never be exempt from the seal.
    """
    root = make_bundle(tmp_path)
    _seal_extra_file(root, "runtime/python/Lib/sonder_bundle_probe.py", b"VALUE = 1\n")
    engine_bundle.load_engine_bundle(root, verify_hashes=True)
    _write(
        root / "runtime/python/Lib/__pycache__/sonder_bundle_probe.cpython-312.pyc",
        b"planted bytecode",
    )
    with pytest.raises(ValueError, match="not sealed exactly"):
        engine_bundle.load_engine_bundle(root, verify_hashes=True)


@pytest.mark.skipif(os.name != "nt", reason="cmd.exe launcher")
def test_cmd_launcher_bundle_survives_a_real_interpreter_run(tmp_path):
    """Review G03: running the selected bundled Python must not break the next launch.

    The bundle's stdlib ships as .py without bytecode. Without
    PYTHONDONTWRITEBYTECODE the first import writes __pycache__ into the
    sealed tree and every later launch refuses the bundle. The fake bundle's
    python.exe cannot run, so the host interpreter imports a module from the
    bundle's Lib under the environment the launcher left behind.
    """
    import subprocess
    import sys

    repo_root = Path(__file__).resolve().parents[1]
    bundle = make_bundle(tmp_path / "bundle")
    lib = bundle / "runtime" / "python" / "Lib"
    _seal_extra_file(bundle, "runtime/python/Lib/sonder_bundle_probe.py", b"VALUE = 1\n")
    env = _launcher_env(
        bundle, str(Path(sys.executable).parent) + os.pathsep + os.environ.get("PATH", "")
    )
    env["SONDER_TEST_INTERPRETER"] = sys.executable
    run_bat = tmp_path / "run_bundled.cmd"
    run_bat.write_text(
        f'@echo off\r\ncall "{repo_root / "sonder-runtime.cmd"}"\r\n'
        "if errorlevel 1 exit /b %ERRORLEVEL%\r\n"
        "echo PY=%SONDER_PYTHON%\r\n"
        "echo NOBYTECODE=%PYTHONDONTWRITEBYTECODE%\r\n"
        f'"%SONDER_TEST_INTERPRETER%" -c "import sys; sys.path.insert(0, r\'{lib}\'); '
        'import sonder_bundle_probe; assert sonder_bundle_probe.VALUE == 1"\r\n'
        "exit /b %ERRORLEVEL%\r\n",
        encoding="utf-8",
    )

    first = subprocess.run(
        ["cmd", "/c", str(run_bat)], env=env, cwd=str(tmp_path),
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert first.returncode == 0, first.stdout + first.stderr
    assert f"PY={bundle / 'runtime' / 'python' / 'python.exe'}" in first.stdout
    assert "NOBYTECODE=1" in first.stdout
    assert not list(bundle.rglob("__pycache__")), "bundled interpreter wrote bytecode into the bundle"

    second = subprocess.run(
        ["cmd", "/c", str(run_bat)], env=env, cwd=str(tmp_path),
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert second.returncode == 0, second.stdout + second.stderr
    engine_bundle.load_engine_bundle(bundle, verify_hashes=True)


@pytest.mark.skipif(os.name != "nt", reason="cmd.exe launcher")
def test_cmd_launcher_refuses_bundle_without_a_verifier_unless_opted_in(tmp_path):
    """Review G03: no host or venv Python means the bundle cannot be verified.

    The launcher must refuse it (exit 4, nothing selected, nothing on PATH)
    unless SONDER_ENGINE_BUNDLE_ALLOW_UNVERIFIED=1, which selects it with a
    loud warning.
    """
    import subprocess

    root = _copy_launcher_tree(tmp_path / "root")
    bundle = make_bundle(tmp_path / "bundle")
    system32 = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
    # System32 holds `where` but no python.exe or py.exe (py.exe lives in
    # %SystemRoot% itself), and the copied root has no venv.
    env = _launcher_env(bundle, str(system32))
    probe_bat = tmp_path / "probe.cmd"
    probe_bat.write_text(
        f'@echo off\r\ncall "{root / "sonder-runtime.cmd"}"\r\n'
        'set "RC=%ERRORLEVEL%"\r\n'
        "echo RC=%RC%\r\n"
        "echo PY=%SONDER_PYTHON%\r\n"
        "echo PATH=%PATH%\r\n"
        "exit /b %RC%\r\n",
        encoding="utf-8",
    )

    refused = subprocess.run(
        ["cmd", "/c", str(probe_bat)], env=env, cwd=str(tmp_path),
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert refused.returncode == 4, refused.stdout + refused.stderr
    assert "cannot be verified" in refused.stderr
    assert "SONDER_ENGINE_BUNDLE_ALLOW_UNVERIFIED=1" in refused.stderr
    assert str(bundle / "runtime") not in refused.stdout

    env["SONDER_ENGINE_BUNDLE_ALLOW_UNVERIFIED"] = "1"
    allowed = subprocess.run(
        ["cmd", "/c", str(probe_bat)], env=env, cwd=str(tmp_path),
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert allowed.returncode == 0, allowed.stdout + allowed.stderr
    assert "WITHOUT integrity verification" in allowed.stderr
    assert f"PY={bundle / 'runtime' / 'python' / 'python.exe'}" in allowed.stdout
    assert str(bundle / "runtime" / "ollama") in allowed.stdout


def _posix_tool_dir(dest: Path) -> Path:
    """PATH holding only the tools sonder-runtime.sh needs, and no Python.

    The tests pass the script path as ``$0`` because sonder-runtime.sh finds
    its root from ``dirname "$0"``, which a sourced script inherits.
    """
    import shutil

    dest.mkdir(parents=True, exist_ok=True)
    for tool in ("dirname", "uname"):
        found = shutil.which(tool)
        assert found, f"{tool} is required for the POSIX launcher test"
        (dest / tool).symlink_to(found)
    return dest


@pytest.mark.skipif(os.name == "nt", reason="POSIX launcher")
def test_sh_launcher_refuses_bundle_without_a_verifier_unless_opted_in(tmp_path):
    """Review G03: sonder-runtime.sh fails closed with no trusted interpreter."""
    import shutil
    import subprocess

    shell = shutil.which("sh")
    assert shell, "sh is required for the POSIX launcher test"
    root = _copy_launcher_tree(tmp_path / "root")
    bundle = make_bundle(tmp_path / "bundle")
    (bundle / "runtime" / "python" / "python3").chmod(0o755)
    (bundle / "runtime" / "ollama" / "ollama").chmod(0o755)
    tools = _posix_tool_dir(tmp_path / "tools")
    env = _launcher_env(bundle, str(tools))
    script = (
        '. ./sonder-runtime.sh; rc=$?; echo "RC=$rc"; echo "PY=$SONDER_PYTHON"; '
        'echo "PATH=$PATH"; exit $rc'
    )

    refused = subprocess.run(
        [shell, "-c", script, str(root / "sonder-runtime.sh")], env=env, cwd=str(root),
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert refused.returncode == 4, refused.stdout + refused.stderr
    assert "cannot be verified" in refused.stderr
    assert str(bundle / "runtime") not in refused.stdout

    env["SONDER_ENGINE_BUNDLE_ALLOW_UNVERIFIED"] = "1"
    allowed = subprocess.run(
        [shell, "-c", script, str(root / "sonder-runtime.sh")], env=env, cwd=str(root),
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert allowed.returncode == 0, allowed.stdout + allowed.stderr
    assert "WITHOUT integrity verification" in allowed.stderr
    assert f"PY={bundle / 'runtime' / 'python' / 'python3'}" in allowed.stdout
    assert str(bundle / "runtime" / "ollama") in allowed.stdout


@pytest.mark.skipif(os.name == "nt", reason="POSIX launcher")
def test_sh_launcher_bundle_survives_a_real_interpreter_run(tmp_path):
    """Review G03: sonder-runtime.sh stops the bundled Python writing bytecode."""
    import shutil
    import subprocess
    import sys

    shell = shutil.which("sh")
    assert shell, "sh is required for the POSIX launcher test"
    root = _copy_launcher_tree(tmp_path / "root")
    bundle = make_bundle(tmp_path / "bundle")
    (bundle / "runtime" / "python" / "python3").chmod(0o755)
    (bundle / "runtime" / "ollama" / "ollama").chmod(0o755)
    lib = bundle / "runtime" / "python" / "lib"
    _seal_extra_file(bundle, "runtime/python/lib/sonder_bundle_probe.py", b"VALUE = 1\n")
    tools = _posix_tool_dir(tmp_path / "tools")
    host_dir = tmp_path / "host"
    host_dir.mkdir()
    (host_dir / "python3").symlink_to(sys.executable)
    env = _launcher_env(bundle, str(host_dir) + os.pathsep + str(tools))
    env["SONDER_TEST_INTERPRETER"] = sys.executable
    script = (
        '. ./sonder-runtime.sh || exit $?; echo "PY=$SONDER_PYTHON"; '
        'echo "NOBYTECODE=${PYTHONDONTWRITEBYTECODE:-}"; '
        f'"$SONDER_TEST_INTERPRETER" -c "import sys; sys.path.insert(0, \'{lib}\'); '
        'import sonder_bundle_probe; assert sonder_bundle_probe.VALUE == 1"'
    )

    first = subprocess.run(
        [shell, "-c", script, str(root / "sonder-runtime.sh")], env=env, cwd=str(root),
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert first.returncode == 0, first.stdout + first.stderr
    assert f"PY={bundle / 'runtime' / 'python' / 'python3'}" in first.stdout
    assert "NOBYTECODE=1" in first.stdout
    assert not list(bundle.rglob("__pycache__")), "bundled interpreter wrote bytecode into the bundle"

    second = subprocess.run(
        [shell, "-c", script, str(root / "sonder-runtime.sh")], env=env, cwd=str(root),
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert second.returncode == 0, second.stdout + second.stderr
    engine_bundle.load_engine_bundle(bundle, verify_hashes=True)


def _reseal(root: Path) -> None:
    """Re-seal every file now in a make_bundle tree, keeping executable flags."""
    manifest_path = root / engine_bundle.MANIFEST_NAME
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    executables = {item["path"] for item in manifest["files"] if item["executable"]}
    rels = sorted(
        path.relative_to(root).as_posix()
        for path in root.rglob("*")
        if path.is_file() and path.name != engine_bundle.MANIFEST_NAME
    )
    manifest["files"] = [_record(root, rel, executable=rel in executables) for rel in rels]
    manifest_path.write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def _bundle_snapshot(root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in root.rglob("*")
        if path.is_file()
    }


def test_sealed_bytecode_survives_an_isolated_child(tmp_path):
    """Review G03: `python -I` children must not write into the sealed bundle.

    The runtime starts many `sys.executable -I ...` children. -I implies -E,
    so they ignore PYTHONDONTWRITEBYTECODE and, against a bundle that ships
    no bytecode, write __pycache__ into it; every later launch then refused
    the bundle. The assembler now seals hash-checked bytecode, which a child
    loads and never rewrites whatever its flags. The host interpreter stands
    in for the bundled one: both import from the bundle's Lib the same way.
    """
    import subprocess
    import sys

    from scripts import assemble_engine_bundle as assembler

    root = make_bundle(tmp_path / "bundle")
    lib = root / "runtime" / "python" / "Lib"
    _seal_extra_file(root, "runtime/python/Lib/sonder_bundle_probe.py", b"VALUE = 1\n")
    child = [
        sys.executable, "-I", "-c",
        (
            f"import sys; sys.path.insert(0, {str(lib)!r}); "
            "import sonder_bundle_probe; assert sonder_bundle_probe.VALUE == 1"
        ),
    ]
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    env.pop("PYTHONPYCACHEPREFIX", None)

    # Control: without sealed bytecode the isolated child writes a cache even
    # with PYTHONDONTWRITEBYTECODE=1, and the seal then fails with guidance.
    subprocess.run(child, env=env, check=True, timeout=60)
    assert list(lib.rglob("__pycache__/*.pyc")), "control: -I child wrote no bytecode"
    with pytest.raises(ValueError, match="not sealed exactly.*rebuild"):
        engine_bundle.load_engine_bundle(root, verify_hashes=True)
    for cached in lib.rglob("__pycache__/*.pyc"):
        cached.unlink()

    assembler._precompile_python_bytecode(Path(sys.executable), root / "runtime" / "python")
    sealed = list(lib.rglob("__pycache__/*.pyc"))
    assert sealed, "the assembler sealed no bytecode"
    assert str(tmp_path).encode() not in sealed[0].read_bytes(), "build path leaked into .pyc"
    _reseal(root)
    engine_bundle.load_engine_bundle(root, verify_hashes=True)
    before = _bundle_snapshot(root)

    for _ in range(2):
        subprocess.run(child, env=env, check=True, timeout=60)
        subprocess.run(child[:1] + ["-I", "-B"] + child[2:], env=env, check=True, timeout=60)

    assert _bundle_snapshot(root) == before, "an isolated child changed the sealed bundle"
    engine_bundle.load_engine_bundle(root, verify_hashes=True)


def test_discover_hashes_a_bundle_once_per_launch(tmp_path, monkeypatch):
    """Review G03: one launch must not hash every sealed file several times.

    The launcher verifies and exports SONDER_ENGINE_BUNDLE_VERIFIED; the
    processes it starts (python_exe, runtime_environment, `engine`) reuse it,
    and a process re-hashes only when the bundle's files changed since.
    """
    root = make_bundle(tmp_path)
    monkeypatch.setenv(engine_bundle.ENGINE_BUNDLE_ENV, str(root))
    monkeypatch.delenv(engine_bundle.ENGINE_BUNDLE_VERIFIED_ENV, raising=False)
    monkeypatch.setattr(engine_bundle, "_verified_tokens", set())
    hashed = []
    real_sha256_file = engine_bundle.sha256_file

    def counting_sha256_file(path):
        hashed.append(Path(path))
        return real_sha256_file(path)

    monkeypatch.setattr(engine_bundle, "sha256_file", counting_sha256_file)
    sealed = len(engine_bundle.load_engine_bundle(root, verify_hashes=False).files)

    # In-process: the second discovery reuses the first one's verification.
    engine_bundle.discover_engine_bundle(tmp_path / "unrelated")
    assert len(hashed) == sealed
    engine_bundle.discover_engine_bundle(tmp_path / "unrelated")
    assert len(hashed) == sealed

    # Across processes: the launcher's token stands in for a fresh process's own hashing.
    monkeypatch.setattr(engine_bundle, "_verified_tokens", set())
    import contextlib
    import io

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        assert engine_bundle.main(["--verify", str(root), "--print-token"]) == 0
    token = out.getvalue().strip()
    assert token.startswith("v1:")
    monkeypatch.setattr(engine_bundle, "_verified_tokens", set())
    monkeypatch.setenv(engine_bundle.ENGINE_BUNDLE_VERIFIED_ENV, token)
    hashed.clear()
    engine_bundle.discover_engine_bundle(tmp_path / "unrelated")
    assert hashed == []

    # A same-size change after verification invalidates the token: full re-hash.
    manifest = json.loads((root / engine_bundle.MANIFEST_NAME).read_text(encoding="utf-8"))
    python_path = root / manifest["runtime"]["python"]
    original = python_path.read_bytes()
    stat_before = python_path.stat()
    python_path.write_bytes(bytes([original[0] ^ 0xFF]) + original[1:])
    os.utime(python_path, ns=(stat_before.st_atime_ns, stat_before.st_mtime_ns + 1_000_000))
    with pytest.raises(ValueError, match="hash mismatch"):
        engine_bundle.discover_engine_bundle(tmp_path / "unrelated")


@pytest.mark.skipif(os.name != "nt", reason="cmd.exe launcher")
def test_cmd_launcher_exports_the_verification_token(tmp_path):
    """Review G03: sonder-runtime.cmd passes its verification on to its children."""
    import subprocess
    import sys

    root = _copy_launcher_tree(tmp_path / "root")
    bundle = make_bundle(tmp_path / "bundle")
    env = _launcher_env(
        bundle, str(Path(sys.executable).parent) + os.pathsep + os.environ.get("PATH", "")
    )
    env[engine_bundle.ENGINE_BUNDLE_VERIFIED_ENV] = "v1:stale"
    probe_bat = tmp_path / "probe.cmd"
    probe_bat.write_text(
        f'@echo off\r\ncall "{root / "sonder-runtime.cmd"}"\r\n'
        'set "RC=%ERRORLEVEL%"\r\n'
        "echo TOKEN=%SONDER_ENGINE_BUNDLE_VERIFIED%\r\n"
        "exit /b %RC%\r\n",
        encoding="utf-8",
    )

    proc = subprocess.run(
        ["cmd", "/c", str(probe_bat)], env=env, cwd=str(tmp_path),
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    expected = engine_bundle.verification_token(engine_bundle.load_engine_bundle(bundle))
    assert f"TOKEN={expected}" in proc.stdout

    _write(bundle / "runtime" / "python" / "Lib" / "planted.py", b"x = 1\n")
    refused = subprocess.run(
        ["cmd", "/c", str(probe_bat)], env=env, cwd=str(tmp_path),
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert refused.returncode == 4, refused.stdout + refused.stderr
    assert "v1:" not in refused.stdout, "a stale or failed token survived a refused launch"


@pytest.mark.skipif(os.name == "nt", reason="POSIX launcher")
def test_sh_launcher_exports_the_verification_token(tmp_path):
    """Review G03: sonder-runtime.sh passes its verification on to its children."""
    import shutil
    import subprocess
    import sys

    shell = shutil.which("sh")
    assert shell, "sh is required for the POSIX launcher test"
    root = _copy_launcher_tree(tmp_path / "root")
    bundle = make_bundle(tmp_path / "bundle")
    (bundle / "runtime" / "python" / "python3").chmod(0o755)
    (bundle / "runtime" / "ollama" / "ollama").chmod(0o755)
    tools = _posix_tool_dir(tmp_path / "tools")
    host_dir = tmp_path / "host"
    host_dir.mkdir()
    (host_dir / "python3").symlink_to(sys.executable)
    env = _launcher_env(bundle, str(host_dir) + os.pathsep + str(tools))
    env[engine_bundle.ENGINE_BUNDLE_VERIFIED_ENV] = "v1:stale"
    script = (
        '. ./sonder-runtime.sh; rc=$?; '
        'echo "TOKEN=${SONDER_ENGINE_BUNDLE_VERIFIED:-}"; exit $rc'
    )

    proc = subprocess.run(
        [shell, "-c", script, str(root / "sonder-runtime.sh")], env=env, cwd=str(root),
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    expected = engine_bundle.verification_token(engine_bundle.load_engine_bundle(bundle))
    assert f"TOKEN={expected}" in proc.stdout

    _write(bundle / "runtime" / "python" / "lib" / "planted.py", b"x = 1\n")
    refused = subprocess.run(
        [shell, "-c", script, str(root / "sonder-runtime.sh")], env=env, cwd=str(root),
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert refused.returncode == 4, refused.stdout + refused.stderr
    assert "v1:" not in refused.stdout, "a stale or failed token survived a refused launch"
