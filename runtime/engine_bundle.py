"""Verified platform-specific bundles for offline Sonder Runtime installs.

An engine bundle is optional. Lightweight source/app packages continue to use
the host's Python and Ollama installations, while a sealed bundle can provide
both runtimes and a complete Ollama model-store subset without network access.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import math
import os
import platform as platform_module
import re
import shutil
import stat
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath


MANIFEST_NAME = "ENGINE-BUNDLE.json"
MANIFEST_SIGNATURE_NAME = "ENGINE-BUNDLE.json.sig"
# 2 adds the required `runtime_contract` fingerprint. A schema-1 bundle is
# rejected rather than upgraded in place: it was sealed before anything
# recorded which dependency set it holds, so there is no way to tell a
# current one from a stale one, and "silently wrong at startup" is the
# failure this field exists to prevent.
SCHEMA_VERSION = 2
MAX_MANIFEST_BYTES = 4 * 1024 * 1024
ENGINE_BUNDLE_ENV = "SONDER_ENGINE_BUNDLE"
ENGINE_BUNDLE_PUBLIC_KEY_ENV = "SONDER_ENGINE_BUNDLE_PUBLIC_KEY"
# Set by sonder-runtime.{cmd,sh} to the `verification_token` of the bundle it
# has just hash-verified, so the processes that launch inherits do not hash
# every sealed file (model blobs included) again.
ENGINE_BUNDLE_VERIFIED_ENV = "SONDER_ENGINE_BUNDLE_VERIFIED"
_VERIFICATION_TOKEN_PREFIX = "v1:"
# Tokens of bundles this process has hash-verified itself. Only ever grows by
# whole-string adds, which the GIL makes atomic; read from any thread.
_verified_tokens: set[str] = set()
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_MODEL_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]*(?::[A-Za-z0-9][A-Za-z0-9._-]*)?")


@dataclass(frozen=True)
class BundleFile:
    relative: Path
    size: int
    sha256: str
    executable: bool = False


@dataclass(frozen=True)
class BundleModel:
    name: str
    manifest: Path
    min_ram_gb: float = 0.0


@dataclass(frozen=True)
class EngineBundle:
    root: Path
    manifest_path: Path
    platform: str
    architecture: str
    python_executable: Path
    ollama_executable: Path
    model_store: Path
    base_models: tuple[BundleModel, ...]
    embedding_model: BundleModel
    files: tuple[BundleFile, ...]
    manifest_sha256: str
    runtime_contract: str

    @property
    def identity(self) -> str:
        return f"{self.platform}-{self.architecture}"


def runtime_contract_fingerprint(path: str | os.PathLike[str]) -> str:
    """A stable digest of the pins in a runtime requirements contract.

    Comments, blank lines, ordering, and line endings are all discarded, so a
    CRLF checkout and an LF checkout of the same pins fingerprint identically
    -- otherwise every bundle would look stale on the other platform and the
    signal would be worthless. What remains is exactly the set of pinned
    requirements, which is what a sealed runtime either satisfies or does not.
    """
    text = Path(path).read_text(encoding="utf-8")
    pins = sorted(
        pin
        for pin in (line.split("#", 1)[0].strip() for line in text.splitlines())
        if pin
    )
    if not pins:
        raise ValueError("runtime requirements contract names no pins")
    return hashlib.sha256("\n".join(pins).encode("utf-8")).hexdigest()


def normalize_platform(value: str | None = None) -> str:
    raw = (value or platform_module.system()).strip().casefold()
    aliases = {
        "win32": "windows",
        "win64": "windows",
        "windows": "windows",
        "linux": "linux",
        "darwin": "macos",
        "mac": "macos",
        "macos": "macos",
    }
    try:
        return aliases[raw]
    except KeyError as exc:
        raise ValueError(f"unsupported engine-bundle platform: {value or raw}") from exc


def normalize_architecture(value: str | None = None) -> str:
    raw = (value or platform_module.machine()).strip().casefold().replace("-", "_")
    aliases = {
        "amd64": "x86_64",
        "x64": "x86_64",
        "x86_64": "x86_64",
        "arm64": "arm64",
        "aarch64": "arm64",
    }
    try:
        return aliases[raw]
    except KeyError as exc:
        raise ValueError(f"unsupported engine-bundle architecture: {value or raw}") from exc


def platform_bundle_name(
    platform_name: str | None = None,
    architecture: str | None = None,
) -> str:
    return f"{normalize_platform(platform_name)}-{normalize_architecture(architecture)}"


def _is_reparse(path: Path) -> bool:
    if path.is_symlink():
        return True
    try:
        attrs = getattr(path.lstat(), "st_file_attributes", 0)
    except OSError:
        return False
    return bool(attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def _relative_path(raw: object, label: str) -> Path:
    if not isinstance(raw, str) or not raw or "\\" in raw or "\x00" in raw:
        raise ValueError(f"{label} must be a non-empty POSIX relative path")
    pure = PurePosixPath(raw)
    if pure.is_absolute() or any(part in ("", ".", "..") for part in pure.parts):
        raise ValueError(f"{label} contains an unsafe path")
    if ":" in pure.parts[0]:
        raise ValueError(f"{label} contains an unsafe drive or URI prefix")
    return Path(*pure.parts)


def _assert_safe_source(root: Path, target: Path, label: str) -> None:
    try:
        relative = target.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"{label} escapes the engine bundle") from exc
    current = root
    if _is_reparse(current):
        raise ValueError("engine bundle root may not be a symlink or junction")
    for part in relative.parts:
        current = current / part
        if (current.exists() or current.is_symlink()) and _is_reparse(current):
            raise ValueError(f"{label} traverses a symlink or junction")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _read_manifest(path: Path) -> tuple[dict, bytes]:
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise ValueError(f"engine bundle manifest is unavailable: {path}") from exc
    if size <= 0 or size > MAX_MANIFEST_BYTES:
        raise ValueError("engine bundle manifest has an unsafe size")
    data = path.read_bytes()
    try:
        value = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("engine bundle manifest is not valid UTF-8 JSON") from exc
    if not isinstance(value, dict):
        raise ValueError("engine bundle manifest must be a JSON object")
    return value, data


def _model_spec(raw: object, label: str) -> BundleModel:
    if not isinstance(raw, dict):
        raise ValueError(f"{label} must be an object")
    name = raw.get("name")
    if not isinstance(name, str) or not _MODEL_NAME_RE.fullmatch(name):
        raise ValueError(f"{label}.name is invalid")
    manifest = _relative_path(raw.get("manifest"), f"{label}.manifest")
    ram = raw.get("min_ram_gb", 0)
    if type(ram) not in (int, float) or not math.isfinite(ram):
        raise ValueError(f"{label}.min_ram_gb must be a finite number")
    ram = float(ram)
    if ram < 0 or ram > 1024:
        raise ValueError(f"{label}.min_ram_gb is outside the supported range")
    return BundleModel(name=name, manifest=manifest, min_ram_gb=ram)


def _validate_ollama_model(
    bundle_root: Path,
    model_store_relative: Path,
    model: BundleModel,
    records: dict[str, BundleFile],
) -> None:
    store_prefix = model_store_relative.parts
    if model.manifest.parts[: len(store_prefix)] != store_prefix:
        raise ValueError(f"model manifest for {model.name} is outside model_store")
    key = model.manifest.as_posix()
    if key not in records:
        raise ValueError(f"model manifest is not sealed in files: {key}")
    path = bundle_root / model.manifest
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Ollama model manifest is invalid: {model.name}") from exc
    if not isinstance(manifest, dict) or manifest.get("schemaVersion") != 2:
        raise ValueError(f"Ollama model manifest has an unsupported schema: {model.name}")
    objects = [manifest.get("config"), *(manifest.get("layers") or [])]
    if not objects or not isinstance(manifest.get("layers"), list):
        raise ValueError(f"Ollama model manifest is incomplete: {model.name}")
    for item in objects:
        if not isinstance(item, dict):
            raise ValueError(f"Ollama model manifest has an invalid object: {model.name}")
        digest = item.get("digest")
        size = item.get("size")
        if not isinstance(digest, str) or not digest.startswith("sha256:"):
            raise ValueError(f"Ollama model manifest has an invalid digest: {model.name}")
        digest_hex = digest.removeprefix("sha256:")
        if not _SHA256_RE.fullmatch(digest_hex):
            raise ValueError(f"Ollama model manifest has an invalid digest: {model.name}")
        blob = model_store_relative / "blobs" / f"sha256-{digest_hex}"
        blob_record = records.get(blob.as_posix())
        if blob_record is None:
            raise ValueError(f"Ollama model blob is not sealed in files: {blob.as_posix()}")
        if blob_record.sha256 != digest_hex:
            raise ValueError(f"Ollama model blob digest disagrees with manifest: {blob.as_posix()}")
        if type(size) is not int or size != blob_record.size:
            raise ValueError(f"Ollama model blob size disagrees with manifest: {blob.as_posix()}")


def sign_manifest(
    bundle_dir: str | os.PathLike[str],
    private_key_path: str | os.PathLike[str],
    *,
    signature_path: str | os.PathLike[str] | None = None,
) -> Path:
    """Write a detached Ed25519 signature over ``ENGINE-BUNDLE.json``."""
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    except ImportError as exc:
        raise RuntimeError(
            "cryptography is required to sign an engine bundle manifest"
        ) from exc
    root = Path(bundle_dir).expanduser().absolute()
    manifest_path = root if root.name == MANIFEST_NAME else root / MANIFEST_NAME
    root = manifest_path.parent
    _assert_safe_source(root, manifest_path, "engine bundle manifest")
    _, manifest_bytes = _read_manifest(manifest_path)
    key = serialization.load_pem_private_key(
        Path(private_key_path).expanduser().read_bytes(), password=None
    )
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError("engine bundle signing key must be an Ed25519 private key")
    signature = key.sign(manifest_bytes)
    out_path = (
        Path(signature_path).expanduser()
        if signature_path is not None
        else root / MANIFEST_SIGNATURE_NAME
    )
    out_path.write_text(base64.b64encode(signature).decode("ascii") + "\n", encoding="ascii")
    return out_path


def verify_manifest_signature(
    manifest_bytes: bytes,
    signature_path: str | os.PathLike[str],
    public_key_path: str | os.PathLike[str],
) -> None:
    """Verify a detached Ed25519 signature over *manifest_bytes* (fail closed)."""
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    except ImportError as exc:
        raise ValueError(
            "cryptography is required for engine bundle signature verification"
        ) from exc
    sig_file = Path(signature_path).expanduser()
    if _is_reparse(sig_file):
        raise ValueError("engine bundle manifest signature must not be a symlink")
    if not sig_file.is_file():
        raise ValueError("engine bundle manifest signature is missing")
    pub_file = Path(public_key_path).expanduser()
    if _is_reparse(pub_file) or not pub_file.is_file():
        raise ValueError("engine bundle public key is missing or unsafe")
    try:
        pub = serialization.load_pem_public_key(pub_file.read_bytes())
    except Exception as exc:
        raise ValueError("engine bundle public key is invalid") from exc
    if not isinstance(pub, Ed25519PublicKey):
        raise ValueError("engine bundle public key must be an Ed25519 key")
    try:
        raw_sig = sig_file.read_text(encoding="ascii").strip()
        sig_bytes = base64.b64decode(raw_sig, validate=True)
    except Exception as exc:
        raise ValueError("engine bundle manifest signature is malformed") from exc
    if len(sig_bytes) != 64:
        raise ValueError("engine bundle manifest signature is malformed")
    try:
        pub.verify(sig_bytes, manifest_bytes)
    except InvalidSignature as exc:
        raise ValueError("engine bundle manifest signature verification failed") from exc


def load_engine_bundle(
    path: str | os.PathLike[str],
    *,
    verify_hashes: bool = True,
    expected_platform: str | None = None,
    expected_architecture: str | None = None,
    public_key: str | os.PathLike[str] | None = None,
    signature_path: str | os.PathLike[str] | None = None,
) -> EngineBundle:
    """Load and fail-closed validate an engine bundle directory or manifest."""
    supplied = Path(path).expanduser().absolute()
    manifest_path = supplied if supplied.name == MANIFEST_NAME else supplied / MANIFEST_NAME
    root = manifest_path.parent.absolute()
    _assert_safe_source(root, manifest_path, "engine bundle manifest")
    if not manifest_path.is_file() or _is_reparse(manifest_path):
        raise ValueError("engine bundle manifest is missing or unsafe")
    raw, manifest_bytes = _read_manifest(manifest_path)
    effective_pubkey = public_key
    if effective_pubkey is None:
        env_pubkey = os.environ.get(ENGINE_BUNDLE_PUBLIC_KEY_ENV, "").strip()
        if env_pubkey:
            effective_pubkey = Path(env_pubkey)
    if effective_pubkey is not None:
        effective_sig = (
            Path(signature_path).expanduser()
            if signature_path is not None
            else root / MANIFEST_SIGNATURE_NAME
        )
        if effective_sig.parent.absolute() == root:
            _assert_safe_source(root, effective_sig, "engine bundle manifest signature")
        verify_manifest_signature(manifest_bytes, effective_sig, effective_pubkey)
    if raw.get("schema") != SCHEMA_VERSION:
        raise ValueError("engine bundle manifest has an unsupported schema")

    contract = raw.get("runtime_contract")
    if not isinstance(contract, str) or not _SHA256_RE.fullmatch(contract):
        raise ValueError(
            "engine bundle runtime_contract must be a sha256 digest of the "
            "runtime requirements it was sealed for"
        )

    if not isinstance(raw.get("platform"), str) or not raw["platform"].strip():
        raise ValueError("engine bundle platform must be a string")
    if not isinstance(raw.get("architecture"), str) or not raw["architecture"].strip():
        raise ValueError("engine bundle architecture must be a string")
    platform_name = normalize_platform(raw["platform"])
    architecture = normalize_architecture(raw["architecture"])
    wanted_platform = normalize_platform(expected_platform)
    wanted_architecture = normalize_architecture(expected_architecture)
    if platform_name != wanted_platform or architecture != wanted_architecture:
        raise ValueError(
            "engine bundle targets "
            f"{platform_name}-{architecture}, not {wanted_platform}-{wanted_architecture}"
        )

    runtime = raw.get("runtime")
    if not isinstance(runtime, dict):
        raise ValueError("engine bundle runtime must be an object")
    python_relative = _relative_path(runtime.get("python"), "runtime.python")
    ollama_relative = _relative_path(runtime.get("ollama"), "runtime.ollama")
    model_store_relative = _relative_path(raw.get("model_store"), "model_store")

    base_raw = raw.get("base_models")
    if not isinstance(base_raw, list) or not base_raw:
        raise ValueError("engine bundle base_models must be a non-empty list")
    base_models = tuple(
        _model_spec(item, f"base_models[{index}]")
        for index, item in enumerate(base_raw)
    )
    names = [model.name for model in base_models]
    if len(names) != len(set(names)):
        raise ValueError("engine bundle contains duplicate base model names")
    embedding_model = _model_spec(raw.get("embedding_model"), "embedding_model")

    files_raw = raw.get("files")
    if not isinstance(files_raw, list) or not files_raw:
        raise ValueError("engine bundle files must be a non-empty list")
    records: dict[str, BundleFile] = {}
    for index, item in enumerate(files_raw):
        if not isinstance(item, dict):
            raise ValueError(f"files[{index}] must be an object")
        relative = _relative_path(item.get("path"), f"files[{index}].path")
        key = relative.as_posix()
        if key in (MANIFEST_NAME, MANIFEST_SIGNATURE_NAME) or key in records:
            raise ValueError("engine bundle contains a duplicate or self-referential file path")
        size = item.get("size")
        digest = item.get("sha256")
        executable = item.get("executable", False)
        if type(size) is not int or size < 0:
            raise ValueError(f"files[{index}].size must be a non-negative integer")
        if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
            raise ValueError(f"files[{index}].sha256 must be lowercase SHA-256")
        if type(executable) is not bool:
            raise ValueError(f"files[{index}].executable must be a boolean")
        record = BundleFile(relative, size, digest, executable)
        target = root / relative
        _assert_safe_source(root, target, f"engine bundle file {key}")
        if not target.is_file() or _is_reparse(target):
            raise ValueError(f"engine bundle file is missing or unsafe: {key}")
        if target.stat().st_size != size:
            raise ValueError(f"engine bundle size mismatch: {key}")
        if verify_hashes and sha256_file(target) != digest:
            raise ValueError(f"engine bundle hash mismatch: {key}")
        records[key] = record

    for label, relative in (
        ("runtime.python", python_relative),
        ("runtime.ollama", ollama_relative),
    ):
        record = records.get(relative.as_posix())
        if record is None:
            raise ValueError(f"{label} is not sealed in files")
        if not record.executable:
            raise ValueError(f"{label} must be marked executable")

    store_key = model_store_relative.as_posix() + "/"
    model_records = {key for key in records if key.startswith(store_key)}
    if not model_records:
        raise ValueError("engine bundle model_store has no sealed files")
    model_store_path = root / model_store_relative
    if not model_store_path.is_dir() or _is_reparse(model_store_path):
        raise ValueError("engine bundle model_store is missing or unsafe")
    actual_bundle_files: set[str] = set()
    for directory, dirs, files in os.walk(root, followlinks=False):
        directory_path = Path(directory)
        for name in dirs:
            if _is_reparse(directory_path / name):
                raise ValueError("engine bundle contains a symlink or junction")
        for name in files:
            target = directory_path / name
            if _is_reparse(target):
                raise ValueError("engine bundle contains a symlink or junction")
            rel_posix = target.relative_to(root).as_posix()
            if rel_posix in (MANIFEST_NAME, MANIFEST_SIGNATURE_NAME):
                continue
            actual_bundle_files.add(rel_posix)
    sealed_keys = set(records)
    if actual_bundle_files != sealed_keys:
        extras = sorted(actual_bundle_files - sealed_keys)
        missing = sorted(sealed_keys - actual_bundle_files)
        detail = extras[0] if extras else missing[0]
        bytecode = next((item for item in extras if _is_bytecode_cache(item)), None)
        if bytecode is not None:
            raise ValueError(
                f"engine bundle is not sealed exactly: {bytecode}: a Python "
                "interpreter wrote bytecode into the sealed bundle. Bundles "
                "assembled before sealed bytecode was added ship no .pyc files; "
                "rebuild this one with scripts/assemble_engine_bundle.py"
            )
        raise ValueError(f"engine bundle is not sealed exactly: {detail}")

    for model in (*base_models, embedding_model):
        _validate_ollama_model(root, model_store_relative, model, records)

    return EngineBundle(
        root=root,
        manifest_path=manifest_path,
        platform=platform_name,
        architecture=architecture,
        python_executable=root / python_relative,
        ollama_executable=root / ollama_relative,
        model_store=model_store_path,
        base_models=base_models,
        embedding_model=embedding_model,
        files=tuple(records.values()),
        manifest_sha256=hashlib.sha256(manifest_bytes).hexdigest(),
        runtime_contract=contract,
    )


def discover_engine_bundle(
    system_root: Path,
    *,
    verify_hashes: bool = True,
) -> EngineBundle | None:
    """Find an explicit or conventionally bundled runtime for this platform."""
    candidates: list[Path] = []
    override = os.environ.get(ENGINE_BUNDLE_ENV, "").strip()
    if override:
        candidates.append(Path(override).expanduser())
    identity = platform_bundle_name()
    candidates.extend((system_root / "engine" / identity, system_root / "engine"))
    seen: set[str] = set()
    for candidate in candidates:
        key = os.path.normcase(os.path.abspath(candidate))
        if key in seen:
            continue
        seen.add(key)
        manifest = candidate if candidate.name == MANIFEST_NAME else candidate / MANIFEST_NAME
        if manifest.is_file():
            if not verify_hashes:
                return load_engine_bundle(candidate, verify_hashes=False)
            return _load_verified_once(candidate)
    return None


def _is_bytecode_cache(relative_posix: str) -> bool:
    parts = relative_posix.split("/")
    return "__pycache__" in parts[:-1] or parts[-1].endswith((".pyc", ".pyo"))


def verification_token(bundle: EngineBundle) -> str:
    """A cheap fingerprint of a loaded bundle's current on-disk state.

    It binds the bundle root and manifest digest to each sealed file's size and
    modification time (plus inode, device and inode-change time on POSIX, where
    a process cannot set those). Computing it stats every sealed file but reads
    none, so it lets a process skip re-hashing a bundle another process of the
    same launch has just hash-verified, and re-hash it if anything changed.

    It detects change, not tampering by someone who can also restore
    modification times: Windows lets the file's owner set those. That user can
    already rewrite the unsealed runtime code beside the bundle, so the token
    adds no trust the launch did not already have.
    """
    digest = hashlib.sha256()
    # realpath, so a launcher's %~dp0 spelling and the runtime's resolved
    # checkout path name the same bundle.
    digest.update(os.fsencode(os.path.normcase(os.path.realpath(bundle.root))))
    digest.update(b"\0" + bundle.manifest_sha256.encode("ascii"))
    for record in sorted(bundle.files, key=lambda item: item.relative.as_posix()):
        info = (bundle.root / record.relative).stat()
        fields = [record.relative.as_posix(), info.st_size, info.st_mtime_ns]
        if os.name != "nt":
            fields.extend((info.st_ino, info.st_dev, info.st_ctime_ns))
        digest.update(b"\0" + os.fsencode("\x1f".join(str(field) for field in fields)))
    return _VERIFICATION_TOKEN_PREFIX + digest.hexdigest()


def _load_verified_once(candidate: Path) -> EngineBundle:
    """Load *candidate* with full hash verification at most once per launch.

    The structural load (manifest, signature when a key is configured, sizes,
    exact seal of the file set, model manifests) always runs. Content hashing
    is skipped only when this process already hash-verified the bundle in its
    current state, or when the launcher that started it did and exported the
    matching token in ``SONDER_ENGINE_BUNDLE_VERIFIED``.
    """
    bundle = load_engine_bundle(candidate, verify_hashes=False)
    token = verification_token(bundle)
    if token in _verified_tokens or os.environ.get(ENGINE_BUNDLE_VERIFIED_ENV, "") == token:
        return bundle
    bundle = load_engine_bundle(candidate, verify_hashes=True)
    _verified_tokens.add(verification_token(bundle))
    return bundle


def containing_bundle_root(path: str | os.PathLike[str]) -> Path | None:
    """The engine bundle directory that holds *path*, or None.

    A bare command name is looked up on PATH first. Used to recognise the
    bundled interpreter wherever it was chosen from (SONDER_PYTHON or
    discovery) so nothing writes into its sealed tree.
    """
    raw = os.fspath(path)
    if raw and not os.path.dirname(raw):
        raw = shutil.which(raw) or raw
    current = Path(raw).expanduser().absolute()
    for directory in (current, *current.parents):
        if (directory / MANIFEST_NAME).is_file():
            return directory
    return None


def select_base_model(
    bundle: EngineBundle,
    ram_gb: float,
    requested: str = "",
    preferred: str = "",
) -> str:
    if requested:
        for model in bundle.base_models:
            if model.name == requested:
                return model.name
        raise ValueError(
            f"requested model {requested!r} is not in offline bundle; available: "
            + ", ".join(model.name for model in bundle.base_models)
        )
    if preferred:
        for model in bundle.base_models:
            if model.name == preferred and model.min_ram_gb <= ram_gb:
                return model.name
    eligible = [model for model in bundle.base_models if model.min_ram_gb <= ram_gb]
    if not eligible:
        return min(bundle.base_models, key=lambda item: item.min_ram_gb).name
    return max(eligible, key=lambda item: item.min_ram_gb).name


def default_sonder_home() -> Path:
    configured = os.environ.get("SONDER_HOME", "").strip()
    if configured:
        return Path(configured).expanduser()
    if os.name == "nt":
        root = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
        return Path(root or Path.home()) / "sonder"
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    if xdg:
        return Path(xdg).expanduser() / "sonder"
    return Path.home() / ".local" / "share" / "sonder"


def _assert_safe_destination(root: Path, target: Path) -> None:
    root_absolute = root.absolute()
    target_absolute = target.absolute()
    try:
        relative = target_absolute.relative_to(root_absolute)
    except ValueError as exc:
        raise ValueError("model-store destination escapes Sonder home") from exc
    current = root_absolute
    if current.exists() and _is_reparse(current):
        raise ValueError("Sonder home may not be a symlink or junction")
    for part in relative.parts:
        current = current / part
        if (current.exists() or current.is_symlink()) and _is_reparse(current):
            raise ValueError("model-store destination traverses a symlink or junction")


def install_model_store(
    bundle: EngineBundle,
    home: Path | None = None,
) -> tuple[Path, int, int]:
    """Copy the sealed model subset into writable shared state atomically."""
    home = (home or default_sonder_home()).absolute()
    destination = home / "ollama-models"
    _assert_safe_destination(home, destination)
    destination.mkdir(parents=True, exist_ok=True)
    model_prefix = bundle.model_store.relative_to(bundle.root).parts
    copied = 0
    reused = 0
    for record in bundle.files:
        if record.relative.parts[: len(model_prefix)] != model_prefix:
            continue
        suffix = Path(*record.relative.parts[len(model_prefix) :])
        source = bundle.root / record.relative
        target = destination / suffix
        _assert_safe_destination(home, target)
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_file() and target.stat().st_size == record.size:
            if sha256_file(target) == record.sha256:
                reused += 1
                continue
        elif target.exists() and not target.is_file():
            raise ValueError(f"model-store destination is not a regular file: {suffix.as_posix()}")
        fd, temp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=str(target.parent))
        os.close(fd)
        temp_path = Path(temp_name)
        try:
            with source.open("rb") as incoming, temp_path.open("wb") as outgoing:
                shutil.copyfileobj(incoming, outgoing, length=1024 * 1024)
            if temp_path.stat().st_size != record.size or sha256_file(temp_path) != record.sha256:
                raise ValueError(f"copied model file failed verification: {suffix.as_posix()}")
            os.replace(temp_path, target)
            copied += 1
        finally:
            if temp_path.exists():
                temp_path.unlink()

    receipt = {
        "schema": 1,
        "bundle": bundle.identity,
        "manifest_sha256": bundle.manifest_sha256,
        "base_models": [model.name for model in bundle.base_models],
        "embedding_model": bundle.embedding_model.name,
    }
    receipt_path = destination / "SONDER-BUNDLE-RECEIPT.json"
    fd, temp_name = tempfile.mkstemp(prefix=".receipt.", dir=str(destination))
    os.close(fd)
    temp_path = Path(temp_name)
    try:
        temp_path.write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(temp_path, receipt_path)
    finally:
        if temp_path.exists():
            temp_path.unlink()
    return destination, copied, reused


def runtime_environment(bundle: EngineBundle, model_store: Path) -> dict[str, str]:
    current_path = os.environ.get("PATH", "")
    ollama_dir = str(bundle.ollama_executable.parent)
    path_value = ollama_dir if not current_path else ollama_dir + os.pathsep + current_path
    return {
        "OLLAMA_MODELS": str(model_store),
        "OLLAMA_NO_CLOUD": "1",
        "PATH": path_value,
        "SONDER_OLLAMA_EXE": str(bundle.ollama_executable),
        "SONDER_EMBED_MODEL": bundle.embedding_model.name,
        "SONDER_EMBED_REVISION": "ollama-manifest-sha256:" + sha256_file(
            bundle.root / bundle.embedding_model.manifest
        ),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--verify",
        required=True,
        help=f"bundle directory or {MANIFEST_NAME} path to verify",
    )
    parser.add_argument(
        "--public-key",
        default="",
        help="optional Ed25519 public key PEM for detached manifest signature verification",
    )
    parser.add_argument(
        "--print-token",
        action="store_true",
        help=(
            "after a successful verification print the bundle's verification "
            f"token (for {ENGINE_BUNDLE_VERIFIED_ENV}) on stdout"
        ),
    )
    args = parser.parse_args(argv)
    pubkey = Path(args.public_key).expanduser() if args.public_key.strip() else None
    try:
        bundle = load_engine_bundle(args.verify, verify_hashes=True, public_key=pubkey)
        token = verification_token(bundle)
    except (OSError, ValueError) as exc:
        print(f"[sonder] engine bundle verification failed: {exc}", file=sys.stderr)
        return 4
    if args.print_token:
        print(token)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
