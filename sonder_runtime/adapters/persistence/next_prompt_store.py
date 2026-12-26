"""State-home-isolated atomic JSON store for learned next-prompt transitions."""
from __future__ import annotations

import json
import os
import stat
import uuid
from pathlib import Path

from sonder_runtime.domain.next_prompt import (
    MAX_TRANSITIONS,
    STORE_SCHEMA,
    MarkovTransitionModel,
    TransitionEntry,
    sanitize_transition_prompt,
)
from sonder_runtime.domain.security.redaction import REDACTED
from sonder_runtime.platform import paths as runtime_paths
from sonder_runtime.platform.logging import Redactor
from sonder_runtime.platform.private_files import (
    ensure_private_dir,
    prepare_private_file,
)

DEFAULT_FILENAME = "next_prompt_transitions.json"
MAX_STORE_BYTES = 1_048_576  # 1 MiB read bound
def _reject_nonfinite_constant(token: str) -> None:
    raise ValueError(f"non-finite JSON constant not allowed: {token}")


_REPARSE_ATTR = 0x400


def _is_safe_regular_target(target: Path) -> bool:
    """Refuse symlinks, Windows reparse points, and hard-linked regular files."""
    for candidate in (target, target.parent):
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            return False
        if stat.S_ISLNK(info.st_mode) or (getattr(info, "st_file_attributes", 0) & _REPARSE_ATTR):
            return False
        if candidate == target and stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
            return False
    return True


class JsonNextPromptStore:
    """Bounded, redacted, atomic JSON persistence under ``SONDER_HOME``."""

    def __init__(
        self,
        path: Path | str | None = None,
        *,
        redactor: Redactor | None = None,
        max_transitions: int = MAX_TRANSITIONS,
    ) -> None:
        self._explicit_path = Path(path) if path is not None else None
        self._redactor = redactor
        self._max_transitions = max(1, min(MAX_TRANSITIONS, int(max_transitions)))

    @property
    def path(self) -> Path:
        if self._explicit_path is not None:
            return self._explicit_path
        return Path(runtime_paths.default_home()) / DEFAULT_FILENAME

    def _effective_redactor(self) -> Redactor:
        return self._redactor if self._redactor is not None else Redactor()

    def _filter_entries(
        self,
        model: MarkovTransitionModel,
        redactor: Redactor,
    ) -> list[TransitionEntry]:
        safe_entries: list[TransitionEntry] = []
        for entry in model.entries()[: self._max_transitions]:
            scrubbed = redactor.redact(entry.prompt)
            if scrubbed != entry.prompt or REDACTED in scrubbed:
                continue
            validated = sanitize_transition_prompt(scrubbed)
            if not validated:
                continue
            safe_entries.append(
                TransitionEntry(
                    prev_intent=entry.prev_intent,
                    outcome=entry.outcome,
                    tool_family=entry.tool_family,
                    next_intent=entry.next_intent,
                    prompt=validated,
                    count=entry.count,
                    last_turn=entry.last_turn,
                    updated_at=entry.updated_at,
                    scope_id=entry.scope_id,
                )
            )
        return safe_entries

    def load(self) -> MarkovTransitionModel:
        """Load transitions fail-open; refuses links, reparse points, and oversized files."""
        target = self.path
        try:
            if not _is_safe_regular_target(target):
                return MarkovTransitionModel(max_transitions=self._max_transitions)
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(str(target), flags)
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode) or st.st_nlink > 1 or st.st_size > MAX_STORE_BYTES:
                    return MarkovTransitionModel(max_transitions=self._max_transitions)
                chunks: list[bytes] = []
                remaining = MAX_STORE_BYTES + 1
                while remaining > 0:
                    chunk = os.read(fd, min(65536, remaining))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    remaining -= len(chunk)
                raw_bytes = b"".join(chunks)
                if len(raw_bytes) > MAX_STORE_BYTES:
                    return MarkovTransitionModel(max_transitions=self._max_transitions)
            finally:
                os.close(fd)
            raw = json.loads(
                raw_bytes.decode("utf-8"),
                parse_constant=_reject_nonfinite_constant,
            )
        except (
            OSError,
            UnicodeDecodeError,
            json.JSONDecodeError,
            ValueError,
            OverflowError,
            RecursionError,
        ):
            return MarkovTransitionModel(max_transitions=self._max_transitions)
        loaded = MarkovTransitionModel.from_dict(raw, max_transitions=self._max_transitions)
        redactor = self._effective_redactor()
        return MarkovTransitionModel(
            max_transitions=self._max_transitions,
            turn_counter=loaded.turn_counter,
            entries=self._filter_entries(loaded, redactor),
        )

    def save(self, model: MarkovTransitionModel) -> None:
        """Atomically persist redacted transitions via unique ``O_CREAT|O_EXCL`` temp file."""
        target = self.path
        redactor = self._effective_redactor()
        safe_entries = [entry.as_dict() for entry in self._filter_entries(model, redactor)]
        payload = json.dumps(
            {
                "schema": STORE_SCHEMA,
                "turn_counter": int(model.turn_counter),
                "entries": safe_entries,
            },
            indent=2,
            sort_keys=True,
            ensure_ascii=True,
        ).encode("utf-8")
        if len(payload) > MAX_STORE_BYTES:
            return
        if not _is_safe_regular_target(target):
            raise OSError("refusing to overwrite linked or reparse-point next-prompt store")
        ensure_private_dir(target.parent)
        tmp_path = target.parent / f".{target.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
        flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_BINARY", 0)
        )
        fd: int | None = None
        try:
            fd = os.open(str(tmp_path), flags, 0o600)
            view = memoryview(payload)
            written = 0
            while written < len(view):
                n = os.write(fd, view[written:])
                if n <= 0:
                    raise OSError("short write to next-prompt temp file")
                written += n
            os.fsync(fd)
            os.close(fd)
            fd = None
            prepare_private_file(tmp_path, create=False)
            if not _is_safe_regular_target(target):
                raise OSError("refusing to overwrite linked or reparse-point next-prompt store")
            os.replace(str(tmp_path), str(target))
            prepare_private_file(target, create=False)
        except BaseException:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise


__all__ = ["DEFAULT_FILENAME", "MAX_STORE_BYTES", "JsonNextPromptStore"]
