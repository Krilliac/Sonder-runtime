"""Regression tests for lane L08 documentation and script drift fixes."""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


def test_ag_drift_006_no_retired_ollama_fallback_recipes_or_stale_deploy_warning():
    security = _read("SECURITY.md")
    si_runbook = _read("docs/runbooks/sonder-inference.md")
    stack_runbook = _read("docs/runbooks/local-server-stack.md")

    for name, text in (
        ("SECURITY.md", security),
        ("docs/runbooks/sonder-inference.md", si_runbook),
        ("docs/runbooks/local-server-stack.md", stack_runbook),
    ):
        assert "SONDER_INFERENCE_FALLBACK=ollama" not in text, name
        assert 'SONDER_INFERENCE_FALLBACK="ollama"' not in text, name

    assert "Currently broken" not in security
    assert "No\nmodule named 'ollama_endpoint'" not in security
    assert "No module named 'ollama_endpoint'" not in security
    assert "fallback to ollama" not in si_runbook.lower()
    assert "fall back to ollama" not in si_runbook.lower()
    assert "400" in si_runbook


def test_ag_drift_008_app_readme_updated_for_sonder_inference():
    app_readme = _read("app/README.md")

    assert "Ollama is the local inference host" not in app_readme
    assert "+ Ollama inference" not in app_readme
    assert "SONDER_INFERENCE_FALLBACK=ollama" not in app_readme
    assert "SONDER_EMBEDDING_PROVIDER=ollama" not in app_readme
    assert "Sonder Inference serves no embeddings" not in app_readme
    assert "an Ollama runtime" not in app_readme
    assert "Python/Ollama" not in app_readme
    assert "Ollama preflight" not in app_readme
    assert "Sonder Inference" in app_readme
    assert "SONDER_INFERENCE_EMBED_MODEL" in app_readme

