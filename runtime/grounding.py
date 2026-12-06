"""grounding — sandboxed code execution for Sonder Runtime's grounded-practice loop.

Stdlib only. Pulls a fenced python code block out of a model response and
actually runs it (optionally with an appended assertion-based check) in a
subprocess, so pass/fail is grounded in real execution rather than a model's
own say-so.
"""
import contextlib
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import sonder_logging

_CODE_BLOCK_RE = re.compile(r"```([^\n`]*)\n(.*?)```", re.DOTALL)
_FILE_INFO_RE = re.compile(r"(?:^|\s)(?:file|path)\s*[:=]\s*([^\s`]+)", re.IGNORECASE)
_FILE_FIRST_LINE_RE = re.compile(
    r"^\s*(?://|#|<!--)\s*(?:file|path)\s*[:=]\s*([^\s<]+)\s*(?:-->)?\s*$",
    re.IGNORECASE,
)
DEFAULT_TIMEOUT = 8
MAX_TIMEOUT = 60
# Inline `python -c` runner limit, well under Windows' ~32K command line.
_MAX_INLINE_RUNNER_CHARS = 24_000
RUNNABLE_FENCE_LANGS = {
    "py": "python",
    "python": "python",
    "js": "javascript",
    "node": "javascript",
    "javascript": "javascript",
    "powershell": "powershell",
    "pwsh": "powershell",
    "ps1": "powershell",
    "c++": "cpp",
    "cpp": "cpp",
    "cxx": "cpp",
    "cc": "cpp",
    "c99": "c",
    "c": "c",
    "c11": "c",
    "csharp": "csharp",
    "cs": "csharp",
    "c#": "csharp",
    "shell": "bash",
    "bash": "bash",
    "zsh": "bash",
    "sh": "bash",
    "rb": "ruby",
    "ruby": "ruby",
    "perl": "perl",
    "pl": "perl",
    "php": "php",
    "lua": "lua",
    "rscript": "r",
    "r": "r",
    "go": "go",
    "golang": "go",
    "java": "java",
    "ts": "typescript",
    "typescript": "typescript",
    "rust": "rust",
    "rs": "rust",
    "dart": "dart",
    "zig": "zig",
    "kotlin": "kotlin",
    "kt": "kotlin",
    "swift": "swift",
    "ex": "elixir",
    "exs": "elixir",
    "elixir": "elixir",
    "scala": "scala",
    "haskell": "haskell",
    "hs": "haskell",
    "jl": "julia",
    "julia": "julia",
    "nim": "nim",
    "sqlite": "sql",
    "sql": "sql",
    "sqlite3": "sql",
    "bat": "batch",
    "batch": "batch",
    "cmd": "batch",
}

# Formal proof fences are selectable by ``extract_code_block`` but are not
# executable through the general-purpose /run language surface. They go to the
# dedicated Lean verifier, which applies trust-gap checks and the pinned Lake
# environment before invoking the kernel.
EXTRACTION_FENCE_LANGS = {
    "lean": "lean",
    "lean4": "lean",
}


def normalize_language(language):
    lang = (language or "python").strip().lower()
    return RUNNABLE_FENCE_LANGS.get(
        lang, EXTRACTION_FENCE_LANGS.get(lang, lang),
    )


_LANG_FENCE = {
    "python": "python",
    "javascript": "javascript",
    "powershell": "powershell",
    "cpp": "cpp",
    "csharp": "csharp",
    "bash": "bash",
    "ruby": "ruby",
    "perl": "perl",
    "php": "php",
    "lua": "lua",
    "haskell": "haskell",
    "hs": "haskell",
    "julia": "julia",
    "jl": "julia",
    "nim": "nim",
    "sql": "sql",
    "sqlite": "sql",
    "sqlite3": "sql",
    "batch": "batch",
    "bat": "batch",
    "cmd": "batch",
    "r": "r",
    "go": "go",
    "java": "java",
    "typescript": "typescript",
    "rust": "rust",
}


def extract_code_block(text, language=None):
    """Return the best runnable code block from a model response.

    By default this returns Python, preferring explicit python fences and
    ignoring bare shell-command blocks such as `/run python file.py`. Pass a
    language to select a runnable non-Python fence.
    """
    blocks = [
        ((lang or "").strip().lower(), body.strip())
        for lang, body in _CODE_BLOCK_RE.findall(text or "")
    ]
    if language is None:
        for lang, code in reversed(blocks):
            first = (lang.split() or [""])[0]
            if first and normalize_language(first) == "python":
                return code
        for lang, code in reversed(blocks):
            if lang == "" and not _looks_like_shell_block(code):
                return code
        return None
    want = normalize_language(language)
    for lang, code in reversed(blocks):
        first = (lang.split() or [""])[0]
        if normalize_language(first) == want:
            return code
    return None


def _fence_language(info):
    first = ((info or "").strip().split() or [""])[0].lower()
    return RUNNABLE_FENCE_LANGS.get(first)


def extract_runnable_code_block(text):
    """Return {"language": ..., "code": ...} for the best single runnable block.

    Unlike extract_code_block(), this accepts non-Python runnable fences for the
    user-facing /run command. Bare fences are treated as Python unless they look
    like shell commands.
    """
    blocks = [
        ((lang or "").strip(), body.strip())
        for lang, body in _CODE_BLOCK_RE.findall(text or "")
    ]
    for info, body in reversed(blocks):
        language = _fence_language(info)
        if language:
            return {"language": language, "code": body}
    for info, body in reversed(blocks):
        if not (info or "").strip() and not _looks_like_shell_block(body):
            return {"language": "python", "code": body}
    return None


def _path_from_fence(info, body):
    m = _FILE_INFO_RE.search(info or "")
    if m:
        return m.group(1), body
    lines = (body or "").splitlines()
    if lines:
        m = _FILE_FIRST_LINE_RE.match(lines[0])
        if m:
            return m.group(1), "\n".join(lines[1:]).lstrip("\n")
    return None, body


def extract_project_files(text):
    """Extract multi-file project blocks from Markdown fences.

    Supported forms:
      ```file:src/main.cpp
      ...
      ```

      ```cpp file=src/main.cpp
      ...
      ```

      ```cpp
      // file: src/main.cpp
      ...
      ```
    """
    files = []
    for info, body in _CODE_BLOCK_RE.findall(text or ""):
        path, content = _path_from_fence(info, body)
        if path:
            files.append({"path": path.strip(), "content": content.strip()})
    return files


def _looks_like_shell_block(body):
    lines = [line.strip() for line in (body or "").splitlines() if line.strip()]
    if not lines:
        return True
    first = lines[0].lower()
    shell_prefixes = (
        "/run ",
        "$ ",
        "> ",
        "python ",
        "python3 ",
        "py ",
        "pip ",
        "cd ",
        "bash ",
        "sh ",
        "powershell ",
        "pwsh ",
    )
    return first.startswith(shell_prefixes)


def _decode_timeout_stream(value):
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def clamp_timeout(timeout, default=DEFAULT_TIMEOUT, maximum=MAX_TIMEOUT):
    try:
        value = int(timeout)
    except (TypeError, ValueError):
        value = default
    return max(1, min(value, maximum))


def _scratch_cwd():
    """A throwaway working directory for generated code.

    Generated code is untrusted model output. With no explicit cwd the child
    inherits this process's, which for the nightly job is the Sonder source
    tree, so a relative-path write lands in the repository. Not hypothetical:
    an overnight PowerShell candidate created a stray file named "2" in the
    repo root through a mis-typed redirect.
    """
    return tempfile.mkdtemp(prefix="sonder-gen-")


_DRAIN_GRACE = 5


class _WindowsJob:
    """Kill-on-close Job Object holding one child and all its descendants."""

    def __init__(self):
        import ctypes
        from ctypes import wintypes

        class _Basic(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class _Extended(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", _Basic),
                ("IoInfo", ctypes.c_uint64 * 6),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateJobObjectW.restype = wintypes.HANDLE
        k32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
        k32.SetInformationJobObject.argtypes = [
            wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD,
        ]
        k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        self._k32 = k32
        self._handle = k32.CreateJobObjectW(None, None)
        if not self._handle:
            raise OSError("CreateJobObjectW failed")
        info = _Extended()
        info.BasicLimitInformation.LimitFlags = 0x2000  # KILL_ON_JOB_CLOSE
        if not k32.SetInformationJobObject(
            self._handle, 9, ctypes.byref(info), ctypes.sizeof(info),
        ):
            self.close()
            raise OSError("SetInformationJobObject failed")

    def assign(self, proc):
        return bool(self._k32.AssignProcessToJobObject(
            self._handle, int(proc._handle),
        ))

    def terminate(self):
        self._k32.TerminateJobObject(self._handle, 1)

    def close(self):
        if self._handle:
            self._k32.CloseHandle(self._handle)
            self._handle = None


def _kill_tree(proc, job):
    """Kill the child and every descendant, including orphaned grandchildren."""
    if os.name == "nt":
        if job is not None:
            job.terminate()
        else:
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                subprocess.run(
                    ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                    stdin=subprocess.DEVNULL, capture_output=True, timeout=10,
                )
    else:
        import signal
        with contextlib.suppress(OSError):
            os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(OSError):
        proc.kill()


def _run_tree(command, input_text=None, timeout=DEFAULT_TIMEOUT, cwd=None, env=None):
    """Run ``command`` and return a CompletedProcess, bounded by ``timeout``.

    The child runs in its own Job Object (Windows) or session (POSIX). On
    timeout the whole tree is killed and the pipes are drained for at most
    a few seconds, so a grandchild that inherited the pipes cannot stall the
    caller past the bound (on Windows the pipe reader threads are abandoned
    rather than closed, since closing would block on them). Raises subprocess.TimeoutExpired carrying the
    partial output; spawn failures propagate unchanged.
    """
    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(
        command,
        stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=cwd,
        env=env,
        **kwargs,
    )
    job = None
    if os.name == "nt":
        try:
            job = _WindowsJob()
            if not job.assign(proc):
                job.close()
                job = None
        except OSError:
            job = None
    try:
        try:
            out, err = proc.communicate(input=input_text, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            out, err = exc.stdout, exc.stderr
            _kill_tree(proc, job)
            try:
                out, err = proc.communicate(timeout=_DRAIN_GRACE)
            except subprocess.TimeoutExpired as drain:
                out = drain.stdout if drain.stdout is not None else out
                err = drain.stderr if drain.stderr is not None else err
                if os.name != "nt":
                    # On Windows communicate() reads the pipes in daemon
                    # threads that hold the BufferedReader lock while blocked,
                    # so close() here would block until the grandchild exits.
                    # Those threads are left behind instead.
                    for stream in (proc.stdout, proc.stderr):
                        with contextlib.suppress(OSError, ValueError):
                            stream.close()
            raise subprocess.TimeoutExpired(
                command, timeout, output=out, stderr=err,
            ) from None
        return subprocess.CompletedProcess(command, proc.returncode, out, err)
    finally:
        if job is not None:
            job.terminate()
            job.close()
        elif proc.poll() is None:
            _kill_tree(proc, None)


def run_code_detail(
    code,
    extra="",
    timeout=DEFAULT_TIMEOUT,
    interp=None,
    stdin="",
    compile_first=False,
):
    """Run code in a fresh subprocess and return structured execution details."""
    timeout = clamp_timeout(timeout)
    interp = interp or sys.executable
    src = code + (("\n\n" + extra) if extra else "")
    # Candidate code can read its own source through __file__. Keep the check
    # and completion token out of that file, while still detecting early exit.
    sentinel = "__SONDER_CHECKS_DONE_%s__" % secrets.token_hex(16) if extra else ""
    # Keep generated scripts and their import root in one owned tree.
    scratch = _scratch_cwd()
    path = runner_path = None
    try:
        fd, path = tempfile.mkstemp(suffix=".py", dir=scratch)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(code)
        try:
            if compile_first:
                try:
                    compile(src, path, "exec")
                except (SyntaxError, ValueError, OverflowError) as exc:
                    return {
                        "ok": False,
                        "returncode": 1,
                        "stdout": "",
                        "stderr": "compile failed\n%s" % exc,
                        "timeout": timeout,
                        "timed_out": False,
                        "error": "",
                    }
            command = [interp, path]
            if sentinel:
                runner = (
                    "import runpy as _sonder_runpy\n"
                    "_sonder_vars = _sonder_runpy.run_path(%r, run_name='__main__')\n"
                    "exec(%r, _sonder_vars)\n"
                    "import sys as _sonder_sys\n"
                    "_sonder_sys.__stdout__.write(%r)\n"
                    "_sonder_sys.__stdout__.flush()\n"
                ) % (path, extra, "\n" + sentinel + "\n")
                command = [interp, "-c", runner]
            if sentinel and len(runner) > _MAX_INLINE_RUNNER_CHARS:
                # Windows caps a command line near 32K characters; a large check
                # suite runs from a second file instead (readable by the
                # candidate, so this path only guards against accidental exits).
                rfd, runner_path = tempfile.mkstemp(suffix=".py", dir=scratch)
                with os.fdopen(rfd, "w", encoding="utf-8") as rf:
                    rf.write(runner)
                command = [interp, runner_path]
            p = _run_tree(
                command,
                input_text=stdin or "",
                timeout=timeout,
                cwd=scratch,
                env=sonder_logging.child_environment(),
            )
            stdout, stderr = p.stdout or "", p.stderr or ""
            checks_finished = not sentinel or sentinel in stdout
            if sentinel:
                stdout = stdout.replace("\n" + sentinel + "\n", "").replace(sentinel, "")
                if not checks_finished:
                    stderr += (
                        "\nthe program exited before the appended checks "
                        "finished; they did not run"
                    )
            return {
                "ok": p.returncode == 0 and checks_finished,
                "returncode": p.returncode,
                "stdout": stdout.strip(),
                "stderr": stderr.strip(),
                "timeout": timeout,
                "timed_out": False,
                "error": "",
            }
        except subprocess.TimeoutExpired as exc:
            return {
                "ok": False,
                "returncode": None,
                "stdout": _decode_timeout_stream(exc.stdout).strip(),
                "stderr": _decode_timeout_stream(exc.stderr).strip(),
                "timeout": timeout,
                "timed_out": True,
                "error": "timed out after %ss" % timeout,
            }
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
        for script_path in (runner_path, path):
            if script_path:
                with contextlib.suppress(OSError):
                    os.unlink(script_path)


def format_run_result(result):
    """Format a structured run result for humans using the REPL/HTTP /run command."""
    if result.get("timed_out"):
        status = "timed out"
    else:
        status = "ok" if result.get("ok") else "failed"
    rc = result.get("returncode")
    lines = [
        "status: %s" % status,
        "timeout: %ss" % result.get("timeout"),
        "returncode: %s" % ("(none)" if rc is None else rc),
    ]
    if result.get("error"):
        lines.append("error: %s" % result["error"])
    stdout = result.get("stdout") or ""
    stderr = result.get("stderr") or ""
    if "EOFError" in stderr:
        lines.append(
            "note: this program tried to read keyboard input, but /run is "
            "non-interactive. Generate a scripted smoke test or pass data another way."
        )
    if result.get("timed_out"):
        lines.append(
            "note: the process was still running. For /run, games and demos need "
            "a bounded smoke-test path or an auto-exit timer."
        )
    if stdout:
        lines.extend(["", "stdout:", stdout])
    if stderr:
        lines.extend(["", "stderr:", stderr])
    if not stdout and not stderr:
        lines.extend(["", "(no stdout/stderr captured)"])
    return "\n".join(lines)


def run_code(code, extra="", timeout=DEFAULT_TIMEOUT, interp=None, compile_first=True):
    """Run `code` (plus optional `extra` appended, e.g. assertions) in a fresh
    subprocess. Returns (ok, output) where ok is True iff the process exited 0,
    and output is combined stdout+stderr.
    """
    result = run_code_detail(
        code,
        extra=extra,
        timeout=timeout,
        interp=interp,
        compile_first=compile_first,
    )
    output = "\n".join(
        part for part in (
            result.get("stdout") or "",
            result.get("stderr") or "",
            result.get("error") or "",
        )
        if part
    ).strip()
    return result.get("ok") is True, output


def compile_code(code, timeout=8, interp=None):
    """Syntax-compile Python code without executing it."""
    interp = interp or sys.executable
    fd, path = tempfile.mkstemp(suffix=".py")
    bytecode_path = path + "c"
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(code)
        try:
            c = subprocess.run(
                [
                    interp,
                    "-c",
                    (
                        "import py_compile,sys; "
                        "py_compile.compile(sys.argv[1], cfile=sys.argv[2], "
                        "doraise=True)"
                    ),
                    path,
                    bytecode_path,
                ],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout,
                env=sonder_logging.child_environment(),
            )
            if c.returncode == 0:
                return True, "compiled"
            return False, ("compile failed\n" + ((c.stdout or "") + (c.stderr or "")).strip()).strip()
        except subprocess.TimeoutExpired:
            return False, "(timed out after %ss)" % timeout
    finally:
        # py_compile otherwise leaves a unique .pyc in the shared temp cache.
        for temporary_path in (path, bytecode_path):
            try:
                os.unlink(temporary_path)
            except OSError:
                pass


def _combine(proc):
    return ((proc.stdout or "") + (proc.stderr or "")).strip()


def _missing(exe):
    return False, "missing runtime/compiler: %s" % exe


def _run_cmd(cmd, timeout, cwd=None, input_text=None):
    disposable = _scratch_cwd() if cwd is None else ""
    try:
        p = _run_tree(
            cmd, input_text=input_text, timeout=timeout, cwd=cwd or disposable,
            env=sonder_logging.child_environment(),
        )
        return p.returncode == 0, _combine(p)
    except FileNotFoundError:
        return _missing(cmd[0])
    except subprocess.TimeoutExpired:
        return False, "(timed out after %ss)" % timeout
    finally:
        if disposable:
            shutil.rmtree(disposable, ignore_errors=True)


# Appended checks run after the candidate code, so code that terminates the
# process successfully first (process.exit(0), PowerShell ``exit 0``,
# std::exit(0), Environment.Exit(0)) would pass without one check running.
# As in ``run_code_detail`` for Python, a per-run random sentinel is emitted
# only after the checks finish; a run without it fails, and the sentinel is
# stripped from the reported output.
#
# The sentinel never appears in a file, argument or environment variable the
# candidate can read (its own source, the compiled binary, the command line,
# /proc/self/environ).  The child receives it on stdin, and trusted wrapper
# code drains stdin before candidate code runs and keeps it in a variable the
# candidate does not name.  The checks text is read before candidate code runs
# too, so a candidate cannot blank or rewrite the checks file.
#
# This is a mitigation, not a defence against a hostile candidate: candidate
# code shares the process with the checks, so code written to attack the
# runner can still obtain the sentinel.  Known routes: PowerShell
# ``Get-Variable -Scope`` on the bootstrap's variable, C++ static initializers
# and C# module initializers that read stdin before the wrapper ``main`` does,
# memory scans, and monkey-patching the runner (the Python path has the same
# limit).  Closing them needs process isolation between candidate and checks;
# tests/test_grounding_language_check_sentinel.py pins the first two as strict
# xfails.
_CHECKS_NOT_FINISHED = (
    "the program exited before the appended checks finished; they did not run"
)


def _checks_sentinel():
    return "__SONDER_CHECKS_DONE_%s__" % secrets.token_hex(16)


def _finish_checked_run(result, sentinel):
    ok, out = result
    if not sentinel:
        return ok, out
    finished = sentinel in out
    out = out.replace("\n" + sentinel + "\n", "").replace(sentinel, "").strip()
    if not finished:
        out = (out + "\n" + _CHECKS_NOT_FINISHED).strip()
    return ok and finished, out


# Run as ``node -e <this> <code.js> <checks.js>``.  It drains stdin into a
# closure local first (the candidate then reads EOF, as with the old DEVNULL
# stdin), then runs the candidate and the checks as two scripts in one realm:
# top-level declarations stay shared as in the old single concatenated file,
# while a candidate top-level ``return`` is a syntax error instead of a way to
# skip the checks.  ``require``, ``module``, ``__filename`` and
# ``require.main === module`` keep their CommonJS meaning for the candidate.
# fs.writeSync is synchronous, so the sentinel cannot be lost to a buffered
# stream or reordered after a later process.exit().
_JAVASCRIPT_CHECKS_BOOTSTRAP = r"""(() => {
'use strict';
const fs = require('fs'), vm = require('vm'), path = require('path'), Module = require('module');
const writeSync = fs.writeSync, readFileSync = fs.readFileSync, runInThisContext = vm.runInThisContext;
const chunks = [], buf = Buffer.alloc(256);
for (;;) {
  let n = 0;
  try { n = fs.readSync(0, buf, 0, buf.length, null); }
  catch (error) { if (error.code === 'EOF') break; throw error; }
  if (n === 0) break;
  chunks.push(buf.toString('latin1', 0, n));
}
const sentinel = chunks.join('').trim();
const codeFile = process.argv[1], checksFile = process.argv[2];
// Both texts are read before any candidate code runs: the checks file sits in
// a directory the candidate can write and its path is in process.argv.
const codeSource = readFileSync(codeFile, 'utf8');
const checksSource = readFileSync(checksFile, 'utf8');
const mod = { exports: {}, filename: codeFile, id: '.', loaded: false };
const req = Module.createRequire(codeFile);
req.main = mod;
globalThis.module = mod;
globalThis.exports = mod.exports;
globalThis.require = req;
globalThis.__filename = codeFile;
globalThis.__dirname = path.dirname(codeFile);
runInThisContext(codeSource, { filename: codeFile });
runInThisContext(checksSource, { filename: checksFile });
if (!sentinel) throw new Error('no completion token on stdin');
writeSync(1, '\n' + sentinel + '\n');
})();
"""


def _powershell_checks_bootstrap(code_path, checks_path):
    """``-Command`` text that runs the candidate, then the checks.

    The sentinel is read from stdin into a private variable before either
    runs.  Both run as script blocks, not script files, so ``exit`` anywhere
    (including inside a candidate function the checks call) ends the process
    before the sentinel write, ``break`` outside a loop unwinds the whole
    command, and a candidate top-level ``return`` ends only the candidate
    block.  The checks file ends by capturing ``$?``: a final check statement
    that failed without terminating (Write-Error, a failing native command)
    fails the run instead of reading as a pass.

    Both files are read and parsed before any candidate code runs (the checks
    file sits in a directory the candidate can write, and its path is in the
    command line), and the checks block is held in a ``Constant`` variable of
    the shared scope so the dot-sourced candidate cannot reassign it.
    """
    def quoted(path):
        return "'%s'" % path.replace("'", "''")

    return (
        "$private:sonderSentinel = [Console]::In.ReadToEnd().Trim()\n"
        "$private:sonderOut = [Console]::Out\n"
        "$private:sonderCandidate = [scriptblock]::Create([System.IO.File]::ReadAllText(%s))\n"
        "$private:sonderChecks = [scriptblock]::Create([System.IO.File]::ReadAllText(%s))\n"
        "$global:__sonder_checks_ok = $false\n"
        "& {\n"
        "    Set-Variable -Name __sonder_checks_block -Value $args[1] -Option Constant\n"
        "    . $args[0]\n"
        "    . $__sonder_checks_block\n"
        "    $global:__sonder_checks_ok = $__sonder_checks_ok\n"
        "} $private:sonderCandidate $private:sonderChecks\n"
        "if (-not $private:sonderSentinel) { exit 1 }\n"
        "$private:sonderOut.Write(\"`n\" + $private:sonderSentinel + \"`n\")\n"
        "$private:sonderOut.Flush()\n"
        "if (-not $global:__sonder_checks_ok) { exit 1 }\n"
    ) % (quoted(code_path), quoted(checks_path))


_POWERSHELL_CHECKS_TRAILER = "\n$__sonder_checks_ok = $?\n"


_CPP_MAIN_RE = re.compile(r"\bint\s+main\s*\(([^)]*)\)\s*\{")
_CSHARP_MAIN_RE = re.compile(r"\bstatic\s+(?:async\s+)?[\w.<>]+\s+(Main)\s*\(")
_CPP_RAW_STRING_PREFIXES = frozenset(("R", "u8R", "uR", "UR", "LR"))


class _ChecksNotInstrumentable(ValueError):
    """The checks define an entry point whose body cannot be delimited."""


def _mask_c_like(source):
    """Same-length copy of C/C++/C# ``source`` with comments and literals blanked.

    Comments, string literals (C++ raw ``R"d(...)d"``, C# verbatim ``@"..."``
    and C# 11 raw triple-quoted literals included) and character literals
    become spaces (newlines are kept), and a C++14 digit separator ``'``
    becomes a space, so offsets found in the result index the original text.
    """
    out = list(source)
    length = len(source)

    def blank(start, end):
        for position in range(start, min(end, length)):
            if out[position] != "\n":
                out[position] = " "

    index = 0
    while index < length:
        char = source[index]
        pair = source[index:index + 2]
        if pair == "//":
            end = source.find("\n", index)
            end = length if end < 0 else end
        elif pair == "/*":
            end = source.find("*/", index + 2)
            end = length if end < 0 else end + 2
        elif char in "\"'":
            start = index
            while start > 0 and (source[start - 1].isalnum() or source[start - 1] in "_@$"):
                start -= 1
            prefix = source[start:index]
            end = -1
            if char == "'" and prefix[:1].isdigit():
                end = index + 1  # digit separator, as in 1'000'000
            elif char == '"' and prefix in _CPP_RAW_STRING_PREFIXES:
                paren = source.find("(", index + 1, index + 18)
                if paren > 0:
                    closing = ")" + source[index + 1:paren] + '"'
                    found = source.find(closing, paren + 1)
                    end = length if found < 0 else found + len(closing)
            elif char == '"' and "@" in prefix:
                end = index + 1
                while end < length:
                    if source[end] == '"':
                        if source[end + 1:end + 2] != '"':
                            break
                        end += 1
                    end += 1
                end += 1
            elif source.startswith('"""', index):
                quotes = len(source[index:]) - len(source[index:].lstrip('"'))
                found = source.find('"' * quotes, index + quotes)
                end = length if found < 0 else found + quotes
            if end < 0:
                end = index + 1
                while end < length and source[end] not in (char, "\n"):
                    end += 2 if source[end] == "\\" else 1
                end += 1
        else:
            index += 1
            continue
        blank(index, end)
        index = max(end, index + 1)
    return "".join(out)


def _matching_brace(source, open_index):
    """Index of the ``}`` closing the ``{`` at ``open_index`` (C-like lexing)."""
    depth, index, length = 0, open_index, len(source)
    while index < length:
        char = source[index]
        pair = source[index:index + 2]
        if pair == "//":
            index = source.find("\n", index)
            if index < 0:
                return -1
            continue
        if pair == "/*":
            index = source.find("*/", index + 2)
            if index < 0:
                return -1
            index += 2
            continue
        if char in "\"'":
            index += 1
            while index < length and source[index] != char:
                index += 2 if source[index] == "\\" else 1
            index += 1
            continue
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return index
        index += 1
    return -1


def _cpp_checked_source(code, extra):
    """Run the checks' ``main`` as a function, then emit the sentinel.

    The wrapper ``main`` reads the sentinel from stdin before calling the
    checks and echoes it after they return; no sentinel is compiled in.
    Returns ``None`` when the checks define no ``int main(...)`` (nothing to
    instrument).  ``return 0;`` is added at the end of the renamed body
    because falling off a non-``main`` function is undefined.

    The entry point and its closing brace are located on a copy with
    comments and literals blanked, so a commented-out or quoted ``main`` is
    never the one renamed.  A ``main`` whose closing brace cannot be found
    raises ``_ChecksNotInstrumentable`` rather than running uninstrumented.
    """
    masked = _mask_c_like(extra)
    match = _CPP_MAIN_RE.search(masked)
    if not match:
        return None
    close = _matching_brace(masked, match.end() - 1)
    if close < 0:
        raise _ChecksNotInstrumentable("checks entry point has no matching closing brace")
    entry = "__sonder_checks_main_%s" % secrets.token_hex(8)
    params = match.group(1).strip()
    takes_args = bool(params) and params != "void"
    renamed = (
        extra[:match.start()]
        + "int %s(%s) {" % (entry, extra[match.start(1):match.end(1)])
        + extra[match.end():close] + "\nreturn 0;\n" + extra[close:]
    )
    wrapper = (
        "\n#include <cstdio>\n"
        "#include <string>\n"
        "int main(int argc, char** argv) {\n"
        "    (void)argc; (void)argv;\n"
        "    std::string sonder_sentinel;\n"
        "    for (int ch = std::getchar(); ch != EOF; ch = std::getchar()) {\n"
        "        if (ch != '\\r' && ch != '\\n') sonder_sentinel.push_back(static_cast<char>(ch));\n"
        "    }\n"
        "    if (sonder_sentinel.empty()) return 1;\n"
        "    int sonder_checks_rc = %s(%s);\n"
        "    std::fputs(\"\\n\", stdout);\n"
        "    std::fputs(sonder_sentinel.c_str(), stdout);\n"
        "    std::fputs(\"\\n\", stdout);\n"
        "    std::fflush(stdout);\n"
        "    return sonder_checks_rc;\n"
        "}\n"
    ) % (entry, "argc, argv" if takes_args else "")
    return "%s\n\n%s\n%s" % (code, renamed, wrapper)


def _csharp_checked_source(code, extra):
    """Invoke the checks' ``Main`` through a wrapper entry point.

    The wrapper reads the sentinel from stdin before invoking the checks and
    echoes it after they return; no sentinel is compiled in.  Returns
    ``None`` when the checks define no ``static ... Main(`` method.  As for
    C++, the method is located on a copy with comments and literals blanked.
    """
    match = _CSHARP_MAIN_RE.search(_mask_c_like(extra))
    if not match:
        return None
    entry = "SonderChecksMain_%s" % secrets.token_hex(8)
    renamed = extra[:match.start(1)] + entry + extra[match.end(1):]
    wrapper = (
        "\ninternal static class SonderChecksEntry_%(tag)s {\n"
        "    public static int Main(string[] args) {\n"
        "        string sonderSentinel = System.Console.In.ReadToEnd().Trim();\n"
        "        if (sonderSentinel.Length == 0) return 1;\n"
        "        System.Reflection.MethodInfo target = null;\n"
        "        foreach (System.Type type in typeof(SonderChecksEntry_%(tag)s).Assembly.GetTypes()) {\n"
        "            System.Reflection.MethodInfo found = type.GetMethod(\"%(entry)s\",\n"
        "                System.Reflection.BindingFlags.Static | System.Reflection.BindingFlags.Public\n"
        "                | System.Reflection.BindingFlags.NonPublic);\n"
        "            if (found != null) { target = found; break; }\n"
        "        }\n"
        "        object result;\n"
        "        try {\n"
        "            result = target.Invoke(null, target.GetParameters().Length == 0\n"
        "                ? null : new object[] { args });\n"
        "        } catch (System.Reflection.TargetInvocationException error) {\n"
        "            System.Runtime.ExceptionServices.ExceptionDispatchInfo.Capture(\n"
        "                error.InnerException).Throw();\n"
        "            throw;\n"
        "        }\n"
        "        int code = 0;\n"
        "        System.Threading.Tasks.Task task = result as System.Threading.Tasks.Task;\n"
        "        if (task != null) {\n"
        "            task.GetAwaiter().GetResult();\n"
        "            System.Threading.Tasks.Task<int> valued = task as System.Threading.Tasks.Task<int>;\n"
        "            if (valued != null) code = valued.Result;\n"
        "        } else if (result is int) {\n"
        "            code = (int)result;\n"
        "        }\n"
        "        System.Console.Out.Write(\"\\n\" + sonderSentinel + \"\\n\");\n"
        "        System.Console.Out.Flush();\n"
        "        return code;\n"
        "    }\n"
        "}\n"
    ) % {"tag": entry[-16:], "entry": entry}
    return "%s\n\n%s\n%s" % (code, renamed, wrapper)


def _run_javascript(code, extra, timeout, execute):
    node = shutil.which("node")
    if not node:
        return _missing("node")
    sentinel = _checks_sentinel() if extra and execute else ""
    src = code + (("\n\n" + extra) if extra else "")
    with tempfile.TemporaryDirectory() as td:
        path = os.path.join(td, "program.js")
        with open(path, "w", encoding="utf-8") as f:
            f.write(src)
        ok, out = _run_cmd([node, "--check", path], timeout)
        if not ok or not execute:
            return (ok, "compiled" if ok else ("compile failed\n" + out).strip())
        if not sentinel:
            return _run_cmd([node, path], timeout)
        # The candidate and the checks run from separate files that hold no
        # sentinel; it reaches the bootstrap on stdin only.
        code_path = os.path.join(td, "candidate.js")
        checks_path = os.path.join(td, "checks.js")
        for target, text in ((code_path, code), (checks_path, extra)):
            with open(target, "w", encoding="utf-8") as f:
                f.write(text)
        return _finish_checked_run(
            _run_cmd(
                [node, "-e", _JAVASCRIPT_CHECKS_BOOTSTRAP, code_path, checks_path],
                timeout,
                input_text=sentinel + "\n",
            ),
            sentinel,
        )


def _run_powershell(code, extra, timeout, execute):
    exe = shutil.which("pwsh") or shutil.which("powershell")
    if not exe:
        return _missing("pwsh/powershell")
    sentinel = _checks_sentinel() if extra and execute else ""
    src = code + (("\n\n" + extra) if extra else "")
    with tempfile.TemporaryDirectory() as td:
        path = os.path.join(td, "program.ps1")
        with open(path, "w", encoding="utf-8") as f:
            f.write(src)
        if not execute:
            # "compiled" previously meant only that the file was written, so a
            # syntactically broken script reported success. Parse it for real:
            # PSParser.Tokenize reports parse errors without running anything.
            checker = (
                "$errors = $null; "
                "[void][System.Management.Automation.PSParser]::Tokenize("
                "(Get-Content -Raw -LiteralPath '%s'), [ref]$errors); "
                "if ($errors.Count -gt 0) { "
                "$errors | ForEach-Object { Write-Output $_.Message }; exit 1 }"
                % path.replace("'", "''")
            )
            ok, out = _run_cmd(
                [exe, "-NoProfile", "-NonInteractive", "-Command", checker],
                timeout,
            )
            if ok:
                return True, "compiled"
            return False, ("compile failed\n" + out).strip()
        if not sentinel:
            return _run_cmd(
                [exe, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", path], timeout,
            )
        # The candidate and the checks run from separate files that hold no
        # sentinel; it reaches the bootstrap on stdin only.
        code_path = os.path.join(td, "candidate.ps1")
        checks_path = os.path.join(td, "checks.ps1")
        for target, text in (
            (code_path, code), (checks_path, extra + _POWERSHELL_CHECKS_TRAILER),
        ):
            with open(target, "w", encoding="utf-8") as f:
                f.write(text)
        return _finish_checked_run(
            _run_cmd(
                [
                    exe, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
                    _powershell_checks_bootstrap(code_path, checks_path),
                ],
                timeout,
                input_text=sentinel + "\n",
            ),
            sentinel,
        )


def _run_cpp(code, extra, timeout, execute):
    compiler = shutil.which("g++") or shutil.which("clang++") or shutil.which("cl")
    if not compiler:
        return _missing("g++/clang++/cl")
    sentinel = _checks_sentinel() if extra and execute else ""
    try:
        src = _cpp_checked_source(code, extra) if sentinel else None
    except _ChecksNotInstrumentable as exc:
        return False, "checks entry point could not be instrumented: %s" % exc
    if src is None:
        # Checks without an ``int main`` cannot be instrumented.
        sentinel = ""
        src = code + (("\n\n" + extra) if extra else "")
    with tempfile.TemporaryDirectory() as td:
        source = os.path.join(td, "main.cpp")
        exe = os.path.join(td, "main.exe" if os.name == "nt" else "main")
        with open(source, "w", encoding="utf-8") as f:
            f.write(src)
        if os.path.basename(compiler).lower() == "cl.exe":
            # /std:c++17 has to be explicit: MSVC still defaults to C++14, so
            # without it a snippet that compiled through code_runner.run_code
            # (which passes the flag) failed here with a C++14 diagnostic and
            # no hint that a sibling path would have built it. The g++/clang++
            # branch below has always pinned the same standard.
            ok, out = _run_cmd(
                [compiler, "/nologo", "/EHsc", "/std:c++17", source, "/Fe:" + exe],
                timeout,
                cwd=td,
            )
        else:
            ok, out = _run_cmd([compiler, "-std=c++17", source, "-o", exe], timeout, cwd=td)
        if not ok or not execute:
            return (ok, "compiled" if ok else ("compile failed\n" + out).strip())
        if not sentinel:
            return _run_cmd([exe], timeout, cwd=td)
        # Nothing in the binary or its cwd carries the sentinel; it arrives on
        # stdin. The instrumented source is removed before the binary runs.
        os.unlink(source)
        return _finish_checked_run(
            _run_cmd([exe], timeout, cwd=td, input_text=sentinel + "\n"), sentinel,
        )


def _run_csharp(code, extra, timeout, execute):
    compiler = shutil.which("csc")
    dotnet = shutil.which("dotnet")
    sentinel = _checks_sentinel() if extra and execute else ""
    src = _csharp_checked_source(code, extra) if sentinel else None
    if src is None:
        # Checks without a ``Main`` cannot be instrumented.
        sentinel = ""
        src = code + (("\n\n" + extra) if extra else "")
    with tempfile.TemporaryDirectory() as td:
        source = os.path.join(td, "Program.cs")
        exe = os.path.join(td, "Program.exe")
        with open(source, "w", encoding="utf-8") as f:
            f.write(src)
        if compiler:
            ok, out = _run_cmd([compiler, "/nologo", "/out:" + exe, source], timeout, cwd=td)
            if not ok or not execute:
                return (ok, "compiled" if ok else ("compile failed\n" + out).strip())
            if not sentinel:
                return _run_cmd([exe], timeout, cwd=td)
            os.unlink(source)
            return _finish_checked_run(
                _run_cmd([exe], timeout, cwd=td, input_text=sentinel + "\n"), sentinel,
            )
        if dotnet:
            project = os.path.join(td, "App.csproj")
            with open(project, "w", encoding="utf-8") as f:
                f.write('<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><OutputType>Exe</OutputType><TargetFramework>net8.0</TargetFramework><ImplicitUsings>enable</ImplicitUsings><Nullable>enable</Nullable></PropertyGroup></Project>')
            ok, out = _run_cmd([dotnet, "build", project, "--nologo", "-v:q"], timeout, cwd=td)
            if not ok or not execute:
                return (ok, "compiled" if ok else ("compile failed\n" + out).strip())
            run = [dotnet, "run", "--project", project, "--no-build"]
            if not sentinel:
                return _run_cmd(run, timeout, cwd=td)
            # As above: drop the instrumented source, pass the sentinel on stdin.
            os.unlink(source)
            return _finish_checked_run(
                _run_cmd(run, timeout, cwd=td, input_text=sentinel + "\n"), sentinel,
            )
        return _missing("csc/dotnet")


def run_language_code(code, language="python", extra="", timeout=8, interp=None, execute=True):
    """Compile and optionally run code in a supported language."""
    lang = normalize_language(language)
    timeout = max(1, min(int(timeout or 8), 120))
    if lang == "python":
        if execute:
            return run_code(code, extra, timeout=timeout, interp=interp, compile_first=True)
        return compile_code(code, timeout=timeout, interp=interp)
    if lang == "javascript":
        return _run_javascript(code, extra, timeout, execute)
    if lang == "powershell":
        return _run_powershell(code, extra, timeout, execute)
    if lang == "cpp":
        return _run_cpp(code, extra, timeout, execute)
    if lang == "csharp":
        return _run_csharp(code, extra, timeout, execute)
    return False, "unsupported language: %s" % language


def _normalize_job(job, index, default_timeout):
    if isinstance(job, str):
        return {
            "name": "job-%d" % (index + 1),
            "language": "python",
            "code": job,
            "extra": "",
            "timeout": default_timeout,
            "execute": True,
        }
    if not isinstance(job, dict):
        raise ValueError("job %d must be a string or object" % (index + 1))
    code = job.get("code")
    if not isinstance(code, str) or not code.strip():
        raise ValueError("job %d is missing non-empty code" % (index + 1))
    timeout = job.get("timeout", default_timeout)
    try:
        timeout = int(timeout)
    except (TypeError, ValueError):
        timeout = default_timeout
    timeout = max(1, min(timeout, 120))
    return {
        "name": str(job.get("name") or "job-%d" % (index + 1)),
        "language": normalize_language(job.get("language") or job.get("lang") or "python"),
        "code": code,
        "extra": str(job.get("extra") or job.get("check") or ""),
        "timeout": timeout,
        "execute": bool(job.get("execute", True)),
    }


def run_code_jobs(jobs, max_workers=4, default_timeout=8, interp=None):
    """Compile and run many snippets in parallel.

    jobs may be strings or dicts with code/name/language/extra/check/timeout/execute.
    Returns a list of result dicts in input order.
    """
    if not isinstance(jobs, list):
        raise ValueError("jobs must be a list")
    if not jobs:
        return []
    max_workers = max(1, min(int(max_workers or 1), 16, len(jobs)))
    default_timeout = max(1, min(int(default_timeout or 8), 120))
    normalized = [_normalize_job(job, i, default_timeout) for i, job in enumerate(jobs)]
    results = [None] * len(normalized)

    def one(index, job):
        started = time.time()
        ok, out = run_language_code(
            job["code"],
            language=job["language"],
            extra=job["extra"],
            timeout=job["timeout"],
            interp=interp,
            execute=job["execute"],
        )
        # A job may fail because a phase exceeded its timeout. For compiled
        # languages the timeout is enforced per phase (compile, then run), so
        # the total `seconds` below can legitimately exceed the per-phase
        # budget without any single phase timing out. Flag genuine timeouts
        # explicitly so the formatter can distinguish them from other failures
        # and show the budget — otherwise "9.1s elapsed / timed out after 8s"
        # reads as a self-contradiction when the two are different clocks.
        timed_out = (not ok) and "timed out after" in (out or "")
        return {
            "index": index,
            "name": job["name"],
            "language": job["language"],
            "ok": bool(ok),
            "output": out,
            "seconds": round(time.time() - started, 3),
            "timed_out": timed_out,
            "timeout": job["timeout"],
        }

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = [pool.submit(one, i, job) for i, job in enumerate(normalized)]
        for future in as_completed(futures):
            result = future.result()
            results[result["index"]] = result
    return results


def format_code_jobs(results):
    passed = sum(1 for r in results if r.get("ok"))
    timed_out = sum(1 for r in results if r.get("timed_out"))
    header = "parallel code jobs: %d/%d passed" % (passed, len(results))
    if timed_out:
        header += " (%d timed out)" % timed_out
    lines = [header]
    compiled_langs = {"cpp", "csharp", "javascript"}
    for r in results:
        if r.get("timed_out"):
            # Show the enforced budget next to the total elapsed so the two
            # are reconcilable. For compiled languages the budget is per phase
            # (compile and run are timed separately), so total elapsed can
            # exceed it — say so rather than leave the reader to guess.
            budget = r.get("timeout")
            scope = "s/phase" if r.get("language") in compiled_langs else "s limit"
            status = "TIMEOUT %s%s" % (budget, scope) if budget else "TIMEOUT"
        else:
            status = "PASS" if r.get("ok") else "FAIL"
        lines.append("[%s] %s [%s] (%.3fs)" % (
            status,
            r.get("name", "?"),
            r.get("language", "python"),
            r.get("seconds", 0),
        ))
        out = (r.get("output") or "").strip()
        if out:
            lines.append(out[:2000])
    return "\n".join(lines)
