"""Regression tests for lane L08 item 4 (ag-drift-003): bootstrap_engine and setup_alias."""
from __future__ import annotations

import io
import json
from pathlib import Path
from types import SimpleNamespace

import bootstrap_engine
import setup_alias

ROOT = Path(__file__).resolve().parents[1]


class _FakeResponse:
    def __init__(self, payload: dict, status: int = 200):
        self._raw = json.dumps(payload).encode("utf-8")
        self.status = status

    def read(self, _limit: int = -1) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _stub_bootstrap_prereqs(monkeypatch, *, models_payload: dict):
    monkeypatch.setattr(bootstrap_engine, "total_ram_gb", lambda: 8)
    monkeypatch.setattr(bootstrap_engine, "_load_bundle", lambda args: None)
    monkeypatch.setattr(
        bootstrap_engine,
        "ensure_python_deps",
        lambda *args, **kwargs: (True, "ok"),
    )
    monkeypatch.setattr(
        bootstrap_engine,
        "ensure_ollama_running",
        lambda *args, **kwargs: (True, "Sonder Inference is reachable."),
    )
    monkeypatch.setattr(
        bootstrap_engine.ollama_endpoint,
        "open_url",
        lambda req, **kwargs: _FakeResponse(models_payload),
    )


def test_bootstrap_main_does_not_call_retired_setup_alias(monkeypatch, capsys):
    _stub_bootstrap_prereqs(
        monkeypatch,
        models_payload={"data": [{"id": "sonder-default"}]},
    )

    def fail_if_called(cmd, **kwargs):
        raise AssertionError(f"bootstrap_engine must not invoke subprocess {cmd!r}")

    monkeypatch.setattr(bootstrap_engine, "_run", fail_if_called)

    rc = bootstrap_engine.main([])
    out = capsys.readouterr().out
    assert rc == 0
    assert "sonder-default" in out


def test_bootstrap_main_checks_explicit_model_against_si_models(monkeypatch, capsys):
    _stub_bootstrap_prereqs(
        monkeypatch,
        models_payload={"data": [{"id": "other-model"}]},
    )
    monkeypatch.setattr(
        bootstrap_engine,
        "_run",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("must not call setup_alias")),
    )

    rc = bootstrap_engine.main(["--model", "qwen3:8b"])
    out = capsys.readouterr().out
    assert rc == 2
    assert "sonder-infer" in out.lower()


def test_bootstrap_main_validates_model_dir(monkeypatch, tmp_path, capsys):
    _stub_bootstrap_prereqs(
        monkeypatch,
        models_payload={"data": [{"id": "qwen3:8b"}]},
    )
    monkeypatch.setattr(
        bootstrap_engine,
        "_run",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("must not call setup_alias")),
    )

    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    assert bootstrap_engine.main(["--model", "qwen3:8b", "--model-dir", str(empty_dir)]) == 2

    gguf = empty_dir / "qwen3-8b.gguf"
    gguf.write_bytes(b"GGUF")
    assert bootstrap_engine.main(["--model", "qwen3:8b", "--model-dir", str(empty_dir)]) == 0


def test_setup_alias_is_clear_refusal_stub(capsys):
    rc = setup_alias.main(["--model", "qwen3:8b"])
    out = capsys.readouterr().out.lower()
    assert rc == 2
    assert "retired" in out
    assert "sonder inference" in out or "sonder-infer" in out


def test_docs_do_not_instruct_running_retired_setup_alias():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    ws_runbook = (ROOT / "docs/runbooks/install-workstation-local.md").read_text(encoding="utf-8")
    srv_runbook = (ROOT / "docs/runbooks/install-server-private.md").read_text(encoding="utf-8")

    assert "`setup_alias.py` pulls a base model" not in readme
    assert "./venv/bin/python setup_alias.py" not in ws_runbook
    assert r".\venv\Scripts\python.exe setup_alias.py" not in ws_runbook
    assert "sudo -u sonder /opt/sonder/current/venv/bin/python /opt/sonder/current/setup_alias.py" not in srv_runbook
