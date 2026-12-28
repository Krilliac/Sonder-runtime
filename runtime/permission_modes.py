"""Autonomy modes -- and the privilege axis they deliberately do not control.

Sonder already had per-tool ``allow``/``ask``/``deny`` rules in
``permission_rules``, but nothing ever called ``check()``: the policy was
displayed by ``/permissions`` and enforced nowhere. This module supplies the
missing decision point, and layers a mode on top of it so the same rule set can
mean "ask me about everything" while exploring and "just do it" while grinding.

Two axes, kept apart on purpose
-------------------------------
**Autonomy** (this module's MODES) is how often Sonder stops to ask.
**Privilege** (``elevated``) is what it is allowed to touch at all.

They are not the same question, and folding them into one dial is how you end
up with "auto" silently implying "administrator" -- the single worst
combination, because the setting people reach for when they want fewer prompts
is also the one that widens the blast radius. So no mode grants elevation; it
is always a separate, deliberate, session-scoped act.

Why four modes
--------------
Each is distinguished by a *different* boundary, so none is redundant:

    plan         nothing but reads. The mode for "tell me what you would do".
    manual       ask before anything that is not a read.          (default)
    acceptEdits  file changes flow; running host programs still asks.
    auto         host programs flow too.

The boundary between ``acceptEdits`` and ``auto`` is execution, not risk --
editing a file is recoverable from git, launching a process is not.

Why ``dangerous`` always asks
-----------------------------
In every mode but ``bypass``, including ``auto``, the tools the catalog classes
``dangerous`` (``file_delete``,
``sqlite_mutate``, ``task_delete``, ``git_merge``, ``self_heal_repair``,
``admin_register``/``admin_set_account``, and the policy-changing
``runtime_policy_update``/``permission_rule_set``) still stop and ask.

Read that as the promise it is: ``ask`` is a promise about a *prompt*, and a
prompt needs somebody to answer it. Every protocol surface below passes
``interactive=False`` -- the agent, loop and control paths, both MCP entry
points, the HTTP chain, and a piped console -- and there ``ask`` fails closed
for anything that changes files, runs a host program, or is graded
``dangerous`` (``UNATTENDED_REFUSED_RISKS``): the call is refused with the
remedies named, and the refusal is recorded (see "Unattended callers"). So
``auto`` plus no operator never runs a ``dangerous`` tool; it is refused until
an operator writes an explicit ``allow`` rule or answers at the console.
``plan`` denies everywhere. ``ASK_CAVEAT`` carries the exact rule onto every
surface that repeats the claim.

Note the other qualifier: *what the catalog classes dangerous*, which is not every
``admin_*`` tool. Read-only ones such as ``admin_whoami`` are ordinary ``ask``
tools and do flow in ``acceptEdits``/``auto``. Sonder's agent
loop can be driven by a 7B local model whose measured caller-judged accuracy is
around 53%; "never prompt me again" plus an unattended fleet plus irreversible
tools is not a combination worth shipping as a single keystroke. A standing
exemption for a specific tool is still available -- as an explicit, persistent,
auditable rule via ``permission_rule_set`` -- which is the right shape for that
decision because it is narrow and it is written down.

Bypass
------
``bypass`` is the one mode that skips the prompts: every graded class runs
without asking. It skips prompts (``ask``) only. Every deny rule -- one the
operator wrote, a shipped default such as ``file_delete: deny``, the
degraded-policy deny, the chain-of-thought guard -- and privilege
(elevation), durable-authority tools, process-wide cloud consent
(``BYPASS_HELD_TOOLS``), the effect fence and a name nothing can
classify still stop it. Entering it needs an attended confirmation
(``/mode bypass`` answered at the console, or an administrator's
``confirm_bypass``). Over HTTP it applies to that caller's principal and
session only, and a process-global bypass is not applied to scoped turns.
It is never saved to disk, for the global mode or any scope.

Enforcement scope
-----------------
``decide()`` is a pure function; call sites opt in. Every place a tool is
chosen -- by a model, by a person, or by a protocol client -- does:

    server._agent_dispatch          the agent/workbench/autopilot tool path,
                                    via ``_agent_permission_gate_error``.
                                    ``interactive=False``.
    server._loop_dispatch           the ``loop``/``workflow_run`` actions a
                                    model authors, via
                                    ``_loop_permission_refusal``.
                                    ``interactive=False``.
    reloadable_mcp.call_tool        the protocol entry point an MCP client
                                    arrives at, via ``_refuse_if_gated``.
                                    ``interactive=False``.
    sonder_repl.main                the ~50 hand-written ``/write``-style
                                    branches and the ~25 forwarded to
                                    ``server.control_command``, at one choke
                                    point via ``_named_command_gate``.
                                    ``interactive`` iff stdin is a terminal.
    sonder_repl._run_catalogued     ``/<tool_name>`` typed at the console --
                                    the fallback for everything without a
                                    hand-written branch, via
                                    ``_permission_gate``. Same, via the same
                                    ``_gate_tools`` seam.
    sonder_serve._http_tool_refusal the app's slash chain and its catalogued
                                    fall-through. ``interactive=False``.
    native_mcp                      the typed MCP transport's host-control
                                    tools. ``interactive=False``.

The console's two entries are disjoint by construction: a typed command is
served by a named branch or by the catalogued fallback, never both, so nothing
is prompted for twice.

``interactive`` means "somebody is present to answer", which is why the console
sites compute it (``sonder_repl._console_has_operator``) rather than assert it.
`sonder < script.txt` is a console session with nobody at the keyboard, and
there ``input()`` does not ask anyone anything -- it consumes the next line of
the script. A piped console therefore degrades exactly like a protocol caller.

Interactive surfaces honour ``ask`` by actually asking (the console prompts
``y/N``, defaulting to no).

Unattended callers
------------------
A caller with no one to ask gets one of three answers for a mode's ``ask``:

    mutation / execution / dangerous   refused (``source="unattended"``).
                                       Remedies, named in the refusal: an
                                       explicit ``allow`` rule, a mode that
                                       already allows the class (``acceptEdits``
                                       for file changes, ``auto`` for host
                                       programs; nothing allows ``dangerous``
                                       unattended), the console, or a one-shot
                                       approval of exactly this call (below).
    ask                                proceeds, recorded
                                       (``source="non-interactive"``). This is
                                       the class the catalog gives the chat,
                                       task and memory entry points
                                       (``sonder``, ``agent``, ``task_create``);
                                       refusing it would refuse every
                                       conversation over MCP and HTTP, while
                                       the effects those entry points can
                                       cause are gated tool by tool on the
                                       agent path.
    unclassified / durable authority   refused, as before (5a and 5b below).

``plan`` denies everything that is not a read whoever is present.

One-shot approvals
------------------
A caller that passes its ``arguments`` gives the gate a *call digest*
(``call_digest``: the tool name plus the canonical JSON of the arguments with
the credential knobs removed). When such a call is refused unattended for an
effect class, the refusal carries a call id (the digest's first 16 hex
characters) and the call is noted as pending in the approval ledger
(``sonder_runtime.adapters.security.approval_ledger``). An operator at the
console approves exactly that call once -- ``/approve <call id>``, the
``permission_approve`` tool -- and the next unchanged call, from any surface,
consumes the approval and runs (``source="approval"``). The approval is one
tool and one digest, spent atomically on first use, and expires; it is not a
rule, and it never touches ``plan``'s denials, an explicit ``deny`` rule, the
unclassified grade or the durable-authority class. A preflight
(``record=False``) never spends one.

A spent approval also carries the *reach* the operator approved: the digest
binds the call's ``extra_roots``, so the surface that spent it may honour
exactly those roots for exactly that call (``approval_spent_for``, consulted
by the filesystem adapter's reach scope). That is the only way a call gains
roots it was not configured with, now that the shared
``SONDER_FILE_APPROVAL_CODE`` is retired: a static secret in a model-visible
argument that switched containment off entirely.

Effect fences
-------------
A worker that holds a lease -- the autopilot controller -- installs an effect
fence for the duration of a task (``sonder_runtime.adapters.execution.
effect_fence``). ``decide()`` consults the fence before deciding any tool of
an effect class and refuses (``source="fence"``) the moment the lease is lost
or the run cancelled, whatever the mode or rules say; reads are never fenced.

Every unattended decision that is a refusal, or an allow of anything but a
``safe`` read, is handed to the decision observers the composition root
installs (``add_decision_observer``). The production observer
(``sonder_runtime.adapters.security.permission_receipts``) writes a
content-free receipt -- tool, surface, mode, risk, source, action -- to the
operations event store, and ``unattended_summary()`` shows the running
counts on ``/permissions``. A gate that refuses silently is one operators
route around; a gate that allows silently is one nobody can audit.

The gate sits at those entry points and *not* inside the tool functions
themselves. An internal Python call to ``server.file_write`` is therefore
ungated -- deliberately, because the surfaces above each call the function
directly with their own ``interactive`` value, and gating the bodies as well
would prompt twice for one console command and attribute the agent path's
refusal to the wrong layer.

One deliberate exemption, at the two surfaces a *person* drives Sonder
through: ``permission_mode`` itself is never gated at the console
(``sonder_repl.GATE_EXEMPT_TOOLS``) or at the MCP protocol entry point
(``reloadable_mcp._refuse_if_gated``, which consults the same
``GATE_CONTROL_TOOLS``). It is risk ``ask``, which ``plan`` denies, and the
chosen mode persists to disk -- so gating it would leave whoever selected
``plan`` unable to select anything else, across restarts, with no remedy but
hand-editing ``permission_mode.json``.

Be exact about what that costs, because the exemption is about who can defeat
the gate. Sonder's *own* agent and loop paths get no exemption -- a model
Sonder is running must not be able to lift its own restraint, and
``_agent_dispatch`` cannot reach the tool at all. But an external model
driving Sonder over MCP reaches ``reloadable_mcp`` and therefore *can* lift
``plan`` -- back to ``manual``, and no further.

Raising autonomy is attended-only
---------------------------------
The exemption lets a caller *out* of ``plan``; it must not let one *up* the
dial. An unattended caller (an MCP client, the HTTP chat's ``/permission_mode``
fall-through, ``control_command``) that asks ``permission_mode`` for a mode
more autonomous than both the current mode and ``manual`` -- ``acceptEdits``
or ``auto`` from ``manual``, ``auto`` from ``acceptEdits`` -- is refused with
the remedy named (``unattended_escalation_refusal``). Otherwise the mode, which
persists in ``SONDER_HOME`` and governs every surface sharing that home, could
be switched to ``auto`` by any MCP client and then used to run host programs.
Lowering the mode, and returning from ``plan`` to ``manual``, stay allowed
everywhere. The attended surfaces are the console's ``/mode`` and Shift+Tab
(which run inside ``attended_mode_change()``) and nothing else. The
``POST /v1/permission-mode`` endpoint is held to lowering for every caller,
authenticated administrators included: a raise (global or per session) is
refused with 403 and made at the console, and ``bypass`` is never entered over
HTTP. A new surface is unattended until it says otherwise: that is the
fail-closed default.

Under ``local-open`` that endpoint has no administrator to authorize: every
local process passes its authority check, with no secret at all. An API key
or an admin account proves who is calling, not that a person is present, so
the endpoint calls ``set_mode_without_escalation`` (global) or
``set_session_mode_lowering_only`` (session) for every caller and answers 403
``PERMISSION_MODE_ESCALATION_REFUSED`` for a raise; lowering stays allowed.
``POST /v1/approvals/<call_id>``
follows the same line: under ``local-open`` it refuses to approve a call
(403 ``APPROVAL_REQUIRES_AUTHENTICATED_ADMIN``) and still revokes one; the
console's ``/approve`` is unchanged.

Rules and modes compose; they do not race
-------------------------------------------
``permission_rules`` shipped its own per-tool ``allow``/``ask``/``deny`` rules
long before this module existed, but nothing ever called ``check()`` -- the
policy was displayed by ``/permissions`` and enforced nowhere. ``decide()``
now looks one up on every call, through a small swappable hook
(``_rule_lookup``, module-level, defaulting to ``_default_rule_lookup``, which
reads the real on-disk policy via ``permission_rules`` +
``sonder_paths.default_home()``). A caller may also pass ``rule_lookup=``
directly, which takes precedence over the module hook for that call; this is
what lets ``decide()`` stay testable without ever touching a real, machine-
specific ``permissions.json``.

The combination follows one explicit precedence, in this order:

    0. a lost effect fence     refuses every effect-class call on the fenced
                                 thread before any policy is read (see
                                 "Effect fences" above); reads pass.
    1. an explicit rule DENY   always wins -- over every mode, including auto.
    2. privilege                (``PRIVILEGED_TOOLS`` or a per-call
                                 ``requires_elevation=True`` + ``elevated()``)
                                 is checked next; a rule cannot grant
                                 elevation, the same way no mode can.
    3. an explicit rule ALLOW  satisfies the mode's ASK -- it loosens an ask
                                 into an allow, but never touches a mode that
                                 already allows or (under ``plan``) denies.
    4. plan's denials          are never overridden by a rule -- holding still
                                 is that mode's entire purpose, so an allow
                                 rule is inert there.
    5. anything else           (no rule matched, or a matched rule says
                                 ``ask``, or is otherwise unrecognised) is
                                 inert: the mode alone decides, byte-for-byte
                                 what it decided before rules were wired in --
                                 except that an unattended ``ask`` for an
                                 effect class first looks for a one-shot
                                 approval of exactly this call (5c) and spends
                                 it if one is open.

Why deny outranks every mode, including auto: a rule is a narrower, written
decision about ONE tool (``permission_rule_set file_delete deny``); a mode is
a broad dial covering five risk classes at once for everything Sonder can do.
The narrower, audited, on-the-record decision should outrank the broad one --
which is also why an allow rule only ever *loosens* an ask and never a deny:
letting it loosen a deny would mean a five-risk-class dial (or ``plan``'s
"hold still") could be defeated by a rule that was written down for some
unrelated tool's convenience. ``Decision.reason`` always says which of these
layers actually decided, so an operator can tell a mode refusal from a rule
refusal from an elevation refusal, and ``Decision.source`` says the same thing
in one word (``rule``/``mode``/``privilege``/``unattended``/``non-interactive``)
for anything
that needs to branch on it rather than print it -- notably ``/permissions``,
which must show *which* of the rule and the mode governs a tool. That answer is
produced here, once, where the precedence above is implemented; re-deriving it
at a display surface would be a second copy of this table, free to drift from
the one that enforces.

Why ``PRIVILEGED_TOOLS`` is empty
----------------------------------
``workspace_run`` running ``dism`` genuinely failed with Windows error 740
("elevated permissions are required"). That is evidence a *command* can need
administrator rights -- it is not evidence that ``workspace_run``, or any
other Sonder tool, is inherently privileged. The same ``workspace_run`` also
runs ``dir``, ``git status``, a linter; none of those need anything, and that
is true of every tool in ``EXECUTION_TOOLS``. Privilege here is a property of
what the caller asks a general tool to do, not a fixed property of the tool,
so no tool is named in ``PRIVILEGED_TOOLS``. Marking ``workspace_run`` (or
any execution tool) privileged outright would deny the overwhelming majority
of its ordinary, unprivileged calls -- training operators to route around
the gate rather than trust it, which is the same "refusal nobody can act on"
failure the ``dangerous`` class above exists to avoid. See
``requires_elevation`` on ``decide()`` for how a specific invocation --
rather than a tool name -- gates on privilege instead, and ``/elevate`` (the
``elevate`` tool in ``server.py``) for how a person actually turns the axis
on. ``PRIVILEGED_TOOLS`` is kept live and exercised by
``test_privileged_tools_are_denied_without_elevation`` precisely so that the
day a tool genuinely does require administrator rights just to be invoked,
naming it here is a one-line change into an already-tested path.

Stdlib only. ``command_catalog`` is imported lazily (it imports ``server``);
``permission_rules`` and ``sonder_paths`` are imported lazily for the same
reason -- so this module keeps importing on its own with no cycle.
"""
from __future__ import annotations

import contextlib
import contextvars
import hashlib
import json
import logging
import os
import tempfile
import threading
from collections.abc import Mapping
from dataclasses import dataclass, replace

# --- modes ----------------------------------------------------------------

PLAN = "plan"
MANUAL = "manual"
ACCEPT_EDITS = "acceptEdits"
AUTO = "auto"
BYPASS = "bypass"

# Cycle order for the keybinding: least autonomy -> most.
MODES = (PLAN, MANUAL, ACCEPT_EDITS, AUTO, BYPASS)
# Keybindings and unattended switch hints only cycle through non-bypass modes;
# entering ``bypass`` always requires explicit operator confirmation.
_CYCLE_MODES = (PLAN, MANUAL, ACCEPT_EDITS, AUTO)
DEFAULT_MODE = MANUAL

# Set only by surfaces where a person is present to make a mode change
# (the console). Default False: every other caller is unattended.
_ATTENDED_MODE_CHANGE: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "sonder_attended_mode_change", default=False,
)
_BYPASS_CONFIRMED: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "sonder_bypass_confirmed", default=False,
)
_MODE_SCOPE: contextvars.ContextVar[tuple[str, str] | None] = contextvars.ContextVar(
    "sonder_mode_scope", default=None,
)
_AGENT_APPROVAL_HOOK: contextvars.ContextVar[object] = contextvars.ContextVar(
    "sonder_agent_approval_hook", default=None,
)
_PREAPPROVED_EXECUTION: contextvars.ContextVar[dict[str, object] | None] = contextvars.ContextVar(
    "sonder_preapproved_execution", default=None,
)
_PREAPPROVED_CAPTURE: contextvars.ContextVar[dict[str, object] | None] = contextvars.ContextVar(
    "sonder_preapproved_capture", default=None,
)
_SCOPED_MODES: dict[str, str] = {}
# Scope keys whose bypass was entered at the console (attended and confirmed).
# Only these are exempt from the stricter-of-global rule; never persisted.
_CONSOLE_BYPASS_SCOPES: set[str] = set()

LOCAL_OPEN_PRINCIPAL = "local-open"
_MODE_SCOPE_CAPPED: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "sonder_mode_scope_capped", default=False,
)
LOCAL_OPEN_SCOPE_REFUSAL = (
    "refused: a local-open (unauthenticated) scope cannot hold a permission "
    "mode above manual; set SONDER_API_KEY or SONDER_REQUIRE_ACCOUNT=1, or "
    "work at the attended Sonder console."
)


def bind_unauthenticated_caller(unauthenticated: bool) -> None:
    """Declare whether the current handler thread serves a local-open request."""
    _MODE_SCOPE_CAPPED.set(bool(unauthenticated))


def _is_local_open_principal(principal) -> bool:
    return str(principal or "").strip().lower() == LOCAL_OPEN_PRINCIPAL


def _scope_key_is_local_open(key) -> bool:
    parts = _split_scope_key(key)
    return parts is not None and _is_local_open_principal(parts[0])


def _above_manual(mode) -> bool:
    return mode in MODES and MODES.index(mode) > MODES.index(MANUAL)


@contextlib.contextmanager
def clear_preapproved_scope():
    """Clear any inherited pre-approved execution tickets (e.g. for delegated children)."""
    token = _PREAPPROVED_EXECUTION.set(None)
    cap_token = _PREAPPROVED_CAPTURE.set(None)
    try:
        yield
    finally:
        _PREAPPROVED_CAPTURE.reset(cap_token)
        _PREAPPROVED_EXECUTION.reset(token)


@contextlib.contextmanager
def capture_preapproved_scope():
    """Collect allowed decisions from a surface gate so downstream chain gates do not double-spend."""
    captured: dict[str, object] = {}
    token = _PREAPPROVED_CAPTURE.set(captured)
    try:
        yield captured
    finally:
        _PREAPPROVED_CAPTURE.reset(token)


def note_preapproved_decision(tool_name: str, decision) -> None:
    """Record an allowed surface decision if ``capture_preapproved_scope`` is active."""
    captured = _PREAPPROVED_CAPTURE.get()
    if captured is None or decision is None or not getattr(decision, "allowed", False):
        return
    canonical = str(tool_name or "").strip().lstrip("/")
    if canonical:
        captured[canonical] = decision


@contextlib.contextmanager
def preapproved_tools_scope(decisions):
    """Allow the immediately following dispatch of tools in ``decisions`` once without double-spending."""
    normalized = {
        str(name or "").strip().lstrip("/"): decision
        for name, decision in dict(decisions or {}).items()
        if str(name or "").strip().lstrip("/")
        and decision is not None
        and getattr(decision, "allowed", False)
    }
    if not normalized:
        yield normalized
        return
    merged = dict(_PREAPPROVED_EXECUTION.get() or {})
    merged.update(normalized)
    token = _PREAPPROVED_EXECUTION.set(merged)
    try:
        yield normalized
    finally:
        _PREAPPROVED_EXECUTION.reset(token)


@contextlib.contextmanager
def preapproved_scope(tool_name: str, decision):
    """Allow the immediately following dispatch of ``tool_name`` without double-spending a one-shot approval."""
    canonical = str(tool_name or "").strip().lstrip("/")
    if not canonical or decision is None or not getattr(decision, "allowed", False):
        yield decision
        return
    with preapproved_tools_scope({canonical: decision}):
        yield decision


def consume_preapproved_decision(tool_name: str):
    """Pop and return the pre-approved decision iff it matches ``tool_name``.

    Never bypasses step 0 (resume-reality mutation block or active effect fences):
    when an effect-class tool is fenced, returns ``None`` so the caller falls
    through to ``decide()`` and receives the authoritative ``source="fence"``
    refusal and receipt.
    """
    entry = _PREAPPROVED_EXECUTION.get()
    if not entry:
        return None
    canonical = str(tool_name or "").strip().lstrip("/")
    if not canonical or canonical not in entry:
        return None
    remaining = dict(entry)
    decision = remaining.pop(canonical, None)
    _PREAPPROVED_EXECUTION.set(remaining or None)
    if decision is None or not getattr(decision, "allowed", False):
        return None
    decision_risk = getattr(decision, "risk", "")
    if decision_risk in UNATTENDED_REFUSED_RISKS or risk_of(canonical) in UNATTENDED_REFUSED_RISKS:
        from sonder_runtime.adapters.execution import effect_fence
        from sonder_runtime.application.execution.resume_reality import (
            ResumeMutationBlocked, require_mutation_allowed,
        )
        try:
            require_mutation_allowed()
        except ResumeMutationBlocked:
            return None
        if effect_fence.check_all():
            return None
    return decision


@contextlib.contextmanager
def agent_approval_hook(hook):
    """Install a per-turn interactive approval hook for ``agent()`` dispatch refusals."""
    token = _AGENT_APPROVAL_HOOK.set(hook)
    try:
        yield hook
    finally:
        _AGENT_APPROVAL_HOOK.reset(token)


def current_agent_approval_hook():
    return _AGENT_APPROVAL_HOOK.get()

ALLOW, ASK, DENY = "allow", "ask", "deny"

MODE_LABELS = {
    PLAN: "plan",
    MANUAL: "manual",
    ACCEPT_EDITS: "accept edits",
    AUTO: "auto",
    BYPASS: "bypass",
}

# The one sentence that keeps every "ask" claim on this module's surfaces
# honest, defined once so the copies cannot drift. `ask` is a promise about a
# prompt; with nobody to prompt, the effect classes are refused and the ask
# class proceeds on the record. `server._permission_mode_context` prints this
# on every `/permissions` render and the presentation functions below repeat
# it, so a reader of any of them can get from a row to their own answer.
ASK_CAVEAT = (
    "'ask' means a prompt at the console; with nobody to ask, file changes, "
    "host programs, and destructive tools are refused (write an allow rule, "
    "pick a mode that allows the class, or answer at the console), while "
    "ask-class tools proceed and are recorded; plan denies, bypass skips the "
    "prompts but not an explicit deny rule, and tools nothing can classify are "
    "always refused."
)

MODE_BLURBS = {
    PLAN: "reads only - no writes, no commands",
    MANUAL: "ask before anything that is not a read; refused when nobody can be asked",
    ACCEPT_EDITS: "file changes proceed; running programs asks, or is refused unattended",
    # This string has the widest reach of any of them:
    # `server.permission_mode_data()` ships it to the Flutter client, which
    # renders it on the mode chip and in the mode picker. Name where the prompt
    # happens and what happens when it cannot, because both are true and only
    # one used to be said.
    AUTO: "file changes and programs proceed; destructive asks at the console, or is refused unattended",
    BYPASS: "all non-admin tools run without prompts and root containment is bypassed (local operator/admin only)",
}

# Colour hints for whatever renders the indicator (ANSI 256 palette).
MODE_COLOURS = {PLAN: 117, MANUAL: 250, ACCEPT_EDITS: 114, AUTO: 221, BYPASS: 196}

# The grade ``risk_of`` returns when it CANNOT grade: an empty name, a blind
# catalog, or a name nothing has ever heard of. Deliberately not one of the
# severity classes, because severity cannot express this.
#
# Every production gate calls ``decide(interactive=False)`` --
# ``reloadable_mcp._refuse_if_gated``, ``server._agent_permission_gate_error``,
# ``server._loop_permission_refusal``, ``server._control_tool_refusal``,
# ``sonder_serve._http_tool_refusal`` -- and that path once degraded ASK to
# ALLOW for every grade. The effect classes now fail closed there
# (``UNATTENDED_REFUSED_RISKS``), but the ``ask`` class still proceeds, so a
# name graded ``ask`` by accident would still run unattended. Returning a
# scarier class was the previous attempt at failing closed and it achieved
# nothing; what is needed is a class no degrade applies to.
UNCLASSIFIED = "unclassified"

# Work reachable through a gate that legitimately fronts no registered tool,
# with the grade it would carry if it did. Without this, ``sleep`` -- a clamped
# ``time.sleep`` in ``server._loop_dispatch`` -- lands on the unknown-name path
# and the change above would refuse it: the classifier denying service to the
# runtime, which is the failure a fail-closed change has to avoid. Declaring it
# makes the exception visible and reviewable instead of silent, exactly as
# ``EXECUTION_COMMANDS`` declares ``/runwindow``. A drift test pins this to the
# loop actions that really run no tool, so it cannot become a list of strings.
NON_TOOL_WORK = {"sleep": "safe"}

# Host-control tools registered by the native MCP transport rather than the
# legacy server MCP registry. Keeping the two compute mutations explicit here
# makes unattended policy fail by deliberate class instead of "unclassified".
NATIVE_MCP_WORK = {
    "compute_submit": "execution",
    "agent_lane": "execution",
    "agents_mailbox_mutate": "mutation",
    "hooks_mutate": "mutation",
    "next_prompt_mutate": "mutation",
    "reprompt_mutate": "mutation",
    "watch_mutate": "mutation",
    "compute_cancel": "mutation",
    # Readers of an already placed job: its status, and one bounded,
    # digest-verified artifact returned inline (nothing written, nothing
    # launched). Graded so native MCP can put them through the same decision
    # as submit/cancel instead of skipping it.
    "compute_status": "safe",
    "compute_artifact_fetch": "safe",
    # Developer tools (bootstrap/developer_tools.py). ``tool_inventory`` runs
    # only fixed read-only version switches of allowlisted host tools;
    # ``output_digest`` reads a guarded file window or the caller's own
    # test-run job; ``test_run_result`` polls the caller's own job. The
    # launching tool, ``test_run``, is graded by ``EXECUTION_TOOLS``.
    "tool_inventory": "safe",
    "output_digest": "safe",
    # claim_check (bootstrap/claim_check_agent_tools.py) only reads files the
    # repository read guard allows and writes nothing.
    "claim_check": "safe",
    # next_prompt (bootstrap/next_prompt_agent_tools.py) predicts redacted
    # follow-up prompts read-only and never mutates stored transitions.
    "next_prompt": "safe",
    # reprompt_watch (bootstrap/reprompt_watch_agent_tools.py) arms automated
    # continuation and async-wait wakeup watches; ask before mutating state.
    "reprompt_watch": "ask",
    "test_run_result": "safe",
    # C++ build tools (bootstrap/build_tools.py). The two readers of the
    # caller's own jobs and the model reader never write or launch;
    # ``build_fix_restore`` writes pre-images back, so it is a mutation.
    "build_model": "safe",
    "build_job_result": "safe",
    "build_fix_result": "safe",
    "build_fix_restore": "mutation",
    # ``build_job`` and ``build_fix`` launch host processes (the build, and
    # through it the project's own custom commands). They are execution by
    # ``NATIVE_EXECUTION_TOOLS`` below; they are native-only names, so they
    # cannot sit in ``EXECUTION_TOOLS``, whose drift test pins it to the
    # legacy MCP registry.
    "build_job": "execution",
    "build_fix": "execution",
    # Not a tool: the separate decision a build asking for network access
    # needs (``allow_network=true``). Graded like the build itself, but on its
    # own name, so an operator can deny network builds with one rule while
    # still allowing builds, and an approval of one never covers the other.
    "build_network": "execution",
    # Not a tool: the second decision a desktop action takes when it looks
    # irreversible (send, delete, purchase, ...; domain/computer_use/rules.py).
    # ``dangerous`` so an allow rule or ``auto`` for ``ui_action`` never covers
    # it; a person approves each such action once, at the console.
    "computer_use_irreversible": "dangerous",
    # Crash and profile digests (bootstrap/debug_tools.py). ``crash_triage``
    # and ``profile_digest`` run pure readers over guarded files and launch
    # nothing; ``debug_run_result`` polls the caller's own run and cannot
    # cancel it. ``crash_digest`` and ``profile_capture_digest`` launch host
    # debuggers/profilers and are graded by ``EXECUTION_TOOLS``.
    "crash_triage": "safe",
    "profile_digest": "safe",
    "debug_run_result": "safe",
    # Multi-file projects (design 7.1, 7.2). Classification only: the four model
    # tools and the five user-only actions. ``project_play``/``project_stop``/
    # ``project_open``/``project_download``/``project_delete`` are never model
    # tools (Q4); they are named here so the HTTP and REPL routes grade them.
    # Native-only names, so they cannot sit in ``EXECUTION_TOOLS``.
    "project_write": "mutation",
    "project_read": "safe",
    "project_list": "safe",
    "project_verify": "execution",
    "project_play": "execution",
    "project_stop": "safe",
    "project_open": "safe",
    "project_download": "safe",
    "project_delete": "dangerous",
    # Link / Unlink folder (design 6.1a, 7.2). Link writes the manifest and a
    # state-home grant that outlives the call; it also confirms once per folder
    # in every mode (``ALWAYS_ASK_TOOLS``). Unlink only drops that grant.
    "project_link": "mutation",
    "project_unlink": "safe",
    "load_skill": "safe",
}

# Native-only tools that start a host process. ``risk_of`` grades them
# ``execution`` exactly like ``EXECUTION_TOOLS``; they live apart only because
# ``EXECUTION_TOOLS`` is pinned to the legacy registry by a drift test and
# these names (``build_job``/``build_fix``) deliberately do not exist there --
# the legacy ``build_run`` keeps its own name and meaning.
NATIVE_EXECUTION_TOOLS = frozenset({"build_job", "build_fix"})

# Risk classes an unattended caller is refused for when the mode says ``ask``.
# ``safe`` never reaches the ask branch; ``ask`` proceeds on the record (see
# "Unattended callers" above); ``unclassified`` is refused by its own branch.
UNATTENDED_REFUSED_RISKS = frozenset({"mutation", "execution", "dangerous"})

# Argument names that carry authority rather than describing the call. They
# are removed before a call is digested, so the call an operator approved and
# the call a surface retries hash the same whatever token, approval string or
# host-injected knob travelled with them -- and so that none of them is ever
# previewed.
CREDENTIAL_ARGUMENTS = frozenset({
    "token", "approval", "bypass", "developer_authorized",
    "parent_token", "password",
})

# Bulk payloads: digested in full (an approval is for exactly this content)
# but never previewed; ``argument_preview`` shows their length instead.
BULK_ARGUMENTS = frozenset({
    "content", "patch", "operations", "operations_json", "old", "new", "text",
    "prompt", "code", "stdin", "args_json", "inputs_json",
    # Compute job inputs may carry arbitrary credentials even under innocuous
    # environment variable names or command-line flags.
    "environment", "arguments",
})

CALL_ID_CHARS = 16

# The longest line ``argument_preview`` returns; the same bound as the approval
# ledger's ``MAX_PREVIEW_CHARS``. Values are not cut one by one: an operator
# approving a call by its id must be able to read every non-bulk argument it
# binds (a command padded past a per-value cut once hid its harmful tail). A
# longer line is cut, ends in the ledger's ``PREVIEW_TRUNCATED`` and is led by
# its ``PREVIEW_INCOMPLETE`` mark. The ledger redacts what it stores, so the
# stored preview can show less than this line; it then carries the same mark
# and the call is approvable only with its full arguments.
PREVIEW_CHARS = 2000


def _call_body(arguments) -> dict | None:
    if arguments is None:
        return None
    try:
        items = dict(arguments)
    except (TypeError, ValueError):
        return None
    return {
        str(key): value for key, value in items.items()
        if str(key) not in CREDENTIAL_ARGUMENTS
    }


def call_digest(tool_name: str, arguments) -> str:
    """SHA-256 over the tool name and its canonical, credential-free arguments.

    "" when there is nothing to digest (no arguments, or arguments that have no
    canonical JSON form): such a call can neither be approved nor pending.
    """
    name = str(tool_name or "").strip().lstrip("/")
    body = _call_body(arguments)
    if not name or body is None:
        return ""
    try:
        canonical = json.dumps(
            body, sort_keys=True, separators=(",", ":"), default=str, ensure_ascii=True,
        )
    except (TypeError, ValueError):
        return ""
    return hashlib.sha256(("%s\n%s" % (name, canonical)).encode("utf-8")).hexdigest()


def call_id(digest: str) -> str:
    """The short, typeable form of a call digest."""
    return str(digest or "")[:CALL_ID_CHARS]


def run_code_detail(tool_name: str, arguments) -> str:
    """The exact ``code`` of a ``run_code`` call, for the operator to read.

    ``argument_preview`` shows ``code`` only by its length (a bulk payload), so
    an operator approving a ``run_code`` call could not see what they approved.
    This is the separate view: the raw text, unbounded here (the ledger redacts
    and bounds what it stores). "" for any other tool or a call without
    string code. It is display-only and never feeds ``call_digest``.
    """
    if str(tool_name or "").strip().lstrip("/") != "run_code":
        return ""
    body = _call_body(arguments)
    code = body.get("code") if body else None
    return code if isinstance(code, str) else ""


def preview_fields(arguments) -> list[tuple[str, str, bool]]:
    """``(key, value, literal)`` for every argument a call binds, sorted.

    Credential knobs omitted; bulk payloads given only by their length; other
    values in full -- strings as they are, anything else as JSON (``literal``,
    shown unquoted). This is what the approval ledger stores as a pending
    call's preview (``approval_ledger.render_preview``), redacting each
    ``key=value`` field as one unit.
    """
    body = _call_body(arguments)
    if not body:
        return []
    fields = []
    for key in sorted(body):
        value = body[key]
        if key in BULK_ARGUMENTS:
            try:
                size = len(value) if isinstance(value, (str, bytes, list, tuple, dict)) else len(str(value))
            except Exception:
                size = 0
            fields.append((key, ("<%d chars>" if isinstance(value, str) else "<%d items>") % size, True))
            continue
        if isinstance(value, str):
            fields.append((key, value, False))
            continue
        try:
            fields.append((key, json.dumps(value, sort_keys=True, default=str, ensure_ascii=True), True))
        except (TypeError, ValueError):
            fields.append((key, str(value), False))
    return fields


def argument_preview(arguments, limit: int = PREVIEW_CHARS) -> str:
    """``preview_fields`` as one bounded, unredacted ``key=value`` line.

    Keys and string values are shown bare only when they are a single plain
    token, JSON-quoted (control, bidi and other non-ASCII characters escaped)
    otherwise. A line over ``limit`` is cut, ends in ``PREVIEW_TRUNCATED`` and
    starts with ``PREVIEW_INCOMPLETE`` (both the ledger's). What the ledger
    stores and ``/approvals`` shows is this line after redaction, which may
    show less (and is then marked the same way).
    """
    from sonder_runtime.adapters.security import approval_ledger

    return approval_ledger.render_preview(preview_fields(arguments), limit=limit)

# Read-only branches of a slash command that fronts a dangerous tool, graded
# because they were declared. ``/selfmod status`` reads
# ``selfmod.format_status`` and calls no registered tool, but the chain gates
# grade ``/selfmod`` by its strictest member, which would refuse the read for
# an unattended caller. ``command_catalog.narrow_branch_tools`` substitutes
# these names for the read forms it recognises from the argument grammar, and
# a drift test pins each entry to a narrowing rule that actually produces it,
# so this cannot become a list of free-floating exemptions.
READ_BRANCH_WORK = {
    "selfmod_status": "safe",   # /selfmod [status|show|list|history|inspect|diff|tests|backups]
    "goal_status": "safe",      # /goal [show|status|history|proposals]
    "training_status": "safe",  # /training [plan|status|hardware|help]
    "memory_candidates_preview": "safe",  # /memorycandidates
    "promotions_preview": "safe",         # /promotions
    "next_prompt_status": "safe",         # /next [list|json|preview|help|?]
    "reprompt_status": "safe",            # /reprompt [status|json|help|?]
    "watch_status": "safe",               # /watch [status|json|help|?]
    "hooks_read": "safe",                 # /hooks [list|explain|status|help|?]
    "prewarm_status": "safe",             # /prewarm [json]
    "prediction_status": "safe",          # /prediction [json]
}

# Work an HTTP route performs without fronting a registered tool, graded
# because it was declared. ``POST /v1/recall``
# (``sonder_runtime/interfaces/http/thin_routes.py``) runs ``RecallHandler``
# -> ``MemoryFacade.recall``: it pages past interaction episodes out of the
# memory store and writes nothing -- the same read class as ``memory_search``
# over the same store. Lending it ``apply_learned``'s name instead made that
# tool's rules and grade (``ask``, refused under ``plan``) govern a different
# operation. ``thin_routes.ROUTE_TOOLS`` binds the route to this name, and a
# drift test pins every entry to a route bound to it and to no registered
# tool, so this cannot become a list of free-floating exemptions.
HTTP_ROUTE_WORK = {"recall": "safe"}

# risk class -> action, per mode. "execution" is a synthetic class: tools that
# start a host process, split out of `ask`/`mutation` so acceptEdits and auto
# differ by something real.
#
# ``unclassified`` reads as ASK outside ``plan`` so a person at a console is
# *asked* rather than refused, but ``decide()`` refuses to degrade it for a
# caller with nobody to ask. An operator who wants such a name to run says so
# with an explicit ``allow`` rule, which still satisfies the ASK below; that is
# the escape hatch that keeps failing closed from becoming a denial of service.
_MATRIX = {
    PLAN: {"safe": ALLOW, "ask": DENY, "mutation": DENY,
           "execution": DENY, "dangerous": DENY, UNCLASSIFIED: DENY},
    MANUAL: {"safe": ALLOW, "ask": ASK, "mutation": ASK,
             "execution": ASK, "dangerous": ASK, UNCLASSIFIED: ASK},
    ACCEPT_EDITS: {"safe": ALLOW, "ask": ALLOW, "mutation": ALLOW,
                   "execution": ASK, "dangerous": ASK, UNCLASSIFIED: ASK},
    AUTO: {"safe": ALLOW, "ask": ALLOW, "mutation": ALLOW,
           "execution": ALLOW, "dangerous": ASK, UNCLASSIFIED: ASK},
    # Bypass skips the prompts for every graded class. ``unclassified`` stays
    # ASK: "nothing could classify this" is not a prompt to skip, so a person
    # at the console is asked and an unattended caller is refused (5a below).
    BYPASS: {"safe": ALLOW, "ask": ALLOW, "mutation": ALLOW,
             "execution": ALLOW, "dangerous": ALLOW, UNCLASSIFIED: ASK},
}

# Tools that start a host process. Kept here rather than imported from server
# so this module stays importable on its own; a drift test cross-checks it
# against server's own execution sets.
EXECUTION_TOOLS = frozenset({
    "file_check",
    "agent_lane",
    "workspace_run", "script_run", "run_code", "run_project", "isolated_run",
    "build_run", "build_clean", "test_run", "lint_run", "format_code",
    "typecheck_run", "dependency_add", "dependency_remove", "dependency_update",
    "dependency_audit", "codegen_build_loop", "ensemble_codegen_build_loop",
    "improve_function",
    "parallel_run_code", "parallel_generate_run", "parallel_generate_run_languages",
    "game_generate_and_test", "game_generation_campaign", "game_reference_suite",
    "campaign_generate_compile_execute_record", "campaign_repo_repair",
    "self_heal_repair", "scaffold_project", "compiler_cache_status",
    "crash_digest", "profile_capture_digest",
    # Desktop input (bootstrap/computer_use_tools.py): each call injects mouse
    # or keyboard input into a live application window.
    "ui_action", "computer_task",
    # Model-written Blender Python (bootstrap/mesh_agent_tools.py): runs in a
    # headless Blender subprocess at run_code trust, not a sandbox.
    "mesh_generate",
    # Local Hunyuan3D-2 + headless Blender turnaround preview (bootstrap/mesh_agent_tools.py).
    "generate_3d_model",
})

# The same class, for work that no *registered tool* fronts. ``EXECUTION_TOOLS``
# above is pinned by a drift test to names the MCP registry actually knows, and
# that invariant is worth keeping -- but a console branch can start a host
# process without going through a tool at all. ``/runwindow`` calls
# ``code_runner.run_code_window`` directly, so it resolved to nothing, and a
# gate handed an empty set allows: ``/run`` was refused under ``plan`` while
# ``/runwindow`` launched the same code block in a detached console.
#
# Entries here are the stand-in names ``command_catalog._UNREGISTERED_BRANCH_WORK``
# maps such branches to, and a drift test requires that correspondence in both
# directions, so this cannot drift into a free-floating list of strings.
EXECUTION_COMMANDS = frozenset({"runwindow", "play"})

# Registered tools that mutate persistent state (outside _WORK_MUTATION_TOOLS)
# and must grade ``mutation`` rather than ``ask`` so unattended callers cannot
# auto-run them in ``manual`` mode.
MUTATION_TOOLS = frozenset({
    "workflow_save",
    "workflow_delete",
    "scratchpad_write",
    "scratchpad_delete",
    "update_emotion_vectors",
    "tune_emotion_vectors",
    "learn_preference",
    "sonder_remember_fact",
    "set_context_size",
})

# Tools that need OS administrator rights UNCONDITIONALLY -- just being
# invoked, regardless of what they are asked to do. Refused unless elevation
# is on. Deliberately empty; see "Why PRIVILEGED_TOOLS is empty" above before
# adding to this. A per-call need for elevation belongs in
# ``requires_elevation=True`` at the ``decide()`` call site instead.
PRIVILEGED_TOOLS = frozenset()

# The gate's own control, exempt at every surface a *person* reaches the gate
# through: the console and the MCP protocol entry point. ``permission_mode`` is
# risk ``ask``, which ``plan`` denies, and the chosen mode persists to disk --
# so gating it would leave whoever selected ``plan`` unable to select anything
# else, across restarts, with no remedy but hand-editing
# ``permission_mode.json``. A refusal nobody can act on is the failure this
# module's ``dangerous``-always-asks note already argues against, and it is
# worse here because the refusal message names the very tool it is refusing.
#
# ``server._agent_dispatch`` and ``server._loop_dispatch`` deliberately do NOT
# consult this: a model must not be able to lift its own restraint. The
# distinction is who is choosing -- a person driving Sonder, or Sonder driving
# itself -- not how hard the tool is to reach.
GATE_CONTROL_TOOLS = frozenset({"permission_mode"})

# Tools that hand out authority which outlives the call. The non-interactive
# degrade does not apply to these -- see ``decide()`` step 5b.
#
# Task #18 made ``UNCLASSIFIED`` non-degradable and left ``dangerous``
# degradable, and for an elevation primitive that ordering is inverted: the
# grade for "we do not know what this is" refuses to relax while the grade for
# "this is the most dangerous thing we have" still does. Measured with no
# operator rules, every one of these came back ALLOW in manual, acceptEdits and
# auto with ``interactive=False``, which is the only path the five production
# gates use.
#
# Why this class and not the whole ``dangerous`` grade. The catalog grades 19
# commands ``dangerous``; 8 of them are reachable from
# ``server._agent_dispatch`` (``file_delete``, ``git_cherry_pick``,
# ``git_merge``, ``memory_privacy_repair``, ``memory_quality_repair``,
# ``self_heal_repair``, ``sqlite_mutate``, ``task_delete``). A class-wide
# non-degrade would refuse all eight in every non-interactive lane -- the agent
# and autopilot lanes entirely -- which is a shutdown, not a gate. So the line
# is drawn where the degrade's own justification stops holding rather than at
# the severity label.
#
# That justification is a trade: accept an unanswerable prompt resolving to
# yes, because the result can be undone afterwards. For privilege the "undo" is
# "the operator can revoke it later", which assumes the operator KNOWS IT
# HAPPENED -- and a degraded prompt is precisely the notification that did not
# occur. Granting an account, assuming one, logging in, switching elevation on,
# or writing a standing permission rule all leave state behind and no prompt
# behind. None of the five is dispatchable by the agent or loop paths
# (measured against ``tool_capabilities.dispatch_names``), so this costs those
# lanes nothing; the surfaces it binds are the MCP protocol entry point and the
# HTTP one, where "nobody is present" is literally true.
#
# ``permission_rule_set`` is a member because without it the class does not
# bind. ``decide()`` resolves an explicit ALLOW rule at step 3, BEFORE the
# degrade, so a caller who can write rules unattended writes one for
# ``admin_register`` and walks through. Bootstrapping authority has to cost a
# person's attention or it is not a boundary.
#
# Both routes out survive and are deliberate: a console operator arrives with
# ``interactive=True`` and is asked, and an explicit ``allow`` rule -- narrow,
# persistent, auditable -- still satisfies the ask at step 3. A refusal with no
# route out is one operators learn to route around.
#
# Not extended to ``/selfmod``: ``server._selfmod_command`` gates the two
# source-writing actions on the ACTION (``_SELFMOD_SOURCE_WRITING_ACTIONS``),
# because ``/selfmod status`` and ``/selfmod deploy`` arrive at the same
# command and refusing a status read unattended is the over-refusal these
# gates exist to avoid. That is the right shape there and the wrong shape
# here; the two mechanisms compose, and this list must not grow to swallow
# that one.
#
# ``permission_approve`` is a member for the same reason ``permission_rule_set``
# is: it issues authority that outlives the call (a one-shot approval another
# caller spends later), so a caller that could approve unattended would
# approve its own next call. The console operator answering the prompt is the
# route out, exactly as for the rest of the class.
DURABLE_AUTHORITY_TOOLS = frozenset({
    "admin_login", "admin_register", "admin_set_account",
    "elevate", "permission_rule_set", "permission_approve",
})

# What ``bypass`` still holds besides the durable-authority tools. Over HTTP a
# bypass is one principal's and one session's, but ``cloud_opt_in`` is
# process-wide: turning it on sends every later ``cloud-*`` prompt of every
# caller off the machine, and enabling it is explicit consent, which a skipped
# prompt is not. Bypass holds these as it holds the durable-authority tools: an
# unattended caller is refused, the console is asked, and an explicit allow
# rule still lets them run, as in every other mode.
BYPASS_HELD_TOOLS = DURABLE_AUTHORITY_TOOLS | frozenset({
    "cloud_opt_in", "update_system_profile",
})

# Consent that only a person may give. ``cloud_opt_in on`` sets
# ``SONDER_ALLOW_CLOUD=1`` for the whole process, so every later ``cloud-*``
# prompt, from every caller, leaves the machine. An unattended enabling call is
# refused in every mode, including bypass, and neither an ``allow`` rule nor a
# one-shot approval reopens it. Only the enabling form is held here: ``status``
# reads and ``off`` revokes, and both keep the ordinary grading.
UNATTENDED_CONSENT_TOOLS = frozenset({"cloud_opt_in"})

CONSENT_PREFLIGHT_NOTE = (
    "  arguments: action=status (enabling forms such as 'on' are refused to "
    "every unattended caller in every mode; only the attended Sonder console "
    "can enable it)"
)

_CONSENT_NON_ENABLING_ACTIONS = {
    "cloud_opt_in": frozenset({
        "status", "show", "",
        "off", "disable", "disabled", "0", "false", "no",
    }),
}


def enables_unattended_consent(tool_name: str, arguments) -> bool:
    """True when this call of a consent tool would grant consent (fails closed)."""
    name = str(tool_name or "").strip().lstrip("/")
    if name not in UNATTENDED_CONSENT_TOOLS:
        return False
    if not isinstance(arguments, Mapping):
        return True
    action = str(arguments.get("action") or "status").strip().lower()
    return action not in _CONSENT_NON_ENABLING_ACTIONS[name]

_LOCK = threading.RLock()
_STATE = {"mode": DEFAULT_MODE, "elevated": False, "elevation_reason": ""}
_LOADED = False

# --- unattended decision receipts ----------------------------------------
#
# ``decide()`` is pure and must not open a database. Observers are installed
# by the composition root (``sonder_runtime.adapters.security.
# permission_receipts``) and receive every unattended decision worth a
# receipt: a refusal, or an allow of anything but a ``safe`` read. The
# counters below are process-local and back the ``/permissions`` summary
# line; the durable record is the observer's. An observer that raises is
# dropped for that call and never changes the decision.
_DECISION_OBSERVERS: list = []
_UNATTENDED_LOCK = threading.Lock()
_UNATTENDED = {"refused": 0, "allowed": 0, "last_refusal": "", "last_allow": ""}
_FIRST_REFUSAL_HINT = (
    "first unattended permission refusal in this process: /permissions shows "
    "which rule or mode governs each tool; /mode acceptEdits lets file changes "
    "proceed unattended and /mode auto lets host programs proceed too"
)
_HINT_STATE = {"shown": False}
_log = logging.getLogger(__name__)


def add_decision_observer(observer) -> None:
    """Register ``observer(decision, surface)`` for unattended decisions."""
    if not callable(observer):
        raise TypeError("a decision observer must be callable")
    with _UNATTENDED_LOCK:
        if observer not in _DECISION_OBSERVERS:
            _DECISION_OBSERVERS.append(observer)


def remove_decision_observer(observer) -> None:
    with _UNATTENDED_LOCK:
        if observer in _DECISION_OBSERVERS:
            _DECISION_OBSERVERS.remove(observer)


def _worth_a_receipt(decision) -> bool:
    """A refusal, or an allow of anything that is not a read."""
    return decision.action == DENY or decision.risk != "safe"


def _observe(decision, surface: str) -> None:
    label = "%s via %s" % (decision.tool or "(empty name)", surface or "unspecified")
    with _UNATTENDED_LOCK:
        if decision.action == DENY:
            _UNATTENDED["refused"] += 1
            _UNATTENDED["last_refusal"] = label
        else:
            _UNATTENDED["allowed"] += 1
            _UNATTENDED["last_allow"] = label
        observers = list(_DECISION_OBSERVERS)
    for observer in observers:
        try:
            observer(decision, surface or "unspecified")
        except Exception:
            # The receipt is evidence, not authority: a broken sink must
            # neither block nor change the decision it was told about.
            continue


def _note_first_refusal() -> None:
    with _UNATTENDED_LOCK:
        if _HINT_STATE["shown"]:
            return
        _HINT_STATE["shown"] = True
    _log.warning(_FIRST_REFUSAL_HINT)


def unattended_summary() -> str:
    """One line for ``/permissions``: what unattended callers got since start."""
    with _UNATTENDED_LOCK:
        refused, allowed = _UNATTENDED["refused"], _UNATTENDED["allowed"]
        last_refusal, last_allow = _UNATTENDED["last_refusal"], _UNATTENDED["last_allow"]
    parts = ["unattended decisions since start: %d refused, %d allowed" % (refused, allowed)]
    if last_refusal:
        parts.append("last refusal: %s" % last_refusal)
    if last_allow:
        parts.append("last allow: %s" % last_allow)
    return "; ".join(parts)


def reset_unattended_for_tests() -> None:
    with _UNATTENDED_LOCK:
        _UNATTENDED.update({"refused": 0, "allowed": 0, "last_refusal": "", "last_allow": ""})
        _HINT_STATE["shown"] = False


@dataclass(frozen=True)
class Decision:
    """One gate decision, including *which layer* actually made it.

    ``reason`` is prose for a person; ``source`` is the same fact in a form
    something else can branch on. It exists because ``/permissions`` has to
    tell an operator whether a rule or the mode governs a tool, and the only
    honest place to answer that is here, where the precedence is implemented.
    A renderer that re-derived it from ``(rule, mode)`` would be a second copy
    of the precedence table, free to drift from the one that enforces.
    """

    action: str          # allow | ask | deny
    mode: str
    risk: str
    reason: str
    tool: str = ""
    # rule | mode | privilege | unattended | non-interactive | unclassified |
    # durable-authority | approval | fence -- the layer that decided.
    # Defaulted to the commonest case so the field cannot be forgotten into a
    # crash, but every return site in decide() sets it explicitly.
    source: str = "mode"
    # The short digest of the call this decision is about, when the caller
    # passed arguments (see "One-shot approvals"); "" otherwise. A digest, not
    # an argument: the receipt stays content-free.
    call_id: str = ""

    @property
    def allowed(self) -> bool:
        return self.action == ALLOW

    def to_dict(self) -> dict:
        return {"action": self.action, "mode": self.mode, "risk": self.risk,
                "reason": self.reason, "tool": self.tool, "source": self.source,
                "call_id": self.call_id}


# --- persistence ----------------------------------------------------------


def _state_path() -> str:
    try:
        import sonder_paths
        home = sonder_paths.default_home()
    except Exception:
        home = os.path.expanduser("~/.sonder")
    return os.path.join(home, "permission_mode.json")


def _load() -> None:
    global _LOADED
    with _LOCK:
        if _LOADED:
            return
        _LOADED = True
        _SCOPED_MODES.clear()
        _CONSOLE_BYPASS_SCOPES.clear()
        try:
            with open(_state_path(), encoding="utf-8") as handle:
                saved = json.load(handle)
        except (OSError, ValueError):
            return
        if not isinstance(saved, dict):
            return
        mode = str(saved.get("mode", "")).strip()
        if mode in _MATRIX and mode != BYPASS:
            _STATE["mode"] = mode
        raw_scopes = saved.get("scopes")
        current_format = saved.get("scope_format") == _SCOPE_FORMAT
        if isinstance(raw_scopes, dict):
            for key, value in raw_scopes.items():
                if current_format:
                    parts = _split_scope_key(key)
                    scope_key = _scope_key(*parts) if parts is not None else None
                else:
                    # Legacy "principal|session" keys: migrate only when the
                    # split is unambiguous (exactly one "|"); anything else
                    # could belong to another principal, so it is dropped,
                    # which fails closed.
                    scope_key = _migrate_legacy_scope_key(key)
                scope_mode = str(value or "").strip()
                # Bypass is never restored, for a scope any more than for the
                # global mode: each entry needs a fresh, attended confirmation.
                if scope_key and scope_mode in _MATRIX and scope_mode != BYPASS:
                    if _scope_key_is_local_open(scope_key) and _above_manual(scope_mode):
                        scope_mode = MANUAL
                    _SCOPED_MODES[scope_key] = scope_mode
        _clamp_scopes_unlocked(_STATE["mode"])
        # Elevation is deliberately NOT restored from disk. It is a decision
        # about this session made by whoever is at the keyboard now; silently
        # resuming it days later is exactly the surprise to avoid.


class ModePersistenceError(ValueError):
    """A mode change could not be saved, so it was not (fully) made.

    A ``ValueError`` on purpose: every surface that reports a refused mode
    change -- the ``permission_mode`` tool and ``POST /v1/permission-mode``
    both catch ``ValueError`` -- reports this one too, instead of claiming a
    change the next start would silently undo.
    """


def _write_state(mode: str, scopes: dict[str, str] | None = None) -> None:
    """Replace the saved mode atomically; raises ``OSError`` on any failure.

    The temporary sibling is named ``<file>.tmp-*``, which the file-tool
    guard's control-plane inventory protects alongside the file itself.
    """
    path = _state_path()
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    # Never persist bypass across restarts: not as the global fallback mode,
    # and not for any (principal, session) scope. A bypass scope lives only in
    # this process's memory.
    persisted_default = DEFAULT_MODE if mode == BYPASS else mode
    payload: dict = {"mode": persisted_default}
    kept = {
        key: (MANUAL if _scope_key_is_local_open(key) and _above_manual(value) else value)
        for key, value in (scopes or {}).items() if value != BYPASS
    }
    if kept:
        payload["scopes"] = kept
        payload["scope_format"] = _SCOPE_FORMAT
    handle, temporary = tempfile.mkstemp(
        prefix=os.path.basename(path) + ".tmp-", dir=directory,
    )
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(payload, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _discard_saved_state() -> bool:
    """Remove the saved mode so the next start uses DEFAULT_MODE."""
    try:
        os.remove(_state_path())
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return True


def _save(previous: str, *, scope: str | None = None, scope_prior: str | None = None) -> None:
    """Persist ``_STATE["mode"]`` (caller holds ``_LOCK``), failing closed.

    ``scope_prior`` is the scope's own entry before the change (``None`` when it
    had none), so a refused raise puts back exactly that: a scope that was
    following the global mode keeps following it.
    """
    mode = _SCOPED_MODES[scope] if (scope and scope in _SCOPED_MODES) else _STATE["mode"]
    try:
        _write_state(_STATE["mode"], dict(_SCOPED_MODES) if _SCOPED_MODES else None)
        return
    except OSError as exc:
        failure = "%s: %s" % (type(exc).__name__, exc)
    order = {name: index for index, name in enumerate(MODES)}
    if order.get(mode, len(MODES)) > order.get(previous, -1):
        if scope:
            if scope_prior in _MATRIX:
                _SCOPED_MODES[scope] = scope_prior
            else:
                _SCOPED_MODES.pop(scope, None)
        else:
            _STATE["mode"] = previous
        raise ModePersistenceError(
            "permission mode not changed: saving %s failed (%s); the mode "
            "stays %s" % (mode, failure, previous)
        )
    if _discard_saved_state():
        restart = "the next start will use %s" % DEFAULT_MODE
    else:
        restart = (
            "the saved mode (%s) could not be removed either, so the next "
            "start may restore it" % previous
        )
    raise ModePersistenceError(
        "permission mode is %s for this session only: saving it failed (%s); "
        "%s" % (mode, failure, restart)
    )


# --- mode state -----------------------------------------------------------


_SCOPE_FORMAT = 2
_MAX_SCOPE_PRINCIPAL = 256
_MAX_SCOPE_SESSION = 128


def _scope_text_valid(text: str, limit: int) -> bool:
    return len(text) <= limit and not any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text)


def _scope_key(principal: str = "", session: str = "") -> str | None:
    """Unambiguous scope key: a compact JSON array ``[principal, session]``.

    ``None`` for an empty scope or an over-long / control-character id, so an
    invalid id never names a stored scope (callers that write refuse it).
    """
    p = str(principal or "").strip()
    s = str(session or "").strip()
    if not p and not s:
        return None
    if not (_scope_text_valid(p, _MAX_SCOPE_PRINCIPAL) and _scope_text_valid(s, _MAX_SCOPE_SESSION)):
        return None
    return json.dumps([p, s], separators=(",", ":"), ensure_ascii=True)


def _split_scope_key(key) -> tuple[str, str] | None:
    try:
        parts = json.loads(str(key or ""))
    except ValueError:
        return None
    if (isinstance(parts, list) and len(parts) == 2
            and all(isinstance(part, str) for part in parts)):
        return parts[0], parts[1]
    return None


def _migrate_legacy_scope_key(key) -> str | None:
    text = str(key or "").strip()
    if text.count("|") != 1:
        return None
    principal, session = text.split("|")
    return _scope_key(principal, session)


def _require_scope_key(pair) -> str | None:
    """The key for a bound scope, ``None`` when unscoped; refuses an invalid scope."""
    if pair is None:
        return None
    key = _scope_key(pair[0], pair[1])
    if key is None:
        raise ValueError(
            "invalid permission-mode scope: the principal must be at most %d and the "
            "session id at most %d characters, without control characters"
            % (_MAX_SCOPE_PRINCIPAL, _MAX_SCOPE_SESSION)
        )
    return key


def _clamp_scopes_unlocked(ceiling: str) -> dict[str, str]:
    """Drop every scope not stricter than *ceiling*; returns what was dropped.

    Caller holds ``_LOCK``. A dropped scope follows the global mode, which is
    never looser than the ceiling it was clamped to.
    """
    order = {mode: index for index, mode in enumerate(MODES)}  # strictest first
    limit = order.get(ceiling, order[DEFAULT_MODE])
    dropped = {
        key: value for key, value in _SCOPED_MODES.items()
        if order.get(value, len(MODES)) >= limit
    }
    for key in dropped:
        del _SCOPED_MODES[key]
        _CONSOLE_BYPASS_SCOPES.discard(key)
    return dropped


class mode_scope:
    """Bind principal/session scope for ``permission_modes`` lookups and writes."""

    def __init__(self, principal: str = "", session: str = "", *, local_open: bool = False):
        p = str(principal or "").strip()
        s = str(session or "").strip()
        self._pair: tuple[str, str] | None = (p, s) if (p or s) else None
        self._capped = bool(local_open) or _is_local_open_principal(p)
        self._token = None
        self._capped_token = None
        self._owner_ctx = None

    def __enter__(self):
        self._token = _MODE_SCOPE.set(self._pair)
        self._capped_token = _MODE_SCOPE_CAPPED.set(
            bool(self._capped or _MODE_SCOPE_CAPPED.get())
        )
        try:
            principal = self._pair[0] if self._pair is not None else ""
            if principal.startswith("account:"):
                from sonder_runtime.adapters.security import approval_ledger
                owner = "ap-" + hashlib.sha256(principal.encode("utf-8")).hexdigest()
                self._owner_ctx = approval_ledger.owner_scope(owner)
                self._owner_ctx.__enter__()
        except BaseException:
            self._owner_ctx = None
            _MODE_SCOPE_CAPPED.reset(self._capped_token)
            self._capped_token = None
            _MODE_SCOPE.reset(self._token)
            self._token = None
            raise
        return self

    def __exit__(self, *exc):
        if self._owner_ctx is not None:
            try:
                self._owner_ctx.__exit__(*exc)
            finally:
                self._owner_ctx = None
        if self._capped_token is not None:
            _MODE_SCOPE_CAPPED.reset(self._capped_token)
            self._capped_token = None
        if self._token is not None:
            _MODE_SCOPE.reset(self._token)
            self._token = None
        return False


class attended_bypass_confirm:
    """Context in which an explicit operator confirmation for ``bypass`` was given."""

    def __enter__(self):
        self._token = _BYPASS_CONFIRMED.set(True)
        return self

    def __exit__(self, *exc):
        _BYPASS_CONFIRMED.reset(self._token)
        return False


def _reset_for_tests() -> None:
    """Reset module-level permission-mode caches for isolated unit tests."""
    global _LOADED
    with _LOCK:
        _LOADED = False
        _STATE.clear()
        _STATE.update(mode=DEFAULT_MODE, elevated=False, elevation_reason="")
        _SCOPED_MODES.clear()
        _CONSOLE_BYPASS_SCOPES.clear()
    _MODE_SCOPE_CAPPED.set(False)


def _scoped_entry_unlocked(pair: tuple[str, str] | None) -> tuple[str, str] | None:
    """``(key, mode)`` of the scope that applies to *pair*, or None."""
    if pair is None:
        return None
    principal, session = pair
    if session:
        key = _scope_key(principal, session)
        if key and key in _SCOPED_MODES:
            return key, _SCOPED_MODES[key]
    if principal:
        pkey = _scope_key(principal, "")
        if pkey and pkey in _SCOPED_MODES:
            return pkey, _SCOPED_MODES[pkey]
    return None


def _scoped_mode_unlocked(pair: tuple[str, str] | None) -> str | None:
    entry = _scoped_entry_unlocked(pair)
    return entry[1] if entry is not None else None


def _current_mode_uncapped() -> str:
    pair = _MODE_SCOPE.get()
    with _LOCK:
        entry = _scoped_entry_unlocked(pair)
        scoped = entry[1] if entry is not None else None
        mode = _STATE["mode"]
        if scoped is not None:
            # The stricter of scope and global. The one exception is a bypass
            # scope entered at the console (attended and confirmed, never
            # persisted); a bypass scope from any other route is capped, and
            # every global write clears even the console one.
            if scoped == BYPASS and entry[0] in _CONSOLE_BYPASS_SCOPES:
                return scoped
            if mode in MODES and MODES.index(scoped) > MODES.index(mode):
                return mode
            return scoped
        if pair is not None and mode == BYPASS:
            return DEFAULT_MODE
        return mode


def current_mode() -> str:
    _load()
    mode = _current_mode_uncapped()
    if _MODE_SCOPE_CAPPED.get() and _above_manual(mode):
        return MANUAL
    return mode


class attended_mode_change:
    """Context in which a mode change is made by a person who is present.

    Only the console enters it (``/mode`` and the Shift+Tab keybinding).
    Protocol and HTTP callers never do, so they cannot raise autonomy.
    """

    def __enter__(self):
        self._token = _ATTENDED_MODE_CHANGE.set(True)
        return self

    def __exit__(self, *exc):
        _ATTENDED_MODE_CHANGE.reset(self._token)
        return False


def mode_change_attended() -> bool:
    return bool(_ATTENDED_MODE_CHANGE.get())


def is_unattended_escalation(current: str, target: str) -> bool:
    """True when *target* is more autonomous than both *current* and manual.

    That is the change an unattended caller may not make: it can always lower
    the mode, and can always get from ``plan`` back to the ``manual`` default.
    """
    order = {mode: index for index, mode in enumerate(MODES)}
    if current not in order or target not in order:
        return True
    return order[target] > max(order[current], order[DEFAULT_MODE])


def unattended_escalation_refusal(target_name: str) -> str:
    """"" when an unattended caller may select *target_name*, else the refusal.

    Raises ``ValueError`` for an unknown mode, like ``set_mode``.
    """
    target = resolve_mode(target_name)
    current = current_mode()
    if target == BYPASS and not (mode_change_attended() and _BYPASS_CONFIRMED.get()):
        return (
            "refused: bypass mode requires explicit attended confirmation "
            "(run /mode bypass and confirm 'yes' at the console; it is never entered over "
            "HTTP); unattended callers cannot enter bypass."
        )
    if mode_change_attended() or not is_unattended_escalation(current, target):
        return ""
    return (
        "refused: raising the permission mode from %s to %s needs a person to "
        "confirm it, and this caller is unattended (an MCP client, the HTTP "
        "chat, or a control command). Run /mode %s at the Sonder console; "
        "POST /v1/permission-mode cannot raise the mode either, with or without "
        "credentials. "
        "Lowering the mode, or returning from plan to manual, is allowed here." % (current, target, target)
    )


def resolve_mode(name: str) -> str:
    """The mode *name* selects (exact name or unambiguous prefix)."""
    wanted = str(name or "").strip().lower().replace(" ", "").replace("-", "")
    if not wanted:
        raise ValueError("mode name is required")
    match = None
    for mode in MODES:
        if mode.lower() == wanted:
            match = mode
            break
    if match is None:
        hits = [m for m in MODES if m.lower().startswith(wanted)]
        if len(hits) == 1:
            match = hits[0]
    if match is None:
        raise ValueError(
            "unknown mode '%s'. modes: %s" % (name, ", ".join(MODES))
        )
    return match


def set_mode(name: str) -> str:
    """Set the mode by exact name or unambiguous prefix. Returns the new mode.

    This is the storage primitive; it does not ask who is changing the mode.
    The ``permission_mode`` tool consults ``unattended_escalation_refusal``
    first, which is where unattended callers are held to lowering only.
    """
    _load()
    match = resolve_mode(name)
    pair = _MODE_SCOPE.get()
    scope = _require_scope_key(pair)
    if _MODE_SCOPE_CAPPED.get() and _above_manual(match):
        raise ValueError(LOCAL_OPEN_SCOPE_REFUSAL)
    with _LOCK:
        if scope:
            previous = _scoped_mode_unlocked(pair) or _STATE["mode"]
            prior = _SCOPED_MODES.get(scope)
            _SCOPED_MODES[scope] = match
            if match == BYPASS and mode_change_attended() and _BYPASS_CONFIRMED.get():
                _CONSOLE_BYPASS_SCOPES.add(scope)
            else:
                _CONSOLE_BYPASS_SCOPES.discard(scope)
            _save(previous, scope=scope, scope_prior=prior)
        else:
            _write_global_unlocked(match)
    return match


def _write_global_unlocked(match: str) -> None:
    """Set and save the global mode, clamping stored scopes to it (caller holds ``_LOCK``).

    A scope may never outlive a lowering of the global mode above it. A refused
    save restores the mode and the scopes it would have cleared; a lowering
    that could not be saved still holds for this process.
    """
    previous = _STATE["mode"]
    _STATE["mode"] = match
    dropped = _clamp_scopes_unlocked(match)
    try:
        _save(previous)
    except ModePersistenceError:
        if _STATE["mode"] != match:
            _SCOPED_MODES.update(dropped)
        raise


def global_mode() -> str:
    """The process-global mode, whatever scope is bound: the ceiling for every session."""
    _load()
    with _LOCK:
        return _STATE["mode"]


def set_session_mode(name: str) -> str:
    """Set the bound scope's mode, never above the global mode; returns the new mode.

    This is the administrator's per-session control: a session may be made
    stricter than the global mode, or left level with it, and never looser
    (``MODES`` runs strictest first). ``bypass`` is not entered here -- it has
    its own confirmed route (``set_mode`` under ``mode_scope``) -- and a scope
    that is already in bypass may be lowered to any mode at or below the
    global mode. Raises ``ModeEscalationRefused`` when a capped local-open
    scope asks above ``manual``; ``ValueError`` for an unknown mode, for
    ``bypass``, for a call with no bound scope, and for a mode above the
    global one.
    """
    _load()
    match = resolve_mode(name)
    if match == BYPASS:
        raise ValueError("bypass is entered with its own confirmation, not as a session mode")
    pair = _MODE_SCOPE.get()
    if pair is None:
        raise ValueError("a session mode needs a principal or a session")
    _require_scope_key(pair)
    if _MODE_SCOPE_CAPPED.get() and _above_manual(match):
        raise ModeEscalationRefused(current_mode(), match)
    order = {mode: index for index, mode in enumerate(MODES)}  # strictest first
    # One hold of the (re-entrant) lock across the ceiling check and the scoped
    # write: a concurrent set_global_mode that lowers the global mode must not
    # run between them, or the scope would be written above the new ceiling.
    with _LOCK:
        ceiling = _STATE["mode"]
        if order[match] > order.get(ceiling, order[DEFAULT_MODE]):
            raise ValueError(
                "a session cannot be raised above the global mode (%s): %s is more "
                "autonomous. Lower the request, or have an administrator change the "
                'global mode with scope "global".' % (ceiling, match)
            )
        return set_mode(match)


def set_session_mode_lowering_only(name: str) -> str:
    """``set_session_mode`` for an unattended caller: it may only lower the mode.

    The check and the write share one hold of ``_LOCK``. Raises
    ``ModeEscalationRefused`` (nothing changed) for a raise; going from plan
    back to manual is allowed, as for every unattended caller
    (``is_unattended_escalation``). A raise is made at the console.
    """
    _load()
    target = resolve_mode(name)
    with _LOCK:
        current = current_mode()
        if is_unattended_escalation(current, target):
            raise ModeEscalationRefused(current, target)
        return set_session_mode(target)


def set_global_mode(name: str) -> str:
    """Set the process-global mode for every caller; returns the new mode.

    The administrator's mode control (``POST /v1/permission-mode`` for any mode
    but bypass) uses this. It ignores any bound ``mode_scope`` and clears every
    (principal, session) scope that is not stricter than the new mode, so the
    mode it sets is the one MCP clients, loops, autopilot and every account
    turn now run under -- including a session that was in bypass. That makes
    lowering it a real safety stop. It never loosens a scope: a session a user
    put in a stricter mode (``plan`` under a new global ``auto``) keeps it.
    Bypass is refused here: it is only ever entered for one caller's scope (or
    at the attended console) and never applies process-wide over HTTP.
    """
    _load()
    match = resolve_mode(name)
    if match == BYPASS:
        raise ValueError("bypass is entered per session, never as the global mode over HTTP")
    if _MODE_SCOPE_CAPPED.get() and _above_manual(match):
        raise ValueError(LOCAL_OPEN_SCOPE_REFUSAL)
    with _LOCK:
        _write_global_unlocked(match)
    return match


class ModeEscalationRefused(ValueError):
    """A caller without mode-raising authority asked for more autonomy.

    Raised by ``set_mode_without_escalation`` before any state changes or is
    saved. ``current`` and ``target`` are the exact mode names compared.
    """

    def __init__(self, current: str, target: str):
        super().__init__(
            "permission mode not changed: raising it from %s to %s is refused "
            "for this caller; it may only lower the mode or return from plan "
            "to manual" % (current, target)
        )
        self.current = current
        self.target = target


def mode_escalation_refused() -> type[ValueError]:
    """The exception type ``set_mode_without_escalation`` raises."""
    return ModeEscalationRefused


def set_mode_without_escalation(name: str) -> str:
    """``set_mode`` for a caller that may never raise autonomy.

    The escalation check and the change happen under one hold of ``_LOCK``
    (re-entrant, so ``set_mode`` takes it again), so a concurrent lowering at
    the console cannot slip between the check and the write and be undone.
    Raises ``ModeEscalationRefused`` (nothing changed, nothing saved) when
    *name* is more autonomous than both the current mode and ``manual``;
    ``ValueError`` for an unknown mode, like ``set_mode``. Ignores
    ``attended_mode_change()``: the caller has already decided it holds no
    attended authority.
    """
    _load()
    target = resolve_mode(name)
    with _LOCK:
        current = _STATE["mode"]
        # Under a capped local-open scope the caller sees ``manual`` even if
        # the console previously saved ``auto``/``acceptEdits``. Re-posting
        # that uncapped mode is NOT a lowering and must be refused with 403
        # rather than returning 200 and snapping back to ``manual``.
        capped_reassert = (
            _MODE_SCOPE_CAPPED.get()
            and _above_manual(target)
            and target == current
        )
        if is_unattended_escalation(current, target) or capped_reassert:
            raise ModeEscalationRefused(
                MANUAL if capped_reassert else current,
                target,
            )
        # Verified lowering (or same mode at/below manual): clear looser
        # per-session scopes as a safety stop, even inside a local-open scope.
        token = _MODE_SCOPE_CAPPED.set(False)
        try:
            return set_global_mode(target)
        finally:
            _MODE_SCOPE_CAPPED.reset(token)


def cycle_mode(step: int = 1) -> str:
    """Advance to the next non-bypass mode. Backs the Shift+Tab keybinding."""
    _load()
    pair = _MODE_SCOPE.get()
    scope = _require_scope_key(pair)
    with _LOCK:
        previous = (_scoped_mode_unlocked(pair) if pair is not None else None) or _STATE["mode"]
        if previous in _CYCLE_MODES:
            index = _CYCLE_MODES.index(previous)
            new = _CYCLE_MODES[(index + step) % len(_CYCLE_MODES)]
        else:
            new = _CYCLE_MODES[0] if step >= 0 else _CYCLE_MODES[-1]
        if _MODE_SCOPE_CAPPED.get() and _above_manual(new):
            raise ValueError(LOCAL_OPEN_SCOPE_REFUSAL)
        if scope:
            prior = _SCOPED_MODES.get(scope)
            _SCOPED_MODES[scope] = new
            _CONSOLE_BYPASS_SCOPES.discard(scope)
            _save(previous, scope=scope, scope_prior=prior)
        else:
            _write_global_unlocked(new)
    return new


def bypass_root_containment_active() -> bool:
    """True when ``bypass`` mode is active for an unrestricted (non-user) caller."""
    if current_mode() != BYPASS:
        return False
    try:
        from sonder_runtime.adapters.security import role_tool_policy
        return role_tool_policy.agent_refusal("file_write") == ""
    except Exception:
        return False


# --- privilege axis -------------------------------------------------------


def elevated() -> bool:
    with _LOCK:
        return bool(_STATE["elevated"])


def set_elevated(on: bool, reason: str = "") -> bool:
    """Turn the privilege axis on or off. Never called by a mode change."""
    with _LOCK:
        _STATE["elevated"] = bool(on)
        _STATE["elevation_reason"] = str(reason or "") if on else ""
        return _STATE["elevated"]


def elevation_reason() -> str:
    with _LOCK:
        return _STATE["elevation_reason"]


def host_is_elevated() -> bool:
    """Whether this process actually holds administrator rights."""
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        try:
            return os.geteuid() == 0  # type: ignore[attr-defined]
        except AttributeError:
            return False


# --- classification -------------------------------------------------------


_UNSET_COMMAND = object()


def _host_traits_for(tool_name: str, *, _command=_UNSET_COMMAND):
    """Return the host-owned traits for a built-in, when the registry provides them.

    Kept lazy for the same reason as ``command_catalog``: this root compatibility
    module must remain importable without importing the packaged application.
    """
    try:
        if _command is _UNSET_COMMAND:
            import command_catalog
            cmd = command_catalog.by_name("/" + str(tool_name or "").strip().lstrip("/"))
        else:
            cmd = _command
        if cmd is not None and cmd.native and not cmd.tool:
            return None
        from sonder_runtime.domain.tools.builtin_traits import builtin_traits
        return builtin_traits(tool_name)
    except Exception:
        return None


def _catalog_risk_and_command(tool_name: str) -> tuple[str, object]:
    """Resolve ``(risk, command)`` with a single ``command_catalog.by_name`` lookup."""
    name = str(tool_name or "").strip().lstrip("/")
    if not name:
        # Fail closed. An empty name dispatches nothing today, but returning
        # "safe" here put a fail-OPEN default directly above a comment
        # promising the opposite -- and so, it turned out, did returning
        # "ask": ``decide(interactive=False)`` allows that, so the comment
        # stayed false for a second reason. UNCLASSIFIED is the grade that
        # actually keeps the promise.
        return UNCLASSIFIED, None
    catalogued = ""
    try:
        import command_catalog
    except Exception:
        # The classifier is blind -- see the blind-catalog note below. This
        # used to set ``command_catalog = None`` and skip the lookup block,
        # which left ``catalogued`` empty and fell through to the static
        # tables at the bottom, so a partially-initialised server (the case
        # where an import fails) got a confident grade from a table instead
        # of the refusal the branch below returns for the same condition.
        return UNCLASSIFIED, None
    try:
        command = command_catalog.by_name("/" + name)
    except Exception:
        # The classifier itself is blind. Continuing would report every
        # ``dangerous`` tool as ``ask``, which a caller with nobody to ask
        # resolves to ``allow`` -- a gate that cannot see refusing nothing.
        #
        # This used to return "dangerous", on the stated grounds that it
        # "is the one class that stops in every mode". Measured, that is
        # false on the only path this matters: ``dangerous`` is ASK in
        # manual, acceptEdits and auto, and ``interactive=False`` degrades
        # ASK to ALLOW. The blind-catalog branch therefore allowed
        # git_merge in three of four modes. UNCLASSIFIED is not degraded,
        # so the branch now does what it always said it did.
        #
        # This catches ``Exception``, not just ``CatalogUnavailable``, and the
        # width is the point. ``catalog()`` converts only the registry read
        # into ``CatalogUnavailable``; ``import command_registry``,
        # ``_native_groups()``, ``Command`` construction and ``_category_for``
        # are unwrapped, so the partially-initialised server that
        # ``CatalogUnavailable``'s docstring cites usually arrives as an
        # ``ImportError``/``AttributeError`` instead. A narrower
        # ``except CatalogUnavailable`` beside a broad ``except Exception:
        # command = None`` meant those fell through to the static tables
        # below -- and those tables can answer SOFTER than the catalog:
        # ``self_heal_repair`` is catalog-``dangerous`` and in
        # ``EXECUTION_TOOLS``, so blind it graded ``execution``, which ``auto``
        # ALLOWS outright. The gate cannot know WHY it went blind, only that
        # it did, so every way of going blind must grade the same.
        return UNCLASSIFIED, None
    if command is not None:
        catalogued = command.risk
    if catalogued == "dangerous":
        return "dangerous", command
    if name in EXECUTION_TOOLS or name in EXECUTION_COMMANDS or name in NATIVE_EXECUTION_TOOLS:
        return "execution", command
    if name in MUTATION_TOOLS:
        return "mutation", command
    if catalogued:
        return catalogued, command
    if name in NATIVE_MCP_WORK:
        return NATIVE_MCP_WORK[name], command
    # Work that fronts no registered tool, graded because it was declared.
    # Checked after the catalog so a real tool of the same name always wins.
    if name in NON_TOOL_WORK:
        return NON_TOOL_WORK[name], command
    if name in READ_BRANCH_WORK:
        return READ_BRANCH_WORK[name], command
    if name in HTTP_ROUTE_WORK:
        return HTTP_ROUTE_WORK[name], command
    # Nothing knows this name. Not "probably fine, ask someone" -- that
    # answer was indistinguishable from a catalogued ``ask`` and, with nobody
    # to ask, indistinguishable from ``allow``. Say the classifier failed.
    return UNCLASSIFIED, command


def _catalog_risk_of(tool_name: str) -> str:
    """Risk class for a tool, from the command catalog, with execution split out.

    ``dangerous`` is resolved FIRST and deliberately outranks ``execution``.
    Checking execution first let a tool that is both -- ``self_heal_repair`` is
    in ``EXECUTION_TOOLS`` and in the catalog's dangerous set -- report as
    merely ``execution``, which ``auto`` allows outright. That silently broke
    the one guarantee this module advertises, so the precedence is now
    dangerous > execution > whatever the catalog says.
    """
    return _catalog_risk_and_command(tool_name)[0]


_DEFAULT_CATALOG_RISK_OF = _catalog_risk_of
_DEFAULT_HOST_TRAITS_FOR = _host_traits_for


def risk_of(tool_name: str, *, traits=None) -> str:
    """Keep built-in grades unless explicit host metadata changes them.

    The catalog and static work tables already classify built-ins. Missing
    trait knowledge is not a replacement classification. External advisory
    metadata remains conservative and cannot grant a permission relaxation.
    """
    from sonder_runtime.domain.tools.traits import TriState

    name = str(tool_name or "").strip().lstrip("/")
    if _catalog_risk_of is _DEFAULT_CATALOG_RISK_OF:
        base, cmd = _catalog_risk_and_command(name)
    else:
        base, cmd = _catalog_risk_of(name), _UNSET_COMMAND
    if base in {"dangerous", UNCLASSIFIED}:
        return base
    if traits is None:
        if _host_traits_for is _DEFAULT_HOST_TRAITS_FOR:
            traits = _host_traits_for(name, _command=cmd)
        else:
            traits = _host_traits_for(name)
    if traits is None:
        return base
    if getattr(traits, "host_declared", False) is True:
        if getattr(traits, "destructive", None) is TriState.TRUE:
            return "dangerous"
        # Retain the existing host read contract, without lowering execution
        # or mutation grades. The catalog golden guards this closed set.
        if getattr(traits, "is_read_only", False) and base == "ask":
            return "safe"
        return base
    # Advisory read-only/non-destructive hints cannot lower the conservative
    # external-tool grade. Only a host-owned declaration establishes authority.
    return "dangerous"


# The closed set of tools that stay usable while the permission policy is
# degraded (corrupt, unreadable or partially accepted), so the operator can
# still inspect status and the policy itself in order to repair it.  Every
# other tool, whatever its risk class, is refused until the policy is healthy.
DEGRADED_POLICY_RECOVERY_TOOLS = frozenset({
    "status",
    "permissions",
    "permission_policy",
    "policy_explain",
    "permission_approvals",
    "runtime_policy_status",
    "diagnostics",
    "help",
    "tool_help",
})


def _degraded_recovery_tool(tool_name: str) -> bool:
    """True when ``tool_name`` may run under a degraded permission policy.

    The ``safe`` grade is required as well as membership, so a recovery name
    that is ever regraded cannot be exempted by this list alone.
    """
    name = str(tool_name or "").strip().lstrip("/")
    return name in DEGRADED_POLICY_RECOVERY_TOOLS and risk_of(name) == "safe"


def _degraded_deny_rule() -> dict:
    """The synthetic rule every degraded-policy refusal is governed by.

    Shared by real dispatch (``_default_rule_lookup``) and the snapshot
    renderer (``render_policy_text``) so the two cannot drift.
    """
    return {
        "pattern": "<degraded permission policy>",
        "action": DENY,
        "note": "permission policy could not be enforced safely",
    }


def _default_rule_lookup(tool_name: str) -> dict | None:
    """The production rule source: the real on-disk ``permission_rules`` policy.

    This is the module-level hook ``decide()`` falls back on when no
    ``rule_lookup=`` is passed explicitly. It is deliberately a swappable
    attribute rather than code inlined into ``decide()``: it is the one part
    of the decision that touches the filesystem, and tests monkeypatch
    ``permission_modes._rule_lookup`` so ``decide()`` never has to read a
    real, machine-specific ``permissions.json`` to be exercised.

    Returns ``None`` when nothing genuinely matched. ``permission_rules.check``
    always returns *some* rule dict -- it falls back to a permissive wildcard
    "no matching rule" entry -- and that fallback must read as "no rule" here,
    not as an explicit ask that could be confused for one.
    """
    try:
        import sonder_paths
        import permission_rules
        from sonder_runtime.domain.execution import policy as _policy

        home = sonder_paths.default_home()
        rule, report = permission_rules.check_report(home, tool_name)
    except Exception:
        return None
    # A corrupt, unreadable, or partially accepted policy must not silently
    # turn an operator's explicit deny into an unattended allow.  The normal
    # first-run absence is deliberately healthy (``report.degraded`` is
    # false), so local defaults continue to work as before.  Only the named
    # policy/status recovery tools stay available during recovery; every other
    # tool, including other safe-class reads, is refused until the artifact is
    # repaired rather than inheriting a permissive default.
    if report.degraded and not _degraded_recovery_tool(tool_name):
        return _degraded_deny_rule()
    if not isinstance(rule, dict):
        return None
    if rule == dict(_policy.NO_MATCH_RULE):
        return None
    return rule


# Swappable so tests never have to touch a real, machine-specific
# permissions.json to exercise decide()'s rule-combination logic. Production
# code (and any test that wants the real thing) can restore this to
# ``_default_rule_lookup``, or pass ``rule_lookup=`` to a single ``decide()``
# call instead.
_rule_lookup = _default_rule_lookup


def _default_approval_ledger():
    """The production one-shot approval ledger, resolved lazily (it is an adapter)."""
    from sonder_runtime.adapters.security import approval_ledger

    return approval_ledger.default_ledger()


# Swappable for the same reason ``_rule_lookup`` is: a test of the decision
# logic must not need a real approvals database. Returns the ledger to consult
# (anything with ``consume`` and ``record_pending``), or None to consult none.
_approval_ledger = _default_approval_ledger

# The approval the most recent live decision on this context spent, as
# ``(tool, digest)``. It exists so the surface that made the decision can
# honour the reach the operator approved for exactly that call; it is
# replaced by the next live decision on the same context and cleared by the
# surface when the call is over (``forget_spent_approval``). Per context, so
# two concurrent protocol calls never see each other's.
_SPENT_APPROVAL: contextvars.ContextVar = contextvars.ContextVar(
    "sonder_spent_approval", default=None,
)


def approval_spent_for(tool_name: str, arguments) -> bool:
    """Whether the last live decision on this context spent an approval for exactly this call."""
    spent = _SPENT_APPROVAL.get()
    if spent is None:
        return False
    name = str(tool_name or "").strip().lstrip("/")
    digest = call_digest(name, arguments)
    return bool(digest) and spent == (name, digest)


def forget_spent_approval() -> None:
    """Clear the spent-approval note once the call it was for is over."""
    _SPENT_APPROVAL.set(None)


# Every approval spent while one protocol call runs, so a call that failed can
# give them back (``approval_call_scope``). Separate from ``_SPENT_APPROVAL``,
# which surfaces clear as soon as the reach decision is made.
_CALL_SPENDS: contextvars.ContextVar = contextvars.ContextVar(
    "sonder_call_spends", default=None,
)


# Tools whose failure is known to precede any effect: each validates its whole
# request first and then applies it atomically, so an error reply means nothing
# changed. Only these give a spent approval back. A failure is not proof of no
# effect in general: ``git_merge`` can stop on a conflict after rewriting the
# index and worktree, and a build fails after it ran -- so this is an allowlist,
# never a denylist. Add a tool only after reading that its failure is pre-effect.
RESTORABLE_ON_FAILURE = frozenset({
    # Validates every binding (installed models, capabilities) before the
    # single atomic policy write.
    "runtime_policy_update",
})


class ApprovalCallScope:
    """The approvals one protocol call spent, and the way to give them back."""

    def __init__(self) -> None:
        self.spends: list[tuple] = []

    def restore(self) -> int:
        """Give back what this call spent, because the call failed.

        A surface calls this only when the tool *returned* a failure (a legacy
        ``ERROR:`` reply, a native ``isError`` result) -- never on a raised
        error, which can come after the effect (a post-call audit). Only tools
        in ``RESTORABLE_ON_FAILURE`` are given back. The ledger keeps the
        original expiry and never reopens a revoked or lapsed approval, and
        each spend is given back at most once.
        """
        spends, self.spends = self.spends, []
        restored = 0
        for name, digest, nonce, ledger in spends:
            if name not in RESTORABLE_ON_FAILURE:
                continue
            try:
                restored += ledger.restore(nonce, digest) is not None
            except Exception:
                # Giving an approval back is a courtesy, never a new failure.
                continue
        return restored


@contextlib.contextmanager
def approval_call_scope():
    """Collect the approvals spent while one protocol call runs."""
    scope = ApprovalCallScope()
    token = _CALL_SPENDS.set(scope)
    try:
        yield scope
    finally:
        _CALL_SPENDS.reset(token)


def approval_ledger():
    """The one-shot approval ledger the gate consults, or None when there is none.

    The same hook ``decide()`` resolves, so the ``permission_approve`` tool
    and ``/approvals`` issue into and list from exactly the ledger the gate
    spends from -- in production and under a test that swapped the hook.
    """
    return _ledger_for(None)


def _rule_for(tool_name: str, rule_lookup) -> tuple[str | None, str, dict | None]:
    """Resolve ``(action, pattern, rule)`` for a tool, or ``(None, "", None)``.

    Only ``allow``/``deny`` are meaningful here -- see the module docstring.
    A missing/failing/malformed lookup, or a rule that says ``ask`` (or
    anything not recognised), is treated as "no rule": the mode alone decides.
    """
    lookup = rule_lookup if rule_lookup is not None else _rule_lookup
    if lookup is None:
        return None, "", None
    try:
        rule = lookup(tool_name)
    except Exception:
        return None, "", None
    if not isinstance(rule, dict):
        return None, "", None
    action = str(rule.get("action", "")).strip().lower()
    if action not in (ALLOW, DENY):
        return None, "", None
    return action, str(rule.get("pattern", "")).strip(), rule


def _rule_action_for(tool_name: str, rule_lookup) -> tuple[str | None, str]:
    """Resolve ``(action, pattern)`` for a tool via a rule lookup, or (None, "")."""
    action, pattern, _rule = _rule_for(tool_name, rule_lookup)
    return action, pattern


def decide_for_caller(tool_name: str, *, interactive: bool,
                      gate_control_exempt: bool, surface: str = "",
                      record: bool = True, mode: str | None = None,
                      rule_lookup=None, arguments=None, fence=None, traits=None):
    """``decide()`` plus the one exemption, for callers that share both.

    Returns ``None`` when the tool is exempt and there is therefore nothing to
    decide; otherwise the ``Decision``.

    ``mode`` and ``rule_lookup`` are the same per-call overrides ``decide()``
    takes; the evaluation lane passes them so a ``tool_policy`` scenario can
    ask what this kind of caller would get under a stated mode and rule set
    without touching the operator's own. ``arguments`` and ``fence`` are
    passed through as well: the first lets a one-shot approval of exactly
    this call answer an unattended ask, the second lets a worker's lost
    lease refuse the effect (see ``decide()``).

    The exemption existed as six identical lines at four call sites, and this
    round it drifted at the fifth: the gate added to
    ``server.control_command``'s catalogued fall-through consulted ``decide()``
    without it, so ``permission_mode`` -- risk ``ask``, which ``plan`` denies
    -- came back ``deny`` on that path. A set that must be consulted at every
    person-facing surface, by hand, is a set that will be missed at the next
    surface someone adds; so the surfaces now ask for a decision *for a kind of
    caller* and this function owns which exemptions that kind carries.

    ``gate_control_exempt`` is the caller kind, and it is the whole distinction
    the module docstring draws: a person driving Sonder (console, MCP client,
    app) must keep a way out of ``plan``; Sonder driving itself (the agent and
    loop paths) must not be able to lift its own restraint. It is a required
    keyword because there is no defensible default -- getting it wrong in
    either direction is a security answer, not a convenience.
    """
    if gate_control_exempt and str(tool_name or "").strip().lstrip("/") in GATE_CONTROL_TOOLS:
        return None
    return decide(tool_name, interactive=interactive, mode=mode,
                  rule_lookup=rule_lookup, surface=surface, record=record,
                  arguments=arguments, fence=fence, traits=traits)


def decide(tool_name: str, *, interactive: bool = True,
           mode: str | None = None, rule_lookup=None,
           requires_elevation: bool = False,
           surface: str = "", record: bool = True,
           arguments=None, fence=None, approval_ledger=None, traits=None) -> Decision:
    """Whether ``tool_name`` may run right now.

    ``interactive=False`` means nobody is present to answer a prompt (a direct
    MCP call, the HTTP chain, the agent and loop paths, a piped console). A
    mode's ``ask`` is then answered by the class of the tool: file changes,
    host programs and destructive tools are refused (``source="unattended"``)
    and the refusal names the remedies; ``ask``-class tools proceed and are
    recorded (``source="non-interactive"``); ``plan`` denies regardless. See
    "Unattended callers" in the module docstring for why the line sits there.
    Both routes out survive: an explicit ``allow`` rule is resolved at (3)
    below, before this ever runs, and a console operator who answers the
    prompt reaches here with ``interactive`` already true.

    ``surface`` names the entry point for the receipt an unattended decision
    leaves (``agent``, ``loop``, ``control``, ``mcp``, ``native-mcp``,
    ``http``, ``repl``); it never changes the decision. ``record=False`` is
    for preflight callers (``policy_explain``) that decide without acting.

    ``rule_lookup``, if given, overrides the module-level ``_rule_lookup``
    hook for this call only. See the module docstring for the precedence
    rules that combine a per-tool rule with the active mode.

    ``requires_elevation``, if given, flags THIS invocation -- not the tool in
    general -- as needing administrator rights, the same way a member of
    ``PRIVILEGED_TOOLS`` would. It exists because privilege in Sonder is
    usually a property of what a caller asks a general tool to do (see "Why
    PRIVILEGED_TOOLS is empty" in the module docstring), not a fixed property
    of the tool; a caller that already knows this particular call needs
    administrator rights can say so without every future call to the same
    tool being refused too.

    ``arguments``, if given, are the call's own arguments (a mapping). They
    are never stored or logged: they are digested (``call_digest``) so that an
    unattended refusal of an effect class can name the call (``Decision.
    call_id``), note it as pending, and -- on the next unchanged call -- be
    answered by a one-shot approval an operator issued for exactly it. Both
    the noting and the spending happen only when ``record`` is true: a
    preflight neither burns an approval nor leaves a request behind.

    ``fence``, if given, is an effect fence (``effect_fence.Fence``, or any
    callable returning "" while it holds) consulted before every effect-class
    decision; a fence that no longer holds refuses with ``source="fence"``.

    ``approval_ledger`` overrides the module-level ``_approval_ledger`` hook
    for this call, the way ``rule_lookup`` overrides ``_rule_lookup``.
    """
    from sonder_runtime.adapters.security.powershell_gate import inspect_tool_call, loop_arguments

    inspection = inspect_tool_call(tool_name, loop_arguments(arguments) if surface == "loop" else arguments)
    opaque_powershell = inspection is not None and not inspection.inspectable
    decision = _decide(
        tool_name, interactive=interactive, mode=mode, rule_lookup=rule_lookup,
        requires_elevation=requires_elevation, arguments=arguments, fence=fence,
        approval_ledger=approval_ledger, surface=surface, live=record,
        traits=traits,
        opaque_powershell=opaque_powershell,
    )
    if opaque_powershell:
        decision = replace(decision, reason=(
            "PowerShell requires approval: %s; %s" % (inspection.reason, decision.reason)
        ))
    if record and not interactive and _worth_a_receipt(decision):
        _observe(decision, surface)
    return decision


_EFFECT_NOUNS = {
    "mutation": "changes files",
    "execution": "runs a host program",
    "dangerous": "is destructive or administrative",
}


def _modes_allowing(risk: str) -> list:
    """Standard modes whose matrix allows ``risk`` outright, least autonomous first.

    Excludes ``bypass`` so unattended refusals never suggest escalating into
    unattended bypass mode without explicit operator confirmation.
    """
    return [m for m in _CYCLE_MODES if _MATRIX[m].get(risk) == ALLOW]


# Surfaces whose caller reaches the approval ledger over HTTP, not at a console.
HTTP_APPROVAL_SURFACES = frozenset({"http", "agent", "chat-tool", "chat_tool"})

NO_ROUTE_AROUND = (
    "Do not route around this refusal with another tool or a host program: "
    "the operator's decision applies to the effect, not to the tool's name."
)


def http_approval_text(call: str) -> str:
    """The HTTP routes that approve or decline exactly one pending call."""
    return (
        "approve exactly this call once with POST /v1/approvals/%s, or decline "
        "it with POST /v1/approvals/deny/%s" % (call, call)
    )


def _unattended_reason(name: str, active: str, risk: str, call: str = "",
                       surface: str = "", always_ask: bool = False) -> str:
    """Name what was refused and every route out, so the refusal can be acted on."""
    over_http = surface in HTTP_APPROVAL_SURFACES
    remedies = []
    if not always_ask:
        remedies.append("write an explicit allow rule with /permissions")
        modes = [m for m in _modes_allowing(risk) if m != active]
        if modes:
            remedies.append("switch to %s" % " or ".join(modes))
    remedies.append("run it from the console and answer the prompt")
    if call:
        remedies.append(
            "approve exactly this call once at the console with /approve %s" % call
        )
        if over_http:
            remedies.append(http_approval_text(call))
    noun = _EFFECT_NOUNS.get(risk, "is graded %s" % risk)
    if always_ask:
        noun = ("links a folder, which always asks in every mode"
                if name in ALWAYS_ASK_TOOLS
                else "deletes files, which always asks in every mode")
    text = (
        "%s %s and nobody is here to answer %s's ask, so it is refused "
        "rather than assumed; %s"
        % (name or "(empty name)", noun, MODE_LABELS.get(active, active),
           ", or ".join(remedies))
    )
    if over_http:
        text += ". " + NO_ROUTE_AROUND
    return text


# Tools that ask on every call in every mode, including ``auto`` and ``bypass``,
# though they are not file deletions. ``project_link`` is the one-time
# confirmation per folder of design 6.1a. This is deliberately not
# ``DURABLE_AUTHORITY_TOOLS``: that class refuses an unattended caller outright
# before the approval ledger is consulted, which would leave the HTTP 409 ->
# ``POST /v1/approvals/{call_id}`` flow with no way to succeed. ``always_ask``
# keeps the ask in bypass AND lets a one-shot approval bound to the exact call
# satisfy it. Grants nothing standing: an allow rule cannot waive it.
ALWAYS_ASK_TOOLS = frozenset({"project_link"})


def always_asks(tool_name: str, arguments=None) -> bool:
    """Whether this call asks every time, in every mode (including bypass).

    ``ALWAYS_ASK_TOOLS`` (``project_link``: the grant outlives the call), and
    deleting files: the ``file_delete`` tool, and a host program or code
    (``git rm``, ``rm``, ``del``, ``Remove-Item``, ``os.remove``...) run
    through a host-program tool (``delete_calls.HOST_PROGRAM_TOOLS``). The
    ask is answered per call: an approval is one-shot and bound to the exact
    call (see ``decide``), and no mode, rule or grant makes it a standing
    yes. A fault while deciding fails closed for those tools: it answers
    ``True``.
    """
    from sonder_runtime.domain.security import delete_calls

    name = str(tool_name or "").strip().lstrip("/")
    if name in ALWAYS_ASK_TOOLS:
        return True
    try:
        return delete_calls.deletes_files(name, arguments)
    except Exception:
        return name in delete_calls.DELETE_TOOLS or name in delete_calls.HOST_PROGRAM_TOOLS


def _rule_file_hint(pattern: str, rule_lookup) -> str:
    """Where the operator's rule lives and the command that changes it ("" if unknown)."""
    if rule_lookup is not None or _rule_lookup is not _default_rule_lookup:
        return ""
    try:
        import sonder_paths
        import permission_rules

        path = permission_rules.policy_path(sonder_paths.default_home())
    except Exception:
        return ""
    if not pattern or pattern.startswith("<"):
        return "; repair or remove %s" % path
    return (
        "; the rule is in %s, and `permission_rule_set %s ask` (or allow) changes it"
        % (path, pattern)
    )


def _fence_reason(fence) -> str:
    """"" while ``fence`` holds; otherwise why it does not (a failing check included)."""
    check = getattr(fence, "check", fence)
    label = getattr(fence, "label", "") or "effect fence"
    try:
        return str(check() or "")
    except Exception as exc:
        return "%s could not be verified: %s" % (label, exc)


def _ledger_for(approval_ledger):
    if approval_ledger is not None:
        return approval_ledger
    provider = _approval_ledger
    if provider is None:
        return None
    try:
        return provider()
    except Exception:
        # No ledger is "no approval can apply", never a crash of the gate.
        return None


def _decide(tool_name: str, *, interactive: bool, mode: str | None,
            rule_lookup, requires_elevation: bool, arguments=None, fence=None,
            approval_ledger=None, surface: str = "", live: bool = True,
            traits=None, opaque_powershell: bool = False) -> Decision:
    active = mode or current_mode()
    if active not in _MATRIX:
        # Report the mode actually applied. Echoing an unknown name back in the
        # Decision put a mode that was never in effect into the audit trail.
        active = DEFAULT_MODE
    # Keep the historical one-argument call shape for host-default decisions.
    # Permission gate integrations and plugins have long monkeypatched
    # ``risk_of(name)``; passing an explicit ``traits=None`` keyword would
    # break those callables even though it carries no additional information.
    risk = (risk_of(tool_name) if traits is None
            else risk_of(tool_name, traits=traits))
    if opaque_powershell and risk != UNCLASSIFIED:
        risk = "dangerous"
    name = str(tool_name or "").strip().lstrip("/")
    digest = call_digest(name, arguments)
    call = call_id(digest)
    if live:
        # A live decision starts a new call on this context; whatever the
        # previous one spent is not this one's.
        _SPENT_APPROVAL.set(None)

    # A restored execution may read while its workspace reality is unresolved.
    # This in-memory check has no Git/IO cost and never changes tool risk grades.
    if risk in UNATTENDED_REFUSED_RISKS:
        from sonder_runtime.application.execution.resume_reality import (
            ResumeMutationBlocked, require_mutation_allowed,
        )
        try:
            require_mutation_allowed()
        except ResumeMutationBlocked as exc:
            return Decision(DENY, active, risk, str(exc), name,
                            source="fence", call_id=call)

    # 0. The fence on this thread's effects, before any policy is read. A
    #    worker whose lease is gone produces no effect whatever the mode or
    #    the rules say; it may still read. When ``fence`` is omitted (or is the
    #    ambient ``effect_fence.current()``), check every active fence on the
    #    stack so an inner fence never shadows a lost outer fence; explicit
    #    test overrides (a distinct ``fence=`` argument) still take precedence.
    if risk in UNATTENDED_REFUSED_RISKS:
        from sonder_runtime.adapters.execution import effect_fence

        if fence is None or fence is effect_fence.current():
            lost = _fence_reason(effect_fence.check_all)
        else:
            lost = _fence_reason(fence)
        if lost:
            return Decision(
                DENY, active, risk,
                "%s %s, and the fence on this worker's effects no longer holds: %s"
                % (name or "(empty name)", _EFFECT_NOUNS.get(risk, "is graded %s" % risk), lost),
                name, source="fence", call_id=call,
            )

    rule_action, rule_pattern, _rule_row = _rule_for(name, rule_lookup)

    # 1. An explicit deny is a narrower, written-down decision than any mode
    #    dial, so it wins outright -- including over auto and bypass, and
    #    immune to the unattended rule below. Bypass skips ``ask`` only: every
    #    deny rule holds in it, the shipped defaults (``file_delete``) and the
    #    degraded-policy deny included, with no exception.
    if rule_action == DENY:
        return Decision(
            DENY, active, risk,
            "rule denies this tool (pattern %r); an explicit deny outranks "
            "every mode, including auto%s"
            % (rule_pattern or name, _rule_file_hint(rule_pattern, rule_lookup)),
            name,
            source="rule", call_id=call,
        )

    # 2. Privilege is a separate axis from both modes and rules; neither can
    #    grant it. A tool can need it unconditionally (PRIVILEGED_TOOLS,
    #    currently empty by design) or only for this one call
    #    (requires_elevation, set by the caller).
    if (name in PRIVILEGED_TOOLS or requires_elevation) and not elevated():
        return Decision(DENY, active, risk, "needs elevation, which is off", name,
                        source="privilege", call_id=call)

    # 2b. Consent only a person may give (UNATTENDED_CONSENT_TOOLS): refused
    #     to every unattended caller in every mode, including bypass. Ahead of
    #     the bypass allowance, the allow-rule branch (3) and one-shot approval.
    if not interactive and enables_unattended_consent(name, arguments):
        return Decision(
            DENY, active, risk,
            "%s would give consent that applies to every later caller, and "
            "only a person may give it: no mode, allow rule or one-shot "
            "approval grants it unattended; run it at the Sonder console, or "
            "set SONDER_ALLOW_CLOUD=1 in the host configuration"
            % (name or "(empty name)"),
            name,
            source="durable-authority", call_id=call,
        )

    if (
        active == BYPASS
        and name in BYPASS_HELD_TOOLS
        and rule_action != ALLOW
        and (name not in UNATTENDED_CONSENT_TOOLS or enables_unattended_consent(name, arguments))
    ):
        if not interactive:
            return Decision(
                DENY, active, risk,
                "%s grants authority that outlives this call, and there is no "
                "one here to be told it happened; run it from the console and "
                "answer the prompt, or write an explicit allow rule with "
                "/permissions" % (name or "(empty name)"),
                name,
                source="durable-authority", call_id=call,
            )
        return Decision(
            ASK, active, risk,
            mode_reason(ASK, active, risk),
            name,
            source="durable-authority", call_id=call,
        )

    mode_action = _MATRIX[active].get(risk, ASK)
    if opaque_powershell and mode_action == ALLOW:
        mode_action = ASK

    # 2c. ALWAYS_ASK_TOOLS (project_link) and deleting files ask every time in
    #     every mode (including bypass): no
    #     mode or allow rule can waive it; unattended requires a one-shot
    #     approval bound to the exact call. ``plan`` keeps denying it outright.
    always_ask = always_asks(name, arguments)
    if always_ask and mode_action == ALLOW:
        mode_action = ASK

    # 3. An explicit allow loosens an ask into an allow -- but only an ask:
    #    it must not appear to have decided anything when the mode already
    #    allowed the tool, and (4) plan's denials are never a mode's "ask" in
    #    the first place, so this branch naturally never fires under plan.
    if rule_action == ALLOW and mode_action == ASK and not always_ask:
        return Decision(
            ALLOW, active, risk,
            "rule allows this tool (pattern %r), satisfying %s's ask"
            % (rule_pattern or name, MODE_LABELS.get(active, active)),
            name,
            source="rule", call_id=call,
        )

    # 5. No rule applied (or it was inert): the mode alone decides, exactly as
    #    it did before rules were wired in.
    action = mode_action
    if action == ASK and not interactive:
        # 5a. The one grade no rule below may touch. "Nobody is here to
        #     answer" is never a reason to proceed when the gate does not know
        #     what it is confirming. An explicit ``allow`` rule already
        #     resolved above (3), so an operator who wants this name to run
        #     has a written way to say so.
        if risk == UNCLASSIFIED and not always_ask:
            return Decision(
                DENY, active, risk,
                "nothing could classify %r, and there is no one to ask; "
                "refusing rather than downgrading an unclassified tool. Add a "
                "permission rule for it, or register it in the command catalog"
                % (name or "(empty name)"),
                name,
                source="unclassified", call_id=call,
            )
        # 5b. Authority that outlives the call -- see DURABLE_AUTHORITY_TOOLS.
        #     For a tool that grants authority the undo is "the operator
        #     revokes it later", which assumes the operator learned it
        #     happened, and an unanswered prompt is exactly the notice that
        #     did not reach them. Resolved after the explicit-allow branch at
        #     (3), so an operator who wants this unattended still has a
        #     written way to say so.
        if name in DURABLE_AUTHORITY_TOOLS:
            return Decision(
                DENY, active, risk,
                "%s grants authority that outlives this call, and there is no "
                "one here to be told it happened; run it from the console and "
                "answer the prompt, or write an explicit allow rule with "
                "/permissions" % (name or "(empty name)"),
                name,
                source="durable-authority", call_id=call,
            )
        # 5c. The effect classes fail closed. A prompt nobody answered is not
        #     a yes; the refusal names every route out so it is a gate, not a
        #     wall, and the receipt the caller leaves (see ``_observe``) is how
        #     an operator learns what unattended work wanted to happen.
        #
        #     One route out is answered right here: an operator may already
        #     have approved exactly this call (tool + argument digest). The
        #     approval is spent atomically on the way through, and only for a
        #     live decision -- a preflight neither spends one nor leaves a
        #     pending request behind.
        if risk in UNATTENDED_REFUSED_RISKS or always_ask:
            ledger = _ledger_for(approval_ledger) if (digest and live) else None
            if ledger is not None:
                try:
                    approval = ledger.consume(name, digest, surface=surface)
                except Exception:
                    approval = None
                if approval is not None:
                    _SPENT_APPROVAL.set((name, digest))
                    scope = _CALL_SPENDS.get()
                    if scope is not None:
                        scope.spends.append((name, digest, getattr(approval, "nonce", ""), ledger))
                    return Decision(
                        ALLOW, active, risk,
                        "one-shot approval %s by %s covers exactly this call "
                        "(call %s) and is now spent" % (
                            getattr(approval, "nonce", "?"),
                            getattr(approval, "approver", "?"), call),
                        name, source="approval", call_id=call,
                    )
                try:
                    extra = run_code_detail(name, arguments)
                    ledger.record_pending(
                        name, digest, surface=surface,
                        preview=preview_fields(arguments),
                        **({"detail": extra} if extra else {}),
                    )
                except Exception:
                    # The ledger is a route out, not the gate: a ledger that
                    # cannot be written leaves the refusal exactly as it was.
                    pass
            _note_first_refusal()
            return Decision(
                DENY, active, risk,
                _unattended_reason(name, active, risk, call, surface, always_ask), name,
                source="unattended", call_id=call,
            )
        # 5d. The ``ask`` class proceeds on the record: it is the grade the
        #     catalog gives the chat, task and memory entry points, whose
        #     effects are gated tool by tool on the agent path. Refusing it
        #     would refuse every conversation held over MCP or HTTP.
        return Decision(
            ALLOW, active, risk,
            "no interactive prompt available; %s-class tools proceed "
            "unattended and are recorded" % risk,
            name,
            source="non-interactive", call_id=call,
        )
    decision_source = (
        "mode:bypass" if active == BYPASS and risk == "dangerous" and action == ALLOW
        else "mode"
    )
    reason = mode_reason(action, active, risk)
    if always_ask and action == ASK:
        reason = ("%s every time, in every mode (%s)"
                  % ("linking a folder asks" if name in ALWAYS_ASK_TOOLS
                     else "deleting files asks", reason))
    return Decision(action, active, risk, reason, name,
                    source=decision_source, call_id=call)


# Plain words for each risk class, used in the reason an operator reads at an
# approval prompt. Never the class name itself ("ask tools" means nothing to
# a person deciding whether to type y).
RISK_PLAIN = {
    "safe": "commands that only read",
    "ask": "commands that contact services or touch the workspace",
    "mutation": "commands that change files",
    "execution": "commands that run programs",
    "dangerous": "destructive or administrative commands",
    UNCLASSIFIED: "commands it cannot classify",
}


def mode_reason(action: str, mode: str, risk: str) -> str:
    """Plain reason for a mode decision: which mode, what it does, to what.

    ``manual mode asks before commands that contact services or touch the
    workspace``. Always names the mode and the effect in words.
    """
    label = "%s mode" % MODE_LABELS.get(mode, mode)
    what = RISK_PLAIN.get(risk, "%s commands" % risk)
    verb = {ALLOW: "allows", ASK: "asks before", DENY: "blocks"}.get(action, action)
    return "%s %s %s" % (label, verb, what)


def render_policy_text(home, tool_name: str, mode_context_fn, permission_rules_mod) -> str:
    """Render the effective rule + mode table for one home snapshot."""
    rules, report = permission_rules_mod.load_report(home)
    mode = current_mode()
    base_lookup = permission_rules_mod.rule_lookup(rules)

    # Apply the same fail-closed degraded deny as real dispatch, so the table
    # never shows a surviving rule's verdict for a tool dispatch would refuse.
    def lookup(name):
        if report.degraded and not _degraded_recovery_tool(name):
            return _degraded_deny_rule()
        return base_lookup(name)

    table = permission_rules_mod.format_policy(
        home, tool_name,
        decide=lambda name: decide(name, interactive=True, mode=mode, rule_lookup=lookup),
        snapshot=(rules, report),
    )
    return "%s\n\n%s\n  %s" % (table, mode_context_fn(mode), unattended_summary())


# --- presentation ---------------------------------------------------------


def status_line(colour: bool = False) -> str:
    """Compact indicator for a prompt or status bar."""
    mode = current_mode()
    label = MODE_LABELS.get(mode, mode)
    if elevated():
        label += " +admin"
    if not colour:
        return label
    return "\x1b[38;5;%dm%s\x1b[0m" % (MODE_COLOURS.get(mode, 250), label)


def describe(mode: str | None = None) -> str:
    """Full explanation of a mode and what it permits, for /mode and /help."""
    active = mode or current_mode()
    if active not in _MATRIX:
        raise ValueError("unknown mode '%s'" % active)
    lines = [
        "%s -- %s" % (MODE_LABELS.get(active, active), MODE_BLURBS.get(active, "")),
        "",
    ]
    order = ("safe", "ask", "mutation", "execution", "dangerous", UNCLASSIFIED)
    labels = {
        "safe": "read-only tools",
        "ask": "tools that touch the workspace",
        "mutation": "tools that change files",
        "execution": "tools that run host programs",
        "dangerous": "destructive/administrative tools",
        # Shown rather than hidden: the row reads "ask", but it is the one
        # row a non-interactive caller is refused on instead of allowed, and
        # ASK_CAVEAT below would otherwise state the opposite for it.
        UNCLASSIFIED: "tools nothing can classify",
    }
    width = max(len(labels[k]) for k in order)
    for key in order:
        lines.append("  %-*s  %s" % (width, labels[key], _MATRIX[active][key]))
    if ASK in _MATRIX[active].values():
        # The rows above are the raw matrix, and an `ask` row read alone is a
        # promise this mode only keeps for a caller somebody can answer for.
        lines += ["", "  %s" % ASK_CAVEAT]
    lines += [
        "",
        "  privilege: %s" % (
            "elevated" + (" (%s)" % elevation_reason() if elevation_reason() else "")
            if elevated() else "normal - no mode grants this"
        ),
    ]
    return "\n".join(lines)


def overview() -> str:
    """All modes, marking the active one. Backs `/mode` with no argument."""
    active = current_mode()
    lines = ["sonder permission modes", ""]
    width = max(len(MODE_LABELS[m]) for m in MODES)
    for mode in MODES:
        marker = ">" if mode == active else " "
        lines.append("  %s %-*s  %s" % (
            marker, width, MODE_LABELS[mode], MODE_BLURBS[mode],
        ))
    lines += [
        "",
        "  shift+tab cycles   /mode <name> sets   /mode <name> --explain details",
        # One sentence, not a flat claim with a caveat filed underneath it: a
        # reader who stopped at the full stop after "auto." had read something
        # false, and nothing on that line invited them to read on.
        "  destructive tools ask in every mode, including auto, of a caller",
        "  who can be asked. %s" % ASK_CAVEAT,
    ]
    if elevated():
        lines.append("  PRIVILEGE: elevated%s" % (
            " - " + elevation_reason() if elevation_reason() else ""))
    return "\n".join(lines)
