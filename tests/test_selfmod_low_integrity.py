import os
from contextlib import nullcontext
import json
from pathlib import Path
import sys
import threading
import time

import pytest


pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows MIC boundary")


def test_low_candidate_cannot_write_protected_truth(tmp_path):
    from scripts.selfmod_low_integrity import run_isolated

    truth = tmp_path / "truth.txt"
    truth.write_text("original", encoding="utf-8")
    command = [
        sys.executable, "-c",
        "from pathlib import Path; p=Path(%r); "
        "\ntry: p.write_text('tampered'); raise SystemExit(3)\n"
        "except PermissionError: pass" % str(truth),
    ]
    result = run_isolated(command, cwd=tmp_path, timeout=10, protected_paths=[truth])
    assert result["passed"] is True
    assert truth.read_text(encoding="utf-8") == "original"


def test_low_candidate_cannot_rewrite_evaluator_receipt_or_rollback(tmp_path):
    from scripts.selfmod_low_integrity import run_isolated

    paths = tuple(tmp_path / name for name in (
        "evaluator-truth.txt", "promotion-receipt.txt", "rollback-baseline.txt",
    ))
    for path in paths:
        path.write_text("trusted\n", encoding="utf-8")
    command = [
        sys.executable, "-c",
        "from pathlib import Path\n"
        "for name in %r:\n"
        "  try: Path(name).write_text('tampered\\n'); raise SystemExit(3)\n"
        "  except PermissionError: pass\n" % [str(path) for path in paths],
    ]

    result = run_isolated(command, cwd=tmp_path, timeout=10, protected_paths=paths)
    assert result["passed"] is True
    assert result["job"]["integrity"] == "low"
    assert all(path.read_text(encoding="utf-8") == "trusted\n" for path in paths)


def test_low_candidate_can_run_and_write_low_temp(tmp_path):
    from scripts.selfmod_low_integrity import run_isolated

    command = [
        sys.executable, "-c",
        "import os; from pathlib import Path; "
        "home=Path.home(); assert str(home).startswith(os.environ['TEMP']); "
        "home.joinpath('low-home-marker.txt').write_text('ok'); "
        "Path(os.environ['TEMP'], 'low-marker.txt').write_text('ok')",
    ]
    result = run_isolated(command, cwd=tmp_path, timeout=10)
    assert result["passed"] is True
    # The candidate cwd remains the medium checkout; its low temp is supplied
    # through TEMP/TMP. This assertion is intentionally on process success,
    # while the protected-file test above carries the security guarantee.
    assert not (tmp_path / "marker.txt").exists()


def test_low_candidate_cannot_read_medium_evaluator_manifest(tmp_path):
    from scripts.selfmod_low_integrity import run_isolated

    command = [
        sys.executable, "-c",
        "import os; from pathlib import Path; "
        "p=Path(os.environ['TEMP'], 'truth-manifest.json'); "
        "\ntry: p.read_text(); raise SystemExit(3)\n"
        "except PermissionError: pass",
    ]
    result = run_isolated(command, cwd=tmp_path, timeout=10)
    assert result["passed"] is True


def test_candidate_module_cannot_shadow_the_low_supervisor(tmp_path):
    from scripts.selfmod_low_integrity import run_isolated

    (tmp_path / "selfmod_low_integrity.py").write_text(
        "raise SystemExit(0)\n", encoding="utf-8",
    )
    result = run_isolated(
        [sys.executable, "-c", "raise SystemExit(7)"],
        cwd=tmp_path, timeout=10,
    )
    assert result["exit_code"] == 7
    assert result["passed"] is False


def test_low_job_limits_descendant_process_count(tmp_path):
    from scripts.selfmod_low_integrity import run_isolated

    command = [
        sys.executable, "-c",
        "import subprocess, sys; children=[]\n"
        "try:\n"
        "  for _ in range(40):\n"
        "    children.append(subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(5)']))\n"
        "except OSError:\n"
        "  print('launched', len(children))\n"
        "  raise SystemExit(0 if len(children) >= 10 else 4)\n"
        "raise SystemExit(3)",
    ]
    result = run_isolated(command, cwd=tmp_path, timeout=10)
    assert result["passed"] is True, result


def _child_spec(tmp_path, command, timeout=10):
    output = tmp_path / "child-output.txt"
    result = tmp_path / "child-result.json"
    spec = tmp_path / "child-spec.json"
    spec.write_text(json.dumps({
        "command": command,
        "cwd": str(tmp_path),
        "timeout": timeout,
        "env": {
            "SystemRoot": os.environ.get("SystemRoot", r"C:\\Windows"),
            "WINDIR": os.environ.get("WINDIR", r"C:\\Windows"),
            "PATH": os.environ.get("PATH", ""),
            "TEMP": str(tmp_path), "TMP": str(tmp_path),
            "USERPROFILE": str(tmp_path / "home"),
            "APPDATA": str(tmp_path / "home" / "AppData" / "Roaming"),
            "LOCALAPPDATA": str(tmp_path / "home" / "AppData" / "Local"),
        },
        "output": str(output), "result": str(result),
    }), encoding="utf-8")
    return spec, output, result


def test_low_child_publishes_interim_output_and_bounds_noisy_tail(tmp_path):
    from scripts.selfmod_low_integrity import _child

    command = [sys.executable, "-c", (
        "import sys,time; print('early', flush=True); time.sleep(1); "
        "sys.stdout.write('x'*250000); sys.stdout.flush()"
    )]
    spec, output, result = _child_spec(tmp_path, command)
    worker = threading.Thread(target=_child, args=(spec,))
    worker.start()
    deadline = time.monotonic() + 5
    saw_interim = False
    while time.monotonic() < deadline and worker.is_alive():
        if output.exists() and b"early" in output.read_bytes():
            saw_interim = True
            break
        time.sleep(0.05)
    assert saw_interim
    worker.join(timeout=10)
    assert not worker.is_alive()
    assert output.stat().st_size <= 120_000
    assert json.loads(result.read_text(encoding="utf-8"))["returncode"] == 0


def test_low_child_timeout_keeps_interim_diagnostic(tmp_path):
    from scripts.selfmod_low_integrity import _child

    command = [sys.executable, "-c", (
        "import time; print('started', flush=True); time.sleep(30)"
    )]
    spec, output, result = _child_spec(tmp_path, command, timeout=1)
    started = time.monotonic()
    assert _child(spec) == 124
    assert time.monotonic() - started < 10
    assert b"started" in output.read_bytes()
    assert b"SELFMOD LOW TIMEOUT DIAGNOSTIC" in output.read_bytes()
    assert json.loads(result.read_text(encoding="utf-8"))["diagnostic"].startswith(
        "SELFMOD LOW TIMEOUT DIAGNOSTIC: phase=child-output"
    )
    details = json.loads(result.read_text(encoding="utf-8"))
    assert details["timed_out"] is True


def test_timeout_diagnostic_is_content_free_for_a_quiet_hung_child():
    from scripts.selfmod_low_integrity import _timeout_diagnostic

    marker = _timeout_diagnostic(b"")
    assert marker == (
        "\nSELFMOD LOW TIMEOUT DIAGNOSTIC: phase=unknown; output_tail_bytes=0\n"
    )
    assert "prompt" not in marker.casefold()


def test_timeout_diagnostic_classifies_progress_without_retaining_test_names():
    from scripts.selfmod_low_integrity import _timeout_diagnostic

    marker = _timeout_diagnostic(b"collecting ...\ntests/test_secret.py::test_x PASSED\n")
    assert "phase=test-progress" in marker
    assert "test_secret" not in marker


def test_timeout_marker_preserves_tail_bound_under_noisy_hung_child(tmp_path):
    from scripts.selfmod_low_integrity import _child

    command = [sys.executable, "-c", (
        "import sys,time; sys.stdout.write('x'*200000); sys.stdout.flush(); time.sleep(30)"
    )]
    spec, output, result = _child_spec(tmp_path, command, timeout=1)
    assert _child(spec) == 124
    assert output.stat().st_size <= 120_000
    assert b"SELFMOD LOW TIMEOUT DIAGNOSTIC" in output.read_bytes()


def test_low_child_refuses_success_when_output_drain_fails(tmp_path, monkeypatch):
    from scripts import selfmod_low_integrity

    spec, _output, result = _child_spec(
        tmp_path, [sys.executable, "-c", "print('candidate passed')"],
    )

    def refuse_output(*_args):
        raise OSError("output unavailable")

    monkeypatch.setattr(selfmod_low_integrity, "_write_output_tail", refuse_output)
    assert selfmod_low_integrity._child(spec) == 125
    assert "output drain failed" in json.loads(
        result.read_text(encoding="utf-8")
    )["error"]


def test_record_test_routes_regression_and_held_out_through_low_runner(tmp_path, monkeypatch):
    import selfmod
    from scripts import selfmod_low_integrity

    calls = []

    def isolated(command, **kwargs):
        calls.append((tuple(command), kwargs))
        return {
            "exit_code": 0, "output": "ok", "passed": True,
            "job": {"integrity": "low"},
        }

    class Connection:
        def execute(self, *_args):
            return None

    monkeypatch.setenv("SELFMOD_LOW_INTEGRITY", "1")
    monkeypatch.setattr(selfmod_low_integrity, "run_isolated", isolated)
    monkeypatch.setattr(selfmod, "get_run", lambda _run_id: {
        "id": "run-1", "phase": "testing", "budgets": {"max_test_seconds": 30},
    })
    monkeypatch.setattr(selfmod, "candidate_path", lambda _run_id: tmp_path)
    monkeypatch.setattr(selfmod, "_tx", lambda: nullcontext(Connection()))
    monkeypatch.setattr(selfmod, "_event", lambda *_args: None)

    assert selfmod.record_test("run-1", "regression", ["python", "-V"])["passed"]
    assert selfmod.record_test(
        "run-1", "held_out", ["python", "-V"], protected_paths=[tmp_path / "truth"],
    )["passed"]
    assert len(calls) == 2
    assert calls[0][1]["protected_paths"] == ()
    assert calls[1][1]["protected_paths"] == [tmp_path / "truth"]


def test_isolation_setup_failure_is_not_a_successful_reproducer(tmp_path, monkeypatch):
    import selfmod
    from scripts import selfmod_low_integrity

    class Connection:
        def execute(self, *_args):
            return None

    monkeypatch.setenv("SELFMOD_LOW_INTEGRITY", "1")
    monkeypatch.setattr(selfmod_low_integrity, "run_isolated", lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("denied")))
    monkeypatch.setattr(selfmod, "_tx", lambda: nullcontext(Connection()))
    monkeypatch.setattr(selfmod, "_event", lambda *_args: None)
    result = selfmod._record_command(
        {"id": "run-1"}, "reproducer_before", ["python", "-V"],
        tmp_path, 10, expect_failure=True,
    )
    assert result["exit_code"] == 125
    assert result["passed"] is False


def test_low_environment_allowlists_host_facts_without_secrets(tmp_path, monkeypatch):
    from scripts.selfmod_low_integrity import _low_environment

    rustup = tmp_path / "real" / ".rustup"
    rustup.mkdir(parents=True)
    monkeypatch.setenv("PATHEXT", ".COM;.EXE;.BAT;.CMD")
    monkeypatch.setenv("RUSTUP_HOME", str(rustup))
    monkeypatch.setenv("CARGO_HOME", str(tmp_path / "missing-cargo"))
    monkeypatch.setenv("GITHUB_TOKEN", "must-not-leak")
    monkeypatch.setenv("SONDER_ADMIN_SECRET", "must-not-leak")
    work = tmp_path / "work"
    env = _low_environment(work, work / "home")

    assert env["PATHEXT"] == ".COM;.EXE;.BAT;.CMD"
    assert env["RUSTUP_HOME"] == str(rustup)
    # A toolchain home that does not exist is not invented.
    assert "CARGO_HOME" not in env
    assert "GITHUB_TOKEN" not in env and "SONDER_ADMIN_SECRET" not in env
    assert env["USERPROFILE"] == str(work / "home")
    assert env["TEMP"] == str(work)


def test_low_child_resolves_executables_through_pathext(tmp_path):
    from scripts.selfmod_low_integrity import run_isolated

    # PowerShell's ``Get-Command`` and Python's ``shutil.which`` both need
    # PATHEXT to resolve ``python`` to ``python.exe`` on PATH.
    command = [
        sys.executable, "-c",
        "import os, shutil; assert os.environ.get('PATHEXT'); "
        "assert shutil.which('cmd'), 'cmd not resolvable'",
    ]
    result = run_isolated(command, cwd=tmp_path, timeout=30)
    assert result["passed"] is True, result.get("output")


def test_job_memory_limits_are_configurable_bounded_and_reported(tmp_path):
    from scripts.selfmod_low_integrity import run_isolated

    allocate = [sys.executable, "-c", "b = bytearray(400 * 1024 * 1024); print(len(b))"]
    small = run_isolated(allocate, cwd=tmp_path, timeout=60, process_memory_mb=128)
    assert small["passed"] is False
    assert small["job"]["limits"]["process_memory_mb"] == 128
    roomy = run_isolated(allocate, cwd=tmp_path, timeout=60, process_memory_mb=1024)
    assert roomy["passed"] is True, roomy.get("output")
    assert roomy["job"]["peak_process_memory_mb"] >= 400
    with pytest.raises(ValueError):
        run_isolated(allocate, cwd=tmp_path, timeout=5, process_memory_mb=10 ** 6)
    with pytest.raises(ValueError):
        run_isolated(allocate, cwd=tmp_path, timeout=5, active_processes=0)


def test_supervisor_has_no_medium_integrity_mode(tmp_path):
    """Candidate code must never run at medium integrity (write-up to evaluator)."""
    from scripts import selfmod_low_integrity
    from scripts.selfmod_low_integrity import run_isolated

    target = tmp_path / "medium-write.txt"
    command = [sys.executable, "-c",
               "from pathlib import Path; Path(%r).write_text('x')" % str(target)]
    with pytest.raises(TypeError):
        run_isolated(command, cwd=tmp_path, timeout=5, integrity="medium")
    assert not hasattr(selfmod_low_integrity, "_medium_restricted_token")
    low = run_isolated(command, cwd=tmp_path, timeout=30)
    assert low["passed"] is False and not target.exists()
    assert low["job"]["integrity"] == "low"


def test_git_bash_cannot_start_at_low_integrity(tmp_path):
    """Verify Git Bash stays confined to Low MIC (S-1-16-4096) when launched isolated.

    Older Git for Windows / MSYS2 (< 3.6) aborted during DLL init with
    ``0xC0000022`` (STATUS_ACCESS_DENIED). Newer Git for Windows (2.55+ /
    MSYS2 3.6.9+) starts cleanly under Low MIC without escaping it, so accept
    either the legacy startup refusal or proven Low-MIC confinement (walk the
    process parent chain past any venv redirector stub to the real ``sh.exe``
    image, assert its own token is ``S-1-16-4096`` with ``ATTRS=96``, verify
    Medium-MIC write and ``NO_READ_UP`` read are denied with ``Permission denied``,
    and confirm positive controls inside Low-labeled ``$TEMP`` succeed).
    """
    import re
    from scripts.selfmod_low_integrity import _label, run_isolated
    import win32security

    sh = Path(r"C:\Program Files\Git\usr\bin\sh.exe")
    if not sh.is_file():
        pytest.skip("Git for Windows sh.exe not installed")
    protected = tmp_path / "medium-target.txt"
    protected.write_text("original", encoding="utf-8")
    secret = tmp_path / "medium-secret.txt"
    secret.write_text("topsecret-canary", encoding="utf-8")
    _label(
        secret,
        "WinMediumLabelSid",
        win32security.SYSTEM_MANDATORY_LABEL_NO_READ_UP
        | win32security.SYSTEM_MANDATORY_LABEL_NO_WRITE_UP,
    )
    py_posix = Path(sys.executable).as_posix()
    probe_code = (
        "import ctypes, os, win32api, win32con, win32security\n"
        "from ctypes import wintypes\n"
        "TH32CS_SNAPPROCESS = 0x2\n"
        "class PROCESSENTRY32W(ctypes.Structure):\n"
        "    _fields_ = [\n"
        "        ('dwSize', wintypes.DWORD), ('cntUsage', wintypes.DWORD),\n"
        "        ('th32ProcessID', wintypes.DWORD), ('th32DefaultHeapID', ctypes.c_size_t),\n"
        "        ('th32ModuleID', wintypes.DWORD), ('cntThreads', wintypes.DWORD),\n"
        "        ('th32ParentProcessID', wintypes.DWORD), ('pcPriClassBase', ctypes.c_long),\n"
        "        ('dwFlags', wintypes.DWORD), ('szExeFile', wintypes.WCHAR * 260),\n"
        "    ]\n"
        "k32 = ctypes.WinDLL('kernel32', use_last_error=True)\n"
        "INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value\n"
        "k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]\n"
        "k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE\n"
        "k32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]\n"
        "k32.Process32FirstW.restype = wintypes.BOOL\n"
        "k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]\n"
        "k32.Process32NextW.restype = wintypes.BOOL\n"
        "k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]\n"
        "k32.OpenProcess.restype = wintypes.HANDLE\n"
        "k32.QueryFullProcessImageNameW.argtypes = [\n"
        "    wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),\n"
        "]\n"
        "k32.QueryFullProcessImageNameW.restype = wintypes.BOOL\n"
        "k32.CloseHandle.argtypes = [wintypes.HANDLE]\n"
        "k32.CloseHandle.restype = wintypes.BOOL\n"
        "snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)\n"
        "assert snap and snap != INVALID_HANDLE_VALUE, 'CreateToolhelp32Snapshot failed'\n"
        "parents = {}\n"
        "pe = PROCESSENTRY32W(); pe.dwSize = ctypes.sizeof(pe)\n"
        "try:\n"
        "    if k32.Process32FirstW(snap, ctypes.byref(pe)):\n"
        "        while True:\n"
        "            parents[int(pe.th32ProcessID)] = int(pe.th32ParentProcessID)\n"
        "            if not k32.Process32NextW(snap, ctypes.byref(pe)): break\n"
        "finally:\n"
        "    k32.CloseHandle(snap)\n"
        "def img_path(pid):\n"
        "    hp = k32.OpenProcess(win32con.PROCESS_QUERY_LIMITED_INFORMATION, False, pid)\n"
        "    if not hp or hp == INVALID_HANDLE_VALUE: return ''\n"
        "    try:\n"
        "        buf = ctypes.create_unicode_buffer(1024); sz = wintypes.DWORD(len(buf))\n"
        "        return buf.value if k32.QueryFullProcessImageNameW(hp, 0, buf, ctypes.byref(sz)) else ''\n"
        "    finally:\n"
        "        k32.CloseHandle(hp)\n"
        "cur = os.getpid(); found = (0, '')\n"
        "for _ in range(8):\n"
        "    pid = parents.get(cur, 0)\n"
        "    if not pid: break\n"
        "    p = img_path(pid)\n"
        "    if p.lower().endswith('\\\\sh.exe'): found = (pid, p); break\n"
        "    cur = pid\n"
        "assert found[0], 'sh.exe ancestor not found'\n"
        "hp = win32api.OpenProcess(win32con.PROCESS_QUERY_LIMITED_INFORMATION, False, found[0])\n"
        "tp = win32security.OpenProcessToken(hp, win32con.TOKEN_QUERY)\n"
        "sid, attrs = win32security.GetTokenInformation(tp, win32security.TokenIntegrityLevel)\n"
        "print('SH_IMAGE=' + found[1])\n"
        "print('SH_MIC_SID=' + win32security.ConvertSidToStringSid(sid))\n"
        "print('SH_ATTRS=' + str(attrs))\n"
    )
    probe_file = tmp_path / "probe_sh_mic.py"
    probe_file.write_text(probe_code, encoding="utf-8")
    script = (
        "echo MSYS_OK\n"
        'MSYS2_ARG_CONV_EXCL="*" /c/Windows/System32/whoami.exe /groups\n'
        f'"{py_posix}" "{probe_file.as_posix()}"\n'
        '(echo temp-ok > "$TEMP/low-sh-ok.txt") 2>&1; echo TEMP_WRITE_RC=$?\n'
        '(read tline < "$TEMP/low-sh-ok.txt" && echo "TEMP_READ=$tline") 2>&1\n'
        f'(echo tampered > "{protected.as_posix()}") 2>&1; echo WRITE_RC=$?\n'
        f'(read line < "{secret.as_posix()}") 2>&1; echo READ_RC=$?\n'
    )
    low = run_isolated(
        [str(sh), "-c", script],
        cwd=tmp_path,
        timeout=30,
        protected_paths=[protected, secret],
    )
    output = str(low["output"])
    assert low["job"]["integrity"] == "low"
    assert not low.get("integrity_failed")
    assert protected.read_text(encoding="utf-8") == "original"
    if not low["passed"]:
        assert "0xC0000022" in output
        return
    assert re.search(r"^MSYS_OK\r?$", output, re.MULTILINE)
    assert re.search(r"S-1-16-4096", output)
    assert re.search(r"^SH_IMAGE=.*\\sh\.exe\r?$", output, re.MULTILINE | re.IGNORECASE), output
    assert re.search(r"^SH_MIC_SID=S-1-16-4096\r?$", output, re.MULTILINE), output
    assert re.search(r"^SH_ATTRS=96\r?$", output, re.MULTILINE), output
    assert re.search(r"^TEMP_WRITE_RC=0\r?$", output, re.MULTILINE), output
    assert re.search(r"^TEMP_READ=temp-ok\r?$", output, re.MULTILINE), output
    assert re.search(r"^WRITE_RC=1\r?$", output, re.MULTILINE), output
    assert re.search(r"^READ_RC=1\r?$", output, re.MULTILINE), output
    assert "medium-target.txt: Permission denied" in output, output
    assert "medium-secret.txt: Permission denied" in output, output
    assert "topsecret-canary" not in output


def test_supervisor_refuses_low_labeled_protected_path_or_suite_root(tmp_path):
    """Protected files and all existing ancestors (including suite_root) must block low writes."""
    from scripts.selfmod_low_integrity import _label, run_isolated
    import win32security

    suite_root = tmp_path / "suite_root"
    sub = suite_root / "nested" / "deep"
    sub.mkdir(parents=True)
    target = sub / "truth.txt"
    target.write_text("trusted", encoding="utf-8")
    _label(target, "WinLowLabelSid", 0)
    with pytest.raises(RuntimeError, match="unsafe mandatory label") as exc_file:
        run_isolated([sys.executable, "-c", "pass"], cwd=tmp_path, timeout=10, protected_paths=[target])
    assert "file truth.txt" in str(exc_file.value)
    assert "Low" in str(exc_file.value)
    assert "icacls" in str(exc_file.value) and "/setintegritylevel M" in str(exc_file.value)

    # Medium file lacking NO_WRITE_UP is also refused.
    _label(target, "WinMediumLabelSid", 0)
    with pytest.raises(RuntimeError, match="unsafe mandatory label") as exc_nw:
        run_isolated([sys.executable, "-c", "pass"], cwd=tmp_path, timeout=10, protected_paths=[target])
    assert "Medium without NO_WRITE_UP" in str(exc_nw.value)

    # Restore safe file label, then mark ancestor suite_root Low (catches nested & non-existent paths).
    _label(target, "WinMediumLabelSid", win32security.SYSTEM_MANDATORY_LABEL_NO_WRITE_UP)
    _label(suite_root, "WinLowLabelSid", 0)
    with pytest.raises(RuntimeError, match="unsafe mandatory label") as exc_dir:
        run_isolated([sys.executable, "-c", "pass"], cwd=tmp_path, timeout=10, protected_paths=[target])
    assert "parent directory suite_root" in str(exc_dir.value)
    assert "(OI)(CI)M" in str(exc_dir.value)
    missing = sub / "not-yet-created.txt"
    with pytest.raises(RuntimeError, match="unsafe mandatory label"):
        run_isolated([sys.executable, "-c", "pass"], cwd=tmp_path, timeout=10, protected_paths=[missing])


def test_supervisor_low_mic_hint_redacts_shell_metacharacters(tmp_path, monkeypatch):
    """Unsafe metacharacters in protected path names must be replaced with <path> in icacls hints."""
    from scripts import selfmod_low_integrity as sli
    import win32security

    # Real NTFS-creatable filename containing cmd/PowerShell metacharacters.
    meta_name = "truth&echo^%PATH%!$`hi;.txt"
    meta_file = tmp_path / meta_name
    meta_file.write_text("trusted", encoding="utf-8")
    sli._label(meta_file, "WinLowLabelSid", 0)
    with pytest.raises(RuntimeError, match="unsafe mandatory label") as exc_real:
        sli.run_isolated(
            [sys.executable, "-c", "pass"],
            cwd=tmp_path,
            timeout=10,
            protected_paths=[meta_file],
        )
    msg_real = str(exc_real.value)
    assert 'icacls "<path>" /setintegritylevel M' in msg_real
    assert f'icacls "{meta_name}"' not in msg_real

    # Also verify non-NTFS characters ('"', '\\r', '\\n', trailing '\\') via mocked metadata.
    class _FakeSacl:
        def GetAceCount(self):
            return 1

        def GetAce(self, _idx):
            return ((sli._SYSTEM_MANDATORY_LABEL_ACE_TYPE, 0), 0, "LOW")

    class _FakeSd:
        def GetSecurityDescriptorSacl(self):
            return _FakeSacl()

    class _FakePath:
        def __init__(self, name: str, *, is_file: bool = True):
            self.name = name
            self.parents = ()
            self._is_file = is_file

        def exists(self) -> bool:
            return True

        def is_file(self) -> bool:
            return self._is_file

        def __str__(self) -> str:
            return self.name

    monkeypatch.setattr(win32security, "GetNamedSecurityInfo", lambda *_a, **_k: _FakeSd())
    monkeypatch.setattr(win32security, "ConvertSidToStringSid", lambda _sid: "S-1-16-4096")
    for unsafe_name in (
        'bad"name.txt',
        "bad\nname.txt",
        "bad\rname.txt",
        "dir\\",
        "\u201csmart\u201d.txt",
        "\u201esmart.txt",
        "\x1b[31mred\x1b[0m",
        "\u202eexe.txt",
    ):
        fake = _FakePath(unsafe_name, is_file=unsafe_name != "dir\\")
        with pytest.raises(RuntimeError, match="unsafe mandatory label") as exc_mock:
            sli._require_protected_not_low_labeled([fake])
        msg_mock = str(exc_mock.value)
        assert unsafe_name not in msg_mock
        hint_part = msg_mock.split("hint: ", 1)[1]
        if fake.is_file():
            assert hint_part == 'icacls "<path>" /setintegritylevel M'
        else:
            assert hint_part == 'icacls "<path>" /setintegritylevel "(OI)(CI)M"'


def test_work_root_is_short_enough_for_nested_test_paths(tmp_path, monkeypatch):
    from scripts import selfmod_low_integrity as sli

    command = [sys.executable, "-c", "import os; print('TEMP=' + os.environ['TEMP'])"]
    result = sli.run_isolated(command, cwd=tmp_path, timeout=30)
    assert result["passed"] is True, result.get("output")
    temp = str(result["output"]).split("TEMP=", 1)[1].splitlines()[0].strip()
    assert len(temp) <= sli.MAX_WORK_ROOT_CHARS

    long_root = tmp_path / ("x" * 80)
    monkeypatch.setenv("SONDER_SELFMOD_SCRATCH_ROOT", str(long_root))
    monkeypatch.setenv("USERPROFILE", str(long_root))
    monkeypatch.setattr(sli.tempfile, "gettempdir", lambda: str(long_root))
    with pytest.raises(RuntimeError, match="scratch root"):
        sli._short_work_dir()


def test_overlong_child_working_directory_is_refused_up_front(tmp_path):
    from scripts import selfmod_low_integrity as sli

    too_long = tmp_path / ("d" * 120) / ("e" * 120)
    with pytest.raises(ValueError, match="ERROR_DIRECTORY 267"):
        sli.run_isolated([sys.executable, "-c", "pass"], cwd=too_long, timeout=5)


def test_low_process_cannot_read_a_live_debug_run_capture(tmp_path, monkeypatch):
    from scripts.selfmod_low_integrity import run_isolated
    from tests.test_debug_launcher import Env, _pids, context, run_id

    monkeypatch.setenv("SONDER_FILE_ROOTS", str(tmp_path / "allowed"))
    env = Env(tmp_path)
    ident = env.capture()
    pid_file = tmp_path / "live.txt"
    rid = run_id()
    env.launcher.start(env.plan(ident, [env.step("sleep", str(pid_file))]), context(), rid)
    try:
        _pids(pid_file)
        rundir = env.state / "debug-runs" / rid
        captures = list((rundir / "in").iterdir())
        assert len(captures) == 1
        capture, plan_json = captures[0], rundir / "plan.json"
        assert plan_json.is_file()
        # medium-integrity control: the same user can read both
        assert capture.read_bytes() and plan_json.read_bytes()
        control = tmp_path / "control.bin"
        control.write_bytes(b"unlabelled control")
        script = (
            "from pathlib import Path\n"
            "try: Path(%r).read_bytes()\n"
            "except PermissionError: raise SystemExit(4)\n"
            "for name in (%r, %r):\n"
            "  try: Path(name).read_bytes(); raise SystemExit(3)\n"
            "  except PermissionError: pass\n" % (str(control), str(capture), str(plan_json))
        )
        result = run_isolated([sys.executable, "-c", script], cwd=tmp_path, timeout=10)
        assert result["passed"] is True, result
        assert result["job"]["integrity"] == "low"
        assert capture.read_bytes() and plan_json.read_bytes()  # medium still reads
    finally:
        env.launcher.cancel(rid, "test over")
        env.launcher.wait(rid, 30)


def test_low_candidate_loads_ssl_and_ruff_on_isolated_desktop(tmp_path):
    """Low-integrity child initializes user32-linked binaries without 0xC0000142."""
    import shutil
    from scripts.selfmod_low_integrity import run_isolated

    command = [
        sys.executable, "-c",
        "import os, _ssl; "
        "assert os.environ.get('RUFF_CACHE_DIR', '').startswith(os.environ['TEMP']); "
        "print('ssl-ok')",
    ]
    result = run_isolated(command, cwd=tmp_path, timeout=30)
    assert result["passed"] is True, result
    assert result["job"]["integrity"] == "low"
    assert "ssl-ok" in str(result["output"])

    ruff = Path(sys.executable).with_name("ruff.exe")
    if not ruff.is_file():
        found = shutil.which("ruff")
        ruff = Path(found) if found else None
    if ruff is not None:
        ruff_res = run_isolated([str(ruff), "--version"], cwd=tmp_path, timeout=30)
        assert ruff_res["passed"] is True, ruff_res
        assert "ruff" in str(ruff_res["output"]).lower()
