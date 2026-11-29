"""ReDoS bounds for regex_lab and schema_validate on non-wildcard repeat chains.

The static hazard check only flagged ``.``/negated-class repeats, so a chain of
overlapping unbounded repeats such as ``\\w*\\w*\\w*\\w*\\w*!`` was handed to
``re`` in-process with up to 32k characters and no deadline, pinning the GIL.
Python's ``re`` cannot be interrupted from a thread, so every call that can
reach the catastrophic path runs in a child interpreter here: a regression
shows up as a failed wall-clock assertion instead of hanging the whole suite.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from sonder_runtime.adapters.inspection import regex_lab as rl_mod

# Generous: a working fix (static block or killable worker deadline) answers in
# well under a few seconds; the unfixed quintic pattern on 30k chars runs for
# hours.
CHILD_BUDGET_SECONDS = 25
CATASTROPHIC = r"\w*\w*\w*\w*\w*!"
LONG_INPUT_CHARS = 30_000


def _child_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(p for p in sys.path if p)
    if extra:
        env.update(extra)
    return env


def _run_child(source: str, extra_env: dict[str, str] | None = None) -> dict:
    """Run ``source`` (which prints one JSON document) under a hard wall clock."""
    try:
        proc = subprocess.run(
            [sys.executable, "-c", textwrap.dedent(source)],
            capture_output=True,
            text=True,
            timeout=CHILD_BUDGET_SECONDS,
            env=_child_env(extra_env),
        )
    except subprocess.TimeoutExpired:
        pytest.fail(
            "call did not return within %ds: unbounded in-process regex execution"
            % CHILD_BUDGET_SECONDS
        )
    assert proc.returncode == 0, proc.stderr[-2000:]
    return json.loads(proc.stdout.strip().splitlines()[-1])


# --- static hazard detection -------------------------------------------------


@pytest.mark.parametrize("pattern", [
    r"\w*\w*\w*\w*\w*!",
    r"a*a*a*a*a*!",
    r"[a-z]*[a-z]*[a-z]*!",
    r"\d+\d+\d+\d+!",
    r"\w+\w+\w+!",
    r"\s*\s*\s*\s*$",
    r"\w*\d*\w*\d*\w*!",
])
def test_detect_flags_adjacent_overlapping_unbounded_repeats(pattern):
    hazards = rl_mod.detect_redos_hazards(pattern)
    assert hazards, f"{pattern!r} has no hazard report"
    assert any(h["severity"] == "high" for h in hazards), hazards


@pytest.mark.parametrize("pattern", [
    r"\d+\.\d+",
    r"[a-z]+@[a-z]+\.com",
    r"\w+\s+\w+",
    r"^\s*\w+\s*=\s*\d+$",
    r"a*b*c*d*e*",
])
def test_detect_does_not_flag_disjoint_or_separated_repeats(pattern):
    hazards = rl_mod.detect_redos_hazards(pattern)
    assert not any(h["severity"] == "high" for h in hazards), hazards


# --- regex_lab: catastrophic input returns promptly -------------------------


def test_regex_lab_quintic_chain_on_30k_input_is_blocked_quickly():
    out = _run_child(f"""
        import json
        from sonder_runtime.adapters.inspection.regex_lab import regex_lab
        res = regex_lab({CATASTROPHIC!r}, text="a" * {LONG_INPUT_CHARS})
        print(json.dumps(res))
    """)
    assert out["ok"] is True
    entry = out["text_result"]
    assert entry["execution_blocked"] is True
    assert entry["matched"] is False
    assert entry.get("blocked_reason")


def test_regex_lab_deadline_applies_even_when_static_check_misses_pattern():
    """Defence in depth: with the hazard analyzer disabled the run itself is bounded."""
    out = _run_child(f"""
        import json
        from sonder_runtime.adapters.inspection import regex_lab as rl
        rl._analyze_redos = lambda pattern, flag_bits=0: []
        res = rl.regex_lab({CATASTROPHIC!r}, text="a" * {LONG_INPUT_CHARS})
        print(json.dumps(res))
    """)
    assert out["ok"] is True
    entry = out["text_result"]
    assert entry["execution_blocked"] is True
    assert entry["matched"] is False
    assert entry.get("blocked_reason")


def test_regex_lab_benign_pattern_on_30k_input_still_runs():
    res = rl_mod.regex_lab(r"\w+!", text="a" * (LONG_INPUT_CHARS - 1) + "!")
    entry = res["text_result"]
    assert not entry.get("execution_blocked")
    assert entry["matched"] is True
    assert entry["matches"][0]["span"] == [0, LONG_INPUT_CHARS]


# --- regex_lab: blocked execution must not satisfy assertions ---------------


def test_regex_lab_blocked_run_does_not_pass_should_not_match():
    res = rl_mod.regex_lab(r"(a+)+$", should_not_match=["b", "c"])
    assert res["ok"] is True
    assert res["assertions_passed"] is not True


def test_regex_lab_blocked_run_with_mixed_assertions_does_not_pass():
    res = rl_mod.regex_lab(r"(a+)+$", should_match=["aaa"], should_not_match=["b"])
    assert res["assertions_passed"] is not True


def test_regex_lab_blocked_run_assertions_report_the_block():
    res = rl_mod.regex_lab(r"(a+)+$", should_not_match=["b"])
    failures = res.get("assertion_failures") or []
    assert failures, "blocked assertion must be reported, not silently dropped"
    assert any("block" in json.dumps(f).lower() for f in failures), failures


def test_regex_lab_timed_out_run_does_not_pass_should_not_match():
    out = _run_child(f"""
        import json
        from sonder_runtime.adapters.inspection import regex_lab as rl
        rl._analyze_redos = lambda pattern, flag_bits=0: []
        res = rl.regex_lab({CATASTROPHIC!r}, should_not_match=["a" * {LONG_INPUT_CHARS}])
        print(json.dumps(res))
    """)
    assert out["ok"] is True
    assert out["assertions_passed"] is not True


def test_regex_lab_unblocked_assertions_still_pass_and_fail_correctly():
    ok = rl_mod.regex_lab(r"^\d+$", should_match=["123"], should_not_match=["abc"])
    assert ok["assertions_passed"] is True
    assert ok["assertion_failures"] == []
    bad = rl_mod.regex_lab(r"^\d+$", should_match=["abc"], should_not_match=["123"])
    assert bad["assertions_passed"] is False
    assert len(bad["assertion_failures"]) == 2


# --- schema_validate: pattern keyword ---------------------------------------


def _schema_child(tmp_path: Path, pattern: str, value: str, *, disable_static: bool = False) -> dict:
    data_file = tmp_path / "payload.json"
    data_file.write_text(json.dumps(value), encoding="utf-8")
    schema = json.dumps({"type": "string", "pattern": pattern})
    patch = (
        "sv.detect_redos_hazards = lambda pattern, flag_bits=0: []" if disable_static else "pass"
    )
    return _run_child(
        f"""
        import json
        from sonder_runtime.adapters.inspection import schema_validate as sv
        {patch}
        try:
            res = sv.validate_schema({str(data_file)!r}, schema_json={schema!r})
            print(json.dumps({{"raised": False, "valid": res["valid"], "errors": res["errors"]}}))
        except sv.SchemaValidateError as exc:
            print(json.dumps({{"raised": True, "message": str(exc)}}))
        """,
        {"SONDER_FILE_ROOTS": str(tmp_path)},
    )


def test_schema_validate_quintic_pattern_on_30k_string_is_rejected_quickly(tmp_path):
    out = _schema_child(tmp_path, CATASTROPHIC, "a" * LONG_INPUT_CHARS)
    assert out["raised"] is True, out
    message = out["message"].lower()
    assert "redos" in message or "time" in message, out


def test_schema_validate_pattern_deadline_applies_when_static_check_misses(tmp_path):
    out = _schema_child(tmp_path, CATASTROPHIC, "a" * LONG_INPUT_CHARS, disable_static=True)
    # A timed-out match is an error or a failed validation, never a pass.
    assert out["raised"] is True or out["valid"] is False, out


def test_schema_validate_benign_pattern_still_validates(tmp_path):
    out = _schema_child(tmp_path, r"^\w+!$", "abc!")
    assert out == {"raised": False, "valid": True, "errors": []}
    out = _schema_child(tmp_path, r"^\w+!$", "abc")
    assert out["raised"] is False and out["valid"] is False


# --- schema_validate: one time budget per call ------------------------------

# Rated medium (not refused), so each match runs. Matching is cubic in the
# length here: on 600 chars one match takes roughly 0.1-0.5s (machine and load
# dependent), safely under the 2s per-match limit, so only a per-call budget
# stops it; without one the total grows with the number of records / array
# items (2,000 x 0.1s is already far past the budget and the child timeout).
NEAR_LIMIT_PATTERN = r"\w*\w*!"
NEAR_LIMIT_VALUE = "a" * 600
NEAR_LIMIT_COUNT = 2_000
# Wrapped in ``not`` so each failed match is a pass of the outer schema: no
# validation error is recorded, so MAX_ERRORS never ends the run early and
# every record / item pays for its match.
NEAR_LIMIT_SCHEMA = {"type": "string", "not": {"pattern": NEAR_LIMIT_PATTERN}}


def _schema_budget_child(
    tmp_path: Path,
    data_name: str,
    data_text: str,
    schema: dict,
    overrides: dict[str, float] | None = None,
) -> dict:
    """Run one ``validate_schema`` call in a child; ``overrides`` sets module limits first."""
    data_file = tmp_path / data_name
    data_file.write_text(data_text, encoding="utf-8")
    return _run_child(
        f"""
        import json, time
        from sonder_runtime.adapters.inspection import schema_validate as sv
        for name, value in {dict(overrides or {})!r}.items():
            setattr(sv, name, value)
        from sonder_runtime.adapters.inspection.regex_worker import RegexExecWorker
        RegexExecWorker().close()  # warm process start-up outside the timed call
        started = time.monotonic()
        try:
            res = sv.validate_schema({str(data_file)!r}, schema_json={json.dumps(schema)!r})
            out = {{"raised": False, "valid": res["valid"], "error_count": res["error_count"]}}
        except sv.SchemaValidateError as exc:
            out = {{"raised": True, "message": str(exc)}}
        out["elapsed"] = time.monotonic() - started
        out["budget"] = getattr(sv, "PATTERN_MATCH_BUDGET_SECONDS", None)
        print(json.dumps(out))
        """,
        {"SONDER_FILE_ROOTS": str(tmp_path)},
    )


def _assert_budget_stopped(out: dict) -> None:
    assert out["raised"] is True, out
    assert "regex time budget" in out["message"].lower(), out
    assert out["budget"] is not None, out
    # The whole call is bounded by one budget plus slack for worker start-up
    # and the in-process tree walk -- not by count x per-match limit.
    assert out["elapsed"] < out["budget"] + 12.0, out


def test_near_limit_pattern_is_rated_medium_not_refused():
    hazards = rl_mod.detect_redos_hazards(NEAR_LIMIT_PATTERN)
    assert hazards, hazards
    assert not any(h.get("severity") == "high" for h in hazards), hazards


def test_schema_validate_many_near_limit_jsonl_records_share_one_budget(tmp_path):
    data = "\n".join(json.dumps({"v": NEAR_LIMIT_VALUE}) for _ in range(NEAR_LIMIT_COUNT))
    schema = {"type": "object", "properties": {"v": NEAR_LIMIT_SCHEMA}}
    _assert_budget_stopped(_schema_budget_child(tmp_path, "records.jsonl", data, schema))


def test_schema_validate_many_near_limit_array_items_share_one_budget(tmp_path):
    data = json.dumps([NEAR_LIMIT_VALUE] * NEAR_LIMIT_COUNT)
    schema = {"type": "array", "items": NEAR_LIMIT_SCHEMA}
    _assert_budget_stopped(_schema_budget_child(tmp_path, "items.json", data, schema))


def test_schema_validate_many_benign_records_fit_the_budget(tmp_path):
    data = "\n".join(
        json.dumps({"id": f"rec_{i}", "tag": f"t{i % 7}!"}) for i in range(5_000)
    )
    schema = {
        "type": "object",
        "properties": {
            "id": {"type": "string", "pattern": r"^rec_\d+$"},
            "tag": {"type": "string", "pattern": r"^t\d!$"},
        },
    }
    out = _schema_budget_child(tmp_path, "benign.jsonl", data, schema)
    assert out["raised"] is False and out["valid"] is True and out["error_count"] == 0, out


# Cheap, unhazarded patterns: each match is microseconds of regex work and one
# worker pipe round trip (measured 0.05-0.3ms, load dependent), so 3,000
# records x 3 fields spend roughly 0.5-3s of wall clock almost entirely on
# round trips and only milliseconds on regex work.
BENIGN_RECORDS = 3_000
BENIGN_SCHEMA = {
    "type": "object",
    "properties": {
        "id": {"type": "string", "pattern": r"^rec_\d+$"},
        "tag": {"type": "string", "pattern": r"^t\d!$"},
        "email": {"type": "string", "pattern": r"^[a-z0-9]+@[a-z]+\.com$"},
    },
}


def _benign_records_text() -> str:
    return "\n".join(
        json.dumps({"id": f"rec_{i}", "tag": f"t{i % 7}!", "email": f"u{i}@ex.com"})
        for i in range(BENIGN_RECORDS)
    )


def test_schema_validate_round_trips_do_not_spend_the_regex_budget(tmp_path):
    # The budget counts regex execution, not pipe round trips: with it cut to
    # 0.25s, a benign file whose 9,000 matches take 0.5s or more of wall clock
    # (round trips) but only milliseconds of regex work must still validate.
    # (A wall-clock budget measured from the first match fails here -- and at
    # 10s it left the largest JSONL file, 10,000 records x 3 fields, which
    # took up to 9.8s on a loaded machine, with no headroom.)
    out = _schema_budget_child(
        tmp_path, "benign3.jsonl", _benign_records_text(), BENIGN_SCHEMA,
        {"PATTERN_MATCH_BUDGET_SECONDS": 0.25},
    )
    assert out["raised"] is False and out["valid"] is True and out["error_count"] == 0, out


def test_schema_validate_wall_clock_ceiling_bounds_many_cheap_matches(tmp_path):
    # What the regex budget does not count (one round trip per match, i.e.
    # sheer volume of pattern-checked values) is bounded by a separate
    # wall-clock ceiling on the matching phase. 0.05s is well under what 9,000
    # round trips take even on an idle machine.
    out = _schema_budget_child(
        tmp_path, "benign3w.jsonl", _benign_records_text(), BENIGN_SCHEMA,
        {"PATTERN_MATCH_WALL_SECONDS": 0.05},
    )
    assert out["raised"] is True, out
    assert "wall-clock" in out["message"].lower(), out
    assert out["elapsed"] < 0.05 + 12.0, out


def test_pattern_matcher_charges_each_match_its_worker_regex_time():
    # Every match must be charged the worker's own regex time. Measuring the
    # round trip that caps the charge with a coarse clock (time.monotonic
    # ticks every ~15.6ms on Windows) rounds most short matches down to a free
    # zero, so many short-but-slow matches would never spend the budget.
    # In-process is safe here: the regex itself only ever runs in the worker.
    from sonder_runtime.adapters.inspection import schema_validate as sv
    from sonder_runtime.adapters.inspection.regex_worker import RegexExecWorker

    matcher = sv._PatternMatcher()
    worker = RegexExecWorker()
    reported: list[float] = []
    real_execute = worker.execute

    def recording_execute(request, timeout):
        reply = real_execute(request, timeout)
        reported.append(reply["regex_seconds"])
        return reply

    worker.execute = recording_execute  # type: ignore[method-assign]
    matcher._worker = worker
    try:
        for i in range(300):
            assert matcher.search(r"^rec_\d+$", f"rec_{i}") is True
    finally:
        matcher.close()
    assert len(reported) == 300
    assert sum(reported) > 0
    assert matcher._regex_spent == pytest.approx(sum(reported), rel=1e-6)


# --- schema_validate: batched pattern matching --------------------------------

# One worker round trip per value took ~0.09ms, so a benign array of about 650K
# pattern-checked strings ran into the 60s wall ceiling. Measured on the
# development machine for 400K one-character strings against ^x$: 34.9s with
# one round trip per value, 2.7-4.8s batched, against 1.7-3.4s for walking the
# same array with no pattern at all. The bound is relative to that walk, so a
# slower (hosted) machine scales both sides: batched must stay within 6x the
# walk plus 5s, while per-value round trips cost ~20x the walk.
BATCH_VALUE_COUNT = 400_000
BATCH_WALK_FACTOR = 6.0
BATCH_WALK_SLACK_SECONDS = 5.0


def test_schema_validate_many_one_char_strings_are_batched(tmp_path):
    data_file = tmp_path / "many.json"
    data_file.write_text(json.dumps(["x"] * BATCH_VALUE_COUNT), encoding="utf-8")
    walk_schema = json.dumps({"type": "array", "items": {"type": "string", "minLength": 1}})
    pattern_schema = json.dumps({"type": "array", "items": {"type": "string", "pattern": "^x$"}})
    source = textwrap.dedent(f"""
        import json, time
        from sonder_runtime.adapters.inspection import schema_validate as sv
        out = {{}}
        for name, schema in (("walk", {walk_schema!r}), ("pattern", {pattern_schema!r})):
            started = time.monotonic()
            try:
                res = sv.validate_schema({str(data_file)!r}, schema_json=schema)
                out[name] = {{"valid": res["valid"], "error_count": res["error_count"]}}
            except sv.SchemaValidateError as exc:
                out[name] = {{"raised": str(exc)}}
            out[name + "_elapsed"] = time.monotonic() - started
        print(json.dumps(out))
    """)
    proc = subprocess.run(
        [sys.executable, "-c", source], capture_output=True, text=True, timeout=180,
        env=_child_env({"SONDER_FILE_ROOTS": str(tmp_path)}),
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out["pattern"] == {"valid": True, "error_count": 0}, out
    assert out["pattern_elapsed"] < BATCH_WALK_FACTOR * out["walk_elapsed"] + BATCH_WALK_SLACK_SECONDS, out


def test_schema_validate_batch_reports_non_matching_values(tmp_path):
    values = ["x"] * 5_000
    values[1] = "y"
    values[4_500] = "xx"
    out = _schema_child_items(tmp_path, values, "^x$")
    assert out["raised"] is False and out["valid"] is False, out
    assert [e["path"] for e in out["errors"]] == ["$[1]", "$[4500]"], out


def _schema_child_items(
    tmp_path: Path,
    values: list,
    pattern: str,
    *,
    disable_static: bool = False,
    schema_doc: dict | None = None,
) -> dict:
    data_file = tmp_path / "items.json"
    data_file.write_text(json.dumps(values), encoding="utf-8")
    schema = json.dumps(
        schema_doc if schema_doc is not None
        else {"type": "array", "items": {"type": "string", "pattern": pattern}}
    )
    patch = (
        "sv.detect_redos_hazards = lambda pattern, flag_bits=0: []" if disable_static else "pass"
    )
    return _run_child(
        f"""
        import json, time
        from sonder_runtime.adapters.inspection import schema_validate as sv
        {patch}
        from sonder_runtime.adapters.inspection.regex_worker import RegexExecWorker
        RegexExecWorker().close()  # warm process start-up outside the timed call
        started = time.monotonic()
        try:
            res = sv.validate_schema({str(data_file)!r}, schema_json={schema!r})
            out = {{"raised": False, "valid": res["valid"], "errors": res["errors"]}}
        except sv.SchemaValidateError as exc:
            out = {{"raised": True, "message": str(exc)}}
        out["elapsed"] = time.monotonic() - started
        print(json.dumps(out))
        """,
        {"SONDER_FILE_ROOTS": str(tmp_path)},
    )


def test_schema_validate_batch_with_one_catastrophic_value_stops_at_the_match_limit(tmp_path):
    # 40 cheap values around one catastrophic one: the batch must not hide it.
    # The per-match limit (2s) stops it, not the 3s regex budget, and the
    # message names the value.
    values = ["a!"] * 40
    values[17] = "a" * LONG_INPUT_CHARS
    out = _schema_child_items(tmp_path, values, CATASTROPHIC, disable_static=True)
    assert out["raised"] is True, out
    message = out["message"]
    assert "$[17]" in message, out
    assert "2.0s time limit" in message, out
    assert out["elapsed"] < 2.0 + 12.0, out


def test_regex_worker_batch_names_the_slow_text_and_the_per_match_limit():
    import time

    from sonder_runtime.adapters.inspection.regex_worker import RegexExecWorker, RegexTimeout

    with RegexExecWorker(track_progress=True) as worker:
        reply = worker.execute_batch(
            r"^\w+!$", 0, ["ab!", "ab", "c!", "!"], per_match_limit=2.0, timeout=10.0,
        )
        assert reply["results"] == [True, False, True, False]
        assert reply["regex_seconds"] >= 0
    with RegexExecWorker(track_progress=True) as worker:
        started = time.monotonic()
        with pytest.raises(RegexTimeout) as caught:
            worker.execute_batch(
                CATASTROPHIC, 0, ["a!", "a!", "a" * LONG_INPUT_CHARS, "a!"],
                per_match_limit=1.0, timeout=20.0,
            )
        elapsed = time.monotonic() - started
    assert caught.value.per_match is True and caught.value.index == 2
    assert elapsed < 1.0 + 12.0


class _TimingOutWorker:
    """Stands in for ``RegexExecWorker``: every request outlives its deadline."""

    def execute(self, request, timeout):
        from sonder_runtime.adapters.inspection.regex_worker import RegexTimeout

        raise RegexTimeout("stub")

    def execute_batch(self, pattern, flags, texts, *, per_match_limit, timeout):
        from sonder_runtime.adapters.inspection.regex_worker import RegexTimeout

        raise RegexTimeout("stub")

    def close(self):
        pass


def _matcher_with_timing_out_worker():
    from sonder_runtime.adapters.inspection import schema_validate as sv

    matcher = sv._PatternMatcher()
    matcher._worker = _TimingOutWorker()  # type: ignore[assignment]
    matcher._worker_tracked = True
    return sv, matcher


@pytest.mark.parametrize("batched", [False, True])
def test_pattern_matcher_budget_bound_timeout_reports_the_regex_budget(batched):
    sv, matcher = _matcher_with_timing_out_worker()
    matcher._regex_spent = sv.PATTERN_MATCH_BUDGET_SECONDS - 0.1  # < 2s left: "budget" bound
    with pytest.raises(sv.SchemaValidateError) as caught:
        if batched:
            matcher.prefetch("^x$", [("$[0]", "x"), ("$[1]", "x")])
        matcher.search("^x$", "x")
    message = str(caught.value).lower()
    assert "regex time budget" in message, message
    assert "wall-clock" not in message and "pattern-checked" not in message, message


@pytest.mark.parametrize("batched", [False, True])
def test_pattern_matcher_wall_bound_timeout_reports_the_wall_limit_not_volume(batched):
    import time

    sv, matcher = _matcher_with_timing_out_worker()
    matcher._wall_deadline = time.monotonic() + 0.5  # < 2s left: "wall" bound
    with pytest.raises(sv.SchemaValidateError) as caught:
        if batched:
            matcher.prefetch("^x$", [("$[0]", "x"), ("$[1]", "x")])
        matcher.search("^x$", "x")
    message = str(caught.value).lower()
    assert "wall-clock" in message and "still running" in message, message
    assert "too many" not in message and "regex time budget" not in message, message


def test_pattern_matcher_spent_wall_ceiling_before_a_match_reports_volume():
    import time

    sv, matcher = _matcher_with_timing_out_worker()
    matcher._wall_deadline = time.monotonic() - 1.0
    matcher._matches = 12
    with pytest.raises(sv.SchemaValidateError) as caught:
        matcher.search("^x$", "x")
    message = str(caught.value).lower()
    assert "wall-clock" in message and "after 12 matches" in message and "too many" in message, message


def test_pattern_matcher_prefetch_charges_the_batch_regex_time():
    from sonder_runtime.adapters.inspection import schema_validate as sv

    matcher = sv._PatternMatcher()
    try:
        entries = [(f"$[{i}]", f"rec_{i}") for i in range(500)] + [("$[500]", "nope")]
        matcher.prefetch(r"^rec_\d+$", entries)
        assert matcher._failure is None
        assert matcher._matches == 501
        assert 0 < matcher._regex_spent < sv.PATTERN_MATCH_BUDGET_SECONDS
        assert matcher.search(r"^rec_\d+$", "rec_7") is True
        assert matcher.search(r"^rec_\d+$", "nope") is False
        assert matcher._matches == 501  # both answered from the batch
    finally:
        matcher.close()


# --- schema_validate: batch path against a real worker -------------------------


def test_schema_validate_items_with_direct_pattern_stop_at_the_batch_deadline(tmp_path):
    # The ``not``-wrapped near-limit tests above never reach the batch path (the
    # items schema has no ``pattern`` of its own); here the items carry it.
    out = _schema_child_items(tmp_path, [NEAR_LIMIT_VALUE] * NEAR_LIMIT_COUNT, NEAR_LIMIT_PATTERN)
    assert out["raised"] is True, out
    assert "regex time budget" in out["message"].lower(), out
    assert out["elapsed"] < 3.0 + 12.0, out


# Matches (second alternative) but only after the first alternative has failed
# in cubic time: ~10-30ms per 200 characters, no validation error per value (so
# MAX_ERRORS never ends the run), and each 100-value window finishes inside its
# batch deadline, so only the budget charged across windows can stop the run.
SLOW_MATCH_PATTERN = r"^(?:\w*\w*\w*!|\w+)$"


def test_schema_validate_batch_charges_its_regex_time_across_windows(tmp_path):
    # Distinct values: an identical value is answered from the stored result of
    # its first occurrence and costs no further regex time.
    values = ["a" * 190 + f"{i:010d}" for i in range(2_000)]
    out = _schema_child_items(tmp_path, values, SLOW_MATCH_PATTERN, disable_static=True)
    assert out["raised"] is True, out
    assert "regex time budget" in out["message"].lower(), out
    assert out["elapsed"] < 3.0 + 12.0, out


def test_pattern_matcher_defers_a_failed_batch_and_keeps_earlier_answers():
    from sonder_runtime.adapters.inspection import schema_validate as sv

    original = sv.MAX_BATCH_CHARS
    sv.MAX_BATCH_CHARS = 50  # first batch: the five "a!" texts; second: the catastrophic one alone
    matcher = sv._PatternMatcher()
    try:
        entries = [(f"$[{i}]", "a!") for i in range(5)]
        entries.append(("$[5]", "a" * LONG_INPUT_CHARS))
        entries.append(("$[6]", "b!"))
        matcher.prefetch(CATASTROPHIC, entries)  # second batch fails; third never runs
        assert matcher._failure is not None
        matches_before = matcher._matches
        assert matches_before == 5
        # Earlier answers come from the first batch, without touching the worker.
        assert matcher.search(CATASTROPHIC, "a!") is True
        assert matcher._matches == matches_before
        with pytest.raises(sv.SchemaValidateError) as caught:
            matcher.search(CATASTROPHIC, "a" * LONG_INPUT_CHARS)
        assert "$[5]" in str(caught.value) and "2.0s time limit" in str(caught.value)
        with pytest.raises(sv.SchemaValidateError):
            matcher.search(CATASTROPHIC, "b!")  # never answered: the failure stays raised
    finally:
        sv.MAX_BATCH_CHARS = original
        matcher.close()


def test_pattern_matcher_only_maps_progress_once_a_batch_is_used():
    from sonder_runtime.adapters.inspection import schema_validate as sv

    matcher = sv._PatternMatcher()
    try:
        assert matcher.search(r"^x$", "x") is True
        assert matcher._worker is not None and matcher._worker._progress is None
        matcher.prefetch(r"^x$", [("$[0]", "x"), ("$[1]", "y")])
        assert matcher._worker is not None and matcher._worker._progress is not None
        assert matcher.search(r"^x$", "y") is False
        assert matcher._matches == 3
    finally:
        matcher.close()


def test_schema_validate_prefetch_does_not_run_values_past_the_error_cap(tmp_path):
    # ``not`` probes the items; 100 fast non-matching strings fill the probe's
    # error list, so the old loop never reached the 4096-character value that
    # takes minutes to match. Prefetching must not run it either.
    values = ["a"] * 100 + ["a" * 4096]
    schema_doc = {"type": "array", "not": {"items": {"type": "string", "pattern": NEAR_LIMIT_PATTERN}}}
    out = _schema_child_items(tmp_path, values, NEAR_LIMIT_PATTERN, schema_doc=schema_doc)
    assert out["raised"] is False and out["valid"] is True, out
    assert out["elapsed"] < 8.0, out


def test_regex_worker_child_stops_a_text_that_finishes_past_the_limit():
    import time

    from sonder_runtime.adapters.inspection.regex_worker import RegexExecWorker, RegexTimeout

    with RegexExecWorker(track_progress=True) as worker:
        # Blind the parent's progress watch so only the child's own check (made
        # after the text finishes) can report the slow text. 600 characters
        # take ~0.3s here, the limit is 0.05s, and "a!" takes microseconds.
        worker._progress_word = lambda: 0  # type: ignore[method-assign]
        started = time.monotonic()
        with pytest.raises(RegexTimeout) as caught:
            worker.execute_batch(
                r"\w*\w*!", 0, ["a!", "a!", "a" * 600, "a!"], per_match_limit=0.05, timeout=30.0,
            )
        elapsed = time.monotonic() - started
    assert caught.value.per_match is True and caught.value.index == 2
    assert elapsed < 10.0
