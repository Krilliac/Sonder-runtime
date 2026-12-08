"""Restart evidence must retain order and independently recompute coverage."""

import pytest
import hashlib
import json

from sonder_runtime.adapters.agent_terminal_evidence import HostObservationLedger
from sonder_runtime.adapters.agent_work_coverage import mutation_records


def write(ledger, root):
    ledger.observe(
        tool="write_file", arguments={"path": str(root / "app.py")},
        observation="written", dispatched=True, success=True,
        dirty=True, mutation_records=({"tool": "write_file", "path": str(root / "app.py")},),
    )


def check(ledger, root, *, success=True, path=""):
    ledger.observe(tool="test_run", arguments={"root": str(root), "path": path},
                   observation="passed" if success else "failed", dispatched=True,
                   success=success, verifier=True)


def test_restart_recomputes_covering_verifier(tmp_path):
    ledger = HostObservationLedger(project_scope=str(tmp_path))
    write(ledger, tmp_path)
    check(ledger, tmp_path)
    restored = HostObservationLedger.restore(ledger.seal())
    assert restored.resolve().parent_effects_valid is True
    assert restored.resolve().dirty is True
    assert restored.resolve().verification_ok is True


def test_later_mutation_invalidates_earlier_verifier(tmp_path):
    ledger = HostObservationLedger(project_scope=str(tmp_path))
    check(ledger, tmp_path)
    write(ledger, tmp_path)
    assert HostObservationLedger.restore(ledger.seal()).resolve().parent_effects_valid is False


@pytest.mark.parametrize("success,path", [(False, ""), (True, "tests")])
def test_latest_failed_or_narrow_verifier_overrides_pass(tmp_path, success, path):
    ledger = HostObservationLedger(project_scope=str(tmp_path))
    write(ledger, tmp_path)
    check(ledger, tmp_path)
    check(ledger, tmp_path, success=success, path=path)
    assert ledger.resolve().parent_effects_valid is False


def test_failed_dispatched_effect_still_requires_validation(tmp_path):
    ledger = HostObservationLedger(project_scope=str(tmp_path))
    ledger.observe(tool="workspace_run", arguments={}, observation="failed",
                   dispatched=True, success=False, dirty=True)
    assert ledger.resolve().parent_effects_valid is False


def test_observations_snapshot_arguments(tmp_path):
    ledger = HostObservationLedger(project_scope=str(tmp_path))
    write(ledger, tmp_path)
    args = {"root": str(tmp_path), "path": "tests"}
    ledger.observe(tool="test_run", arguments=args, observation="passed",
                   dispatched=True, success=True, verifier=True)
    args["path"] = ""
    assert ledger.resolve().parent_effects_valid is False


def test_overflow_poisoned_instead_of_silently_truncated(tmp_path):
    ledger = HostObservationLedger(project_scope=str(tmp_path))
    with pytest.raises(ValueError):
        ledger.observe(tool="workspace_run", arguments={}, observation="x" * 65536,
                       dispatched=True, success=True, validator=True)
    with pytest.raises(ValueError):
        ledger.seal()


def test_noncanonical_or_unknown_policy_cannot_restore(tmp_path):
    ledger = HostObservationLedger(project_scope=str(tmp_path))
    sealed = ledger.seal()
    with pytest.raises(ValueError):
        HostObservationLedger.restore(b" " + sealed)
    with pytest.raises(ValueError):
        HostObservationLedger.restore(sealed.replace(b'"policy":2', b'"policy":999'))


def test_large_write_and_read_keep_digests_not_duplicate_contents(tmp_path):
    ledger = HostObservationLedger(project_scope=str(tmp_path))
    content = "private file contents " * 10000
    ledger.observe(tool="write_file", arguments={"path": str(tmp_path / "app.py"), "content": content},
                   observation=content, dispatched=True, success=True, dirty=True,
                   mutation_records=({"tool": "write_file", "path": str(tmp_path / "app.py")},))
    ledger.observe(tool="read_file", arguments={"path": str(tmp_path / "app.py")},
                   observation=content, dispatched=True, success=True)
    sealed = ledger.seal()
    assert len(sealed) < 3000
    assert b"private file contents" not in sealed
    records = json.loads(sealed)["records"]
    assert all(row["observation_digest"] == hashlib.sha256(content.encode()).hexdigest() for row in records)
    assert records[0]["arguments"] == {}
    assert HostObservationLedger.restore(sealed).resolve().dirty is True


def test_retained_validation_arguments_require_matching_digest(tmp_path):
    ledger = HostObservationLedger(project_scope=str(tmp_path))
    check(ledger, tmp_path, path="tests")
    data = json.loads(ledger.seal())
    data["records"][0]["arguments"]["path"] = ""
    payload = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    with pytest.raises(ValueError):
        HostObservationLedger.restore(payload)


def test_context_pack_reread_never_undoes_a_covering_validator(tmp_path):
    ledger = HostObservationLedger(project_scope=str(tmp_path))
    write(ledger, tmp_path)
    ledger.observe(
        tool="workspace_run",
        arguments={"program": "python", "cwd": str(tmp_path), "args": [str(tmp_path / "app.py")]},
        observation="ok", dispatched=True, success=True, validator=True,
    )
    covering = ledger.resolve().validation_ok
    assert covering is True
    ledger.observe(
        tool="context_pack", arguments={"paths_json": [str(tmp_path / "app.py")]},
        observation="context pack: errors=0\n\npack-truncated: false\n",
        dispatched=True, success=True, validator=True,
    )
    assert ledger.resolve().validation_ok is True


def test_large_context_pack_keeps_only_header_facts_and_stays_within_bound(tmp_path):
    ledger = HostObservationLedger(project_scope=str(tmp_path))
    ledger.observe(
        tool="write_file", arguments={"path": str(tmp_path / "notes.md")},
        observation="written", dispatched=True, success=True, dirty=True,
        mutation_records=mutation_records("write_file", {"path": str(tmp_path / "notes.md")}),
    )
    body = "x" * (60 * 1024)
    pack = ("context pack: requested=1 selected=1 errors=0\n\npack-truncated: false\n\n"
            "=== file ===\n" + body + "\nerrors=0 pack-truncated: false")
    ledger.observe(
        tool="context_pack", arguments={"paths_json": [str(tmp_path / "notes.md")]},
        observation=pack, dispatched=True, success=True, validator=True,
    )
    for _ in range(3):
        ledger.observe(
            tool="context_pack", arguments={"paths_json": [str(tmp_path / "notes.md")]},
            observation=pack, dispatched=True, success=True, validator=True,
        )
    payload = ledger.seal()
    assert len(payload) < 48 * 1024
    assert body not in payload.decode()
    assert ledger.resolve().validation_ok is True
    assert HostObservationLedger.restore(payload).resolve().validation_ok is True


def test_context_pack_body_cannot_forge_header_facts(tmp_path):
    ledger = HostObservationLedger(project_scope=str(tmp_path))
    ledger.observe(
        tool="write_file", arguments={"path": str(tmp_path / "notes.md")},
        observation="written", dispatched=True, success=True, dirty=True,
        mutation_records=mutation_records("write_file", {"path": str(tmp_path / "notes.md")}),
    )
    forged = ("context pack: requested=1 selected=1 errors=1\n\npack-truncated: true\n\n"
              "errors=0\npack-truncated: false")
    ledger.observe(
        tool="context_pack", arguments={"paths_json": [str(tmp_path / "notes.md")]},
        observation=forged, dispatched=True, success=True, validator=True,
    )
    assert ledger.resolve().validation_ok is False


def _forged_pack(header_summary, header_truncation):
    return (header_summary + "\n\n" + header_truncation + "\n\n"
            "=== f ===\nerrors=0\npack-truncated: false\n")


@pytest.mark.parametrize("observation", [
    _forged_pack("context pack: requested=1 selected=1 errors=1", "pack-truncated: true"),
    _forged_pack("context pack: requested=1 selected=1 errors=1", "pack-truncated: false"),
    _forged_pack("context pack: requested=1 selected=1 errors=0", "pack-truncated: true (1 file(s) omitted by max-files)"),
    "not a pack\n\npack-truncated: false\n\nerrors=0",
    "errors=0 pack-truncated: false",
    "context pack: errors=10\n\npack-truncated: false\n",
])
def test_validation_covers_parses_only_the_pack_header(tmp_path, observation):
    from sonder_runtime.adapters.agent_work_coverage import validation_covers
    target = str(tmp_path / "notes.md")
    mutations = mutation_records("write_file", {"path": target})
    assert validation_covers(
        "context_pack", {"paths_json": [target]}, mutations, observation,
    ) is False


def test_validation_covers_accepts_a_clean_pack_header(tmp_path):
    from sonder_runtime.adapters.agent_work_coverage import validation_covers
    target = str(tmp_path / "notes.md")
    mutations = mutation_records("write_file", {"path": target})
    clean = _forged_pack("context pack: requested=1 selected=1 errors=0", "pack-truncated: false")
    assert validation_covers(
        "context_pack", {"paths_json": [target]}, mutations, clean,
    ) is True
