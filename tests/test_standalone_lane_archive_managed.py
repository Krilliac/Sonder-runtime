"""retrieve_archive and per-action key checks on the managed standalone path."""
import pytest

from sonder_runtime.interfaces.standalone_agent_lanes import (
    controller_scope,
    managed_controller_factory_scope,
)
from tests.test_delegated_verification import lanes
from tests.test_interactive_agent_lanes import (
    _drive_replies,
    _scoped_read_tool,
    _tool_results,
)
from tests.test_managed_standalone_session import setup
from tests.test_standalone_lane_archive_parity import _advertised_actions

__all__ = ["lanes"]


@pytest.fixture
def managed(lanes):
    sessions = []

    def factory(controller, application):
        session, _, _, _ = setup(lanes, controller)
        sessions.append(session)
        return session

    with managed_controller_factory_scope(factory):
        with controller_scope(lambda: object()) as controller:
            yield controller
    for session in sessions:
        session.close()


def run(controller, action, **payload):
    return controller.execute({"action": action, "payload": payload})


def _archived_lane(lanes, controller, output="m" * 200_000, command="archive-lane"):
    service, _, model, root, _, _ = lanes
    _scoped_read_tool(service, output)
    model.requests = []
    (root / command).mkdir()
    lane_id = run(
        controller, "spawn", command_id=command, task="read",
        workspace_root=str(root / command),
    )["lane"]["id"]
    _drive_replies(model, ['{"tool":"read_file","arguments":{"path":"big.txt"}}', "Done"])
    service.run_pending(lane_id, controller._context)
    envelope = _tool_results(service, lane_id)[0]["payload"]["output"]
    return lane_id, envelope["archive_id"]


def test_managed_controller_retrieves_archived_payload(lanes, managed):
    output = "m" * 200_000
    lane_id, archive_id = _archived_lane(lanes, managed, output)
    assert managed._managed_session is not None
    recovered = run(managed, "retrieve_archive", lane_id=lane_id, archive_id=archive_id)
    assert recovered["payload"] == output


def test_managed_retrieve_archive_refuses_another_parents_lane(lanes, managed):
    service, _, model, root, context, _ = lanes
    _, _ = _archived_lane(lanes, managed)
    (root / "foreign").mkdir()
    foreign = service.spawn(
        command_id="foreign", parent_session_id="someone-else", task="other",
        workspace_root=str(root / "foreign"), context=context,
    )["lane"]["id"]
    _scoped_read_tool(service, "f" * 200_000)
    model.requests = []
    _drive_replies(model, ['{"tool":"read_file","arguments":{"path":"big.txt"}}', "Done"])
    service.run_pending(foreign, context)
    archive_id = _tool_results(service, foreign)[0]["payload"]["output"]["archive_id"]
    with pytest.raises(PermissionError, match="another parent"):
        run(managed, "retrieve_archive", lane_id=foreign, archive_id=archive_id)


def test_managed_retrieve_archive_refuses_sibling_archive(lanes, managed):
    _, archive_id = _archived_lane(lanes, managed)
    root = lanes[3]
    (root / "second").mkdir()
    other = run(
        managed, "spawn", command_id="second", task="other",
        workspace_root=str(root / "second"),
    )["lane"]["id"]
    with pytest.raises(ValueError, match="archive reference is unavailable"):
        run(managed, "retrieve_archive", lane_id=other, archive_id=archive_id)


@pytest.mark.parametrize(
    "action,payload",
    [
        ("retrieve_archive", {"lane_id": "x", "archive_id": "a", "extra": 1}),
        ("list", {"bogus": 1}),
        ("inspect", {"lane_id": "x", "bogus": 1}),
    ],
)
def test_managed_path_rejects_unexpected_keys(lanes, managed, action, payload):
    with pytest.raises(ValueError, match="unexpected argument"):
        run(managed, action, **payload)


@pytest.mark.parametrize("action", _advertised_actions())
def test_managed_controller_accepts_every_advertised_action(lanes, managed, action):
    try:
        run(managed, action)
    except Exception as exc:
        assert "unknown host lane command" not in str(exc)
        assert "unknown standalone lane action" not in str(exc)
