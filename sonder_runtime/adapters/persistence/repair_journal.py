"""Small durable journal for bounded local repair execution."""
from __future__ import annotations

import json
import os
import stat
import tempfile
import threading
from pathlib import Path
from typing import Any

_REPARSE_ATTR = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)


def _is_indirect(metadata: os.stat_result) -> bool:
    return stat.S_ISLNK(metadata.st_mode) or bool(
        getattr(metadata, "st_file_attributes", 0) & _REPARSE_ATTR
    )


class RepairJournal:
    """Atomic single-writer journal used by the local repair seam.

    The journal is intentionally separate from ``operations.db``: repair
    state is a decision ledger, while operation events are an audit stream.
    The application executor writes a ``pending`` record before effects and
    never retries a pending record after a crash without explicit recovery.
    """

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        max_bytes: int = 1_048_576,
        allowed_root: str | os.PathLike[str] | None = None,
    ) -> None:
        self._path = Path(path)
        self._max_bytes = max_bytes
        self._allowed_root = Path(allowed_root) if allowed_root is not None else self._path.parent
        self._lock = threading.Lock()
        if max_bytes <= 0:
            raise ValueError("max_bytes must be positive")

    def _confined_path(self) -> tuple[str, str]:
        for target in (self._allowed_root, self._path):
            abs_target = target.absolute()
            for item in (abs_target, *abs_target.parents):
                try:
                    anc = os.lstat(str(item))
                except FileNotFoundError:
                    continue
                if _is_indirect(anc):
                    raise ValueError("repair journal path contains an indirect entry")
        root_real = os.path.realpath(str(self._allowed_root))
        root_prefix = root_real if root_real.endswith(os.sep) else root_real + os.sep
        target_real = os.path.realpath(str(self._path))
        if not target_real.startswith(root_prefix):
            raise ValueError("repair journal path escapes allowed root")
        return target_real, root_prefix

    def get(self, repair_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._read().get(repair_id)

    def put_if_absent(self, repair_id: str, record: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        with self._lock:
            data = self._read()
            existing = data.get(repair_id)
            if existing is not None:
                return existing, False
            data[repair_id] = record
            self._write(data)
            return record, True

    def replace(self, repair_id: str, record: dict[str, Any]) -> None:
        with self._lock:
            data = self._read()
            if repair_id not in data:
                raise KeyError(repair_id)
            data[repair_id] = record
            self._write(data)

    def _read(self) -> dict[str, Any]:
        target_real, root_prefix = self._confined_path()
        if not target_real.startswith(root_prefix):
            raise ValueError("repair journal path escapes allowed root")
        try:
            meta = os.lstat(target_real)
        except FileNotFoundError:
            return {}
        if _is_indirect(meta) or not stat.S_ISREG(meta.st_mode):
            raise ValueError("repair journal must be a regular file")
        if not target_real.startswith(root_prefix):
            raise ValueError("repair journal path escapes allowed root")
        raw = Path(target_real).read_bytes()
        if len(raw) > self._max_bytes:
            raise ValueError("repair journal exceeds configured bound")
        try:
            value = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("repair journal is invalid") from exc
        if not isinstance(value, dict):
            raise ValueError("repair journal must contain an object")
        return value

    def _write(self, value: dict[str, Any]) -> None:
        payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        if len(payload) > self._max_bytes:
            raise ValueError("repair journal exceeds configured bound")
        target_real, root_prefix = self._confined_path()
        parent_real = os.path.realpath(os.path.dirname(target_real))
        if not target_real.startswith(root_prefix) or (
            parent_real != root_prefix.rstrip(os.sep) and not parent_real.startswith(root_prefix)
        ):
            raise ValueError("repair journal path escapes allowed root")
        os.makedirs(parent_real, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=".repair-", dir=parent_real)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            tmp_real = os.path.realpath(name)
            if not tmp_real.startswith(root_prefix) or not target_real.startswith(root_prefix):
                raise ValueError("repair journal replacement escapes allowed root")
            os.replace(tmp_real, target_real)
        finally:
            if os.path.exists(name):
                os.unlink(name)


__all__ = ["RepairJournal"]
