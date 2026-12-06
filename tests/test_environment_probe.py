"""environment_probe: deterministic host discovery, no subprocesses."""
import environment_probe as ep


def test_probe_reports_this_host_coherently():
    env = ep.probe(refresh=True)
    assert env["os"] in ("Windows", "Linux", "Darwin")
    assert env["is_windows"] == (env["os"] == "Windows")
    assert env["python_version"].count(".") == 2
    assert env["cpu_count"] >= 1
    # Python is running this test, so its interpreter's presence is a given;
    # the probe must find at least one python entry point.
    assert any(name.startswith("python") for name in env["toolchains"])


def test_probe_is_cached_until_refresh(monkeypatch):
    first = ep.probe(refresh=True)
    calls = []
    monkeypatch.setattr(ep.shutil, "which", lambda name: calls.append(name))
    assert ep.probe() is first
    assert calls == [], "a cached probe must not re-scan PATH"


def test_preferred_shell_matches_platform(monkeypatch):
    monkeypatch.setattr(ep.platform, "system", lambda: "Windows")
    monkeypatch.setattr(
        ep.shutil, "which",
        lambda name: "C:\\x\\%s.exe" % name if name in ("powershell", "cmd") else None,
    )
    env = ep.probe(refresh=True)
    assert env["preferred_shell"] == "powershell"

    monkeypatch.setattr(ep.platform, "system", lambda: "Linux")
    monkeypatch.setattr(
        ep.shutil, "which",
        lambda name: "/bin/%s" % name if name in ("bash", "sh") else None,
    )
    env = ep.probe(refresh=True)
    assert env["preferred_shell"] == "bash"
    monkeypatch.undo()
    ep.probe(refresh=True)  # restore a real probe for later tests


def test_undo_then_refresh_leaves_no_fake_environment_cached(monkeypatch):
    # Self-contained: fakes values that cannot occur on a real host, then runs
    # the same undo-then-refresh sequence the faking tests use.
    import platform as real_platform
    monkeypatch.setattr(ep.platform, "system", lambda: "FakeOS")
    monkeypatch.setattr(
        ep.shutil, "which",
        lambda name: "/fake-sentinel/%s" % name if name == "bash" else None,
    )
    fake = ep.probe(refresh=True)
    assert fake["os"] == "FakeOS"
    monkeypatch.undo()
    ep.probe(refresh=True)
    assert ep._cache["os"] == real_platform.system()
    assert ep._cache["os"] != "FakeOS"
    assert "/fake-sentinel/bash" not in ep._cache["shells"].values()


def test_agent_brief_is_one_line_and_names_the_essentials():
    brief = ep.agent_brief(refresh=True)
    assert "\n" not in brief
    assert brief.startswith("environment: ")
    assert "preferred shell:" in brief and "tools:" in brief


def test_format_profile_lists_shells_and_toolchains():
    text = ep.format_profile(refresh=True)
    assert "host environment" in text
    assert "shells:" in text and "toolchains:" in text
    assert "specialist tools:" in text


def test_probe_exposes_specialist_tools_without_subprocesses(monkeypatch):
    seen = []

    def fake_which(name):
        seen.append(name)
        return "C:\\tools\\sccache.exe" if name == "sccache" else None

    monkeypatch.setattr(ep.shutil, "which", fake_which)
    env = ep.probe(refresh=True)
    assert env["specialist_tools"] == {"sccache": "C:\\tools\\sccache.exe"}
    assert "sccache" in seen
    # These optional utilities are reported through the read-only environment
    # surface, but not injected into autonomous prompts: the autonomous runner
    # allowlist deliberately does not authorize arbitrary tool arguments.
    assert "sccache" not in ep.agent_brief()
    assert "sccache" in ep.format_profile()
    monkeypatch.undo()
    ep.probe(refresh=True)  # restore a real probe for later tests


def test_formal_toolchains_are_part_of_read_only_discovery(monkeypatch):
    seen = []

    def fake_which(name):
        seen.append(name)
        return "/tools/%s" % name if name in ("elan", "lean", "lake") else None

    monkeypatch.setattr(ep.shutil, "which", fake_which)
    env = ep.probe(refresh=True)
    assert env["toolchains"] == {
        "elan": "/tools/elan", "lean": "/tools/lean", "lake": "/tools/lake",
    }
    assert {"elan", "lean", "lake"} <= set(seen)
    monkeypatch.undo()
    ep.probe(refresh=True)


def test_probe_lists_the_sonder_infer_binary(monkeypatch):
    monkeypatch.setattr(
        ep.shutil, "which",
        lambda name: "/usr/local/bin/sonder-infer" if name == "sonder-infer" else None,
    )
    env = ep.probe(refresh=True)
    assert env["specialist_tools"] == {"sonder-infer": "/usr/local/bin/sonder-infer"}
    assert "sonder-infer" in ep.format_profile()
    monkeypatch.undo()
    ep.probe(refresh=True)  # restore a real probe for later tests
