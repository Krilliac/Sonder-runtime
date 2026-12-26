"""Every place the runtime can generate with a model, and how each one is classified.

The tool-lane deny list is enforced at the bottom of the generation stack:
``server._chat_request`` refuses a denied model unless its caller declared the
call text-only (``text_only=True``).  ``tests/test_generation_call_sites.py``
walks the source tree with this module's scanner and fails when a generation
call site appears that ``REGISTRY`` below does not classify, so a new lane
cannot silently opt out of the check.

A *site* is one reference, in one enclosing function, to one of:

* a choke point of the generation stack (``CHOKE_POINTS``);
* a text entry point whose reply a caller may run or apply
  (``TEXT_ENTRY_POINTS``: every public or internal wrapper over a stack that
  declares ``text_only=True`` or sits below the check);
* a raw model HTTP path (``ENDPOINT_PATHS``) in a string without whitespace;
* a ``.generate(...)`` call with two or more positional arguments, or a
  ``request=`` / ``context=`` keyword, anywhere (the packaged ``ModelGateway``
  port);
* the unchecked packaged gateway: the ``raw_gateway`` name and any read of an
  ``.model_gateway`` attribute (``Application.model_gateway``);
* a call-time seam (kind ``seam``): ``late(<namespace>, "<tracked name>")`` or
  ``value(<namespace>, "<tracked name>")`` from ``bootstrap/legacy_seams.py``,
  which code moved out of ``server.py`` uses to reach a server function through
  a dependency bundle.  It is a site of the tracked name in its enclosing
  function.  A keyword argument fed by ``late(..., "<tracked name>")`` must be
  spelled ``<tracked name>`` (``CampaignDeps(sonder=late(globals(), "sonder"))``,
  never ``ask=``), so a later ``deps.sonder(...)`` is the site the scan follows;
  a misnamed one is reported in ``Scan.errors``.  An injected tier map read as
  ``value(<namespace>, "TIERS")()`` or ``deps.TIERS()`` is a real binding for
  ``selector_refusal``.  ``SEAM_EXTENSION_ENABLED`` switches all of this off for
  the mutation tests that prove each case is otherwise undetected.

References are calls, bare names (``chat_request=_chat_request``), imports,
names bound to one (``from server import ensemble_answer as ea``, ``ask =
server.offload``, ``functools.partial(server.offload)``) and the string
spelling ``getattr(server, "_make_generate")``.  A name a function binds
itself (a parameter or local variable that happens to be called ``offload``)
is not a reference.  The registry key is ``(path, enclosing qualified name,
callee)`` with the number of references; no line numbers, so unrelated edits
never disturb it.

Limit: a name computed at run time (``getattr(server, "ens" + "emble_answer")``
or ``getattr(server, name)``) cannot be seen statically; review has to catch it.

Classes:

``TEXT``
    The reply is only returned, shown, stored as prose or used to rank; never
    run, applied, written as code or turned into a tool call.  A TEXT site of
    a choke point passes a literal ``text_only=True``.
``EXEC``
    The reply may be run, applied, written or turned into a tool call or task.
    A choke-point EXEC site leaves the default (refuse a denied model).  An
    EXEC site of a text entry point or a raw HTTP path, which the bottom check
    does not see, is preceded by a refusal from ``tool_lane_guard`` (in its
    function, an enclosing one, or every one of its ``guarded_by`` callers)
    whose result stops the function, and which judges the selector the call
    passes. The scanner recognises a fixed set of refusal shapes; new consumers
    must use one of them. An ``if`` test is a refusal call, a walrus or name
    bound to one, or one of those as the first operand of ``or``. The binding
    for ``selector_refusal`` is TIERS, server.TIERS, or a name obtained from
    ``getattr(rt, "TIERS", ...)`` in the same or a lexically enclosing function,
    with an empty-mapping fallback. The scanner cannot prove ``rt`` is the
    runtime; review must verify it. A refusal stops the function only as a
    direct statement of the function body (not nested in an ``if``, ``try``,
    ``with`` or loop) that
    comes before the statement holding the call: an ``if`` whose test holds
    the refusal and whose body ends in ``return`` or ``raise``, or a call
    statement of a same-file helper that refuses that way with ``raise``.  A
    loop body counts as such a block for a call inside the same loop body,
    where the ``if`` may also end in ``continue`` or ``break``.  It judges the
    selector when it judges the same expression (``x or ""`` counts as
    ``x``) and no name, attribute or subscript in that expression is assigned
    or mutated by a method call between the refusal and the call; a call that
    passes none takes its default and is judged by
    ``""``, ``"sonder"`` or ``"local"`` (the default route).  Where the
    judged expression differs by design the entry says why in
    ``selector_reason``.
``CHOKE``
    The generation stack itself: the wrappers that forward ``text_only``, the
    recursions, imports, re-exports and the guard's own plumbing.
``ACCEPTED``
    A named exception with its reason (for example output that is applied only
    after the user confirms it).
``GAP``
    Known to execute model output without a refusal.  The test allows only the
    entries in ``ALLOWED_GAPS``, which is empty: a new gap fails the ratchet.
"""
from __future__ import annotations

import ast
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
# The real server source, for binding call arguments to entry-point
# parameters even when REPO_ROOT points at synthetic sources.
_SERVER_SOURCE = REPO_ROOT / "runtime" / "server.py"

CHOKE_POINTS = (
    "_post_model",
    "_chat_request",
    "_chat_request_with_cloud_fallback",
    "_make_generate",
    "_make_tier_generate",
    "_generate_text",
    "_gateway_generate_text",
)
# Every function over a stack that passes a literal ``text_only=True`` (or sits
# below the check), traced outward to its public callers.
TEXT_ENTRY_POINTS = (
    "sonder",
    "_sonder_impl",
    "_sonder_impl_serialized",
    "_answer",
    "answer_with_history",
    "_answer_with_history_impl",
    "structured_answer_with_history",
    "ensemble_answer",
    "consult",
    "offload",
    "_offload_impl",
    "_offload_tier_impl",
    "model_fanout",
    "_model_fanout_authorized",
    "_execute_fanout_run",
    "model_fanout_resume",
    "model_fanout_synthesize",
    "_fanout_synthesize_run",
    "_fanout_synthesis_generate",
    "vision_analyze",
    "_vision_analyze_impl",
    "_internal_generate_for_route",
)
# Parameters of a text entry point that choose the model or tier.
SELECTOR_PARAMS = frozenset({
    "tier", "tiers", "synth_tier", "model_override", "model", "scope", "profile", "synth_model",
})
# A refusal argument that judges the default route (every configured local tier).
DEFAULT_ROUTE_SELECTORS = frozenset({"''", "'sonder'", "'local'"})
DEFAULT = "<default>"
UNKNOWN = "<unknown selector>"
ENDPOINT_PATHS = (
    "/api/chat", "/api/generate", "/v1/chat/completions", "/v1/completions", "/infill",
)
# ``sonder_runtime/bootstrap/legacy_seams.py``: call-time lookups into server's namespace.
SEAM_HELPER_LATE = "late"
SEAM_HELPER_VALUE = "value"
SEAM_HELPERS = frozenset({SEAM_HELPER_LATE, SEAM_HELPER_VALUE})
SEAM_MODULE = "sonder_runtime.bootstrap.legacy_seams"
SEAM_KIND = "seam"
# The tier map a moved module reads through a seam or its dependency bundle.
TIERS_NAME = "TIERS"
DEPS_BUNDLE_NAME = "deps"
SEAM_EXTENSION_ENABLED = True
GATEWAY_GENERATE = ".generate(request, context)"
# The unchecked packaged gateway.  ``bootstrap/app.py`` builds it once as
# ``raw_gateway`` and hands it to ``Application.model_gateway``; every use of
# either name is counted, so handing it to one more consumer fails the ratchet.
RAW_GATEWAY_FILE = "sonder_runtime/bootstrap/app.py"
RAW_GATEWAY_NAME = "raw_gateway"
RAW_GATEWAY_ATTRIBUTE = "model_gateway"
# Calls that count as an early tool-lane refusal for an EXEC consumer of a
# text entry point or a raw HTTP path.
REFUSAL_CALLS = frozenset({
    "selector_refusal", "resolved_refusal", "denied", "refusal",
    "gateway_refusal", "default_route_refusal", "prompt_refusal",
})
# Refusals whose first argument is not a selector (``prompt_refusal`` judges
# the model request in the prompt's own text).
_NON_SELECTOR_REFUSALS = frozenset({"prompt_refusal"})
_STOPS = (ast.Return, ast.Raise)
_LOOP_STOPS = _STOPS + (ast.Continue, ast.Break)
_LOOPS = (ast.For, ast.AsyncFor, ast.While)
_ENDPOINT = re.compile(
    r"(" + "|".join(re.escape(path) for path in ENDPOINT_PATHS) + r")(?![\w/])"
)

# (root label, glob pattern relative to REPO_ROOT, minimum file count)
ROOTS = (
    ("runtime/server.py", "runtime/server.py", 1),
    ("root", "runtime/*.py", 100),
    ("scripts", "scripts/**/*.py", 50),
    ("examples", "examples/**/*.py", 6),
    ("sonder_runtime", "sonder_runtime/**/*.py", 1250),
)
DOC_POINTER = "docs/wiki/03-configuration.md (Tool-lane deny list: classifying a generation call site)"


@dataclass
class Site:
    count: int = 0
    kinds: set[str] = field(default_factory=set)
    text_only: int = 0          # references that pass a literal text_only=True
    refused: bool = False       # every reference follows a refusal that stops its function
    judged: bool = False        # ... one that judges the selector the reference passes
    selectors: set[str] = field(default_factory=set)  # selector expressions the references pass


@dataclass(frozen=True)
class Entry:
    count: int
    cls: str
    reason: str
    # ``path::qualname`` of functions that refuse before this site is reached,
    # for an EXEC consumer whose refusal sits in its callers.
    guarded_by: tuple[str, ...] = ()
    # Why the refusal rightly judges a different expression than the selector
    # the call passes (an EXEC consumer whose site is not ``judged``).
    selector_reason: str = ""


def source_files() -> dict[str, list[Path]]:
    """Files under each root (tests excluded); the ratchet records a floor per root."""
    found: dict[str, list[Path]] = {}
    for label, pattern, _floor in ROOTS:
        paths = sorted(
            path for path in REPO_ROOT.glob(pattern)
            if path.is_file() and "__pycache__" not in path.parts
            and not path.relative_to(REPO_ROOT).parts[0] == "tests"
        )
        if label == "root":
            paths = [path for path in paths if path.name != "server.py"]
        found[label] = paths
    return found


def _rel(path: Path) -> str:
    return path.relative_to(REPO_ROOT).as_posix()


def _is_true(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and node.value is True


def _passes_text_only(call: ast.Call | None) -> bool:
    return call is not None and any(
        keyword.arg == "text_only" and _is_true(keyword.value) for keyword in call.keywords
    )


def _called_name(call: ast.Call) -> str:
    func = call.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ""


_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)


def _own_nodes(function: ast.AST) -> Iterable[ast.AST]:
    """Every node of ``function``'s own body, not descending into nested functions or classes."""
    stack = list(ast.iter_child_nodes(function))
    while stack:
        node = stack.pop()
        yield node
        if not isinstance(node, _SCOPES):
            stack.extend(ast.iter_child_nodes(node))


def _params(function: ast.AST) -> list[str]:
    args = function.args
    return [arg.arg for arg in (*args.posonlyargs, *args.args)]


def _all_params(function: ast.AST) -> set[str]:
    args = function.args
    names = {arg.arg for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs)}
    names.update(arg.arg for arg in (args.vararg, args.kwarg) if arg is not None)
    return names


def _bound_argument(function: ast.AST, call: ast.Call, param: str) -> ast.AST | None:
    """The expression ``call`` passes for ``function``'s parameter ``param``, or None."""
    for keyword in call.keywords:
        if keyword.arg == param:
            return keyword.value
    positional = _params(function)
    if param in positional:
        index = positional.index(param)
        if index < len(call.args) and not any(isinstance(arg, ast.Starred) for arg in call.args[: index + 1]):
            return call.args[index]
    return None


def _strip_default(expression: str) -> str:
    """``x or ""`` judges what ``x`` selects (an empty ``x`` is the default route)."""
    for suffix in (" or ''", ' or ""'):
        if expression.endswith(suffix):
            return expression[: -len(suffix)]
    return expression


def selector_matches(selector: str, judged: Iterable[str]) -> bool:
    """Whether a refusal that judged the expressions ``judged`` covers ``selector``."""
    judged = {_strip_default(item) for item in judged}
    if selector == DEFAULT or selector in DEFAULT_ROUTE_SELECTORS:
        return bool(judged & DEFAULT_ROUTE_SELECTORS)
    if selector == UNKNOWN:
        return False
    return _strip_default(selector) in judged


_SIGNATURES: dict[str, ast.AST] | None = None


def entry_signatures() -> dict[str, ast.AST]:
    """The ``server.py`` definitions of the text entry points (for argument binding)."""
    global _SIGNATURES
    if _SIGNATURES is None:
        path = _SERVER_SOURCE
        found: dict[str, ast.AST] = {}
        if path.is_file():
            tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename="server.py")
            found = {
                node.name: node for node in tree.body
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in TEXT_ENTRY_POINTS
            }
        _SIGNATURES = found
    return _SIGNATURES


def call_selectors(callee: str, call: ast.Call | None) -> set[str]:
    """The selector expressions one call of a text entry point passes (``DEFAULT`` for none)."""
    if call is None or callee not in TEXT_ENTRY_POINTS:
        return {UNKNOWN}
    if any(keyword.arg is None for keyword in call.keywords):
        return {UNKNOWN}  # **kwargs: cannot be read statically
    function = entry_signatures().get(callee)
    if function is None:
        return {UNKNOWN}
    selectors = set()
    for param in sorted(SELECTOR_PARAMS & _all_params(function)):
        bound = _bound_argument(function, call, param)
        if bound is not None:
            selectors.add(ast.unparse(bound))
    if any(isinstance(arg, ast.Starred) for arg in call.args):
        selectors.add(UNKNOWN)
    return selectors or {DEFAULT}


class _Scanner(ast.NodeVisitor):
    def __init__(self, path: str, tree: ast.Module):
        self.path = path
        self.tree = tree
        imported_tiers = any(
            isinstance(node, ast.ImportFrom) and node.module == "server"
            and any(alias.name == "TIERS" and (alias.asname or alias.name) == "TIERS" for alias in node.names)
            for node in tree.body
        )
        self.imported_tiers = imported_tiers and not any(
            isinstance(node, ast.Name) and node.id == "TIERS"
            and isinstance(node.ctx, (ast.Store, ast.Del))
            or isinstance(node, ast.arg) and node.arg == "TIERS"
            or isinstance(node, ast.ExceptHandler) and node.name == "TIERS"
            or isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and node.name == "TIERS"
            or isinstance(node, ast.ImportFrom) and node.module != "server"
            and any((alias.asname or alias.name) == "TIERS" for alias in node.names)
            or isinstance(node, ast.Import)
            and any((alias.asname or alias.name) == "TIERS" for alias in node.names)
            for node in ast.walk(tree)
        )
        self.shadowed_refusals: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names = [node.name]
            elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
                names = [node.id]
            elif isinstance(node, ast.arg):
                names = [node.arg]
            elif isinstance(node, ast.ExceptHandler):
                names = [node.name] if node.name else []
            elif isinstance(node, ast.Attribute) and isinstance(node.ctx, (ast.Store, ast.Del)):
                names = [node.attr]
            elif isinstance(node, ast.Import):
                names = [alias.asname or alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [
                    alias.asname or alias.name for alias in node.names
                    if node.module != "sonder_runtime.adapters.tool_lane_guard"
                    or (alias.asname or alias.name) != alias.name
                ]
            else:
                names = []
            self.shadowed_refusals.update(name for name in names if name in REFUSAL_CALLS)
        # ``late``/``value`` a file rebinds itself (a parameter, a local, an
        # import from elsewhere) are not trusted to read a real tier map.
        self.shadowed_seams: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names = [node.name]
            elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
                names = [node.id]
            elif isinstance(node, ast.arg):
                names = [node.arg]
            elif isinstance(node, ast.ExceptHandler):
                names = [node.name] if node.name else []
            elif isinstance(node, ast.Import):
                names = [alias.asname or alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [
                    alias.asname or alias.name for alias in node.names
                    if node.module != SEAM_MODULE or (alias.asname or alias.name) != alias.name
                ]
            else:
                names = []
            self.shadowed_seams.update(name for name in names if name in SEAM_HELPERS)
        self.errors: list[str] = []
        self._seam_names: set[int] = set()
        self.scope: list[str] = []
        self.functions: list[ast.AST] = []
        self.parents: dict[ast.AST, ast.AST] = {}
        for parent in ast.walk(tree):
            for child in ast.iter_child_nodes(parent):
                self.parents[child] = parent
        self.docstrings = {
            id(node.body[0].value)
            for node in ast.walk(tree)
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
            and node.body and isinstance(node.body[0], ast.Expr)
            and isinstance(node.body[0].value, ast.Constant)
            and isinstance(node.body[0].value.value, str)
        }
        self.sites: dict[tuple[str, str, str], Site] = {}
        self.definitions: set[str] = set()
        self.text_only_calls: list[tuple[str, str, str]] = []
        self._stopping: dict[int, list[tuple[int, set[str]]]] = {}
        self._locals: dict[int, set[str]] = {}
        self.helpers = {
            node.name: node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        # Same-file helpers: one that returns a refusal's result is itself a
        # refusal (the caller's ``if`` must stop on it); one whose refusal
        # raises stops its caller by being called.
        self.returning_helpers: set[str] = set()
        self.raising_helpers: set[str] = set()
        for _ in range(2):  # a helper over a helper
            for name, node in self.helpers.items():
                if any(
                    isinstance(statement, ast.Return) and statement.value is not None
                    and self._contains_refusal(statement.value)
                    for statement in node.body
                ):
                    self.returning_helpers.add(name)
                if any(
                    isinstance(guard.body[-1], ast.Raise)
                    for guard, _calls in self._guard_tests(node.body)
                ):
                    self.raising_helpers.add(name)
        # Names bound to a choke point or text entry point (import aliases and
        # simple assignments); a reference through one is a site of the original.
        self.aliases: dict[str, tuple[str, bool]] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "server":
                for alias in node.names:
                    if alias.asname and self._tracked(alias.name):
                        self.aliases[alias.asname] = (alias.name, True)
            elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                callee = self._referenced(node.value)
                if callee and node.targets[0].id != callee:
                    self.aliases[node.targets[0].id] = (callee, False)

    @staticmethod
    def _tracked(name: str) -> bool:
        return name in CHOKE_POINTS or name in TEXT_ENTRY_POINTS

    def _referenced(self, value: ast.AST) -> str:
        """The tracked callee an assignment's value names (``server.x``, ``x``, ``partial(server.x)``)."""
        if isinstance(value, ast.Call) and _called_name(value) == "partial" and value.args:
            value = value.args[0]
        if isinstance(value, ast.Attribute) and self._tracked(value.attr):
            return value.attr
        if isinstance(value, ast.Name) and self._tracked(value.id):
            return value.id
        return ""

    # -- refusals ------------------------------------------------------------
    def _is_refusal_call(self, node: ast.AST) -> bool:
        if not isinstance(node, ast.Call):
            return False
        name = _called_name(node)
        if name in REFUSAL_CALLS and name in self.shadowed_refusals:
            return False
        if name in self.returning_helpers and name not in REFUSAL_CALLS:
            return True
        if name not in REFUSAL_CALLS:
            return False
        if name == "selector_refusal":
            binding = node.args[1] if len(node.args) > 1 else next(
                (kw.value for kw in node.keywords if kw.arg == "bindings"), None,
            )
            if not self._real_bindings(binding, node):
                return False
        return True

    def _known_tier_map(self, name: str, call: ast.Call) -> bool:
        """Find an unmodified runtime TIERS binding in this lexical function chain."""
        boundary = call.lineno
        scope = self.parents.get(call)
        while scope is not None:
            if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
                stores = []
                for node in _own_nodes(scope):
                    if getattr(node, "lineno", boundary) >= boundary:
                        continue
                    if isinstance(node, ast.Name) and node.id == name and isinstance(node.ctx, (ast.Store, ast.Del)):
                        stores.append(node)
                    elif isinstance(node, ast.ExceptHandler) and node.name == name:
                        stores.append(node)
                    elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == name:
                        stores.append(node)
                    elif isinstance(node, (ast.Import, ast.ImportFrom)) and any(
                        (alias.asname or alias.name) == name for alias in node.names
                    ):
                        stores.append(node)
                if stores:
                    if len(stores) != 1:
                        return False
                    assignment = self.parents.get(stores[0])
                    return (
                        isinstance(assignment, ast.Assign)
                        and isinstance(assignment.value, ast.Call)
                        and _called_name(assignment.value) == "getattr"
                        and len(assignment.value.args) >= 2
                        and isinstance(assignment.value.args[0], ast.Name)
                        and assignment.value.args[0].id in ("server", "rt")
                        and isinstance(assignment.value.args[1], ast.Constant)
                        and assignment.value.args[1].value == "TIERS"
                    )
                boundary = scope.lineno
            scope = self.parents.get(scope)
        return False

    @staticmethod
    def _seam(node: ast.AST | None) -> tuple[str, str] | None:
        """``(helper, name)`` of ``late(<ns>, "<tracked>")`` or ``value(<ns>, "<tracked>")``."""
        if not SEAM_EXTENSION_ENABLED or not isinstance(node, ast.Call):
            return None
        helper = _called_name(node)
        if (
            helper in SEAM_HELPERS and len(node.args) == 2 and not node.keywords
            and isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, str)
            and _Scanner._tracked(node.args[1].value)
        ):
            return helper, node.args[1].value
        return None

    def _injected_tier_map(self, node: ast.Call) -> bool:
        """``value(<ns>, "TIERS")()`` or ``deps.TIERS()``: the tier map a moved module was handed."""
        if not SEAM_EXTENSION_ENABLED or node.args or node.keywords:
            return False
        getter = node.func
        if isinstance(getter, ast.Attribute):
            return (
                getter.attr == TIERS_NAME and isinstance(getter.value, ast.Name)
                and getter.value.id == DEPS_BUNDLE_NAME
            )
        return (
            isinstance(getter, ast.Call) and _called_name(getter) == SEAM_HELPER_VALUE
            and SEAM_HELPER_VALUE not in self.shadowed_seams
            and len(getter.args) == 2 and not getter.keywords
            and isinstance(getter.args[1], ast.Constant) and getter.args[1].value == TIERS_NAME
        )

    def _real_bindings(self, node: ast.AST | None, call: ast.Call) -> bool:
        """Accept TIERS, server.TIERS, an injected tier map, or a lexical runtime TIERS fallback."""
        if isinstance(node, ast.Call) and self._injected_tier_map(node):
            return True
        if isinstance(node, ast.Name):
            return node.id == "TIERS" and (self.path in ("server.py", "runtime/server.py") or self.imported_tiers)
        if isinstance(node, ast.Attribute):
            return node.attr == "TIERS" and isinstance(node.value, ast.Name) and node.value.id == "server"
        if isinstance(node, ast.Call):
            return (
                _called_name(node) == "getattr" and len(node.args) == 3
                and isinstance(node.args[0], ast.Name) and node.args[0].id == "server"
                and isinstance(node.args[1], ast.Constant) and node.args[1].value == "TIERS"
                and isinstance(node.args[2], ast.Dict) and not node.args[2].keys
            )
        return (
            isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or)
            and len(node.values) == 2 and isinstance(node.values[0], ast.Name)
            and self._known_tier_map(node.values[0].id, call)
            and isinstance(node.values[1], ast.Dict)
            and not node.values[1].keys
        )

    def _contains_refusal(self, node: ast.AST) -> bool:
        return bool(self._test_calls(node, {}))

    def _test_calls(self, node: ast.AST, assigned: dict[str, list[ast.Call]]) -> list[ast.Call]:
        """Fixed truthy shapes: call, walrus, name, or the first operand of or."""
        if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
            return self._test_calls(node.values[0], assigned)
        if isinstance(node, ast.NamedExpr):
            return self._test_calls(node.value, assigned)
        if isinstance(node, ast.Name):
            return assigned.get(node.id, [])
        return [node] if self._is_refusal_call(node) else []

    def _guard_tests(self, block: list[ast.stmt], stops=_STOPS) -> list[tuple[ast.If, list[ast.Call]]]:
        """Each direct ``if`` of ``block`` whose test holds refusal calls and whose body ends in a stop.

        The test may hold the call itself or a name a direct assignment of
        ``block`` bound to one earlier.
        """
        assigned: dict[str, list[ast.Call]] = {}
        found = []
        for node in block:
            if isinstance(node, ast.Assign):
                calls = self._test_calls(node.value, assigned)
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        if calls:
                            assigned[target.id] = calls
                        else:
                            assigned.pop(target.id, None)
                continue
            if not isinstance(node, ast.If) or not isinstance(node.body[-1], stops):
                continue
            calls = self._test_calls(node.test, assigned)
            if calls:
                found.append((node, calls))
        return found

    def _judged_by(self, call: ast.Call, depth: int = 0) -> set[str]:
        """The selector expressions one refusal (or same-file helper) call judges."""
        name = _called_name(call)
        if name in _NON_SELECTOR_REFUSALS:
            return set()
        helper = self.helpers.get(name)
        if helper is not None and name not in REFUSAL_CALLS:
            if depth > 2:
                return set()
            judged = set()
            params = _all_params(helper)
            # Only the refusals that decide the helper's result: a direct
            # ``return`` of one, or a direct ``if`` on one that raises.
            deciding = [
                inner for statement in helper.body
                if isinstance(statement, ast.Return) and statement.value is not None
                for inner in self._test_calls(statement.value, {})
            ] + [
                call_ for guard, calls in self._guard_tests(helper.body)
                if isinstance(guard.body[-1], ast.Raise) for call_ in calls
            ]
            for inner in deciding:
                for expression in self._judged_by(inner, depth + 1):
                    if expression in params:
                        bound = _bound_argument(helper, call, expression)
                        if bound is not None:
                            judged.add(ast.unparse(bound))
                    else:
                        judged.add(expression)
            return judged
        if call.args and not isinstance(call.args[0], ast.Starred):
            return {ast.unparse(call.args[0])}
        for keyword in call.keywords:
            if keyword.arg in ("tiers", "tier", "selector", "model", "name"):
                return {ast.unparse(keyword.value)}
        return set()

    def block_refusals(self, block: list[ast.stmt], stops=_STOPS) -> list[tuple[ast.stmt, set[str]]]:
        """``(statement, judged selectors)`` of each refusal that is a direct statement of ``block``."""
        key = (id(block), stops)
        if key not in self._stopping:
            found = []
            for guard, calls in self._guard_tests(block, stops):
                for call in calls:
                    found.append((guard, self._judged_by(call)))
            for statement in block:
                if (
                    isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Call)
                    and _called_name(statement.value) in self.raising_helpers
                ):
                    found.append((statement, self._judged_by(statement.value)))
            self._stopping[key] = found
        return self._stopping[key]

    def stopping_refusals(self, function: ast.AST) -> list[tuple[ast.stmt, set[str]]]:
        """The refusals that stop ``function``: direct statements of its body."""
        return self.block_refusals(function.body)

    def preceding_refusals(self, function: ast.AST, node: ast.AST) -> list[set[str]]:
        """The judged selectors of each refusal that stops ``function`` before ``node`` runs.

        A refusal counts when it is a direct statement of the function body,
        or of a loop body, that comes before the statement of that same body
        holding ``node``.  A judged expression loses a name assigned anywhere
        in ``function`` between the refusal and ``node``.
        """
        chain = []
        current = node
        while current is not None and current is not function:
            chain.append(current)
            current = self.parents.get(current)
        if current is None:
            return []
        found = []
        for statement in chain:
            parent = self.parents.get(statement)
            if parent is function:
                block, stops = function.body, _STOPS
            elif isinstance(parent, _LOOPS) and statement in parent.body:
                block, stops = parent.body, _LOOP_STOPS
            else:
                continue
            if statement not in block:
                continue
            index = block.index(statement)
            for refusal, judged in self.block_refusals(block, stops):
                if block.index(refusal) < index:
                    found.append(self._unchanged(function, judged, refusal, node))
        return found

    def _unchanged(self, function: ast.AST, judged: set[str], refusal: ast.stmt, node: ast.AST) -> set[str]:
        """Drop selectors written or possibly mutated between refusal and call."""
        after = getattr(refusal, "end_lineno", refusal.lineno)
        before = getattr(node, "lineno", 0)
        between = [inner for inner in ast.walk(function) if after < getattr(inner, "lineno", 0) <= before]
        stored = {
            inner.id for inner in between
            if isinstance(inner, ast.Name) and isinstance(inner.ctx, (ast.Store, ast.Del))
        }
        stored_parts = {
            ast.unparse(inner) for inner in between
            if isinstance(inner, (ast.Attribute, ast.Subscript))
            and isinstance(inner.ctx, (ast.Store, ast.Del))
        }
        mutation_targets = set()
        for inner in between:
            if not isinstance(inner, ast.Call):
                continue
            if _called_name(inner) == "setattr" and inner.args:
                mutation_targets.add(ast.unparse(inner.args[0]))
            elif isinstance(inner.func, ast.Attribute):
                mutation_targets.add(ast.unparse(inner.func.value))
        kept = set()
        for expression in judged:
            try:
                parts = tuple(ast.walk(ast.parse(expression, mode="eval")))
                names = {inner.id for inner in parts if isinstance(inner, ast.Name)}
                attributes = {ast.unparse(inner) for inner in parts if isinstance(inner, (ast.Attribute, ast.Subscript))}
            except SyntaxError:
                names = set()
                attributes = set()
            mutated = bool(attributes & stored_parts) or any(
                stored_part.startswith((attribute + ".", attribute + "["))
                for attribute in attributes for stored_part in stored_parts
            )
            if not attributes:
                mutated = mutated or any(
                    stored_part.startswith((name + ".", name + "["))
                    for name in names for stored_part in stored_parts
                )
            mutated = mutated or bool(mutation_targets & (names | attributes))
            if not names & stored and not mutated:
                kept.add(expression)
        return kept

    def _locally_bound(self, function: ast.AST) -> set[str]:
        key = id(function)
        if key not in self._locals:
            names = _all_params(function)
            for node in _own_nodes(function):
                if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
                    names.add(node.id)
            self._locals[key] = names
        return self._locals[key]

    # -- scope -------------------------------------------------------------
    def _enter(self, node, name):
        self.scope.append(name)
        if not isinstance(node, ast.ClassDef):
            self.functions.append(node)
        self.generic_visit(node)
        if not isinstance(node, ast.ClassDef):
            self.functions.pop()
        self.scope.pop()

    def visit_FunctionDef(self, node):
        if not self.scope:
            self.definitions.add(node.name)
        for decorator in node.decorator_list:
            self.visit(decorator)
        self.visit(node.args)
        if node.returns is not None:
            self.visit(node.returns)
        self.scope.append(node.name)
        self.functions.append(node)
        for statement in node.body:
            self.visit(statement)
        self.functions.pop()
        self.scope.pop()

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_ClassDef(self, node):
        self._enter(node, node.name)

    @property
    def qualname(self) -> str:
        return ".".join(self.scope) or "<module>"

    def _record(self, callee: str, kind: str, node: ast.AST, call: ast.Call | None,
                selectors: set[str] | None = None) -> None:
        site = self.sites.setdefault((self.path, self.qualname, callee), Site())
        first = site.count == 0
        site.count += 1
        site.kinds.add(kind)
        if _passes_text_only(call):
            site.text_only += 1
        if selectors is None:
            selectors = call_selectors(callee, call) if kind == "call" else {UNKNOWN}
        site.selectors |= selectors
        preceding = [
            judged for function in self.functions
            for judged in self.preceding_refusals(function, node)
        ]
        refused = bool(preceding)
        judged = refused and all(
            any(selector_matches(selector, item) for item in preceding) for selector in selectors
        )
        site.refused = refused if first else site.refused and refused
        site.judged = judged if first else site.judged and judged

    def _owning_call(self, node: ast.AST) -> tuple[str, ast.Call | None]:
        """("call", call) when ``node`` is called, else ("ref", the call it is an argument of)."""
        parent = self.parents.get(node)
        if isinstance(parent, ast.Call) and parent.func is node:
            return "call", parent
        while parent is not None and not isinstance(parent, (ast.Call, ast.stmt)):
            parent = self.parents.get(parent)
        return "ref", parent if isinstance(parent, ast.Call) else None

    # -- references --------------------------------------------------------
    def _name(self, name: str, node: ast.AST) -> None:
        if self._tracked(name):
            kind, call = self._owning_call(node)
            self._record(name, kind, node, call)

    def visit_Name(self, node):
        if node.id == RAW_GATEWAY_NAME:
            kind, call = self._owning_call(node)
            self._record("raw-gateway:" + RAW_GATEWAY_NAME, kind, node, call, {UNKNOWN})
            return
        alias = self.aliases.get(node.id)
        parent = self.parents.get(node)
        receiver = isinstance(parent, ast.Attribute) and parent.value is node
        if alias is not None and isinstance(node.ctx, ast.Load) and not receiver:
            callee, binds_arguments = alias
            kind, call = self._owning_call(node)
            self._record(callee, kind, node, call, None if binds_arguments else {UNKNOWN})
            return
        if self.functions and node.id in self._locally_bound(self.functions[-1]):
            return  # a parameter or local variable of that name, not the server function
        self._name(node.id, node)

    def visit_Attribute(self, node):
        if node.attr == RAW_GATEWAY_ATTRIBUTE and isinstance(node.ctx, ast.Load):
            kind, call = self._owning_call(node)
            self._record("raw-gateway:" + RAW_GATEWAY_ATTRIBUTE, kind, node, call, {UNKNOWN})
        else:
            self._name(node.attr, node)
        self.generic_visit(node)

    def visit_ImportFrom(self, node):
        for alias in node.names:
            if self._tracked(alias.name):
                self._record(alias.name, "import", node, None, {UNKNOWN})

    def visit_Call(self, node):
        seam = self._seam(node)
        if seam is not None:
            # The name is spelled as a string argument: record it once, as a seam.
            self._seam_names.add(id(node.args[1]))
            self._record(seam[1], SEAM_KIND, node, None, {UNKNOWN})
        for keyword in node.keywords:
            fed = self._seam(keyword.value)
            if fed is not None and fed[0] == SEAM_HELPER_LATE and keyword.arg not in (None, fed[1]):
                self.errors.append(
                    "%s :: %s: keyword %r is fed by late(..., %r); name it %r so the scan "
                    "follows deps.%s(...)" % (self.path, self.qualname, keyword.arg, fed[1], fed[1], fed[1])
                )
        if isinstance(node.func, ast.Attribute) and node.func.attr == "generate":
            keywords = {keyword.arg for keyword in node.keywords}
            if len(node.args) >= 2 or keywords & {"request", "context"}:
                self._record(GATEWAY_GENERATE, "call", node, node, {UNKNOWN})
        if _passes_text_only(node):
            self.text_only_calls.append((self.path, self.qualname, _called_name(node)))
        if (
            _called_name(node) in ("getattr", "hasattr", "setattr") and len(node.args) >= 2
            and isinstance(node.args[1], ast.Constant)
            and node.args[1].value in TEXT_ENTRY_POINTS
        ):
            # A text entry point spelled as a string is a site only when looked up.
            self._record(node.args[1].value, "str", node.args[1], None, {UNKNOWN})
        self.generic_visit(node)

    def visit_Constant(self, node):
        value = node.value
        if not isinstance(value, str) or id(node) in self.docstrings or id(node) in self._seam_names:
            return
        if value in CHOKE_POINTS:  # getattr(server, "_make_generate"), __all__, setattr
            self._record(value, "str", node, None, {UNKNOWN})
            return
        if value.split() == [value]:
            for match in _ENDPOINT.finditer(value):
                self._record(match.group(1), "path", node, None, {UNKNOWN})


@dataclass
class Scan:
    sites: dict[tuple[str, str, str], Site]
    files: dict[str, list[Path]]
    definitions: dict[str, set[str]]
    text_only_calls: list[tuple[str, str, str]]
    unparseable: list[str]
    errors: list[str] = field(default_factory=list)


def collect(files: dict[str, list[Path]] | None = None) -> Scan:
    files = source_files() if files is None else files
    sites: dict[tuple[str, str, str], Site] = {}
    definitions: dict[str, set[str]] = {}
    text_only_calls: list[tuple[str, str, str]] = []
    unparseable: list[str] = []
    errors: list[str] = []
    for paths in files.values():
        for path in paths:
            rel = _rel(path)
            try:
                tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=rel)
            except (SyntaxError, UnicodeDecodeError, ValueError) as exc:
                unparseable.append("%s: %s" % (rel, exc))
                continue
            scanner = _Scanner(rel, tree)
            scanner.visit(tree)
            sites.update(scanner.sites)
            definitions[rel] = scanner.definitions
            text_only_calls.extend(scanner.text_only_calls)
            errors.extend(scanner.errors)
    return Scan(sites, files, definitions, text_only_calls, unparseable, errors)


# ---- the registry -----------------------------------------------------------

TEXT, EXEC, CHOKE, ACCEPTED, GAP = "TEXT", "EXEC", "CHOKE", "ACCEPTED", "GAP"
CLASSES = (TEXT, EXEC, CHOKE, ACCEPTED, GAP)

# Choke points that take ``text_only``: a TEXT site of one passes a literal
# ``text_only=True`` and an EXEC site never does.  ``_post_model`` (below the
# check) and ``_gateway_generate_text`` (the unwrapped packaged gateway, which
# declares itself text-only) cannot refuse, so an EXEC site of either needs an
# early refusal like a text entry point does.
FLAGGED_CHOKE_POINTS = (
    "_chat_request",
    "_chat_request_with_cloud_fallback",
    "_make_generate",
    "_make_tier_generate",
    "_generate_text",
)

_UNLOAD = "unloads a model (keep_alive 0); generates nothing"
_LABEL = "route or metric label for this path; generates nothing"
_OWN_CHAT = "Sonder's own OpenAI-compatible chat surface (route matching); answers chat"
_INFILL_PATH = (
    "FIM path constant; the POSTs are SonderInferenceGateway._infill_here, reached only through "
    "ToolLaneGateway.infill (provider binding and deny list before the POST, served model judged after)"
)
_WRAPPED = "holds the ToolLaneGateway that bootstrap/app.py hands tool and apply lanes"
_TRANSPORT = "provider transport inside the packaged gateway; judged by the wrapper or the bridge"
_PROBE = "readiness or conformance probe; the reply is compared, never run"
_SHOWN = "the reply is returned or shown as text"
_REFUSES = "runs or applies the reply; refuses a denied model first"

_ENTRIES = [
    ("runtime/server.py", "_vision_openai_compatible", "/v1/chat/completions", 1, TEXT,
     "local OpenAI-compatible vision inspection; reply returns as text to the caller"),
    # -- repository root -------------------------------------------------------
    ("runtime/consult.py", "_default_ask", "ensemble_answer", 1, TEXT, "consult flow: the answer is shown"),
    ("scripts/curriculum_run.py", "build_gen_fn", "_make_generate", 1, EXEC,
     "generated tasks carry check code that practice runs"),
    ("scripts/curriculum_run.py", "practice_on", "sonder", 1, EXEC,
     "runs the code in the default route's reply; refuses a denied route first"),
    ("scripts/eval_duel.py", "mk", "_make_generate", 1, EXEC, "duel answers are run against task checks"),
    ("scripts/eval_harness.py", "OllamaProvider.__init__", "_make_generate", 1, EXEC,
     "harness answers are scored by running them"),
    ("scripts/eval_model_directed_compaction.py", "Endpoint.chat", "/v1/chat/completions", 1, TEXT,
     "the reply is parsed for a compaction tool call and scored; never run"),
    ("scripts/eval_retrieval.py", "baseline_generate", "_make_generate", 1, EXEC,
     "the baseline answer's code is run against the task check"),
    ("scripts/eval_retrieval.py", "run_task", "sonder", 1, EXEC,
     "runs the code in the reply; refuses a denied model or route first"),
    ("scripts/eval_solver.py", "_gen_fn.gen", "_make_generate", 1, EXEC, "solver attempts are run"),
    ("examples/codegen-arena-shooter/build_skeleton.py", "main", "ensemble_answer", 1, EXEC,
     "writes and compiles the reply; refuses a denied tier first"),
    ("examples/codegen-arena-shooter/build_with_sonder.py", "generate", "ensemble_answer", 1, EXEC,
     "writes and compiles the reply; refuses a denied tier first"),
    ("examples/codegen-arena-shooter/build_with_sonder.py", "repair", "ensemble_answer", 1, EXEC,
     "writes and compiles the reply; refuses a denied tier first"),
    ("examples/codegen-arena-shooter/build_with_sonder.py", "repair_lines", "ensemble_answer", 1, EXEC,
     "writes and compiles the reply; refuses a denied tier first"),
    ("runtime/game_ladder.py", "gen_fn", "sonder", 1, EXEC, "writes and runs the reply; refuses a denied route first"),
    ("scripts/promotion_eval.py", "_local_ollama_url", "/api/generate", 1, EXEC,
     "the generated SQL is run in an in-memory database; evaluate_model refuses a denied model first",
     ("scripts/promotion_eval.py::evaluate_model",),
     "a raw HTTP path carries no selector: evaluate_model judges the model it sends (`model`)"),
    ("runtime/verifiers.py", "llm_judge", "_make_generate", 1, TEXT, "the judge's verdict is parsed as a score"),
    # -- scripts ---------------------------------------------------------------
    ("scripts/audit_live_slash_commands.py", "main", "/v1/chat/completions", 1, TEXT,
     "audits Sonder's own chat surface; classifies the HTTP reply"),
    ("scripts/benchmark_moat.py", "default_model_fn", "_make_generate", 1, TEXT,
     "benchmark answers are scored as text"),
    ("scripts/benchmark_schema_offload.py", "build_live_call.call_fn", "_offload_impl", 1, TEXT,
     "structured offload output is compared with the expected fields"),
    ("scripts/nightly_self_improve.py", "_prewarm_code_model", "/api/chat", 1, TEXT,
     "readiness prewarm; the reply is discarded"),
    ("scripts/nightly_self_improve.py", "_prewarm_code_model", "_generate_text", 1, TEXT,
     "readiness prewarm; the reply is discarded"),
    ("scripts/nightly_selfmod.py", "_ask", "_make_generate", 1, EXEC,
     "the reply is spliced into source; _model_refusal runs first"),
    ("scripts/nightly_selfmod.py", "_ask", "ensemble_answer", 1, EXEC,
     "the reply is spliced into source; _model_refusal runs first", (),
     "the call passes tiers='code' through **kwargs; _model_refusal judges the 'code' tier "
     "when no model is named (the named-model branch generates through _make_generate)"),
    ("scripts/probe_slash_commands.py", "ask", "/v1/chat/completions", 1, TEXT,
     "probes Sonder's own chat surface; records the HTTP reply"),
    ("scripts/replay_failure_pitfall.py", "main", "_generate_text", 1, TEXT,
     "pitfall lesson text, stored as prose"),
    ("scripts/surface_sweep.py", "Sweep.boot", "_make_generate", 1, ACCEPTED,
     "replaces the generator with a stub that never calls a model (offline sweep)"),
    ("scripts/surface_sweep.py", "Sweep.sweep_http.post", "/v1/chat/completions", 1, TEXT,
     "sweeps Sonder's own chat surface; records the HTTP reply"),
    # -- server.py ---------------------------------------------------------------
    ("runtime/server.py", "_agent_negative_claim_review", "_make_tier_generate", 1, EXEC,
     "agent review verdict steers the tool loop"),
    ("runtime/server.py", "_agent_dispatch", "ensemble_answer", 2, TEXT,
     "the agent ensemble_answer and consult tools: local-only multi-model answer returns to the agent as text, prompt input for its next step"),
    ("runtime/server.py", "_agent_dispatch", "offload", 1, TEXT,
     "the agent offload tool: the answer returns to the agent as text, prompt input for its next step"),
    ("runtime/server.py", "_agent_turn", "_make_tier_generate", 1, EXEC, "agent decisions become tool calls"),
    ("runtime/server.py", "_answer", "_chat_request", 1, EXEC,
     "chat tool loop (maybe_answer_chat_tools) runs tools on the model's calls; leaves default refusing text_only=False"),
    ("runtime/server.py", "_answer", "_make_generate", 1, TEXT,
     ("chat answer (sonder, by tier or by name); handed to reference_lookup_lanes.chat_generate, "
      "which forwards text_only to the framed call")),
    ("runtime/server.py", "_answer_with_history_impl", "_chat_request", 1, EXEC,
     "chat tool loop (maybe_answer_chat_tools) runs tools on the model's calls; leaves default refusing text_only=False"),
    ("runtime/server.py", "_answer_with_history_impl", "_make_generate", 1, TEXT,
     ("chat answer with history (MCP and HTTP chat); handed to reference_lookup_lanes.chat_generate, "
      "which forwards text_only to the framed call")),
    ("runtime/server.py", "_answer_with_history_impl", "_answer", 1, TEXT,
     "chat answer with history (MCP and HTTP chat), default route or by tier"),
    ("runtime/server.py", "_autopilot_command", "_model_fanout_authorized", 1, TEXT,
     "host local fanout preflight for /autopilot fanout: bounded candidate text fenced as untrusted reference data"),
    ("runtime/server.py", "_autopilot_json_model", "_make_tier_generate", 1, EXEC,
     "autopilot plans become tasks"),
    ("runtime/server.py", "_autopilot_review_model.generator_factory", "_make_tier_generate", 1, EXEC,
     "autopilot review verdicts steer applied work"),
    ("runtime/server.py", "_chat_request", "/v1/chat/completions", 1, CHOKE, "the Sonder Inference chat transport"),
    ("runtime/server.py", "_chat_request", "_chat_request", 4, CHOKE,
     "continuation, retry and thinking-off recursions; forward text_only"),
    ("runtime/server.py", "_chat_request", "_post_model", 1, CHOKE, "below the check"),
    ("runtime/server.py", "_chat_request", "raw-gateway:" + RAW_GATEWAY_ATTRIBUTE, 2, CHOKE,
     "the legacy bridge to a non-Ollama rung, after require_generation; legacy_chat_bridge judges "
     "the served model the reply reports on every call (an unnamed one is kept only when text-only)"),
    ("runtime/server.py", "_chat_request_with_cloud_fallback", "_chat_request", 1, CHOKE,
     "injected transport; forwards text_only, so the K3 fallback model is judged again"),
    ("runtime/server.py", "_codegen_critic_generation", "_make_tier_generate", 1, EXEC,
     "codegen critic output steers generated code"),
    ("runtime/server.py", "_codegen_observed_generation", "_make_tier_generate", 1, EXEC,
     "generated code is compiled and run"),
    ("runtime/server.py", "_codegen_pinned_generation", "_make_generate", 1, EXEC,
     "generated code is compiled and run"),
    ("runtime/server.py", "_execute_fanout_run.invoke", "_make_generate", 1, TEXT,
     "model_fanout rows: each answer is stored and shown"),
    ("runtime/server.py", "_execution_route_model", "_make_tier_generate", 1, EXEC,
     "route choice for execution; unclear, so left at the refusing default"),
    ("runtime/server.py", "_extract_grounded_impl", "_offload_impl", 1, TEXT,
     "grounded extraction returns structured fields"),
    ("runtime/server.py", "_fanout_synthesize_run", "_fanout_synthesis_generate", 1, TEXT, "fanout synthesis text"),
    ("runtime/server.py", "_fanout_synthesis_generate", "/v1/chat/completions", 1, TEXT, "fanout synthesis text"),
    ("runtime/server.py", "_fanout_synthesis_generate", "_post_model", 1, TEXT, "fanout synthesis text"),
    ("runtime/server.py", "_game_generate_result", "sonder", 1, EXEC,
     "game code is compiled and run; both callers refuse first",
     ("runtime/server.py::game_generate_and_test", "runtime/server.py::game_generation_campaign")),
    ("runtime/server.py", "_gate_answer_code._generate", "_make_generate", 1, EXEC, "repaired or bug-reviewed code is run"),
    ("runtime/server.py", "_generate_text", "_make_tier_generate", 1, CHOKE, "forwards text_only"),
    ("runtime/server.py", "_internal_generate_for_route", "_generate_text", 1, TEXT,
     "titles and history summaries"),
    ("runtime/server.py", "_internal_generate_for_route.generate", "_make_generate", 1, TEXT,
     "titles and history summaries on a cloud route"),
    ("runtime/server.py", "_loop_dispatch", "sonder", 1, TEXT, "loop 'sonder' action returns the text"),
    ("runtime/server.py", "_loop_dispatch", "offload", 1, TEXT, "loop 'offload' action returns the text"),
    ("runtime/server.py", "_make_generate.gen", "_chat_request", 1, CHOKE, "forwards text_only"),
    ("runtime/server.py", "_make_generate.gen", "_chat_request_with_cloud_fallback", 1, CHOKE,
     "forwards text_only"),
    ("runtime/server.py", "_make_tier_generate", "_make_generate", 1, CHOKE,
     "factory for tier_generation; forwards every keyword"),
    ("runtime/server.py", "_maybe_title", "_gateway_generate_text", 1, TEXT, "session title"),
    ("runtime/server.py", "_model_fanout_authorized", "_execute_fanout_run", 1, TEXT,
     "model_fanout rows: each answer is stored and shown"),
    ("runtime/server.py", "_offload_impl", "_offload_tier_impl", 1, TEXT, "offload answer"),
    ("runtime/server.py", "_offload_tier_impl", "_make_tier_generate", 2, TEXT, "offload answer"),
    ("runtime/server.py", "_offload_tier_impl.invoke_nonlearning", "_chat_request", 1, TEXT, "offload answer"),
    ("runtime/server.py", "_offload_tier_impl.invoke_nonlearning", "_chat_request_with_cloud_fallback", 1, TEXT,
     "offload answer"),
    ("runtime/server.py", "_ollama_pool_admin_status_data", "raw-gateway:" + RAW_GATEWAY_ATTRIBUTE, 1, CHOKE,
     "reads the gateway's unified worker status for pool admin status; generates nothing"),
    ("runtime/server.py", "_orchestrator_worker.worker", "_offload_impl", 1, TEXT,
     "fleet text worker: its output is the fleet's text (repository workers use _agent_turn)"),
    ("runtime/server.py", "_post", "/v1/chat/completions", 1, CHOKE, "pool transport below _post_model"),
    ("runtime/server.py", "_post.send", "/v1/chat/completions", 2, CHOKE, "pool transport below _post_model"),
    ("runtime/server.py", "_post.send.transport", "/v1/chat/completions", 2, CHOKE, "pool transport below _post_model"),
    ("runtime/server.py", "_post", "/v1/completions", 1, CHOKE, "pool transport below _post_model"),
    ("runtime/server.py", "_post.send", "/v1/completions", 2, CHOKE, "pool transport below _post_model"),
    ("runtime/server.py", "_post.send.transport", "/v1/completions", 2, CHOKE, "pool transport below _post_model"),
    ("runtime/server.py", "_prepare_agent_mode_run", "_model_fanout_authorized", 1, TEXT,
     "host local fanout preflight for /agent fanout: bounded candidate text fenced as untrusted reference data"),
    ("runtime/server.py", "_prepare_lesson_candidate_bounded.generate", "_gateway_generate_text", 1, TEXT,
     "lesson text, stored as prose and injected into prompts"),
    ("runtime/server.py", "_record_failure_pitfall", "_gateway_generate_text", 1, TEXT,
     "pitfall text, stored as prose"),
    ("runtime/server.py", "_session_history_messages", "_gateway_generate_text", 1, TEXT, "history summary"),
    ("runtime/server.py", "_sonder_impl", "_sonder_impl_serialized", 1, TEXT, "sonder chat answer"),
    ("runtime/server.py", "_sonder_impl_serialized", "_answer", 1, TEXT,
     "sonder chat answer (default route with escalation, or by tier or name)"),
    ("runtime/server.py", "_sonder_impl_serialized", "_internal_generate_for_route", 1, TEXT,
     "titles and history summaries"),
    ("runtime/server.py", "answer_with_history", "_answer_with_history_impl", 1, TEXT, "chat answer with history"),
    ("runtime/server.py", "_vision_analyze_impl", "_chat_request", 1, TEXT, "image description"),
    ("runtime/server.py", "campaign_generate_compile_execute_record.run_one", "sonder", 1, EXEC, _REFUSES),
    ("runtime/server.py", "campaign_repo_repair.run_one", "sonder", 1, EXEC, _REFUSES),
    ("runtime/server.py", "codegen_build_loop", "ensemble_answer", 1, EXEC, _REFUSES, (),
     "generation_tiers is `tiers` or one of the repair tiers resolved from it; the refusal judges "
     "`tiers`, or every configured local tier when it is empty (the ensemble's default)"),
    ("runtime/server.py", "consult", "consult", 1, TEXT, "consult answer"),
    ("runtime/server.py", "consult", "ensemble_answer", 1, TEXT, "consult answer"),
    ("runtime/server.py", "control_command", "ensemble_answer", 1, TEXT, "/ensemble answer"),
    ("runtime/server.py", "control_command", "vision_analyze", 1, TEXT, "/vision answer"),
    ("runtime/server.py", "ensemble_answer", "_make_tier_generate", 3, TEXT,
     ("ensemble members and synthesis, and the factory handed to the shared reference lookup "
      "for its search-terms call (parsed into query words); the answer is returned")),
    ("runtime/server.py", "improve_function.ask", "ensemble_answer", 1, EXEC, _REFUSES, (),
     "`ask` is code_improve's ask_fn, called only with tier=chosen, the selector refused above"),
    ("runtime/server.py", "model_fanout", "_model_fanout_authorized", 1, TEXT, "model_fanout answer"),
    ("runtime/server.py", "model_fanout_resume", "_execute_fanout_run", 1, TEXT,
     "resumed fanout rows: each answer is stored and shown"),
    ("runtime/server.py", "model_fanout_synthesize", "_fanout_synthesize_run", 1, TEXT, "fanout synthesis text"),
    ("runtime/server.py", "offload", "_offload_impl", 1, TEXT, "offload answer"),
    ("runtime/server.py", "parallel_generate_run", "_make_tier_generate", 1, EXEC,
     "candidates are run; refuses a denied tier first"),
    ("runtime/server.py", "parallel_generate_run_languages.one", "_make_tier_generate", 1, EXEC,
     "candidates are run; refuses a denied tier first"),
    ("runtime/server.py", "register_pool_worker", "raw-gateway:" + RAW_GATEWAY_ATTRIBUTE, 1, CHOKE,
     "registers a peer Ollama worker on the gateway; generates nothing"),
    ("runtime/server.py", "sonder", "ensemble_answer", 1, TEXT, "sonder(tier='ensemble') answer"),
    ("runtime/server.py", "sonder", "model_fanout", 1, TEXT, "sonder fanout answer"),
    ("runtime/server.py", "sonder", "_sonder_impl", 1, TEXT, "sonder chat answer"),
    ("runtime/server.py", "structured_answer_with_history", "_make_generate", 1, TEXT,
     "structured answer, validated against the caller's schema"),
    ("runtime/server.py", "vision_analyze", "_vision_analyze_impl", 1, TEXT, "image description"),
    # -- sonder_runtime ------------------------------------------------------------
    ("sonder_runtime/adapters/build/candidates.py", "ModelCandidateGenerator.propose",
     GATEWAY_GENERATE, 1, EXEC, "build_fix patches are applied; " + _WRAPPED),
    ("sonder_runtime/adapters/client_request.py", "build_chat_request", "/v1/chat/completions", 1, TEXT,
     "client of Sonder's own chat surface; prints the reply"),
    ("sonder_runtime/adapters/conversational_subagents.py", "conversational_runner_factory.bind.run",
     GATEWAY_GENERATE, 1, EXEC, "subagent turns call tools; " + _WRAPPED),
    ("sonder_runtime/adapters/inference/ollama_conformance.py", "OllamaConformanceProbe._chat",
     "/v1/chat/completions", 1, TEXT, _PROBE),
    ("sonder_runtime/adapters/inference/ollama_conformance.py", "OllamaConformanceProbe._request",
     "/v1/chat/completions", 1, TEXT, _PROBE),
    ("sonder_runtime/adapters/inference/ollama_vision.py", "OllamaVisionGateway.analyze",
     "/v1/chat/completions", 1, TEXT, "image description"),
    ("sonder_runtime/adapters/inference/openai_compat_gateway.py", "OpenAICompatibleGateway._post",
     "/v1/chat/completions", 1, CHOKE, _TRANSPORT),
    ("sonder_runtime/adapters/inference/openai_compat_gateway.py", "OpenAICompatibleGateway._generate_sent.post",
     "/v1/chat/completions", 1, CHOKE, _TRANSPORT),
    ("sonder_runtime/adapters/inference/openai_compat_gateway.py", "OpenAICompatibleGateway._backend_admission",
     "/v1/chat/completions", 1, CHOKE, "GPU admission gate for the chat path; " + _TRANSPORT),
    ("sonder_runtime/adapters/inference/openai_compat_gateway.py", "OpenAICompatibleGateway._backend_admission",
     "/v1/completions", 1, CHOKE, "GPU admission gate for completions/FIM; " + _TRANSPORT),
    ("sonder_runtime/adapters/inference/openai_compat_gateway.py", "OpenAICompatibleGateway._backend_admission",
     "/infill", 2, CHOKE, "GPU admission gate for /v1/infill and /infill; " + _TRANSPORT),
    ("sonder_runtime/adapters/inference/openai_compat_gateway.py", "OpenAICompatibleGateway._post_chat_accounted",
     "/v1/chat/completions", 2, TEXT,
     "spend-metered chat POST for the protocol probe, which no longer posts chat itself; " + _PROBE),
    ("sonder_runtime/adapters/inference/openrouter_gateway.py", "OpenRouterGateway.generate",
     "/v1/chat/completions", 1, CHOKE, _TRANSPORT),
    ("sonder_runtime/adapters/inference/openrouter_gateway.py", "OpenRouterGateway.stream.worker",
     "/v1/chat/completions", 1, CHOKE, _TRANSPORT),
    ("sonder_runtime/adapters/inference/residency_feedback.py", "record_dispatched_context",
     "/v1/chat/completions", 1, CHOKE, _LABEL),
    ("sonder_runtime/adapters/inference/residency_feedback.py", "record_dispatched_context",
     "/v1/completions", 1, CHOKE, _LABEL),
    ("sonder_runtime/adapters/inference/si_infill.py", "<module>", "/infill", 2, CHOKE,
     _INFILL_PATH),
    ("sonder_runtime/adapters/inference/si_infill.py", "<module>", "/v1/completions", 1, CHOKE,
     _INFILL_PATH),
    ("sonder_runtime/adapters/inference/sonder_inference_gateway.py",
     "SonderInferenceGateway._post_with_transient_retry", "/v1/chat/completions", 1, CHOKE, _TRANSPORT),
    ("sonder_runtime/adapters/inference/sonder_inference_gateway.py",
     "SonderInferenceGateway._generate_here", "/v1/chat/completions", 1, CHOKE,
     _TRANSPORT + "; the one non-thinking retry re-reads the served model, and the response reports it"),
    ("sonder_runtime/adapters/inference/sonder_inference_probe.py",
     "SonderInferenceProtocolProbe._request", "/v1/chat/completions", 1, TEXT, _PROBE),
    ("sonder_runtime/adapters/inference/sonder_responses_client.py", "ResponsesResult", "sonder", 1,
     CHOKE, "dataclass field holding ResponsesSonderMetadata; not a call and generates nothing"),
    ("sonder_runtime/adapters/inference/sonder_responses_client.py", "SonderResponsesSession.send", "sonder", 2,
     CHOKE, "reads ResponsesResult.sonder.session_key metadata; not a call and generates nothing"),
    ("sonder_runtime/adapters/model_bootstrap.py", "LegacyModelBootstrapAdapter.make_generate",
     "_make_generate", 1, CHOKE, "OllamaGateway's generate factory; forwards every keyword"),
    ("sonder_runtime/adapters/security_eval/model_client.py", "GatewayVerdictModel.ask", GATEWAY_GENERATE, 1, TEXT,
     "security_eval verdicts are parsed and scored as text, never run; the registrar hands this the "
     "ServedTierGateway text wrapper, and residency is refused before any request"),
    ("sonder_runtime/adapters/provider_dispatch/fallback.py", "PreSendFallbackGateway.generate",
     GATEWAY_GENERATE, 2, CHOKE, "packaged gateway plumbing"),
    ("sonder_runtime/adapters/fleet_admission.py", "PressureGateway.generate",
     GATEWAY_GENERATE, 1, CHOKE, "shared transport admission before provider dispatch and fallback"),
    ("sonder_runtime/adapters/provider_dispatch/gateway.py", "ProviderDispatchGateway.generate",
     GATEWAY_GENERATE, 1, CHOKE, "packaged gateway plumbing"),
    ("sonder_runtime/adapters/provider_dispatch/gateway.py", "ProviderDispatchGateway.generate_strict_alias",
     GATEWAY_GENERATE, 1, CHOKE, "packaged gateway plumbing"),
    ("sonder_runtime/adapters/repl_services.py", "<module>", "consult", 1, CHOKE,
     "service provider for the consult module; not a call"),
    ("sonder_runtime/adapters/tool_lane_gateway.py", "ServedTierGateway.generate", GATEWAY_GENERATE, 1, CHOKE,
     "ChatService's handle: a bridged tier serving a blocked model is refused before delegating "
     "and a reply reporting one after"),
    ("sonder_runtime/adapters/tool_lane_gateway.py", "ToolLaneGateway.generate", GATEWAY_GENERATE, 1, CHOKE,
     "the wrapper itself: refuses before delegating and judges a non-Ollama reply's model after"),
    ("sonder_runtime/application/agents/interactive_lanes.py", "AgentLaneService.run_pending",
     GATEWAY_GENERATE, 1, EXEC, "interactive lane steps call tools; " + _WRAPPED),
    ("sonder_runtime/application/chat/handle_chat.py", "ChatService.complete", GATEWAY_GENERATE, 1, TEXT,
     "packaged chat answer"),
    ("sonder_runtime/application/ports/code_infill.py", "CodeInfillResponse", "/v1/completions", 1, CHOKE,
     "default endpoint label on the response dataclass; not a call"),
    ("sonder_runtime/application/chat/provider_bridge.py", "generate_via_gateway", GATEWAY_GENERATE, 2, CHOKE,
     "the legacy bridge; legacy_chat_bridge judges the served model it reports"),
    ("sonder_runtime/application/model_batching.py", "generate_batch.invoke", GATEWAY_GENERATE, 1, CHOKE,
     "packaged gateway plumbing"),
    ("sonder_runtime/application/model_gateway/facade.py", "ModelGatewayFacade.generate",
     GATEWAY_GENERATE, 2, CHOKE, "packaged gateway plumbing"),
    ("sonder_runtime/application/model_gateway/facade.py", "ModelGatewayFacade.generate_for_role",
     GATEWAY_GENERATE, 2, CHOKE, "packaged gateway plumbing"),
    ("sonder_runtime/application/model_gateway/health_and_roles.py", "ModelGatewayContract.generate",
     GATEWAY_GENERATE, 1, CHOKE, "packaged gateway plumbing"),
    ("sonder_runtime/application/prefix_cache_report.py", "prewarm_request", "/v1/chat/completions", 2, CHOKE,
     "prefix-cache prewarm; the reply is discarded"),
    ("sonder_runtime/application/routing/backend_conformance.py", "run_gateway_probes",
     GATEWAY_GENERATE, 3, TEXT, _PROBE),
    ("sonder_runtime/application/routing/evidence_gateway.py", "CapabilityEvidenceGateway.generate",
     GATEWAY_GENERATE, 4, CHOKE, "packaged gateway plumbing"),
    ("sonder_runtime/application/structured_output.py", "generate_structured", GATEWAY_GENERATE, 1, CHOKE,
     "packaged gateway plumbing; the reply is parsed and checked, never run or applied"),
    ("sonder_runtime/bootstrap/agent_mode_wiring.py", "dispatch_agent_consult", "consult", 1, TEXT,
     "the agent consult tool: local-only second opinion returns to the agent as text, prompt input for its next step"),
    ("sonder_runtime/bootstrap/app.py", "build_application", "raw-gateway:" + RAW_GATEWAY_NAME, 5, CHOKE,
     "the unwrapped gateway: built once, wrapped as the default handle, attached to the inference "
     "pool, and handed only to Application.model_gateway (the legacy bridge, which judges the served "
     "model on every call) and, through ServedTierGateway, to ChatService (text consumers)"),
    ("sonder_runtime/bootstrap/batch_job_executor.py", "FanoutStepExecutor.execute", "_execute_fanout_run", 1, TEXT,
     "batch step: the answer is vault-sealed and returned to the owner as text, never run or applied"),
    ("sonder_runtime/bootstrap/build_tools.py", "_LazyModelGateway.generate", GATEWAY_GENERATE, 1, CHOKE,
     "lazy handle over the gateway build_fix is given"),
    ("sonder_runtime/bootstrap/mesh_agent_tools.py", "generate_mesh.generate", "_generate_text", 1, EXEC,
     "mesh code is run in a sandbox; refuses a denied tier first"),
    ("sonder_runtime/bootstrap/mesh_agent_tools.py", "generate_mesh.critique", "_vision_analyze_impl", 1, EXEC,
     "the vision critique steers the next round's script; a refused vision tier turns the critique off",
     (), "the call passes no selector: _vision_analyze_impl always answers on the vision tier, "
     "which the critique judges by name ('vision')"),
    ("sonder_runtime/bootstrap/security_eval_agent_tools.py", "evaluate", "raw-gateway:" + RAW_GATEWAY_ATTRIBUTE, 1,
     TEXT, "reads Application.model_gateway only to wrap it in ServedTierGateway (the text consumers' handle, as "
     "ChatService gets it): the tool is text-only, and the checked ToolLaneGateway would refuse the "
     "security adviser models this eval exists to measure; reviewer sign-off requested"),
    ("sonder_runtime/bootstrap/thinking_ensemble.py", "deliberate_for_turn", "_chat_request", 1, TEXT,
     "pre-turn advisory thinking brief passes text_only=True; output is only used as advisory context"),
    ("sonder_runtime/bootstrap/thinking_ensemble.py", "maybe_auto_ensemble_offload", "ensemble_answer", 1, TEXT,
     "non-learning offload answer paired with bound thinking tier; EXEC callers of offload refuse first"),
    ("sonder_runtime/interfaces/http/facades/model_request.py", "<module>", "/v1/chat/completions", 1, TEXT,
     _OWN_CHAT),
    ("sonder_runtime/interfaces/http/facades/model_request.py", "ModelRequestFacade.invoke.complete",
     GATEWAY_GENERATE, 1, TEXT, "HTTP model request; the reply is returned to the client"),
    ("sonder_runtime/interfaces/http/facades/fanout.py", "serve_post.synthesize", "_fanout_synthesize_run", 1, TEXT,
     "HTTP fanout synthesis; the text is returned to the client"),
    ("sonder_runtime/interfaces/http/facades/fanout.py", "serve_post.resume", "_execute_fanout_run", 1, TEXT,
     "HTTP fanout resume; each answer is stored and returned"),
    ("sonder_runtime/interfaces/http/facades/observatory_routes.py", "ecosystem_document",
     "raw-gateway:" + RAW_GATEWAY_ATTRIBUTE, 1, CHOKE,
     "reads the gateway's provider status for the ecosystem document; generates nothing"),
    ("sonder_runtime/interfaces/http/serve.py", "Handler._auth_throttle_gate", "/v1/chat/completions", 1,
     TEXT, _OWN_CHAT),
    ("sonder_runtime/interfaces/http/serve.py", "Handler._handle_post_request", "/v1/chat/completions", 3,
     TEXT, _OWN_CHAT),
    ("sonder_runtime/interfaces/http/serve.py", "Handler._handle_post_request", "ensemble_answer", 1, TEXT,
     "natural-language ensemble reply"),
    ("sonder_runtime/interfaces/http/serve.py", "Handler._handle_post_request", "_model_fanout_authorized", 1,
     TEXT, "HTTP fanout; the answers are returned to the client"),
    ("sonder_runtime/interfaces/http/serve.py", "Handler._record_chat_completion_metric",
     "/v1/chat/completions", 2, TEXT, _OWN_CHAT),
    ("sonder_runtime/interfaces/http/serve.py", "Handler._reject_disallowed_origin", "/v1/chat/completions",
     2, TEXT, _OWN_CHAT),
    ("sonder_runtime/interfaces/http/serve.py", "_do_train", "sonder", 1, EXEC,
     "runs the code in the default route's reply; refuses a denied route first"),
    ("sonder_runtime/interfaces/http/serve.py", "_handle_slash", "ensemble_answer", 1, TEXT, "/ensemble answer"),
    ("sonder_runtime/interfaces/http/serve.py", "_run_prompt", "answer_with_history", 1, TEXT, "HTTP chat"),
    ("sonder_runtime/interfaces/http/serve.py", "_run_structured_prompt", "structured_answer_with_history", 1,
     TEXT, "HTTP structured chat"),
    ("sonder_runtime/interfaces/repl/repl.py", "<module>", "consult", 1, CHOKE,
     "imports the consult service provider; not a call"),
    ("sonder_runtime/interfaces/repl/repl.py", "_run_train", "sonder", 1, EXEC,
     "runs the code in the default route's reply; refuses a denied route first"),
    ("sonder_runtime/interfaces/repl/repl.py", "main", "sonder", 1, TEXT, "REPL chat"),
    ("sonder_runtime/interfaces/repl/repl.py", "main.do_consult", "consult", 1, TEXT, "/consult answer"),
    ("sonder_runtime/interfaces/repl/repl.py", "main.do_refactor", "ensemble_answer", 1, ACCEPTED,
     "/refactor shows the diff and writes only after the user confirms it (same standing as /run)"),
]

# Text entry points that only external clients call (MCP tools with no
# in-repository caller); every other entry point must be referenced somewhere.
UNREFERENCED_ENTRY_POINTS = frozenset({"model_fanout_resume", "model_fanout_synthesize"})

REGISTRY: dict[tuple[str, str, str], Entry] = {
    (path, qualname, callee): Entry(count, cls, reason, *extra)
    for path, qualname, callee, count, cls, reason, *extra in _ENTRIES
}

# GAP entries the ratchet tolerates: none.  Every GAP entry fails.
ALLOWED_GAPS: frozenset[tuple[str, str, str]] = frozenset()

# ``text_only=True`` passed somewhere other than a registered TEXT site.
TEXT_ONLY_DECLARATIONS: dict[tuple[str, str, str], str] = {
    ("sonder_runtime/adapters/inference/ollama_gateway.py", "OllamaGateway.generate", "_generate_factory"):
        "the packaged Ollama gateway: callers that run or apply output hold the "
        "ToolLaneGateway, which judged the request first",
    ("sonder_runtime/adapters/reference_lookup_lanes.py", "terms_generate", "make"):
        "reference lookup's search-terms call, built for the single-model chat lanes "
        "(chat_generate.expander) and for ensemble_answer and consult members "
        "(SharedLookup.retrieve.expand): the reply is only parsed into query words; make is the "
        "lane's _make_generate or the ensemble's _make_tier_generate",
    ("sonder_runtime/adapters/reference_lookup_lanes.py", "terms_generate.generate", "make"):
        "the same search-terms call asked once more as an ordinary call when the no-thinking "
        "reply came back empty or refused: the reply is only parsed into query words",
    ("sonder_runtime/adapters/tool_lane_gateway.py", "ServedTierGateway.generate", "reply_refusal"):
        "ChatService's text handle: a reply that names no model is kept as text; a blocked "
        "reported model is refused whatever the flag says",
}


def _find(path: str, qualname: str) -> tuple[_Scanner, ast.AST | None]:
    tree = ast.parse((REPO_ROOT / path).read_text(encoding="utf-8-sig"), filename=path)
    scanner = _Scanner(path, tree)

    def walk(body, prefix):
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                name = prefix + node.name
                if name == qualname and not isinstance(node, ast.ClassDef):
                    return node
                found = walk(node.body, name + ".")
                if found is not None:
                    return found
        return None

    return scanner, walk(tree.body, "")


def guard_judgements(path: str, qualname: str) -> list[set[str]] | None:
    """The selectors judged by each refusal that stops ``qualname``; None when it does not exist."""
    scanner, function = _find(path, qualname)
    if function is None:
        return None
    return [judged for _statement, judged in scanner.stopping_refusals(function)]


def function_refuses(path: str, qualname: str) -> bool | None:
    """Whether a refusal's result stops ``qualname`` in ``path``; None when it does not exist."""
    judgements = guard_judgements(path, qualname)
    return None if judgements is None else bool(judgements)


def guards_judge(guarded_by: Iterable[str], selectors: Iterable[str]) -> tuple[bool, list[str]]:
    """Whether every ``guarded_by`` guard refuses and judges ``selectors``, and the guards that do not refuse.

    One judging guard does not cover another: each caller reaches the site on
    its own, so each must judge what the site passes.
    """
    selectors = list(selectors)
    judged, unrefused = True, []
    for guard in guarded_by:
        path, qualname = guard.split("::", 1)
        judgements = guard_judgements(path, qualname)
        if not judgements:
            unrefused.append(guard)
            judged = False
            continue
        judged = judged and all(
            any(selector_matches(selector, item) for item in judgements) for selector in selectors
        )
    return judged, unrefused


def needs_refusal(callee: str) -> bool:
    """EXEC sites the bottom check cannot see: text entry points, raw HTTP, unchecked choke points."""
    return (
        callee in TEXT_ENTRY_POINTS or callee in ENDPOINT_PATHS
        or callee in ("_post_model", "_gateway_generate_text")
        or callee.startswith("raw-gateway:")
    )


def entries(cls: str) -> Iterable[tuple[tuple[str, str, str], Entry]]:
    return ((key, entry) for key, entry in sorted(REGISTRY.items()) if entry.cls == cls)
