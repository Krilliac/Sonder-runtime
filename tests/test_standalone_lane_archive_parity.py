"""Prompt-advertised lane actions must be accepted by every controller serving them."""
import re

import pytest

from sonder_runtime.application.server_core.agent_prompts import AGENT_TOOL_HELP
from sonder_runtime.interfaces import standalone_agent_lanes as lanes
from sonder_runtime.interfaces.agent_lane_entrypoint import ACTIONS as ENTRYPOINT_ACTIONS
from sonder_runtime.interfaces.agent_lanes import dispatch_agent_lane_tool
from tests.test_interactive_agent_lanes import (
    _drive_replies,
    _scoped_read_tool,
    _tool_results,
    env,
)
from tests.test_standalone_agent_lanes import app_for, call, spawn

__all__ = ["env"]


def _advertised_actions():
    match = re.search(r'- agent_lane: \{"action": "([^"]+)"', AGENT_TOOL_HELP)
    assert match, "agent_lane line missing from AGENT_TOOL_HELP"
    return tuple(match.group(1).split("|"))


def test_prompt_advertises_expected_actions():
    assert "retrieve_archive" in _advertised_actions()


@pytest.mark.parametrize("action", _advertised_actions())
def test_standalone_controller_accepts_every_advertised_action(env, action):
    with lanes.controller_scope(lambda: app_for(env)) as controller:
        try:
            controller.prepare({"action": action, "payload": {}})
        except ValueError as exc:
            assert "unknown standalone lane action" not in str(exc)


@pytest.mark.parametrize("action", _advertised_actions())
def test_service_dispatcher_accepts_every_advertised_action(env, action):
    service, _, _, _, context, _ = env
    try:
        dispatch_agent_lane_tool(
            service, action, {}, context, "parent", bound_parent_session_id="parent"
        )
    except (ValueError, PermissionError, KeyError, TypeError) as exc:
        assert "unknown agent lane action" not in str(exc)
    assert action in ENTRYPOINT_ACTIONS


def _archived_lane(env, controller, output="z" * 200_000):
    service, _, _, model, context, root = env
    _scoped_read_tool(service, output)
    lane_id = spawn(controller, root)["id"]
    _drive_replies(model, ['{"tool":"read_file","arguments":{"path":"big.txt"}}', "Done"])
    service.run_pending(lane_id, controller._context)
    envelope = _tool_results(service, lane_id)[0]["payload"]["output"]
    return lane_id, envelope["archive_id"]


def test_standalone_controller_retrieves_archived_payload(env):
    output = "z" * 200_000
    with lanes.controller_scope(lambda: app_for(env)) as controller:
        lane_id, archive_id = _archived_lane(env, controller, output)
        recovered = call(
            controller, "retrieve_archive", lane_id=lane_id, archive_id=archive_id
        )
    assert recovered["payload"] == output


def test_standalone_retrieve_archive_validates_arguments(env):
    with lanes.controller_scope(lambda: app_for(env)) as controller:
        lane_id, _ = _archived_lane(env, controller)
        with pytest.raises(ValueError, match="lane_id required"):
            call(controller, "retrieve_archive", archive_id="a")
        with pytest.raises(ValueError, match="archive_id"):
            call(controller, "retrieve_archive", lane_id=lane_id)
        with pytest.raises(ValueError, match="unexpected argument"):
            call(controller, "retrieve_archive", lane_id=lane_id, archive_id="a", x=1)


def test_lane_cannot_retrieve_another_parents_archive(env):
    service, _, _, model, context, root = env
    with lanes.controller_scope(lambda: app_for(env)) as controller:
        _scoped_read_tool(service, "q" * 200_000)
        (root / "foreign").mkdir()
        foreign = service.spawn(
            command_id="foreign", parent_session_id="someone-else", task="other",
            workspace_root=str(root / "foreign"), context=context,
        )["lane"]["id"]
        _drive_replies(model, ['{"tool":"read_file","arguments":{"path":"big.txt"}}', "Done"])
        service.run_pending(foreign, context)
        archive_id = _tool_results(service, foreign)[0]["payload"]["output"]["archive_id"]
        with pytest.raises(PermissionError):
            call(controller, "retrieve_archive", lane_id=foreign, archive_id=archive_id)


def test_lane_cannot_retrieve_sibling_lane_archive(env):
    service, _, _, model, context, root = env
    with lanes.controller_scope(lambda: app_for(env)) as controller:
        sibling, archive_id = _archived_lane(env, controller)
        (root / "child2").mkdir()
        other = call(
            controller, "spawn", command_id="spawn-2", task="other",
            workspace_root=str(root / "child2"),
        )["lane"]["id"]
        assert sibling != other
        with pytest.raises(ValueError, match="archive reference is unavailable"):
            call(controller, "retrieve_archive", lane_id=other, archive_id=archive_id)
