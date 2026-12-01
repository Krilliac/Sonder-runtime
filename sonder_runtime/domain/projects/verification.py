"""Verification states and what they mean per kind and store (design 2026-11-30 sections 5.2, 8.1).

* ``unverified`` - no record for the project's current content hash.
* ``checked`` - static checks passed (and nothing run, or only an inconclusive run).
* ``verified`` - built and ran headless without reported errors (the badge wording is literal and
  never says "works"): browser kind after a smoke without reported errors; console/desktop after
  offline build steps exit 0 and the smoke run printed the expected marker.
* ``partial`` - ran, but without the full evidence (no smoke configuration, marker missing, frame
  invalid, or an inconclusive build step).
* ``failed`` - a check, build step or smoke run failed.

:func:`derive_status` is the single definition of those rules. Records are keyed by
``(project_id, content_hash)``; :func:`select_record` returns the newest one for the current hash.

Pure stdlib; no I/O.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from typing import Any

from sonder_runtime.domain.projects.manifest import KINDS

MAX_CHECK_DETAIL_BYTES = 2048
STORES: tuple[str, ...] = ("folder", "account", "client")


class VerificationStatus(str, Enum):
    UNVERIFIED = "unverified"
    CHECKED = "checked"
    VERIFIED = "verified"
    PARTIAL = "partial"
    FAILED = "failed"


class CheckStatus(str, Enum):
    PASS = "pass"
    FAIL = "fail"
    SKIP = "skip"
    INCONCLUSIVE = "inconclusive"


class Verifier(str, Enum):
    SERVER_STATIC = "server-static"
    PC_RUN = "pc-run"
    BROWSER_SMOKE_HOST = "browser-smoke-host"
    BROWSER_CLICK_SMOKE = "browser-click-smoke"
    CLIENT_RUN = "client-run"
    FORGE = "forge"


class SmokeOutcome(str, Enum):
    """What the smoke run (host, client, or the user's browser) reported."""

    NOT_RUN = "not_run"
    NOT_CONFIGURED = "not_configured"
    MARKER_MISSING = "marker_missing"
    FRAME_INVALID = "frame_invalid"
    OK = "ok"
    ERRORS = "errors"


def _clamp_detail(detail: str) -> str:
    raw = detail.encode("utf-8")
    if len(raw) <= MAX_CHECK_DETAIL_BYTES:
        return detail
    return raw[:MAX_CHECK_DETAIL_BYTES].decode("utf-8", "ignore")


@dataclass(frozen=True)
class CheckResult:
    """One check outcome. ``detail`` is clamped to 2 KB on a character boundary."""

    name: str
    status: CheckStatus
    ms: int = 0
    detail: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "detail", _clamp_detail(self.detail))

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "status": self.status.value, "ms": self.ms, "detail": self.detail}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CheckResult:
        try:
            return cls(
                name=str(data["name"]),
                status=CheckStatus(data["status"]),
                ms=int(data.get("ms", 0)),
                detail=str(data.get("detail", "")),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"invalid check record: {exc}") from exc


@dataclass(frozen=True)
class VerificationRecord:
    project_id: str
    content_hash: str
    status: VerificationStatus
    verifier: Verifier
    checks: tuple[CheckResult, ...]
    started: float
    finished: float
    repaired_rounds: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "content_hash": self.content_hash,
            "status": self.status.value,
            "verifier": self.verifier.value,
            "checks": [c.to_dict() for c in self.checks],
            "started": self.started,
            "finished": self.finished,
            "repaired_rounds": self.repaired_rounds,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> VerificationRecord:
        """Rebuild a record from stored JSON. Raises ``ValueError`` for anything malformed."""
        try:
            return cls(
                project_id=str(data["project_id"]),
                content_hash=str(data["content_hash"]),
                status=VerificationStatus(data["status"]),
                verifier=Verifier(data["verifier"]),
                checks=tuple(CheckResult.from_dict(c) for c in data.get("checks", ())),
                started=float(data["started"]),
                finished=float(data["finished"]),
                repaired_rounds=int(data.get("repaired_rounds", 0)),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"invalid verification record: {exc}") from exc


def _any(checks: Iterable[CheckResult], status: CheckStatus) -> bool:
    return any(c.status is status for c in checks)


def derive_status(
    kind: str,
    *,
    store: str,
    static_checks: Sequence[CheckResult],
    build_checks: Sequence[CheckResult] = (),
    smoke: SmokeOutcome = SmokeOutcome.NOT_RUN,
) -> VerificationStatus:
    """Status for one verification run. ``store`` is ``folder``, ``account`` or ``client``.

    A hosted account store never runs non-browser projects, so for those only the static checks
    count and the result is at most ``checked``; ``build_checks`` and ``smoke`` are ignored.
    Inconclusive or skipped static checks never fail a project and never block ``verified``.
    """
    if kind not in KINDS:
        raise ValueError(f"unknown project kind: {kind!r}")
    if store not in STORES:
        raise ValueError(f"unknown store: {store!r}")
    static_failed = _any(static_checks, CheckStatus.FAIL)

    if kind == "browser":
        if static_failed or smoke is SmokeOutcome.ERRORS:
            return VerificationStatus.FAILED
        return VerificationStatus.VERIFIED if smoke is SmokeOutcome.OK else VerificationStatus.CHECKED

    if store == "account":
        return VerificationStatus.FAILED if static_failed else VerificationStatus.CHECKED
    if static_failed or _any(build_checks, CheckStatus.FAIL) or smoke is SmokeOutcome.ERRORS:
        return VerificationStatus.FAILED
    if smoke is SmokeOutcome.NOT_RUN:
        return VerificationStatus.CHECKED
    if smoke is SmokeOutcome.OK and not _any(build_checks, CheckStatus.INCONCLUSIVE):
        return VerificationStatus.VERIFIED
    return VerificationStatus.PARTIAL


def select_record(records: Iterable[VerificationRecord], content_hash: str) -> VerificationRecord | None:
    """Newest record whose ``content_hash`` equals ``content_hash``; ``None`` if none (or hash empty)."""
    if not content_hash:
        return None
    best: VerificationRecord | None = None
    for rec in records:
        if rec.content_hash == content_hash and (best is None or rec.finished >= best.finished):
            best = rec
    return best


def status_for(records: Iterable[VerificationRecord], content_hash: str) -> VerificationStatus:
    """Status shown for the current hash: the matching record's status, else ``unverified``."""
    rec = select_record(records, content_hash)
    return rec.status if rec is not None else VerificationStatus.UNVERIFIED
