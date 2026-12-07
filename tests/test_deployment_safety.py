import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

import pytest


ROOT = Path(__file__).resolve().parents[1]


def _text(relative):
    return (ROOT / relative).read_text(encoding="utf-8")


def test_legacy_serve_installer_is_loopback_only_and_keeps_key_out_of_unit():
    deploy = _text("deploy_sonder.sh")

    assert "Environment=SONDER_HOST=127.0.0.1" in deploy
    assert "Environment=SONDER_HOST=0.0.0.0" not in deploy
    assert "EnvironmentFile=/etc/sonder/sonder-local.env" in deploy
    assert "Environment=SONDER_API_KEY=" not in deploy
    assert "SERVER_IP=" not in deploy
    assert "Public URL:" not in deploy


def test_legacy_deploy_preflight_imports_the_packaged_ollama_endpoint():
    deploy = _text("deploy_sonder.sh")

    # The top-level ``ollama_endpoint`` module moved into the package; a bare
    # import makes the script die on its first real line under ``set -e``.
    assert not (ROOT / "ollama_endpoint.py").exists()
    assert not re.search(r"(?<!inference )import ollama_endpoint\b", deploy)

    snippets = re.findall(r"python3 -c '([^']+)'", deploy)
    assert len(snippets) == 1
    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(ROOT)
    environment.pop("OLLAMA_HOST", None)
    # ``-S``: the preflight runs on the system interpreter before the venv
    # exists, so it must import with no third-party packages available.
    preflight = subprocess.run(
        [sys.executable, "-S", "-c", snippets[0]],
        cwd=ROOT.parent,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert preflight.returncode == 0, preflight.stderr
    assert preflight.stdout.strip() == "http://127.0.0.1:11437"


def test_legacy_deploy_never_prints_the_api_key():
    deploy = _text("deploy_sonder.sh")
    lines = deploy.splitlines()

    # The only place the generated secret may be expanded is the line that
    # writes it into the root-only environment file.
    uses = [line.strip() for line in lines if re.search(r"\$\{?KEY\b", line)]
    assert uses == ["SONDER_API_KEY=$KEY"]
    printed = [
        line
        for line in lines
        if re.match(r"\s*(echo|printf)\b", line)
        and re.search(r"\$\{?(KEY|SONDER_API_KEY)\b", line)
    ]
    assert printed == []
    assert "set -x" not in deploy
    assert "stored in /etc/sonder/sonder-local.env" in deploy


def test_production_installer_uses_manifest_copy_and_validates_release_tag():
    installer = _text("packaging/install_sonder.sh")

    assert "copy_verified_payload" in installer
    assert "PACKAGE-MANIFEST.json" in installer
    assert "rsync " not in installer
    assert "rm -rf" not in installer
    assert '*[!A-Za-z0-9._-]*' in installer
    assert '${#VERSION_TAG}' in installer


def test_public_remote_examples_require_https_and_never_promote_direct_bind():
    readme = _text("README.md")
    client = _text("CLIENT.md")
    security = _text("SECURITY.md")

    combined = "\n".join((readme, client, security))
    assert "http://your-vps" not in combined
    assert "SONDER_HOST=0.0.0.0" not in readme
    assert "SONDER_HOST=0.0.0.0" not in client
    server_examples = [
        line.split("=", 1)[1] for line in client.splitlines()
        if line.startswith(("export SONDER_SERVER=", "set SONDER_SERVER="))
    ]
    assert server_examples
    assert all(
        urlsplit(url).scheme == "https" and urlsplit(url).hostname == "sonder.example.com"
        for url in server_examples
    )
    assert "secure-remote-access.md" in combined


def test_app_remote_host_hint_requires_https():
    settings_screen = (_text("app/lib/settings_screen.dart") +
                       _text("app/lib/settings/page_connection.dart"))

    # Settings builds its fields through a ``_field(label, hint: ...)`` helper;
    # the promise is the same either way: the server URL hint is HTTPS and no
    # field suggests plain HTTP for a remote host.
    assert "hint: 'https://your-host.example'" in settings_screen
    assert "hint: 'http://" not in settings_screen
    assert "hintText: 'http://" not in settings_screen
    assert "HTTPS off this device; plain HTTP only on loopback." in settings_screen

    api = _text("app/lib/api.dart")
    assert "e.g. https://sonder.example.com" in api
    assert "http://192.168.1.10:11435" not in api

    mobile = _text("MOBILE_HOST_CONTROL.md")
    assert "CI and tagged\nrelease builds keep Android cleartext disabled" in mobile
    assert "--allow-android-cleartext-for-development" in mobile
    assert "--allow-android-cleartext\n" not in mobile
    assert "http://HOST" not in mobile
    assert "http://192.168" not in mobile


def test_mobile_launcher_keeps_managed_runtime_loopback_and_documents_tls():
    launcher = _text("runtime/sonder_launcher.py")
    assert 'DEFAULT_SERVER_HOST = "127.0.0.1"' in launcher
    assert 'server_host=DEFAULT_SERVER_HOST' in launcher
    assert 'os.environ.get("SONDER_HOST", DEFAULT_SERVER_HOST)' in launcher
    assert "managed Sonder API host must be loopback" in launcher
    assert '"--allow-insecure-http-for-development"' in launcher
    assert "non-loopback launcher binding requires TLS" in launcher

    mobile = _text("MOBILE_HOST_CONTROL.md")
    assert "managed Sonder API remains loopback-only" in mobile
    assert "--cert C:\\path\\fullchain.pem --key C:\\path\\privkey.pem" in mobile
    assert "Never open or port-forward" in mobile
    assert "Open TCP ports `11435`" not in mobile
    assert "A non-loopback launcher refuses to start" in mobile

    autostart = _text("sonder-launcher-autostart.cmd")
    assert "if not defined SONDER_LAUNCHER_CERT" in autostart
    assert "if not defined SONDER_LAUNCHER_KEY" in autostart
    assert 'if not exist "%SONDER_LAUNCHER_CERT%"' in autostart
    assert 'if not exist "%SONDER_LAUNCHER_KEY%"' in autostart
    assert "--host 0.0.0.0" in autostart
    assert "--cert " not in autostart
    assert "--key " not in autostart


@pytest.mark.skipif(os.name != "nt", reason="Windows Startup batch integration")
def test_windows_launcher_autostart_fails_closed_and_keeps_secrets_out(tmp_path):
    startup = (
        tmp_path
        / "Microsoft"
        / "Windows"
        / "Start Menu"
        / "Programs"
        / "Startup"
    )
    startup.mkdir(parents=True)
    target = startup / "Sonder Launcher.cmd"
    script = ROOT / "sonder-launcher-autostart.cmd"
    environment = os.environ.copy()
    environment["APPDATA"] = str(tmp_path)
    environment["SONDER_LAUNCHER_TOKEN"] = "x" * 24
    environment.pop("SONDER_LAUNCHER_CERT", None)
    environment.pop("SONDER_LAUNCHER_KEY", None)

    missing = subprocess.run(
        ["cmd.exe", "/d", "/c", "call", str(script)],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert missing.returncode == 2
    assert not target.exists()

    environment["SONDER_LAUNCHER_CERT"] = str(tmp_path / "missing-cert.pem")
    environment["SONDER_LAUNCHER_KEY"] = str(tmp_path / "missing-key.pem")
    absent = subprocess.run(
        ["cmd.exe", "/d", "/c", "call", str(script)],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert absent.returncode == 2
    assert not target.exists()

    cert = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    cert.write_text("test certificate", encoding="ascii")
    key.write_text("test key", encoding="ascii")
    environment["SONDER_LAUNCHER_CERT"] = str(cert)
    environment["SONDER_LAUNCHER_KEY"] = str(key)
    configured = subprocess.run(
        ["cmd.exe", "/d", "/c", "call", str(script)],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert configured.returncode == 0
    startup_command = target.read_text(encoding="utf-8")
    assert "--host 0.0.0.0" in startup_command
    assert environment["SONDER_LAUNCHER_TOKEN"] not in startup_command
    assert str(cert) not in startup_command
    assert str(key) not in startup_command


def test_public_docs_label_prerelease_and_do_not_offer_ungated_tagging():
    readme = _text("README.md")
    app_readme = _text("app/README.md")
    workflow = _text(".github/workflows/build-apps.yml")
    client = _text("CLIENT.md")

    assert "mutable prerelease snapshot" in readme
    assert "Android-prerelease" in readme
    assert "development identity" in app_readme
    assert "release-version-policy.md" in app_readme
    assert "git tag app-v1.0.0" not in app_readme
    assert "ordinary and manual runs do not publish or refresh it" in workflow
    assert "branches: [main]" in workflow
    assert "claude/mobile-desktop-app-gui-gzlhn5" not in workflow
    assert "README.md#quick-start" in client
    assert "README.md#key-capabilities" in client
    assert "README.md#why-sonder" not in client
    assert "README.md#install--run" not in client
    assert "README.md#interfaces" not in client


def test_private_install_docs_match_signed_distribution_and_exact_revision():
    install = _text("docs/runbooks/install-server-private.md")
    assert "SPEC-4 signed bundles are" in install
    assert "Until the SPEC-4 signed distribution exists" not in install
    assert "VERSION_TAG=$(git rev-parse --verify HEAD)" in install


def _find_bash() -> str | None:
    import shutil

    resolved = shutil.which("bash")
    if os.name == "nt":
        if resolved and "system32" not in resolved.lower():
            return resolved
        for candidate in (
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git" / "bin" / "bash.exe",
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git" / "usr" / "bin" / "bash.exe",
        ):
            if candidate.is_file():
                return str(candidate)
        return None
    return resolved


_BASH = _find_bash()


def _extract_bash_function(text: str, name: str) -> str:
    match = re.search(rf"^{name}\(\) \{{.*?^\}}$", text, flags=re.DOTALL | re.MULTILINE)
    assert match, f"bash function {name}() not found in deploy_sonder.sh"
    return match.group(0)


def test_m03_07_deploy_hardens_service_user_release_dir_pip_and_unit_mode():
    deploy = _text("deploy_sonder.sh")

    # No unpinned pip self-upgrade as root.
    assert "--upgrade pip" not in deploy
    assert 'LOCK_FILE="$CLONE_DIR/requirements-runtime.lock"' in deploy
    assert '--require-hashes -r "$LOCK_FILE"' in deploy
    assert "SONDER_REQUIRE_HASHES" in deploy

    # Remote Ollama installer must require a pinned SHA-256 digest before execution.
    assert "SONDER_OLLAMA_INSTALLER_SHA256" in deploy
    assert "install_ollama_verified" in deploy

    # Preflight drops root privileges and isolates Python path.
    assert "PREFLIGHT_RUNNER" in deploy
    assert "PYTHONSAFEPATH=1" in deploy
    assert "PYTHONNOUSERSITE=1" in deploy

    # Systemd unit must run as dedicated unprivileged `sonder` user out of a
    # root-owned release directory (not the user-writable checkout) with mode 0644.
    assert 'CLONE_DIR="/opt/sonder/local-dev"' in deploy
    assert 'CLONE_DIR="$SCRIPT_DIR"' not in deploy
    assert "User=sonder" in deploy
    assert "Group=sonder" in deploy
    assert "ProtectSystem=strict" in deploy
    assert "ProtectHome=true" in deploy
    assert "PrivateTmp=true" in deploy
    assert "install -m 0644" in deploy
    assert "/etc/systemd/system/sonder.service" in deploy
    assert 'chown -R sonder:sonder "$CLONE_DIR/venv"' in deploy
    assert 'chown -R root:root "$CLONE_DIR/venv"' in deploy


@pytest.mark.skipif(_BASH is None, reason="bash unavailable")
def test_m03_07_deploy_ollama_installer_requires_pinned_sha256_via_bash(tmp_path):
    import hashlib

    deploy = _text("deploy_sonder.sh")
    fn_block = _extract_bash_function(deploy, "install_ollama_verified")
    payload = b"#!/bin/sh\necho installed\n"
    expected_sha = hashlib.sha256(payload).hexdigest()
    payload_file = tmp_path / "stub_installer.sh"
    payload_file.write_bytes(payload)

    def run_case(sha_env: str | None):
        curl_ran = tmp_path / "curl.ran"
        sh_ran = tmp_path / "sh.ran"
        for marker in (curl_ran, sh_ran):
            if marker.exists():
                marker.unlink()
        script = "\n".join(
            [
                "set -euo pipefail",
                f'curl() {{ printf "1" > "{curl_ran.as_posix()}"; out=""; while [ $# -gt 0 ]; do if [ "$1" = "-o" ]; then out="$2"; shift 2; else shift; fi; done; cp "{payload_file.as_posix()}" "$out"; }}',
                f'sh() {{ printf "1" > "{sh_ran.as_posix()}"; }}',
                fn_block,
                "install_ollama_verified",
                "",
            ]
        )
        script_file = tmp_path / "test_ollama.sh"
        script_file.write_bytes(script.encode("utf-8"))
        env = dict(os.environ)
        if sha_env is None:
            env.pop("SONDER_OLLAMA_INSTALLER_SHA256", None)
        else:
            env["SONDER_OLLAMA_INSTALLER_SHA256"] = sha_env
        proc = subprocess.run(
            [_BASH, script_file.as_posix()],
            text=True,
            capture_output=True,
            timeout=60,
            env=env,
            cwd=str(tmp_path),
            check=False,
        )
        return proc, curl_ran.exists(), sh_ran.exists()

    # 1. Missing digest fails closed before download or execution.
    proc_missing, curl_ran, sh_ran = run_case(None)
    assert proc_missing.returncode != 0
    assert not curl_ran
    assert not sh_ran

    # 2. Malformed digest fails closed before download or execution.
    proc_bad_fmt, curl_ran, sh_ran = run_case("not-a-valid-sha256")
    assert proc_bad_fmt.returncode != 0
    assert not curl_ran
    assert not sh_ran

    # 3. Mismatched digest aborts before sh runs.
    proc_mismatch, curl_ran, sh_ran = run_case("0" * 64)
    assert proc_mismatch.returncode != 0
    assert curl_ran
    assert not sh_ran

    # 4. Exact matching digest passes and invokes sh.
    proc_ok, curl_ran, sh_ran = run_case(expected_sha)
    assert proc_ok.returncode == 0, proc_ok.stdout + proc_ok.stderr
    assert curl_ran
    assert sh_ran


@pytest.mark.skipif(_BASH is None, reason="bash unavailable")
def test_m03_07_deploy_validates_port_and_env_knobs_via_bash(tmp_path):
    deploy = _text("deploy_sonder.sh")
    fn_int = _extract_bash_function(deploy, "validate_int_range")
    fn_env = _extract_bash_function(deploy, "validate_deploy_env")

    def run_validate(env_overrides: dict[str, str]):
        script = "\n".join(
            [
                "set -euo pipefail",
                fn_int,
                fn_env,
                "validate_deploy_env",
                "",
            ]
        )
        script_file = tmp_path / "test_validate.sh"
        script_file.write_bytes(script.encode("utf-8"))
        env = dict(os.environ)
        env.update(
            {
                "SONDER_PORT": "11435",
                "SONDER_NUM_THREAD": "4",
                "SONDER_NUM_GPU": "999",
                "SONDER_NUM_BATCH": "512",
                "OLLAMA_FLASH_ATTENTION": "1",
                "SONDER_API_KEY": "synthetic_token_0123456789abcdef",
            }
        )
        env.update(env_overrides)
        return subprocess.run(
            [_BASH, script_file.as_posix()],
            text=True,
            capture_output=True,
            timeout=60,
            env=env,
            cwd=str(tmp_path),
            check=False,
        )

    assert run_validate({}).returncode == 0
    for bad in (
        {"SONDER_PORT": "11435\nExecStart=/bin/sh"},
        {"SONDER_PORT": "0"},
        {"SONDER_PORT": "70000"},
        {"SONDER_PORT": "11435 --extra"},
        {"SONDER_NUM_THREAD": "4\nSONDER_API_KEY=evil"},
        {"SONDER_NUM_GPU": "-1"},
        {"SONDER_NUM_BATCH": "0"},
        {"OLLAMA_FLASH_ATTENTION": "1\nINJECT=1"},
        {"SONDER_API_KEY": "validprefix\nINJECT=1"},
    ):
        proc = run_validate(bad)
        assert proc.returncode != 0, f"expected rejection for {bad!r}"


@pytest.mark.skipif(_BASH is None, reason="bash unavailable")
def test_m03_07_deploy_h10_lockfile_selection_via_bash(tmp_path):
    deploy = _text("deploy_sonder.sh")
    match = re.search(r"^(LOCK_FILE=.*?^fi)$", deploy, flags=re.DOTALL | re.MULTILINE)
    assert match, "LOCK_FILE dependency install block not found in deploy_sonder.sh"
    block = match.group(1)

    clone = tmp_path / "local-dev"
    (clone / "venv" / "bin").mkdir(parents=True)
    log_file = tmp_path / "pip.log"
    fake_py = clone / "venv" / "bin" / "python"
    fake_py.write_text(
        f'#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "{log_file.as_posix()}"\n',
        encoding="utf-8",
    )
    fake_py.chmod(0o755)
    (clone / "requirements-runtime.txt").write_text("mcp==2.2.0\n", encoding="utf-8")

    def run_block(env_extra: dict[str, str]):
        script = "\n".join(
            [
                "set -euo pipefail",
                f'CLONE_DIR="{clone.as_posix()}"',
                f'VENV_PY="{fake_py.as_posix()}"',
                block,
                "",
            ]
        )
        script_file = tmp_path / "deps_deploy.sh"
        script_file.write_bytes(script.encode("utf-8"))
        env = dict(os.environ)
        env.update(env_extra)
        return subprocess.run(
            [_BASH, script_file.as_posix()],
            text=True,
            capture_output=True,
            timeout=60,
            env=env,
            cwd=str(tmp_path),
            check=False,
        )

    proc_missing = run_block({"SONDER_REQUIRE_HASHES": "1"})
    assert proc_missing.returncode != 0
    assert "requirements-runtime.lock" in proc_missing.stderr
    assert not log_file.exists()

    (clone / "requirements-runtime.lock").write_text(
        "mcp==2.2.0 --hash=sha256:00\n", encoding="utf-8"
    )
    proc_locked = run_block({"SONDER_REQUIRE_HASHES": "1"})
    assert proc_locked.returncode == 0, proc_locked.stdout + proc_locked.stderr
    recorded = log_file.read_text(encoding="utf-8")
    assert "-m pip install --require-hashes -r" in recorded
    assert "requirements-runtime.lock" in recorded


@pytest.mark.skipif(_BASH is None, reason="bash unavailable")
def test_m03_06_deploy_preflight_runs_as_root_for_root_owned_checkout(tmp_path):
    deploy = _text("deploy_sonder.sh")
    start = deploy.index("PREFLIGHT_RUNNER=()")
    end = deploy.index("CLIENT_OLLAMA_HOST=")
    block = deploy[start:end]

    def run_case(owner: str) -> list[str]:
        script = "\n".join(
            [
                "set -euo pipefail",
                'SCRIPT_DIR="/checkout"',
                'id() { if [ "${1:-}" = "-u" ]; then echo 0; fi; return 0; }',
                f'stat() {{ echo "{owner}"; }}',
                "sudo() { :; }",
                "runuser() { :; }",
                block,
                'echo "RUNNER=${PREFLIGHT_RUNNER[*]-}"',
                "",
            ]
        )
        script_file = tmp_path / f"runner_{owner}.sh"
        script_file.write_bytes(script.encode("utf-8"))
        proc = subprocess.run(
            [_BASH, script_file.as_posix()],
            text=True,
            capture_output=True,
            timeout=60,
            cwd=str(tmp_path),
            check=False,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        line = [l for l in proc.stdout.splitlines() if l.startswith("RUNNER=")][0]
        return line[len("RUNNER="):].split()

    # Root-owned checkout (e.g. cloned under /root, mode 0700): no privilege
    # drop, otherwise the unprivileged user cannot read the checkout.
    assert run_case("root") == []
    # Non-root checkout owner keeps the M03-06/M03-07 drop to that owner.
    dropped = run_case("alice")
    assert dropped[:3] == ["sudo", "-u", "alice"]
