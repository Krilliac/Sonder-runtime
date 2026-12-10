"""analyze_build_command must read build_run commands as the executor does.

``interpreter_argv._executor_build_tokens`` duplicates the tokenising in
``harness_tools._parse_build_run_command``; these tests fail when the two
drift apart, and check that an allowed command never carries a dangerous or
non-identifier env/sudo assignment in the argv that really runs.
"""
from __future__ import annotations

import os
import random

import pytest

import harness_tools
from sonder_runtime.domain.agents import interpreter_argv

pytestmark = pytest.mark.unit

DRIFT_COMMANDS = [
    "env 'GIT_SSH_COMMAND'=id git fetch",
    "env 'BASH_ENV=x.sh' bash s.sh",
    "env GIT_'SSH'_COMMAND=x git fetch",
    "env GIT\\_SSH_COMMAND=x git fetch",
    "env '' make",
    "env\tFOO=1\tmake",
    "e'n'v FOO=1 make",
    "env \"FOO=1\" make",
    "env 'FOO=1 BASH_ENV=x' make",
    "env 'unterminated FOO=1 make",
    "'env FOO=1 make'",
    "'make'",
    "\"C:\\Program Files\\Git\\bin\\make.exe\" -j4",
    "C:\\Program Files\\Git\\bin\\make.exe -j4",
    "'C:\\Program Files\\Git\\bin\\make.exe' -j4",
    "sudo 'LD_PRELOAD'=./x.so make",
    "make CC='gcc -O2'",
    "make   -j4",
]


def _parse(command, name):
    saved = os.name
    os.name = name
    try:
        return harness_tools._parse_build_run_command(command)
    finally:
        os.name = saved


@pytest.mark.parametrize("command", DRIFT_COMMANDS)
@pytest.mark.parametrize("name", ["posix", "nt"])
def test_executor_tokens_match_the_guard_reading(command, name):
    parts, err = _parse(command, name)
    if err:
        return
    assert parts == interpreter_argv._executor_build_tokens(command, name == "nt")


def _leading_assignments(argv):
    """NAME=VALUE tokens env/sudo would read at the head of ``argv``."""
    found = []
    for index, token in enumerate(argv):
        base = interpreter_argv.program_name(token)
        if base not in ("env", "sudo"):
            continue
        options_done = False
        for follower in argv[index + 1:]:
            if not options_done and follower == "--":
                options_done = True
                continue
            if not options_done and follower.startswith("-"):
                continue
            options_done = True
            if base == "sudo":
                # sudo's own is_envar rule (src/parse_args.c), written out here
                # rather than calling the guard's helper, so the oracle stays
                # independent of the code under test.
                if "=" not in follower or follower[:1] in ("/", "="):
                    break
            elif "=" not in follower:
                break
            found.append(follower)
    return found


_POOL = [
    "FOO=1", "APP_MODE=test", "GIT_SSH_COMMAND=id", "BASH_ENV=x.sh", "LD_PRELOAD=./x.so",
    "PYTHONPATH=./x", "NODE_OPTIONS=x", "FOO.BAR=1", "1X=1", "X+=1", "=x", "/a=b",
    "'GIT_SSH_COMMAND'=id", "'BASH_ENV=x.sh'", "GIT_'SSH'_COMMAND=x", "GIT\\_SSH_COMMAND=x",
    "\"BASH_ENV\"=x", "'FOO'=1", "OPENSSL_CONF=x", "RUSTC_WRAPPER=x", "HOME=.", "-i", "-E",
    "''", "--", "CC=gcc",
]


@pytest.mark.parametrize("name", ["posix", "nt"])
def test_allowed_commands_carry_no_dangerous_assignment_in_the_executed_argv(name):
    rng = random.Random(20260912)
    allowed = 0
    for _ in range(2000):
        launcher = rng.choice(["env", "sudo", "'env'", "e'n'v", "/usr/bin/env"])
        body = [rng.choice(_POOL) for _ in range(rng.randint(0, 4))]
        command = " ".join([launcher, *body, "make"])
        plan = interpreter_argv.analyze_build_command(
            command, stdin_present=False, is_windows=(name == "nt"),
        )
        if plan.opaque_reason or plan.launcher or plan.inline_violation or plan.stdin_violation:
            continue
        parts, err = _parse(command, name)
        if err:
            continue
        allowed += 1
        for token in _leading_assignments(parts):
            assert interpreter_argv.dangerous_env_assignment_name(token) == "", (command, token)
    assert allowed > 0
