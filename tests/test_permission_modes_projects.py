"""Permission table for the multi-file projects tools and user actions (L4).

Classification only: nothing here makes a project tool callable. The table is
design section 7.1 (model tools), 7.2 (user actions) and 10.3 (Play joins
``EXECUTION_COMMANDS``). The names are checked against ``permission_modes``
alone, so another lane registering the tools elsewhere cannot break this file.
"""
from __future__ import annotations

import pytest

import permission_modes as pm

pytestmark = pytest.mark.unit

# Design 7.1: model tools and their PC class.
MODEL_TOOL_CLASSES = {
    "project_write": "mutation",
    "project_read": "safe",
    "project_list": "safe",
    "project_verify": "execution",
}

# Design 7.2 / 10.3: user-only actions (never a model tool, Q4).
USER_ACTION_CLASSES = {
    "project_play": "execution",
    "project_stop": "safe",
    "project_open": "safe",
    "project_download": "safe",
    "project_delete": "dangerous",
}

ALL_CLASSES = {**MODEL_TOOL_CLASSES, **USER_ACTION_CLASSES}


@pytest.fixture(autouse=True)
def no_rule_by_default(monkeypatch):
    monkeypatch.setattr(pm, "_rule_lookup", lambda tool_name: None)


@pytest.mark.parametrize("name,expected", sorted(ALL_CLASSES.items()))
def test_every_project_name_has_the_designed_class(name, expected):
    assert pm.risk_of(name) == expected


def test_no_project_name_is_unclassified():
    assert all(pm.risk_of(name) != pm.UNCLASSIFIED for name in ALL_CLASSES)


def test_model_tools_are_exactly_the_four_of_section_7_1():
    assert set(MODEL_TOOL_CLASSES) == {
        "project_write", "project_read", "project_list", "project_verify"}


def test_play_joins_execution_commands_and_grades_execution():
    assert "play" in pm.EXECUTION_COMMANDS
    assert "runwindow" in pm.EXECUTION_COMMANDS
    assert pm.risk_of("play") == "execution"
    assert pm.risk_of("/play") == "execution"


def test_execution_class_never_flows_below_auto():
    for name in ("project_verify", "project_play", "play"):
        assert pm.decide(name, mode=pm.PLAN, record=False).action == pm.DENY, name
        assert pm.decide(name, mode=pm.MANUAL, record=False).action == pm.ASK, name
        assert pm.decide(name, mode=pm.ACCEPT_EDITS, record=False).action == pm.ASK, name
        assert pm.decide(name, mode=pm.AUTO, record=False).action == pm.ALLOW, name


def test_write_flows_in_accept_edits_but_not_plan():
    decide = lambda mode: pm.decide("project_write", mode=mode, record=False).action
    assert decide(pm.PLAN) == pm.DENY
    assert decide(pm.MANUAL) == pm.ASK
    assert decide(pm.ACCEPT_EDITS) == pm.ALLOW


def test_reads_flow_in_every_mode():
    for name in ("project_read", "project_list", "project_stop",
                 "project_open", "project_download"):
        for mode in pm.MODES:
            assert pm.decide(name, mode=mode, record=False).action == pm.ALLOW, (name, mode)


def test_delete_asks_in_every_mode_but_bypass():
    for mode in (pm.MANUAL, pm.ACCEPT_EDITS, pm.AUTO):
        assert pm.decide("project_delete", mode=mode, record=False).action == pm.ASK
    assert pm.decide("project_delete", mode=pm.PLAN, record=False).action == pm.DENY


def test_unattended_callers_are_refused_for_effect_classes():
    for name in ("project_write", "project_verify", "project_play", "project_delete"):
        decision = pm.decide(name, mode=pm.MANUAL, interactive=False, record=False)
        assert decision.action != pm.ALLOW, name


def test_project_names_stay_out_of_the_legacy_execution_set():
    # EXECUTION_TOOLS is pinned to the legacy MCP registry, which has none of these.
    assert not set(ALL_CLASSES) & pm.EXECUTION_TOOLS
    assert not set(ALL_CLASSES) & pm.EXECUTION_COMMANDS


def test_play_stand_in_is_produced_by_the_branch_map():
    # EXECUTION_COMMANDS and the catalog's unregistered-branch map move together.
    import command_catalog

    assert command_catalog._UNREGISTERED_BRANCH_WORK.get("/play") == "play"
