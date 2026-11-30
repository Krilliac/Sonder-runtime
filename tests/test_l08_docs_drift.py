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


def test_ag_drift_007_si_provider_docs_cover_capability_gated_embeddings_and_rerank():
    provider_doc = _read("docs/architecture/sonder-inference-provider.md")
    si_runbook = _read("docs/runbooks/sonder-inference.md")

    for name, text in (
        ("docs/architecture/sonder-inference-provider.md", provider_doc),
        ("docs/runbooks/sonder-inference.md", si_runbook),
    ):
        assert "serves no embeddings" not in text, name
        assert "SONDER_EMBEDDING_PROVIDER=ollama" not in text, name
        assert 'SONDER_EMBEDDING_PROVIDER = "ollama"' not in text, name
        assert "SONDER_INFERENCE_EMBED_MODEL" in text, name
        assert "SONDER_INFERENCE_RERANK_MODEL" in text, name
        assert "/v1/embeddings" in text, name
        assert "/v1/rerank" in text, name

    normalized_provider = " ".join(provider_doc.split())
    assert "does not advertise embeddings capability" in normalized_provider
    assert "configure an embedding model on Sonder Inference" in normalized_provider


def test_ag_drift_009_readme_and_architecture_present_sonder_inference_as_local_server():
    readme = _read("README.md")
    arch = _read("ARCHITECTURE.md")

    assert "wraps an\n[Ollama]" not in readme
    assert "wraps an [Ollama]" not in readme
    assert "Ollama is the local model server" not in readme
    assert "optional generation provider the runtime can use in place of Ollama" not in readme
    assert "Sonder Inference" in readme

    assert "## What Ollama does" not in arch
    assert "Ollama is the local model server used by Sonder" not in arch
    assert "Ollama local model server" not in arch
    assert "Local-first orchestration around an Ollama model server" not in arch
    assert "Sonder Inference" in arch


def test_ag_drift_014_local_server_stack_removes_nonexistent_allowed_origins_and_11434_map():
    stack = _read("docs/runbooks/local-server-stack.md")

    assert "SONDER_ALLOWED_ORIGINS" not in stack
    assert "SONDER_ALLOWED_HOSTS" in stack
    assert "SONDER_CORS_ORIGINS" in stack
    assert "11434" not in stack
    assert "### 3.2 Ollama" not in stack
    assert "ollama serve" not in stack
    assert "127.0.0.1:11437" in stack


def test_ag_drift_015_no_unread_embed_keep_alive_or_num_ctx_in_docs():
    for rel in (
        "docs/wiki/03-configuration.md",
        "docs/runbooks/assemble-model-collection.md",
        "docs/runbooks/multi-pc-ollama.md",
    ):
        text = _read(rel)
        assert "SONDER_EMBED_KEEP_ALIVE" not in text, rel
        assert "SONDER_EMBED_NUM_CTX" not in text, rel


def test_ag_drift_026_requirement_audit_next_python_paths_exist():
    import re

    audit = _read("docs/architecture/REQUIREMENT-AUDIT-NEXT.md")
    cited = sorted(
        set(re.findall(r"(?:sonder_runtime|tests|scripts|runtime)/[A-Za-z0-9_./-]+\.py", audit))
    )
    assert cited
    missing = [path for path in cited if not (ROOT / path).is_file()]
    assert missing == [], f"broken paths in REQUIREMENT-AUDIT-NEXT.md: {missing}"


def test_ag_drift_018_configuration_wiki_defaults_and_all_sonder_config_sections():
    import dataclasses
    import re
    from sonder_runtime.platform.config import ServerConfig, OllamaConfig, SonderConfig

    doc = _read("docs/wiki/03-configuration.md")
    assert f"stream_heartbeat_seconds = {ServerConfig().stream_heartbeat_seconds}" in doc
    assert "stream_heartbeat_seconds = 15" not in doc
    assert f'url = "{OllamaConfig().url}"' in doc
    assert 'url = "http://127.0.0.1:11434"' not in doc
    assert "[models.sonder_30b]" not in doc

    cfg = SonderConfig()
    sections = [
        f.name
        for f in dataclasses.fields(SonderConfig)
        if f.name != "secrets" and dataclasses.is_dataclass(getattr(cfg, f.name))
    ]
    documented = set(re.findall(r"\[([a-z][a-z0-9_]*)\]", doc))
    missing = [s for s in sections if s not in documented]
    assert missing == [], f"missing SonderConfig sections in 03-configuration.md: {missing}"


def test_ag_drift_020_all_sonder_env_vars_and_si_vars_documented():
    import re

    non_operator = {
        "SONDER_CLIENT",
        "SONDER_TOOL_SCHEMA_SUBSET_V1",
        "SONDER_STABLE_ALIAS",
        "SONDER_AUTH_TOKEN",
        "SONDER_MCP_TOKEN",
        "SONDER_REMOTE_TOKEN",
        "SONDER_LAUNCHER_CONTROL_GATE",
        "SONDER_VCVARS_BAT",
        "SONDER_VCVARS_ARGS",
        "SONDER_ALERT_TITLE",
        "SONDER_ALERT_DETAIL",
        "SONDER_SELFMOD_DB",
        "SONDER_SELFMOD_HOME",
        "SONDER_NPU_STAGE_DIR",
        "SONDER_NPU_FAKE_RSS_MB",
        "SONDER_NPU_FORCE_NO_ORT",
        "SONDER_NPU_SIM_CRASH_ON_RUN",
        "SONDER_NPU_SIM_DELAY_MS",
        "SONDER_NPU_SIM_GARBAGE_ON_RUN",
    }
    code_vars: set[str] = set()
    for py in sorted((ROOT / "sonder_runtime").rglob("*.py")):
        text = py.read_text(encoding="utf-8", errors="ignore")
        for m in re.finditer(r'["\'](SONDER_[A-Z0-9_]+)["\']', text):
            var = m.group(1)
            if not var.endswith("_") and var not in non_operator:
                code_vars.add(var)

    doc_vars: set[str] = set()
    for md in sorted((ROOT / "docs").rglob("*.md")):
        doc_vars.update(re.findall(r"\bSONDER_[A-Z0-9_]+\b", md.read_text(encoding="utf-8", errors="ignore")))

    missing_docs = sorted(code_vars - doc_vars)
    assert missing_docs == [], f"undocumented SONDER_* vars ({len(missing_docs)}): {missing_docs[:15]}"

    si_doc = _read("docs/architecture/sonder-inference-provider.md")
    si_vars = sorted(v for v in code_vars if v.startswith("SONDER_INFERENCE_"))
    missing_si = [v for v in si_vars if v not in si_doc]
    assert missing_si == [], f"SONDER_INFERENCE_* missing from sonder-inference-provider.md: {missing_si}"








