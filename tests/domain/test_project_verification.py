"""Verification statuses and per-kind meaning (design section 8.1, 5.2)."""

from __future__ import annotations

import pytest

from sonder_runtime.domain.projects import verification as V

PASS = V.CheckStatus.PASS
FAIL = V.CheckStatus.FAIL
SKIP = V.CheckStatus.SKIP
INC = V.CheckStatus.INCONCLUSIVE
S = V.SmokeOutcome


def chk(status, name="c"):
    return V.CheckResult(name=name, status=status)


def test_enum_values_are_the_wire_strings() -> None:
    assert [s.value for s in V.VerificationStatus] == ["unverified", "checked", "verified", "partial", "failed"]
    assert [s.value for s in V.CheckStatus] == ["pass", "fail", "skip", "inconclusive"]
    assert {v.value for v in V.Verifier} == {
        "server-static",
        "pc-run",
        "browser-smoke-host",
        "browser-click-smoke",
        "client-run",
        "forge",
    }


@pytest.mark.parametrize(
    ("static", "smoke", "expected"),
    [
        ([PASS], S.NOT_RUN, "checked"),
        ([], S.NOT_RUN, "checked"),
        ([PASS, INC, SKIP], S.NOT_RUN, "checked"),
        ([PASS], S.OK, "verified"),
        ([PASS, INC], S.OK, "verified"),
        ([PASS, FAIL], S.OK, "failed"),
        ([PASS], S.ERRORS, "failed"),
        ([FAIL], S.NOT_RUN, "failed"),
    ],
)
def test_browser_status(static, smoke, expected) -> None:
    for store in ("folder", "account", "client"):
        got = V.derive_status("browser", store=store, static_checks=[chk(s) for s in static], smoke=smoke)
        assert got.value == expected, (store, static, smoke)


@pytest.mark.parametrize("kind", ["console", "desktop"])
@pytest.mark.parametrize(
    ("static", "build", "smoke", "expected"),
    [
        ([PASS], [PASS], S.OK, "verified"),
        ([], [], S.OK, "verified"),
        ([PASS, INC], [PASS, SKIP], S.OK, "verified"),
        ([PASS], [PASS], S.NOT_CONFIGURED, "partial"),
        ([PASS], [PASS], S.MARKER_MISSING, "partial"),
        ([PASS], [PASS], S.FRAME_INVALID, "partial"),
        ([PASS], [PASS], S.ERRORS, "failed"),
        ([PASS], [FAIL], S.OK, "failed"),
        ([FAIL], [PASS], S.OK, "failed"),
        ([PASS], [PASS], S.NOT_RUN, "checked"),
        ([PASS], [PASS, INC], S.OK, "partial"),
    ],
)
def test_run_capable_stores_status(kind, static, build, smoke, expected) -> None:
    for store in ("folder", "client"):
        got = V.derive_status(
            kind,
            store=store,
            static_checks=[chk(s) for s in static],
            build_checks=[chk(s) for s in build],
            smoke=smoke,
        )
        assert got.value == expected, (kind, store, static, build, smoke)


@pytest.mark.parametrize("kind", ["console", "desktop"])
def test_hosted_non_browser_is_static_only(kind) -> None:
    ok = V.derive_status(kind, store="account", static_checks=[chk(PASS)], build_checks=[chk(PASS)], smoke=S.OK)
    assert ok is V.VerificationStatus.CHECKED  # never verified without running
    bad = V.derive_status(kind, store="account", static_checks=[chk(FAIL)], smoke=S.OK)
    assert bad is V.VerificationStatus.FAILED
    # build and smoke inputs from an account store are ignored, not trusted
    assert (
        V.derive_status(kind, store="account", static_checks=[chk(PASS)], build_checks=[chk(FAIL)])
        is V.VerificationStatus.CHECKED
    )


def test_unknown_kind_or_store_raises() -> None:
    with pytest.raises(ValueError):
        V.derive_status("service", store="folder", static_checks=[])
    with pytest.raises(ValueError):
        V.derive_status("browser", store="cloud", static_checks=[])


def test_check_detail_is_clamped_to_2kb() -> None:
    assert len(V.CheckResult(name="x", status=PASS, detail="a" * 5000).detail.encode("utf-8")) <= 2048
    clamped = V.CheckResult(name="x", status=PASS, detail="é" * 5000).detail
    assert len(clamped.encode("utf-8")) <= 2048
    assert clamped.encode("utf-8").decode("utf-8") == clamped  # never cut mid-character
    assert V.CheckResult(name="x", status=PASS, detail="short").detail == "short"


def _rec(h, status, finished):
    return V.VerificationRecord(
        project_id="p_1",
        content_hash=h,
        status=status,
        verifier=V.Verifier.PC_RUN,
        checks=(),
        started=finished - 1,
        finished=finished,
        repaired_rounds=0,
    )


def test_record_selection_by_content_hash() -> None:
    records = [
        _rec("h1", V.VerificationStatus.VERIFIED, 10),
        _rec("h2", V.VerificationStatus.FAILED, 20),
        _rec("h1", V.VerificationStatus.PARTIAL, 30),
    ]
    assert V.select_record(records, "h1").finished == 30
    assert V.select_record(records, "h2").status is V.VerificationStatus.FAILED
    assert V.select_record(records, "nope") is None
    assert V.status_for(records, "nope") is V.VerificationStatus.UNVERIFIED
    assert V.status_for(records, "h2") is V.VerificationStatus.FAILED
    assert V.select_record(records, "") is None
    assert V.select_record([_rec("", V.VerificationStatus.VERIFIED, 1)], "") is None


def test_record_round_trips_and_rejects_bad_input() -> None:
    r = V.VerificationRecord(
        project_id="p_1",
        content_hash="h",
        status=V.VerificationStatus.VERIFIED,
        verifier=V.Verifier.BROWSER_CLICK_SMOKE,
        checks=(V.CheckResult(name="syntax", status=PASS, ms=3, detail="ok"),),
        started=1.0,
        finished=2.5,
        repaired_rounds=1,
    )
    d = r.to_dict()
    assert d["status"] == "verified" and d["verifier"] == "browser-click-smoke"
    assert d["checks"] == [{"name": "syntax", "status": "pass", "ms": 3, "detail": "ok"}]
    assert V.VerificationRecord.from_dict(d) == r
    with pytest.raises(ValueError):
        V.VerificationRecord.from_dict(dict(d, status="great"))
    with pytest.raises(ValueError):
        V.VerificationRecord.from_dict(dict(d, verifier="me"))
    with pytest.raises(ValueError):
        V.VerificationRecord.from_dict({"status": "verified"})
