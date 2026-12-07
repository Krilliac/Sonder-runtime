"""Small authenticated-encryption vault for durable fanout prompts.

The fanout receipt database is deliberately useful for progress inspection, but
it must not become a plaintext prompt store.  This module has no database or
logging dependency: it only turns a UTF-8 prompt into a Fernet token and back.
Invalid tokens and unavailable keys intentionally produce the same generic
exception so callers never accidentally expose prompt material in diagnostics.
"""
from __future__ import annotations

import os
import time
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

import sonder_paths
import sonder_runtime.adapters.secrets as sonder_secrets
from sonder_runtime.platform import private_files


class PromptVaultError(RuntimeError):
    """The prompt vault could not safely encrypt or decrypt a value."""


_FERNET_CACHE: dict[str, Fernet] = {}


def key_path() -> Path:
    """Return the operator override or the per-user fanout key location."""
    override = os.environ.get("SONDER_FANOUT_KEY_FILE", "").strip()
    if override:
        return Path(override).expanduser()
    return sonder_paths.default_home() / "secrets" / "fanout.key"


_KEY_REREAD_ATTEMPTS = 5
_KEY_REREAD_DELAY_SECONDS = 0.02


def _reread_key(path: Path) -> bytes:
    for attempt in range(_KEY_REREAD_ATTEMPTS):
        try:
            data = path.read_bytes().strip()
        except OSError:
            data = b""
        if data:
            return data
        if attempt + 1 < _KEY_REREAD_ATTEMPTS:
            time.sleep(_KEY_REREAD_DELAY_SECONDS)
    return b""


def _create_key(path: Path) -> bytes:
    try:
        private_files.ensure_private_dir(path.parent)
        if os.name == "nt":
            private_files.protect_private_dir_windows(path.parent)
        if path.is_symlink() or (
            os.name == "nt"
            and path.exists()
            and private_files._is_reparse_point(os.fspath(path))
        ):
            raise PromptVaultError("fanout prompt vault is unavailable")
        generated = Fernet.generate_key().decode("ascii")
        created = sonder_secrets._create_private_if_missing(path, generated)
        if os.name == "nt":
            if not private_files.protect_private_file_windows(path):
                raise PromptVaultError("fanout prompt vault is unavailable")
        else:
            private_files.restrict_to_owner(path)
        if created:
            return generated.encode("ascii")
        material = _reread_key(path)
        if not material:
            raise PromptVaultError("fanout prompt vault is unavailable")
        return material
    except PromptVaultError:
        raise
    except (OSError, ValueError, sonder_secrets.RotationError) as exc:
        raise PromptVaultError("fanout prompt vault is unavailable") from exc


def _fernet(*, create: bool) -> Fernet:
    path = key_path()
    try:
        cache_key = str(path.expanduser().resolve())
    except (OSError, ValueError) as exc:
        raise PromptVaultError("fanout prompt vault is unavailable") from exc
    cached = _FERNET_CACHE.get(cache_key)
    if cached is not None:
        return cached
    try:
        material = _create_key(path) if create else path.read_bytes().strip()
        cipher = Fernet(material)
    except (OSError, ValueError, TypeError) as exc:
        raise PromptVaultError("fanout prompt vault is unavailable") from exc
    _FERNET_CACHE[cache_key] = cipher
    return cipher


def encrypt_prompt(prompt: str) -> str:
    """Encrypt a prompt with an authenticated, per-user Fernet key."""
    if not isinstance(prompt, str):
        raise PromptVaultError("fanout prompt vault rejected the prompt")
    try:
        return _fernet(create=True).encrypt(prompt.encode("utf-8")).decode("ascii")
    except (UnicodeError, ValueError, TypeError) as exc:
        raise PromptVaultError("fanout prompt vault rejected the prompt") from exc


def decrypt_prompt(ciphertext: str) -> str:
    """Authenticate and decrypt a vault token; fail closed on any mismatch."""
    if not isinstance(ciphertext, str):
        raise PromptVaultError("fanout prompt vault could not decrypt the prompt")
    try:
        return _fernet(create=False).decrypt(ciphertext.encode("ascii")).decode("utf-8")
    except (InvalidToken, UnicodeError, ValueError, TypeError, PromptVaultError) as exc:
        raise PromptVaultError("fanout prompt vault could not decrypt the prompt") from exc


def reset_cache_for_tests() -> None:
    """Clear process-local key state after a test changes its key path."""
    _FERNET_CACHE.clear()
