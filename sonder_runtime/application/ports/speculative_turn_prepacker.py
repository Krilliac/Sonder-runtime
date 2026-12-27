"""Application port and pure value types for ``SpeculativeTurnPrepacker``.

Keeps the application and prediction layers completely free of Win32/OS/filesystem
details while sharing immutable authorization capabilities with the adapter.
"""
from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Protocol, Self

MAX_SELECTED_FILES = 256
MAX_FILE_BYTES = 64_000
MAX_TOTAL_BYTES = 1_000_000
MAX_ESTIMATED_TOKENS = 250_000

_NAME = re.compile(r"[A-Za-z0-9_][-A-Za-z0-9_.]{0,119}")
_PRIVATE = re.compile(
    r"(?:^|[-_.])(?:secrets?|credentials?|passwords?|tokens?|private|id_rsa|"
    r"id_ed25519|ssh|aws|env|netrc|key|pem|p12|pfx|kdbx)(?:[-_.]|$)|"
    r"^(?:con|prn|aux|nul|com[0-9]|lpt[0-9])(?:\.|$)",
    re.I,
)


class PackRefused(ValueError):
    """Fail closed. An invalidated snapshot needs explicit cold refresh."""


class CommitUncertain(RuntimeError):
    """Leaf replacement committed on disk, but cache refresh failed; reconcile host state."""


@dataclass(frozen=True, slots=True)
class PackScope:
    """Bounded principal/project/session/prefix identity tuple."""

    account: str
    project: str
    session: str
    prefix_identity: str

    def __post_init__(self) -> None:
        if any(
            type(v) is not str or not v.strip() or len(v) > 256
            for v in (self.account, self.project, self.session, self.prefix_identity)
        ):
            raise ValueError("incomplete scope")


@dataclass(frozen=True, slots=True, eq=False)
class Selection:
    """Intern this immutable authorization once. Identity is the O(1) capability."""

    names: tuple[str, ...] = field(repr=False)
    epoch: int

    def __post_init__(self) -> None:
        if (
            type(self.epoch) is not int
            or not 0 <= self.epoch < 2**63
            or type(self.names) is not tuple
            or not 1 <= len(self.names) <= MAX_SELECTED_FILES
            or any(
                type(n) is not str
                or not _NAME.fullmatch(n)
                or n.endswith(".")
                or _PRIVATE.search(n)
                for n in self.names
            )
            or len({n.casefold() for n in self.names}) != len(self.names)
        ):
            raise PackRefused("invalid selection")
        object.__setattr__(self, "names", tuple(sorted(self.names)))


@dataclass(frozen=True, slots=True, eq=False)
class RedactionPolicy:
    """Immutable redaction policy bound to a strictly monotonic epoch."""

    epoch: int
    redact: Callable[[str], str] = field(repr=False)
    forbidden: tuple[str, ...] = field(default=(), repr=False)

    def __post_init__(self) -> None:
        if (
            type(self.epoch) is not int
            or not 0 <= self.epoch < 2**63
            or not callable(self.redact)
            or type(self.forbidden) is not tuple
            or len(self.forbidden) > 128
            or any(type(v) is not str or not 1 <= len(v) <= 4096 for v in self.forbidden)
        ):
            raise ValueError("invalid policy")

    def clean(self, text: str) -> str:
        for value in sorted(self.forbidden, key=len, reverse=True):
            text = text.replace(value, "[REDACTED]")
        result = self.redact(text)
        if (
            type(result) is not str
            or "[REDACTION_FAILED]" in result
            or any(value in result for value in self.forbidden)
        ):
            raise PackRefused("redaction failed")
        return result


@dataclass(frozen=True, slots=True)
class PreparedPrefix:
    """Immutable block-segmented wire chunks and metadata published by a prepacker.

    Transports stream ``chunks`` directly without flattening; ``.wire`` joins
    them on demand for legacy consumers.
    """

    chunks: tuple[bytes, ...] = field(repr=False)
    wire_length: int
    prefix_sha256: str
    estimated_shared_tokens: int
    token_table: Mapping[str, int] = field(repr=False)
    revision: int
    content_tokens: int = 0

    @property
    def wire(self) -> bytes:
        return b"".join(self.chunks)


class SpeculativeTurnPrepackerPort(Protocol):
    """Port consumed by ``NextPromptKvPrefixHook`` without adapter coupling."""

    def __enter__(self) -> Self: ...

    def __exit__(self, *args: object) -> None: ...

    def close(self) -> None: ...

    def refresh(
        self, scope: PackScope, selection: Selection, policy: RedactionPolicy
    ) -> PreparedPrefix: ...

    def current_prefix(
        self, scope: PackScope, selection: Selection, policy: RedactionPolicy
    ) -> PreparedPrefix | None: ...

    def pack(
        self, scope: PackScope, selection: Selection, policy: RedactionPolicy
    ) -> PreparedPrefix: ...

    def begin(
        self,
        scope: PackScope,
        selection: Selection,
        policy: RedactionPolicy,
        tool: str,
        names: tuple[str, ...],
    ) -> None: ...

    def capture(
        self, scope: PackScope, policy: RedactionPolicy, name: str, fd: int, post_image: bytes
    ) -> None: ...

    def commit(self, scope: PackScope, policy: RedactionPolicy) -> PreparedPrefix: ...

    def abort(self, scope: PackScope) -> None: ...


class AtomicSingleLeafStagerPort(Protocol):
    """Opt-in sibling-replace single-leaf staging port (disabled by default in production).

    Implementations MUST validate authorization, UTF-8, NUL-freedom, byte bounds,
    and stable redaction BEFORE creating any sibling file, and replace only a
    single flat leaf inside the owned root without altering target metadata assumptions.
    """

    def atomic_single_leaf(
        self,
        scope: PackScope,
        selection: Selection,
        policy: RedactionPolicy,
        tool: str,
        name: str,
        post_image: bytes,
    ) -> PreparedPrefix: ...


__all__ = [
    "AtomicSingleLeafStagerPort",
    "CommitUncertain",
    "MAX_ESTIMATED_TOKENS",
    "MAX_FILE_BYTES",
    "MAX_SELECTED_FILES",
    "MAX_TOTAL_BYTES",
    "PackRefused",
    "PackScope",
    "PreparedPrefix",
    "RedactionPolicy",
    "Selection",
    "SpeculativeTurnPrepackerPort",
]
