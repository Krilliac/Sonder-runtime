"""Proof tests for R32: ``repo_ranked_map`` MCP tool and ``editor-stdio`` CLI."""
from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
from uuid import uuid4

from sonder_runtime import __main__ as runtime_cli
from sonder_runtime.application.protocol.editor_interop import ProtocolEnvelope
from sonder_runtime.application.repository_intelligence import (
    RepositoryIntelligenceFacade,
)
from sonder_runtime.bootstrap.agent_help_tools import discover_agent_tool_registrars
from sonder_runtime.interfaces.cli.commands import RepositoryMapCommand


class _FakeMcp:
    def __init__(self) -> None:
        self.tools: dict[str, object] = {}

    def tool(self):
        def decorator(fn):
            self.tools[fn.__name__] = fn
            return fn

        return decorator


def _frame(message_type: str, payload: dict) -> str:
    return json.dumps(ProtocolEnvelope.create(message_type, payload).to_dict()) + "\n"


def _sample_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "AGENTS.md").write_text("# Agent rules\nKeep edits bounded.\n", encoding="utf-8")
    (repo / ".env").write_text("SECRET_TOKEN=do-not-index\n", encoding="utf-8")
    (repo / "src" / "auth.py").write_text(
        "class TokenVerifier:\n"
        "    def verify_token(self, token: str) -> bool:\n"
        "        return bool(token)\n",
        encoding="utf-8",
    )
    (repo / "src" / "service.py").write_text(
        "from auth import TokenVerifier\n\n"
        "def handle_request(verifier: TokenVerifier, token: str) -> bool:\n"
        "    return verifier.verify_token(token)\n",
        encoding="utf-8",
    )
    (repo / "src" / "misc.py").write_text(
        "def format_banner(title: str) -> str:\n"
        "    return title.upper()\n",
        encoding="utf-8",
    )
    return repo


# ---------------------------------------------------------------------------
# Part 1: repo_ranked_map MCP tool & RepositoryIntelligenceFacade wiring
# ---------------------------------------------------------------------------


def test_repo_ranked_map_tool_is_auto_discovered_and_graded_safe():
    import permission_modes

    from sonder_runtime.adapters import command_catalog
    from sonder_runtime.adapters.mcp_tool_manifest import MCP_TOOL_MANIFEST
    from sonder_runtime.domain.tools import builtin_traits

    registrars = dict(discover_agent_tool_registrars())
    assert "repo_ranked_map_agent_tools" in registrars
    assert "repo_ranked_map" in command_catalog._READ_ONLY
    assert "repo_ranked_map" in builtin_traits.READ_ONLY_TOOLS
    assert any("repo_ranked_map" in key.split("/") for key in MCP_TOOL_MANIFEST)
    assert permission_modes.risk_of("repo_ranked_map") == "safe"

    golden_path = Path(__file__).resolve().parent / "fixtures" / "builtin_risk_golden.json"
    golden = json.loads(golden_path.read_text(encoding="utf-8"))
    assert golden["repo_ranked_map"] == "safe"


def test_repo_ranked_map_indexes_ranks_respects_budget_and_skips_sensitive_files(tmp_path):
    from sonder_runtime.adapters.repository_intelligence import build_repository_facade
    from sonder_runtime.bootstrap import repo_ranked_map_agent_tools

    repo = _sample_repo(tmp_path)
    auth_bytes = (repo / "src" / "auth.py").read_bytes()
    expected_sha = hashlib.sha256(auth_bytes).hexdigest()

    facade, stats = build_repository_facade(
        str(repo),
        root_guard=lambda raw: str(Path(raw).resolve()),
        file_guard=lambda raw: str(Path(raw).resolve()),
    )
    assert isinstance(facade, RepositoryIntelligenceFacade)
    assert stats["files_scanned"] == 3

    # Verify the same facade also drives RepositoryMapCommand cleanly.
    cli_out = io.StringIO()
    assert RepositoryMapCommand(facade).run("verify_token", token_budget=120, out=cli_out) == 0
    cli_payload = json.loads(cli_out.getvalue())
    assert cli_payload["object"] == "repository_map"
    assert cli_payload["entries"][0]["name"].endswith("verify_token")
    assert cli_payload["entries"][0]["sha256"] == expected_sha

    # Verify the MCP tool registration, ranking, relation hits, budget, and recording.
    mcp = _FakeMcp()
    recorded: list[tuple[str, bool]] = []
    repo_ranked_map_agent_tools.register(
        mcp,
        lambda name, args, *, ok, started, summary, output: recorded.append((name, ok)),
        root_guard=lambda raw: str(Path(raw).resolve()),
        file_guard=lambda raw: str(Path(raw).resolve()),
    )
    assert "repo_ranked_map" in mcp.tools

    raw_output = mcp.tools["repo_ranked_map"](
        path=str(repo), query="verify_token", token_budget=120,
    )
    payload = json.loads(raw_output)
    assert payload["ok"] is True
    assert payload["object"] == "repository_map"
    assert payload["generation"] >= 1
    assert payload["total_tokens"] <= 120
    assert payload["entries"][0]["name"].endswith("verify_token")
    assert payload["entries"][0]["path"] == "src/auth.py"
    assert payload["entries"][0]["sha256"] == expected_sha
    assert any(
        entry["name"] == "handle_request" and "verify_token" in entry["relation_hits"]
        for entry in payload["entries"]
    )
    assert all(".env" not in entry["path"] for entry in payload["entries"])
    assert recorded == [("repo_ranked_map", True)]


def test_repo_ranked_map_refuses_invalid_budget_escaped_root_and_network_path(tmp_path):
    from sonder_runtime.bootstrap import repo_ranked_map_agent_tools

    repo = _sample_repo(tmp_path)
    mcp = _FakeMcp()
    repo_ranked_map_agent_tools.register(
        mcp,
        None,
        root_guard=lambda raw: (_ for _ in ()).throw(PermissionError("outside allowed roots")),
    )

    bad_budget = json.loads(
        mcp.tools["repo_ranked_map"](path=str(repo), query="verify", token_budget=0)
    )
    assert bad_budget["ok"] is False
    assert bad_budget["error"]["code"] == "invalid_arguments"

    refused = json.loads(mcp.tools["repo_ranked_map"](path=str(repo), query="verify"))
    assert refused["ok"] is False
    assert refused["error"]["code"] == "root_refused"

    unc = repo_ranked_map_agent_tools.run_repo_ranked_map({"path": r"\\server\share\repo"})
    assert unc["ok"] is False
    assert unc["error"]["code"] == "root_refused"


# ---------------------------------------------------------------------------
# Part 2: sonder editor-stdio CLI subcommand & EditorStdioTransport wiring
# ---------------------------------------------------------------------------


def test_editor_stdio_subcommand_parses_with_export_off_by_default(tmp_path):
    parser = runtime_cli.build_parser()
    args = parser.parse_args(["editor-stdio", "--root", str(tmp_path)])
    assert args.command == "editor-stdio"
    assert args.root == str(tmp_path)
    assert args.allow_export is False
    assert callable(args.func)


def test_editor_stdio_cli_handles_initialize_import_ranked_map_cancel_and_refuses_export_by_default(
    tmp_path, monkeypatch,
):
    repo = _sample_repo(tmp_path)
    (tmp_path / "outside.md").write_text("OUTSIDE_SENTINEL\n", encoding="utf-8")
    expected_agents_sha = hashlib.sha256((repo / "AGENTS.md").read_bytes()).hexdigest()
    expected_auth_sha = hashlib.sha256((repo / "src" / "auth.py").read_bytes()).hexdigest()
    cancel_id = str(uuid4())

    incoming = io.StringIO(
        _frame(
            "session/initialize",
            {
                "implementation": {
                    "name": "test-editor",
                    "version": "1.0",
                    "capabilities": [
                        "cancel",
                        "rules.import",
                        "rules.export",
                        "repository.ranked_map",
                    ],
                }
            },
        )
        + _frame("rules/import", {"paths": ["AGENTS.md"]})
        + _frame("repository/ranked_map", {"query": "verify_token", "token_budget": 120})
        + _frame(
            "rules/export",
            {"documents": [{"path": "RULES.md", "content": "# blocked\n", "kind": "md"}]},
        )
        + _frame("rules/import", {"paths": ["../outside.md"]})
        + _frame(
            "session/cancel_request",
            {"request_id": cancel_id, "session_id": "sess-1", "reason": "user"},
        )
    )
    outgoing = io.StringIO()
    monkeypatch.setattr("sys.stdin", incoming)
    monkeypatch.setattr("sys.stdout", outgoing)

    code = runtime_cli.main(["editor-stdio", "--root", str(repo)])
    assert code == 0

    responses = [json.loads(line) for line in outgoing.getvalue().splitlines()]
    assert len(responses) == 6

    init_resp = responses[0]
    assert init_resp["message_type"] == "session/initialized"
    assert init_resp["payload"]["implementation"]["name"] == "sonder-runtime"
    assert init_resp["payload"]["capabilities"] == [
        "cancel",
        "repository.ranked_map",
        "rules.import",
    ]
    assert "rules.export" not in init_resp["payload"]["capabilities"]

    import_resp = responses[1]
    assert import_resp["message_type"] == "rules/import/result"
    assert import_resp["payload"]["count"] == 1
    assert import_resp["payload"]["documents"][0]["path"] == "AGENTS.md"
    assert import_resp["payload"]["documents"][0]["sha256"] == expected_agents_sha

    map_resp = responses[2]
    assert map_resp["message_type"] == "repository/ranked_map/result"
    assert map_resp["payload"]["object"] == "repository_map"
    assert map_resp["payload"]["entries"][0]["name"].endswith("verify_token")
    assert map_resp["payload"]["entries"][0]["sha256"] == expected_auth_sha

    export_err = responses[3]
    assert export_err["message_type"] == "error"
    assert "allow-export" in export_err["payload"]["message"]
    assert not (repo / "RULES.md").exists()

    escape_err = responses[4]
    assert escape_err["message_type"] == "error"
    assert "unsafe segment" in escape_err["payload"]["message"]
    assert "OUTSIDE_SENTINEL" not in outgoing.getvalue()

    cancel_resp = responses[5]
    assert cancel_resp["message_type"] == "session/cancelled"
    assert cancel_resp["payload"]["request_id"] == cancel_id
    assert cancel_resp["payload"]["session_id"] == "sess-1"


def test_editor_stdio_cli_allows_export_only_with_explicit_opt_in_and_validates_root(
    tmp_path, monkeypatch,
):
    repo = _sample_repo(tmp_path)
    incoming = io.StringIO(
        _frame(
            "session/initialize",
            {
                "implementation": {
                    "name": "test-editor",
                    "version": "1.0",
                    "capabilities": ["rules.export"],
                }
            },
        )
        + _frame(
            "rules/export",
            {
                "documents": [
                    {"path": "exported.rules", "content": "deny network\n", "kind": "rules"}
                ]
            },
        )
    )
    outgoing = io.StringIO()
    monkeypatch.setattr("sys.stdin", incoming)
    monkeypatch.setattr("sys.stdout", outgoing)

    code = runtime_cli.main(["editor-stdio", "--root", str(repo), "--allow-export"])
    assert code == 0

    responses = [json.loads(line) for line in outgoing.getvalue().splitlines()]
    assert responses[0]["payload"]["capabilities"] == ["rules.export"]
    assert responses[1]["message_type"] == "rules/export/result"
    assert responses[1]["payload"]["written"] == ["exported.rules"]
    assert (repo / "exported.rules").read_text(encoding="utf-8") == "deny network\n"

    # Missing root directory fails closed with exit code 2.
    err_buf = io.StringIO()
    monkeypatch.setattr("sys.stderr", err_buf)
    assert runtime_cli.main(["editor-stdio", "--root", str(tmp_path / "does-not-exist")]) == 2


# ---------------------------------------------------------------------------
# Review fixes: oversize results, policy snapshot, sensitive files, confinement
# ---------------------------------------------------------------------------


def _editor_responses(repo: Path, frames: list[str], monkeypatch, *extra: str):
    outgoing = io.StringIO()
    monkeypatch.setattr("sys.stdin", io.StringIO("".join(frames)))
    monkeypatch.setattr("sys.stdout", outgoing)
    code = runtime_cli.main(["editor-stdio", "--root", str(repo), *extra])
    return code, [json.loads(line) for line in outgoing.getvalue().splitlines()]


def _init_frame() -> str:
    return _frame(
        "session/initialize",
        {"implementation": {
            "name": "test-editor", "version": "1.0",
            "capabilities": ["repository.ranked_map"],
        }},
    )


def test_editor_stdio_oversize_result_yields_error_frame_and_session_continues(
    tmp_path, monkeypatch,
):
    from sonder_runtime.bootstrap import editor_stdio_cli

    repo = _sample_repo(tmp_path)
    monkeypatch.setattr(
        editor_stdio_cli,
        "run_repo_ranked_map",
        lambda args, **kwargs: {"ok": True, "object": "repository_map", "blob": "x" * 400_000},
    )
    code, responses = _editor_responses(
        repo,
        [
            _init_frame(),
            _frame("repository/ranked_map", {"query": "verify_token"}),
            _frame("session/ping", {}),
        ],
        monkeypatch,
    )
    assert code == 0
    assert [r["message_type"] for r in responses] == [
        "session/initialized", "error", "session/ping/result",
    ]
    assert "exceeds" in responses[1]["payload"]["message"]
    assert responses[2]["payload"]["ok"] is True


def test_editor_stdio_ranked_map_rejects_absolute_and_escaping_paths(tmp_path, monkeypatch):
    repo = _sample_repo(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "leak.py").write_text("def leaked_marker():\n    return 1\n", encoding="utf-8")
    code, responses = _editor_responses(
        repo,
        [
            _init_frame(),
            _frame("repository/ranked_map", {"path": str(outside), "query": "leaked_marker"}),
            _frame("repository/ranked_map", {"path": "../outside", "query": "leaked_marker"}),
            _frame("repository/ranked_map", {"path": "src", "query": "verify_token"}),
        ],
        monkeypatch,
    )
    assert code == 0
    assert responses[1]["message_type"] == "error"
    assert "relative" in responses[1]["payload"]["message"]
    assert responses[2]["message_type"] == "error"
    assert "escapes" in responses[2]["payload"]["message"]
    assert "leaked_marker" not in json.dumps(responses)
    assert responses[3]["message_type"] == "repository/ranked_map/result"


def test_editor_stdio_rejects_symlinked_root(tmp_path, monkeypatch):
    import pytest

    repo = _sample_repo(tmp_path)
    link = tmp_path / "linked-root"
    try:
        link.symlink_to(repo, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation not permitted on this host")
    err_buf = io.StringIO()
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    monkeypatch.setattr("sys.stdout", io.StringIO())
    monkeypatch.setattr("sys.stderr", err_buf)
    assert runtime_cli.main(["editor-stdio", "--root", str(link)]) == 2
    assert "symlink" in err_buf.getvalue()


def test_editor_guard_skips_indexable_file_under_sensitive_directory(tmp_path, monkeypatch):
    repo = _sample_repo(tmp_path)
    (repo / ".aws").mkdir()
    (repo / ".aws" / "creds_helper.py").write_text(
        "def sensitive_dir_marker():\n    return 'x'\n", encoding="utf-8",
    )
    code, responses = _editor_responses(
        repo,
        [_init_frame(), _frame(
            "repository/ranked_map", {"query": "sensitive_dir_marker verify_token"},
        )],
        monkeypatch,
    )
    assert code == 0
    result = responses[1]
    assert result["message_type"] == "repository/ranked_map/result"
    paths = [entry["path"] for entry in result["payload"]["entries"]]
    assert "src/auth.py" in paths
    assert not any(".aws" in path for path in paths)
    assert "sensitive_dir_marker" not in json.dumps(result["payload"]["entries"])


def test_guarded_index_resolves_policy_snapshot_once(tmp_path, monkeypatch):
    from sonder_runtime.adapters import symbol_index
    from sonder_runtime.adapters.filesystem import file_ops
    from sonder_runtime.bootstrap.editor_stdio_cli import _confined_guard

    def run(count: int) -> int:
        repo = tmp_path / f"many{count}"
        repo.mkdir()
        for i in range(count):
            (repo / f"m{i}.py").write_text(f"def fn_{i}():\n    return {i}\n", encoding="utf-8")
        guard = _confined_guard(repo, allow_root=False)
        root_guard = _confined_guard(repo, allow_root=True)
        calls = {"n": 0}
        original = file_ops.live_control_plane_inventory

        def counting():
            calls["n"] += 1
            return original()

        monkeypatch.setattr(file_ops, "live_control_plane_inventory", counting)
        data = symbol_index.index_repository(
            str(repo), root_guard=root_guard, file_guard=guard,
        )
        monkeypatch.setattr(file_ops, "live_control_plane_inventory", original)
        assert data["files"] == count
        return calls["n"]

    few, many = run(2), run(6)
    assert few == many
    assert many < 6  # fixed cost (root guard + one snapshot), not per file


def test_repo_ranked_map_success_payload_redacts_host_paths_in_index_errors(tmp_path, monkeypatch):
    from sonder_runtime.bootstrap import repo_ranked_map_agent_tools

    leaked = str(tmp_path / "private" / "secret.py")
    monkeypatch.setattr(
        repo_ranked_map_agent_tools,
        "ranked_repository_map",
        lambda **kwargs: {
            "ok": True,
            "entries": [],
            "errors": [{"path": "secret.py", "error": f"could not read {leaked}"}],
        },
    )
    monkeypatch.setattr(
        repo_ranked_map_agent_tools,
        "default_path_redactor",
        lambda: (lambda text: text.replace(str(tmp_path), "<root>")),
    )
    result = repo_ranked_map_agent_tools.run_repo_ranked_map({"path": str(tmp_path)})
    assert result["ok"] is True
    messages = [item["error"] for item in result["errors"]]
    assert messages and all(str(tmp_path) not in message for message in messages)
    assert all("<root>" in message for message in messages)
    assert result["errors"][0]["path"] == "secret.py"


def test_editor_confined_guard_refuses_sensitive_directory_and_outside_paths(tmp_path):
    import pytest

    from sonder_runtime.bootstrap.editor_stdio_cli import _confined_guard

    repo = _sample_repo(tmp_path)
    (repo / ".aws").mkdir()
    sensitive = repo / ".aws" / "creds_helper.py"
    sensitive.write_text("def helper():\n    return 1\n", encoding="utf-8")
    outside = tmp_path / "outside.py"
    outside.write_text("def out():\n    return 1\n", encoding="utf-8")
    guard = _confined_guard(repo, allow_root=False)

    assert guard(str(repo / "src" / "auth.py")) == str((repo / "src" / "auth.py").resolve())
    with pytest.raises(PermissionError):
        guard(str(sensitive))
    with pytest.raises(PermissionError):
        guard(str(outside))
