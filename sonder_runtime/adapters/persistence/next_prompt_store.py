"""State-home-isolated atomic JSON store for learned next-prompt transitions."""
from __future__ import annotations

import json
import os
import stat
import uuid
from pathlib import Path

from sonder_runtime.domain.ctw_next_prompt import CTW_SCHEMA, WorkflowPredictor
from sonder_runtime.domain.next_prompt import (
    MAX_TRANSITIONS,
    STORE_SCHEMA_V2,
    MarkovTransitionModel,
    TransitionEntry,
    has_credential_assignment,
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
P5_SNAPSHOT_DIRNAME = "p5_snapshots"
MAX_P5_SNAPSHOT_BYTES = 48 * 1024  # covers P5S3 (<= 38,884 B) and legacy P5S2 (<= 46,959 B)
_SCOPE_HEX = frozenset("0123456789abcdef")
MAX_STORE_BYTES = 1_048_576  # 1 MiB legacy v1 read bound
MAX_COMPACT_STORE_BYTES = 262_144  # 256 KiB compact v2/CTW envelope bound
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
            if has_credential_assignment(entry.prompt):
                continue
            scrubbed = redactor.redact(entry.prompt)
            if scrubbed != entry.prompt or REDACTED in scrubbed or has_credential_assignment(scrubbed):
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

    def _safe_ctw_for_save(self, model: MarkovTransitionModel, redactor: Redactor) -> WorkflowPredictor:
        ctw = getattr(model, "ctw", None)
        if not isinstance(ctw, WorkflowPredictor):
            return WorkflowPredictor(redactor=redactor.redact)
        for name in ctw.templates:
            if has_credential_assignment(name):
                return WorkflowPredictor(redactor=redactor.redact)
            try:
                scrubbed = redactor.redact(name)
            except Exception:  # noqa: BLE001 - fail closed on redactor errors
                return WorkflowPredictor(redactor=redactor.redact)
            if (
                scrubbed != name
                or REDACTED in scrubbed
                or has_credential_assignment(scrubbed)
                or not sanitize_transition_prompt(scrubbed)
            ):
                return WorkflowPredictor(redactor=redactor.redact)
        return ctw

    def load(self) -> MarkovTransitionModel:
        """Load transitions fail-open; verifies SHA-256 on v2/CTW and refuses links/oversize."""
        target = self.path
        dup_keys_found = False

        def _track_unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
            nonlocal dup_keys_found
            out = dict(pairs)
            if len(out) != len(pairs):
                dup_keys_found = True
            return out

        try:
            if not _is_safe_regular_target(target):
                return MarkovTransitionModel(max_transitions=self._max_transitions)
            flags = (
                os.O_RDONLY
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_BINARY", 0)
            )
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
                object_pairs_hook=_track_unique_pairs,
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
        if (
            isinstance(raw, dict)
            and raw.get("schema") in (STORE_SCHEMA_V2, CTW_SCHEMA)
            and (dup_keys_found or len(raw_bytes) > MAX_COMPACT_STORE_BYTES)
        ):
            return MarkovTransitionModel(max_transitions=self._max_transitions)
        redactor = self._effective_redactor()
        loaded = MarkovTransitionModel.from_dict(
            raw,
            max_transitions=self._max_transitions,
            redactor=redactor.redact,
        )
        return MarkovTransitionModel(
            max_transitions=self._max_transitions,
            turn_counter=loaded.turn_counter,
            entries=self._filter_entries(loaded, redactor),
            ctw=loaded.ctw,
        )

    def _encode_compact_payload(
        self,
        model: MarkovTransitionModel,
        safe_entries: list[TransitionEntry],
        safe_ctw: WorkflowPredictor,
    ) -> bytes | None:
        temp_model = MarkovTransitionModel(
            max_transitions=self._max_transitions,
            turn_counter=model.turn_counter,
            entries=safe_entries,
            ctw=safe_ctw,
        )
        entries_slice = list(safe_entries)
        while True:
            payload = json.dumps(
                temp_model.to_v2_dict(entries=entries_slice),
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
                allow_nan=False,
            ).encode("utf-8")
            if len(payload) <= MAX_COMPACT_STORE_BYTES:
                return payload
            if not entries_slice:
                return None
            # Drop oldest half of legacy entries to stay strictly within 256 KiB.
            entries_slice = entries_slice[: len(entries_slice) // 2]

    def save(self, model: MarkovTransitionModel) -> None:
        """Atomically persist compact checksummed v2 + CTW state via ``O_CREAT|O_EXCL``."""
        target = self.path
        redactor = self._effective_redactor()
        safe_entries = self._filter_entries(model, redactor)
        safe_ctw = self._safe_ctw_for_save(model, redactor)
        payload = self._encode_compact_payload(model, safe_entries, safe_ctw)
        if payload is None:
            payload = self._encode_compact_payload(
                model,
                safe_entries,
                WorkflowPredictor(redactor=redactor.redact),
            )
        if payload is None or len(payload) > MAX_COMPACT_STORE_BYTES:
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

    def _p5_snapshot_dirs(self, scope_id: str) -> tuple[str, str] | None:
        if (
            not isinstance(scope_id, str)
            or len(scope_id) != 16
            or not _SCOPE_HEX.issuperset(scope_id)
        ):
            return None
        home_abs = os.path.normcase(os.path.abspath(str(self.path.parent)))
        snap_abs = os.path.normcase(os.path.abspath(os.path.join(home_abs, P5_SNAPSHOT_DIRNAME)))
        home_abs_pfx = home_abs.rstrip(os.sep) + os.sep
        if not snap_abs.startswith(home_abs_pfx):
            return None
        return home_abs, snap_abs

    @staticmethod
    def _lstat_is_safe_file(abs_path: str) -> bool:
        try:
            info = os.lstat(abs_path)
        except FileNotFoundError:
            return True
        except OSError:
            return False
        if stat.S_ISLNK(info.st_mode) or (getattr(info, "st_file_attributes", 0) & _REPARSE_ATTR):
            return False
        if stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
            return False
        return stat.S_ISREG(info.st_mode)

    @staticmethod
    def _lstat_is_safe_dir(abs_path: str) -> bool:
        try:
            info = os.lstat(abs_path)
        except FileNotFoundError:
            return True
        except OSError:
            return False
        if stat.S_ISLNK(info.st_mode) or (getattr(info, "st_file_attributes", 0) & _REPARSE_ATTR):
            return False
        return stat.S_ISDIR(info.st_mode)

    def load_p5_snapshot(self, scope_id: str) -> bytes | None:
        """Load one bounded per-scope P5 binary snapshot, failing closed to ``None``."""
        dirs = self._p5_snapshot_dirs(scope_id)
        if dirs is None:
            return None
        home_abs, snap_abs = dirs
        try:
            home_abs_pfx = home_abs.rstrip(os.sep) + os.sep
            if not snap_abs.startswith(home_abs_pfx):
                raise ValueError("p5 snapshot dir escapes home")
            if not self._lstat_is_safe_dir(snap_abs):
                return None
            home_real = os.path.normcase(os.path.realpath(home_abs))
            home_pfx = home_real.rstrip(os.sep) + os.sep
            root_real = os.path.normcase(os.path.realpath(snap_abs))
            if not root_real.startswith(home_pfx):
                raise ValueError("p5 snapshot dir escapes home root")
            root_pfx = root_real.rstrip(os.sep) + os.sep
            target_abs = os.path.normcase(os.path.abspath(os.path.join(root_real, f"{scope_id}.p5s")))
            if not target_abs.startswith(root_pfx):
                raise ValueError("p5 snapshot path escapes snapshot root")
            if not self._lstat_is_safe_file(target_abs):
                return None
            real_p = os.path.normcase(os.path.realpath(target_abs))
            if not real_p.startswith(root_pfx):
                raise ValueError("p5 snapshot path escapes snapshot root")
            flags = (
                os.O_RDONLY
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_BINARY", 0)
            )
            fd = os.open(real_p, flags)
            try:
                st = os.fstat(fd)
                if (
                    not stat.S_ISREG(st.st_mode)
                    or st.st_nlink > 1
                    or st.st_size <= 0
                    or st.st_size > MAX_P5_SNAPSHOT_BYTES
                ):
                    return None
                chunks: list[bytes] = []
                remaining = MAX_P5_SNAPSHOT_BYTES + 1
                while remaining > 0:
                    chunk = os.read(fd, min(65536, remaining))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    remaining -= len(chunk)
                raw = b"".join(chunks)
                if not raw or len(raw) > MAX_P5_SNAPSHOT_BYTES:
                    return None
                return raw
            finally:
                os.close(fd)
        except (OSError, ValueError):
            return None

    def save_p5_snapshot(self, scope_id: str, raw: bytes) -> bool:
        """Atomically persist one bounded per-scope P5 binary snapshot."""
        if (
            not isinstance(raw, bytes)
            or not raw
            or len(raw) > MAX_P5_SNAPSHOT_BYTES
        ):
            return False
        dirs = self._p5_snapshot_dirs(scope_id)
        if dirs is None:
            return False
        home_abs, snap_abs = dirs
        home_abs_pfx = home_abs.rstrip(os.sep) + os.sep
        if not snap_abs.startswith(home_abs_pfx):
            raise ValueError("p5 snapshot dir escapes home")
        if not self._lstat_is_safe_dir(snap_abs):
            return False
        home_real = os.path.normcase(os.path.realpath(home_abs))
        home_pfx = home_real.rstrip(os.sep) + os.sep
        root_real = os.path.normcase(os.path.realpath(snap_abs))
        if not root_real.startswith(home_pfx):
            raise ValueError("p5 snapshot dir escapes home root")
        ensure_private_dir(root_real)
        root_pfx = root_real.rstrip(os.sep) + os.sep
        target_abs = os.path.normcase(os.path.abspath(os.path.join(root_real, f"{scope_id}.p5s")))
        if not target_abs.startswith(root_pfx):
            raise ValueError("p5 snapshot path escapes snapshot root")
        if not self._lstat_is_safe_file(target_abs):
            return False
        real_p = os.path.normcase(os.path.realpath(target_abs))
        if not real_p.startswith(root_pfx):
            raise ValueError("p5 snapshot path escapes snapshot root")
        tmp_abs = os.path.normcase(
            os.path.abspath(
                os.path.join(root_real, f".{scope_id}.p5s.{os.getpid()}.{uuid.uuid4().hex}.tmp")
            )
        )
        if not tmp_abs.startswith(root_pfx):
            raise ValueError("p5 snapshot temp path escapes snapshot root")
        real_tmp = os.path.normcase(os.path.realpath(tmp_abs))
        if not real_tmp.startswith(root_pfx):
            raise ValueError("p5 snapshot temp path escapes snapshot root")
        flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_BINARY", 0)
        )
        fd: int | None = None
        try:
            fd = os.open(real_tmp, flags, 0o600)
            view = memoryview(raw)
            written = 0
            while written < len(view):
                n = os.write(fd, view[written:])
                if n <= 0:
                    raise OSError("short write to p5 snapshot temp file")
                written += n
            os.fsync(fd)
            os.close(fd)
            fd = None
            real_tmp = os.path.normcase(os.path.realpath(tmp_abs))
            if not real_tmp.startswith(root_pfx):
                raise ValueError("p5 snapshot temp path escapes snapshot root")
            prepare_private_file(real_tmp, create=False)
            if not target_abs.startswith(root_pfx):
                raise ValueError("p5 snapshot path escapes snapshot root")
            if not self._lstat_is_safe_file(target_abs):
                raise OSError("refusing to overwrite linked or reparse-point p5 snapshot")
            real_p = os.path.normcase(os.path.realpath(target_abs))
            if not real_p.startswith(root_pfx):
                raise ValueError("p5 snapshot path escapes snapshot root")
            os.replace(real_tmp, real_p)
            prepare_private_file(real_p, create=False)
            return True
        except BaseException:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                chk_tmp = os.path.normcase(os.path.realpath(tmp_abs))
                if chk_tmp.startswith(root_pfx):
                    os.unlink(chk_tmp)
            except OSError:
                pass
            raise


__all__ = [
    "DEFAULT_FILENAME",
    "MAX_COMPACT_STORE_BYTES",
    "MAX_P5_SNAPSHOT_BYTES",
    "MAX_STORE_BYTES",
    "P5_SNAPSHOT_DIRNAME",
    "JsonNextPromptStore",
]
