"""command_router -- resolve a natural-language turn to a slash command line.

The REPL already routes on slash commands. This lets the *same* commands be
reached by asking for the thing in plain language ("show me your stats" ->
``/stats``, "switch to the reasoning tier" -> ``/model reasoning``, "read file
foo.py" -> ``/read foo.py``). The resolver returns the synthesized slash line
and the REPL feeds it straight into its existing dispatch, so there is one
implementation per command and the slash form stays the exact, unambiguous way
to invoke it.

Design rules that keep this from hijacking real work:

* Every rule is anchored at the start of the turn and needs an explicit trigger
  phrase. A plain coding question ("how do I cache a parse result") or a task
  for the agent ("fix the failing API tests") matches nothing and falls through
  to the normal chat / workbench path.
* File and orchestration rules require an explicit keyword ("file <path>",
  "orchestrate ...") or a path-with-extension, so ordinary prose that merely
  mentions reading or fixing is left alone.
* Command keywords are ASCII. A turn holding a character that Python folds
  into an ASCII letter (see ``command_text``) resolves only when reading that
  character as the letter and reading it as plain data give the same line.
* The tier-aware trio (consult / route / refactor) is delegated to
  ``intents.classify_command`` so their argument extraction lives in one place.

After every hand-written rule misses, a generic ``command_catalog`` match runs
so the other ~225 commands are reachable in plain language too ("scan for
secrets" -> ``/secret_scan``). The hand-written rules keep first refusal
because they extract arguments the generic path cannot. The generic path is
deliberately narrow -- see ``_catalog_match`` -- because its failure mode is
hijacking a real coding question.

An explicit structured form ("use the file_read tool with path=README.md")
provides a natural-language bridge for every canonical catalog name without
inventing a synonym or weakening the generic matcher's refusal behavior.

``explain`` is the diagnostic twin of ``resolve``: the same pipeline, but it
reports *which* stage claimed or refused the turn (and, for a catalog refusal,
why -- including the tied candidates an ambiguous turn produced). ``resolve``
stays the only dispatch entry point; ``explain`` never dispatches anything.

Stdlib plus the pure ``command_text`` helpers.
"""
import importlib
import re
import unicodedata

from sonder_runtime.application.command_surface import command_text as _command_text


class _LazyService:
    """Keep optional REPL providers behind the interface compatibility seam."""

    def __init__(self, module_name: str, attribute: str | None = None) -> None:
        self._module_name = module_name
        self._attribute = attribute

    def __getattr__(self, name: str):
        provider = importlib.import_module(self._module_name)
        if self._attribute is not None:
            provider = getattr(provider, self._attribute)
        return getattr(provider, name)


# The REPL is an optional interface boundary. Lazy providers preserve its
# historical failure behavior without making this packaged module depend on
# the adapter layer at import time.
command_catalog = _LazyService("sonder_runtime.adapters.command_catalog")
intents = _LazyService("sonder_runtime.adapters.content_services", "intents")
project_scaffold = _LazyService("sonder_runtime.adapters.repl_services", "project_scaffold")

_TIER_COMMANDS = {"consult", "route", "refactor"}
_STRUCTURED_CALL_RE = re.compile(
    r"^(?:use|call|invoke|run)\s+(?:the\s+)?"
    r"(?P<name>/?[A-Za-z0-9][A-Za-z0-9_-]*)\s+"
    r"(?:tool|command)"
    r"(?:\s+(?:with|using|for)\s+(?P<arg>\S.*))?\s*$",
    re.I,
)


def _scaffold_action(match):
    """"create a new rust project named foo" -> /scaffold rust foo.

    Only fires when the whole line is the scaffold ask (the pattern is
    anchored to the end): a request that continues past the name ("...of the
    fibonacci sequence") is real implementation work and falls through to the
    agent, which owns the scaffold tool alongside its file tools.
    """
    kind = project_scaffold.normalize_kind(match.group("kind"))
    if not kind:
        return None
    name = (match.group("name") or "").strip() or "NewProject"
    return "/scaffold %s %s" % (kind, name)


def _fixed(slash):
    """A rule that always yields the same slash command, ignoring the match."""
    return lambda _m: slash


def _with_arg(slash):
    """A rule that appends the captured ``arg`` group; None when it is empty."""

    def build(match):
        arg = (match.group("arg") or "").strip()
        return ("%s %s" % (slash, arg)).strip() if arg else None

    return build


def _web_search_action(match):
    """Keep a follow-on instruction in the normal agent path."""
    arg = (match.group("arg") or "").strip()
    if re.search(
        r"\b(?:and|then)\s+(?:summarize|describe|explain|open|fetch|run|"
        r"show|list|check|verify|validate|download|put|import|save|write|"
        r"copy|move|tell)\b",
        arg,
        re.I,
    ):
        return None
    return ("/web_search %s" % arg).strip() if arg else None


def _weather_action(match):
    """Keep a follow-on request in the normal agent path.

    The bare ``weather``/``forecast`` rule has no ``arg`` group; it routes to
    ``/weather`` so the command's own usage line asks for a place.
    """
    arg = (match.groupdict().get("arg") or "").strip()
    if re.search(
        r"\b(?:and|then)\s+(?:tell|show|explain|describe|recommend|"
        r"suggest|say|summarize|search|fetch|open|run|check)\b",
        arg,
        re.I,
    ):
        return None
    return ("/weather %s" % arg).strip()


_TEST_RUNNER_WORDS = {
    "pytest": "pytest", "ctest": "ctest", "cargo test": "cargo", "go test": "go",
    "dotnet test": "dotnet", "npm test": "npm", "pnpm test": "pnpm",
    "yarn test": "yarn", "gradle test": "gradle", "mvn test": "maven",
    "make test": "make",
}


_PROJECT_PROSE_ARGS = frozenset({
    "file", "files", "folder", "folders", "directory", "directories",
    "root", "structure", "layout", "config", "settings", "readme",
    "docs", "doc", "tests", "test", "code", "path", "tree", "name",
    "up", "down", "out", "in", "on", "off",
})


def _project_action(match):
    arg = (match.group("arg") or "").strip()
    if not arg or len(arg.split()) != 1 or arg.endswith("?"):
        return None
    if not match.group("to") and arg.lower() in _PROJECT_PROSE_ARGS:
        return None
    return "/project %s" % arg


_FACT_PROSE_STARTERS = frozenset({
    "to", "how", "why", "what", "when", "where", "who", "which", "if", "whether",
})


def _fact_action(match):
    verb = (match.group("verb") or "").lower()
    cue = (match.group("cue") or "").strip()
    arg = (match.group("arg") or "").strip()
    if not arg or arg.endswith("?"):
        return None
    if verb == "note" and not cue:
        return None
    first = _command_text.ascii_lower(arg.split(None, 1)[0]).rstrip(",:;")
    if first in _FACT_PROSE_STARTERS:
        return None
    if re.search(
        r"(?:,\s*(?:please|can|could|would|should|fix|run|check|explain|show|tell|help|and)\b|"
        r";|\band\s+(?:then\s+)?(?:fix|check|run|update|explain|show|tell|help|write|delete|create)\b)",
        arg,
        re.I,
    ):
        return None
    return "/fact %s" % arg


_PREFER_PROSE_STARTERS = frozenset({
    "are", "is", "were", "was", "be", "been", "being", "have", "has", "had",
    "do", "does", "did", "don't", "doesn't", "didn't", "aren't", "isn't",
    "weren't", "wasn't", "can", "can't", "could", "would", "should", "will",
    "won't", "must", "may", "might", "seem", "seems", "look", "looks",
    "appear", "for", "in", "on", "of", "to", "with", "from", "by", "at",
    "about", "that", "which", "who", "when", "where", "why", "how", "and",
    "or", "but", "not", "no", "also", "only", "still", "always", "never",
})


def _prefer_action(match):
    arg = (match.group("arg") or "").strip()
    if match.group("show"):
        if not arg or arg.lower() in {"list", "status", "show"}:
            return "/prefer"
        return None
    if not arg:
        return "/prefer"
    if arg.endswith("?"):
        return None
    lower = arg.lower()
    if lower in {"list", "status", "show"}:
        return "/prefer"
    if lower.startswith(("learn ", "forget ")) and not re.search(
        r"(?:;|\band\s+(?:then\s+)?(?:explain|show|tell|help|fix|run)\b)",
        arg,
        re.I,
    ):
        return "/prefer %s" % arg
    if len(arg.split()) == 1 and lower.rstrip(".,!") not in _PREFER_PROSE_STARTERS:
        return "/prefer %s" % arg
    return None


_MASTER_NON_COMMAND_STARTERS = frozenset({
    "the", "a", "an", "this", "that", "these", "those", "my", "your", "our",
    "of", "in", "on", "for", "to", "with", "from", "is", "are", "was", "were",
    "has", "have", "had", "can", "could", "will", "would", "should", "may",
    "might", "must", "do", "does", "did", "branch", "branches", "commit",
    "commits", "repo", "repository", "key", "keys", "password", "passwords",
    "token", "tokens", "secret", "secrets", "plan", "plans", "list", "table",
    "copy", "node", "nodes", "server", "worker", "host", "detail", "record",
    "index", "thesis", "degree", "class", "file", "files", "config", "process",
    "thread", "data", "set",
})


def _master_action(match):
    verb = (match.group("verb") or "").lower()
    arg = (match.group("arg") or "").strip()
    if not arg:
        return None
    if verb == "orchestrate":
        return "/master %s" % arg
    if arg.endswith("?"):
        return None
    first = _command_text.ascii_lower(arg.split(None, 1)[0]).rstrip(",:;")
    if first in _MASTER_NON_COMMAND_STARTERS:
        return None
    return "/master %s" % arg


def _append_action(match):
    arg = (match.group("arg") or "").strip()
    if not arg or arg.endswith("?"):
        return None
    if re.search(
        r"\b(?:and|then)\s+(?:read|open|summarize|describe|explain|check|run|delete|show|tell)\b",
        arg,
        re.I,
    ):
        return None
    return "/append %s" % arg


def _test_runner_action(match):
    """"run cargo test" -> /test cargo (runner names as /test spells them)."""
    words = re.sub(r"\s+", " ", match.group("arg").strip().lower())
    runner = _TEST_RUNNER_WORDS.get(words)
    return "/test %s" % runner if runner else None


_EFFORT_ALIASES = {
    "off": "off",
    "none": "off",
    "disable": "off",
    "disabled": "off",
    "on": "medium",
    "enable": "medium",
    "enabled": "medium",
    "auto": "auto",
    "default": "auto",
    "minimal": "minimal",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "xhigh": "xhigh",
    "max": "max",
}


def _effort_action(match):
    raw = (match.groupdict().get("arg") or "").strip().lower()
    if not raw:
        return "/effort"
    level = _EFFORT_ALIASES.get(raw)
    return ("/effort %s" % level) if level else None


def _temp_action(match):
    raw = (match.groupdict().get("arg") or "").strip().lower()
    if not raw:
        return "/temp"
    if raw in ("auto", "default"):
        return "/temp auto"
    try:
        val = float(raw)
    except ValueError:
        return None
    if 0.0 <= val <= 2.0:
        return "/temp %s" % raw
    return None


def _topk_action(match):
    raw = (match.groupdict().get("arg") or "").strip().lower()
    if raw in ("auto", "default"):
        return "/topk auto"
    if raw.isascii() and raw.isdigit() and 1 <= int(raw) <= 200:
        return "/topk %s" % raw
    return None


def _todo_add_action(match):
    arg = (match.group("arg") or "").strip()
    if not arg or arg.endswith("?"):
        return None
    return "/todo add %s" % arg


def _rule(pattern, action):
    return (re.compile(pattern, re.I), action)


def _structured_catalog_match(value):
    """Resolve an explicitly named catalog command with a preserved argument."""
    match = _STRUCTURED_CALL_RE.fullmatch(value)
    if not match:
        return None
    name = "/" + (match.group("name") or "").lstrip("/")
    try:
        command = command_catalog.by_name(name)
    except command_catalog.CatalogUnavailable:
        # No catalog, no structured match: the turn goes to the rules and chat
        # instead of ending the REPL loop.
        return None
    if command is None:
        return None
    arg = (match.group("arg") or "").strip()
    required = [param for param in command.params if param.required]
    if not arg and required:
        return None
    if arg:
        return "%s %s" % (command.name, arg)
    return command.name


# Ordered; first match wins. Specific patterns precede looser ones. Each pattern
# is anchored with ^ so it only fires when the turn OPENS with the trigger.
_RULES = [
    # --- lifecycle / session ---
    _rule(r"^(?:new session|start over|reset(?: the)? session|fresh session|"
          r"clear(?: the)? session|new thread)\b", _fixed("/new")),
    _rule(r"^(?:show|list)\s+(?:the\s+)?(?:past|recent|sonder)\s+"
          r"(?:sonder\s+)?sessions\s*[?!.]*$", _fixed("/sonder_sessions")),
    _rule(r"^(?:list|show|my)\s+sessions\b", _fixed("/sessions")),
    _rule(r"^resume(?:\s+session)?\s+(?P<arg>.+)$", _with_arg("/resume")),
    _rule(r"^(?:switch(?:\s+to)?|set|use|change(?:\s+to)?)\s+(?:the\s+)?project"
          r"(?:\s+(?P<to>to))?\s+(?P<arg>.+)$", _project_action),
    _rule(r"^(?:current project|what(?:'s| is)\s+(?:the\s+)?(?:current\s+)?project)\b\s*[?!.]*$",
          _fixed("/project")),
    _rule(r"^(?:switch(?:\s+to)?|set|use|change(?:\s+to)?)\s+(?:the\s+)?"
          r"(?:workspace|working\s+(?:directory|folder))\s*(?:to)?\s+(?P<arg>.+)$",
          _with_arg("/workspace")),
    _rule(r"^(?:current|show|what(?:'s| is))\s+(?:the\s+)?(?:current\s+)?"
          r"(?:workspace|working\s+(?:directory|folder))\b", _fixed("/workspace")),
    _rule(r"^(?:create|make)\s+(?:a\s+)?(?:new\s+)?(?:workspace|project\s+(?:directory|folder))"
          r"\s+(?:at|in)\s+(?P<arg>.+)$", _with_arg("/workspace-create")),
    _rule(r"^(?:exit|quit|goodbye|bye|leave)\b\s*[?!.]*$", _fixed("/exit")),

    # --- identity / admin ---
    _rule(r"^who\s+am\s+i\b\s*[?!.]*$", _fixed("/whoami")),
    _rule(r"^(?:admin status|show admin)\b\s*[?!.]*$", _fixed("/admin")),
    _rule(r"^(?:list|show)?\s*accounts\b\s*[?!.]*$", _fixed("/accounts")),

    # --- memory / facts / lessons ---
    _rule(r"^(?P<verb>remember|note|memorize)(?P<cue>\s+(?:that|this)|:)?\s+(?P<arg>.+)$",
          _fact_action),
    _rule(r"^(?:(?:show|list)\s+)?(?:my\s+)?facts\s*[?!.]*$|^what\s+do\s+you\s+remember\s*[?!.]*$",
          _fixed("/facts")),
    _rule(r"^(?:show|list)?\s*(?:learned\s+)?lessons\b", _fixed("/lessons")),

    # --- status / info ---
    _rule(r"^(?:show\s+(?:me\s+)?(?:your\s+)?|what\s+are\s+(?:your\s+)?|runtime\s+|"
          r"usage\s+)?stats\s*[?!.]*$", _fixed("/stats")),
    _rule(r"^(?:suggest|recommend)\s+(?:the\s+)?(?:best\s+)?tier"
          r"(?:\s+for\s+.+)?\s*[?!.]*$", _fixed("/route")),
    _rule(r"^(?:show|list)\s+(?:the\s+)?repo(?:sitory)?\s+log\s*[?!.]*$",
          _fixed("/repo_log")),
    _rule(r"^(?:show|list)\s+(?:the\s+)?(?:task|todo)\s+list\s*[?!.]*$",
          _fixed("/task_list")),
    _rule(r"^(?:show|list)\s+(?:the\s+)?context\s+size\s*[?!.]*$",
          _fixed("/contextsize")),
    _rule(r"^(?:show|list)\s+(?:the\s+)?tool\s+status\s*[?!.]*$",
          _fixed("/toolstatus")),
    _rule(r"^(?:(?:show\s+)?context\s+health|how'?s\s+the\s+context|"
          r"context\s+usage)\s*[?!.]*$", _fixed("/context")),
    _rule(r"^(?:how\s+much\s+context\s+(?:am\s+i|are\s+we)\s+using|"
          r"how\s+full\s+is\s+(?:the|my)\s+context|"
          r"what(?:'s|\s+is)\s+(?:the|my)\s+context\s+(?:usage|health))\s*[?!.]*$",
          _fixed("/context")),
    _rule(r"^(?:show\s+)?(?:context\s+)?compaction(?:\s+plan)?\b|"
          r"^compact\s+(?:the\s+)?context\b", _fixed("/compact")),
    _rule(r"^(?:(?:list\s+)?(?:all\s+)?commands|command\s+registry|"
          r"what\s+commands(?:\s+are\s+there)?)\s*[?!.]*$", _fixed("/commands")),
    _rule(r"^(?:(?:show\s+)?permissions?|permission\s+policy)\s*[?!.]*$", _fixed("/permissions")),
    # Checking source freshness is deliberately separate from `/update`: the
    # former is read-only, while the latter changes the running checkout and
    # keeps its explicit confirmation/authority boundary.
    _rule(r"^(?:check(?:\s+for)?|show)\s+(?:runtime\s+|sonder\s+)?updates?\s*\??$|"
          r"^(?:is|am)\s+(?:sonder|the\s+runtime)\s+(?:up(?:\s+|-)to(?:\s+|-)date|current)\s*\??$",
          _fixed("/updatecheck")),
    _rule(r"^(?:dump|save)\s+(?:the\s+)?(?:chat|debug)(?:\s+log|\s+dump)?\b"
          r"(?:\s+(?P<arg>\S+))?", lambda m: ("/dump %s" % (m.group("arg") or "")).strip()),

    # Source-update discovery is read-only, but must still use the dedicated
    # refresh path rather than letting a chat model guess the checkout state.
    # These are whole-turn forms with no captured prose: an instruction copied
    # out of a page (or a request to do more after checking) cannot become an
    # update check by accident.
    _rule(r"^(?:can\s+you\s+|could\s+you\s+|please\s+)?"
          r"check\s+(?:whether\s+)?(?:sonder\s+)?(?:is\s+)?up(?:\s+|-)to(?:\s+|-)date\s*[?!.]*$",
          _fixed("/updatecheck")),
    _rule(r"^(?:can\s+you\s+|could\s+you\s+|please\s+)?"
          r"check\s+for\s+(?:a\s+)?(?:sonder\s+)?updates?\s*[?!.]*$",
          _fixed("/updatecheck")),

    # --- quality / privacy / emotion / prefs / improvement ---
    _rule(r"^(?:fix|repair)\s+(?:the\s+)?(?:memory\s+)?quality\b", _fixed("/qualityfix apply")),
    _rule(r"^(?:show\s+)?(?:memory\s+)?quality(?:\s+report)?\b", _fixed("/quality")),
    _rule(r"^(?:fix|repair)\s+privacy\b", _fixed("/privacyfix")),
    _rule(r"^(?:privacy\s+review|review\s+privacy)\b", _fixed("/privacyreview")),
    _rule(r"^(?:backfill|build)\s+(?:the\s+)?embeddings\b", _fixed("/embedfix")),
    _rule(r"^(?:show\s+)?(?:emotions?|mood|emotion\s+vectors)\b", _fixed("/emotion")),
    _rule(r"^(?P<show>show\s+)?(?:my\s+)?preferences?\b(?:\s+(?P<arg>.+))?",
          _prefer_action),
    # Self-inspection must use the host's deterministic improvement report,
    # rather than asking the chat model to recall stale diagnostics or stored
    # facts.  These are deliberately complete, question-shaped turns only;
    # a request to inspect a particular file or quoted page text still falls
    # through to the normal conversation/work routes.
    _rule(r"^(?:(?:please\s+)?(?:can|could)\s+you\s+|please\s+)"
          r"(?:inspect|audit)\s+yourself\s+"
          r"(?:and\s+)?(?:tell|show)\s+me\s+(?:the\s+)?next\s+"
          r"(?:grounded\s+)?improvements?\s*[?!.]*$", _fixed("/improve")),
    _rule(r"^(?:(?:please\s+)?(?:can|could)\s+you\s+|please\s+)?"
          r"(?:give|show|tell)\s+me\s+(?:the\s+)?(?:next\s+)?"
          r"grounded\s+improvements?\s*[?!.]*$", _fixed("/improve")),
    _rule(r"^what\s+do\s+you\s+think\s+about\s+(?:the\s+)?system\s+"
          r"you(?:'re|\s+are)\s+(?:currently\s+)?in\s*[?!.]*$",
          _fixed("/improve")),
    _rule(r"^(?:can|could)\s+you\s+find\s+something\s+to\s+do\s*[?!.]*$",
          _fixed("/improve")),
    _rule(r"^(?:show\s+)?(?:system\s+)?improvements?(?:\s+report)?\b|"
          r"^what\s+should\s+(?:you|the\s+system)\s+improve\b", _fixed("/improve")),

    # --- agents / orchestration ---
    _rule(r"^(?:show\s+)?agents?\s+status\b|^master\s+status\b|^(?:show\s+)?agents\b",
          _fixed("/agents")),
    _rule(r"^agent\s+capacity\b|^how\s+much\s+agent\s+capacity\b", _fixed("/capacity")),
    _rule(r"^cancel\s+(?:all\s+)?agents\b", _fixed("/agentcancel")),
    _rule(r"^retry\s+(?:the\s+)?agent\b(?:\s+(?P<arg>.+))?",
          lambda m: ("/agentretry %s" % (m.group("arg") or "")).strip()),
    _rule(r"^(?:show|list|what(?:'s| is)|my)\s+(?:me\s+)?(?:my\s+)?active\s+fanouts?\b",
          _fixed("/fanouts active")),
    _rule(r"^(?:show|list|what(?:'s| is)|my)\s+(?:me\s+)?(?:my\s+)?(?:recent\s+)?fanouts?\b",
          _fixed("/fanouts")),
    _rule(r"^(?:tool\s+)?activity\b|^recent\s+tools?\b|^what\s+tools\s+ran\b",
          _fixed("/activity")),
    # These are deliberately exact whole-turn lifecycle requests.  Listing a
    # goal/workflow is read-only; starting a saved workflow remains an
    # explicitly named request and still goes through the REPL's ordinary
    # ``workflow_run`` permission gate before any saved action can execute.
    _rule(r"^(?:show\s+(?:me\s+)?(?:my\s+)?|what(?:'s|\s+is)\s+(?:my\s+)?)"
          r"(?:(?:current|active)\s+)?goals?\s*[?!.]*$", _fixed("/goal")),
    _rule(r"^(?:show|list)\s+(?:my\s+)?(?:saved\s+)?workflows?\s*[?!.]*$",
          _fixed("/workflow_list")),
    _rule(r"^(?:run|start)\s+(?:the\s+)?(?:saved\s+)?workflow\s+"
          r"(?P<arg>[A-Za-z][A-Za-z0-9_-]{1,63})\s*[?!.]*$",
          lambda m: "/workflow_run " + m.group("arg").lower()),
    _rule(r"^(?P<verb>orchestrate|master)\s+(?P<arg>.+)$", _master_action),
    _rule(r"^autopilot\b(?:\s+(?P<arg>.+))?",
          lambda m: ("/autopilot %s" % (m.group("arg") or "")).strip()),

    # --- local prompt delegation ---
    # These wrappers intentionally name the local execution lane.  They keep
    # the full remainder as one prompt argument, so punctuation and natural
    # language inside the request are not mistaken for a second command.  A
    # bare "ask several models" is left to the normal agent path because it
    # does not establish which runtime or privacy boundary the caller wants.
    _rule(r"^ask\s+(?:several|multiple)\s+local\s+models"
          r"(?:\s+(?:(?:to|about)\s+)?|[:,]\s*)"
          r"(?P<arg>\S.*)$",
          _with_arg("/ensemble")),
    _rule(r"^offload\s+to\s+(?:a\s+)?local\s+model\s*[:,]?\s*"
          r"(?P<arg>.+)$", _with_arg("/offload")),
    _rule(r"^offload\s+(?:(?:this|the)\s+)?(?:local\s+)?"
          r"(?:task|request)\s*(?:to\s+(?:a\s+)?local\s+model\s*)?"
          r"[:,]?\s*(?P<arg>.+)$", _with_arg("/offload")),
    _rule(r"^(?:run|use)\s+(?:a\s+)?local\s+workbench\s+agent\s+"
          r"(?:(?:to\s+)?(?:work|act)\s+)?(?:on|for)\s+(?P<arg>.+)$",
          _with_arg("/work")),

    # --- weather ---
    _rule(r"^(?:check|show|get)\s+(?:the\s+)?weather\s+(?:for|in)\s+"
          r"(?P<arg>.+?)\s*[?!.]*$", _weather_action),
    _rule(r"^(?:weather|forecast)\s+(?:for|in)\s+(?P<arg>.+?)\s*[?!.]*$",
          _weather_action),
    # The capital is the only evidence the remainder is a place name, so it is
    # checked case-sensitively; under the rule's re.I "forecast revenue growth"
    # would otherwise become a weather lookup.
    _rule(r"^(?:weather|forecast)\s+(?P<arg>(?-i:[A-Z])[\w\s,.-]+?)\s*[?!.]*$",
          _weather_action),
    _rule(r"^(?:weather|forecast)\s*[?!.]*$", _weather_action),

    # --- developer tools ---
    # Whole-turn forms only. "which toolchains are installed" stays with /env
    # (host OS + shells); these name the categorized inventory, a test run of
    # the current project, or a digest of one job/log.
    _rule(r"^(?:show|list)\s+(?:me\s+)?(?:the\s+|my\s+)?(?:tool\s+inventory|"
          r"(?:installed|available)\s+(?:dev(?:eloper)?\s+)?tools(?:\s+by\s+category)?)"
          r"\s*[?!.]*$", _fixed("/tools")),
    _rule(r"^tool\s+inventory\s*[?!.]*$", _fixed("/tools")),
    _rule(r"^run\s+(?:the\s+|all\s+(?:the\s+)?)?(?:project'?s?\s+)?tests?\s*[?!.]*$",
          _fixed("/test")),
    _rule(r"^run\s+(?P<arg>pytest|ctest|cargo\s+test|go\s+test|dotnet\s+test|npm\s+test|"
          r"pnpm\s+test|yarn\s+test|gradle\s+test|mvn\s+test|make\s+test)\s*[?!.]*$",
          _test_runner_action),
    _rule(r"^summari[sz]e\s+(?:the\s+)?(?:output|log)\s+(?:of|for|from)\s+"
          r"(?:job\s+)?(?P<arg>\S+)\s*$", _with_arg("/digest")),
    # Crash and profile digests: whole-turn forms naming a capture file only.
    # "profile startup" or "why is this slow" is work for the agent, not a
    # digest, so the profile rule needs analyze/summarize + a capture noun +
    # a path with a capture extension.
    _rule(r"^(?:why did (?:it|this|the game) crash|analy[sz]e (?:the |this )?crash(?: dump)?)"
          r"\s+(?P<arg>\S+\.(?:dmp|mdmp|core|ips|log|txt|xml)|core(?:\.\d+)?)\s*[?!.]*$",
          _with_arg("/crash")),
    _rule(r"^(?:analy[sz]e|summari[sz]e) (?:the |this )?(?:profile|capture|trace)\s+"
          r"(?P<arg>\S+\.(?:json|csv|etl|tracy|zst|gz|out|data|txt)|callgrind\.out\.\d+|perf\.data)"
          r"\s*[?!.]*$", _with_arg("/profile")),
    _rule(r"^fix (?:the|that) crash\s*[?!.]*$", _fixed("/crash fix last")),
    # C/C++ build tools: whole-turn forms that name the build model, or a
    # build *target* by the word "target". "build a game" or "fix the build
    # so the tests pass" is work for the agent, not a build call; the target
    # token is a plain name so the slash line needs no quoting. The resolved
    # line still goes through the console's approval gate.
    _rule(r"^(?:show|describe)\s+(?:me\s+)?(?:the\s+)?(?:c\+\+\s+|cmake\s+)?"
          r"(?:build\s+model|build\s+targets)\s*[?!.]*$", _fixed("/build model")),
    _rule(r"^build\s+(?:the\s+)?target\s+(?P<arg>[A-Za-z0-9_](?:[A-Za-z0-9_.:+-]{0,62}[A-Za-z0-9_])?)\s*[?!.]*$",
          lambda m: "/build run %s" % m.group("arg")),
    _rule(r"^fix\s+(?:the\s+)?(?:failing\s+|broken\s+)?build\s+(?:of|for)\s+(?:the\s+)?target\s+"
          r"(?P<arg>[A-Za-z0-9_](?:[A-Za-z0-9_.:+-]{0,62}[A-Za-z0-9_])?)\s*[?!.]*$", _with_arg("/fix-build")),

    # --- environment ---
    _rule(r"^(?:show\s+(?:the\s+)?|what\s+)?(?:host\s+)?environment\b(?:\s+are\s+you\s+(?:on|in))?\s*\??$",
          _fixed("/env")),
    _rule(r"^what\s+(?:os|platform|system)\s+(?:are\s+you|is\s+this)\s+(?:on|running(?:\s+on)?)\s*\??$",
          _fixed("/env")),
    _rule(r"^(?:which|what)\s+(?:tools?|toolchains?|shells?|compilers?)\s+"
          r"(?:are|do\s+you\s+have)\s+(?:installed|available)\s*\??$", _fixed("/env")),
    # Sonder's own build identity claims its forms before the generic
    # tool-version probe below can read "sonder" as a discovered tool name.
    _rule(r"^(?:what(?:'s|\s+is)\s+(?:your|the|sonder(?:'s)?)\s+version|"
          r"what\s+version\s+(?:are\s+you(?:\s+running)?|is\s+(?:this|sonder)|"
          r"of\s+sonder\s+is\s+this)|"
          r"show\s+(?:me\s+)?(?:the\s+)?(?:sonder\s+)?version|"
          r"sonder\s+version|version)\s*[?!.]*$", _fixed("/version")),
    _rule(r"^(?:what\s+)?version\s+(?:is|of)\s+(?P<arg>[A-Za-z][A-Za-z0-9+._-]{0,63})\s*\??$",
          _with_arg("/toolstatus")),
    _rule(r"^(?:show|inspect|check)\s+(?:me\s+)?(?:my\s+|this\s+|the\s+)?"
          r"(?:(?:gpu|graphics(?:\s+card)?)\s+)?hardware\b\s*\??$", _fixed("/hardware")),
    _rule(r"^what(?:'s|\s+is)\s+(?:my\s+|this\s+|your\s+)"
          r"(?:gpu|graphics(?:\s+card)?|hardware|(?:gpu\s+)?compute\s+capability)\b\s*\??$",
          _fixed("/hardware")),
    _rule(r"^what\s+(?:gpu|graphics\s+card)\s+(?:do\s+i|does\s+this|do\s+you)\s+have\s*\??$",
          _fixed("/hardware")),

    # --- introspection ---
    _rule(r"^(?:chain\s+of\s+thought|your\s+thoughts|private\s+thoughts|"
          r"show\s+your\s+thoughts)\b", _fixed("/cot")),
    _rule(r"^(?:inspect\s+state|debug\s+state|debug\s+info|inspect\s+the\s+runtime)\b",
          _fixed("/debug")),
    _rule(r"^file\s+policy\b", _fixed("/filepolicy")),

    # --- file operations (require the word "file" or a path with an extension) ---
    _rule(r"^(?:verify|check)\s+(?:the\s+)?generated\s+artifact\s+pack\s+"
          r"(?P<arg>\S+)\s*[?!.]*$", _with_arg("/artifact_verify")),
    _rule(r"^(?:ground|validate)\s+(?:the\s+)?artifact\s+(?P<arg>\S+)\s*[?!.]*$",
          _with_arg("/artifact_ground")),
    _rule(r"^search\s+(?:the\s+)?files?\s*[?!.]*$", _fixed("/search")),
    _rule(r"^(?:find|list|search)\s+files?\b(?:\s+(?:matching|named|like)?\s*(?P<arg>.+))?",
          lambda m: ("/files %s" % (m.group("arg") or "")).strip()),
    _rule(r"^(?:read|open|show\s+me)\s+(?:the\s+)?file\s+(?P<arg>\S+)", _with_arg("/read")),
    _rule(r"^read\s+(?P<arg>\S+\.\w+)\s*$", _with_arg("/read")),
    _rule(r"^append\s+to\s+(?:the\s+)?file\s+(?P<arg>\S+(?:\s+.+)?)$", _append_action),
    _rule(r"^append\s+to\s+(?P<arg>\S+\.\w+(?:\s+.+)?)$", _append_action),
    _rule(r"^(?:write|save)\s+(?:to\s+)?file\s+(?P<arg>.+)$", _with_arg("/write")),
    _rule(r"^edit\s+file\s+(?P<arg>.+)$", _with_arg("/edit")),
    _rule(r"^delete\s+(?:the\s+)?file\s+(?P<arg>\S+)", _with_arg("/delete")),

    # --- todos ---
    _rule(r"^(?:show|list)\s+(?:me\s+)?(?:my\s+)?(?:todos?|tasks|task\s+list)\b"
          r"(?:\s+(?P<arg>.+))?",
          lambda m: ("/todo %s" % (m.group("arg") or "")).strip()),
    _rule(r"^(?:what(?:'s| is)\s+(?:on\s+)?(?:my\s+)?(?:todo|task)\s+list)\s*[?!.]*$",
          _fixed("/todo")),
    _rule(r"^(?:please\s+)?(?:add|create)\s+(?:a\s+)?(?:new\s+)?(?:todo|to-do)\s*(?:to|:)\s+"
          r"(?P<arg>\S.+?)\s*[.!]?$", _todo_add_action),
    _rule(r"^(?:please\s+)?(?:add|create)\s+(?:a\s+)?(?:new\s+)?task\s*(?:to|:)\s+"
          r"(?P<arg>\S.+?)\s*[.!]?$", _todo_add_action),
    _rule(r"^(?:please\s+)?(?:add|create)\s+(?:a\s+)?(?:new\s+)?(?:todo|to-do)\s+"
          r"(?P<arg>(?!list\b|app\b|item\b|component\b|widget\b)\S.+?)\s*[.!]?$",
          _todo_add_action),

    # --- repository inspection (read-only) ---
    # These map git-familiar phrasing onto the read-only repo_* tools. The
    # mutating git commands (/git_commit, /git_checkout, ...) are deliberately
    # NOT given natural forms here: they stay reachable only by naming them,
    # under the catalog's adjacency rule for risky commands. Every pattern is
    # a complete turn (resolve() uses fullmatch), so "git status and then
    # push" or a quoted "git status" from a web page falls through to the
    # ordinary chat/work path instead of dispatching.
    _rule(r"^(?:show\s+(?:me\s+)?(?:the\s+)?|what(?:'s|\s+is)\s+(?:the\s+)?)?"
          r"(?:git|repo|repository)\s+status\s*[?!.]*$", _fixed("/repo_status")),
    _rule(r"^is\s+the\s+(?:working\s+)?tree\s+clean\s*[?!.]*$", _fixed("/repo_status")),
    _rule(r"^(?:git\s+log|(?:show|list)\s+(?:me\s+)?(?:the\s+)?"
          r"(?:recent|last|latest)\s+commits?|"
          r"what\s+are\s+the\s+(?:recent|latest)\s+commits?)\s*[?!.]*$",
          _fixed("/repo_log")),
    _rule(r"^(?:git\s+diff|show\s+(?:me\s+)?(?:the\s+)?diff|"
          r"show\s+(?:me\s+)?(?:the\s+)?unstaged\s+changes)\s*[?!.]*$",
          _fixed("/repo_diff")),
    # ``repo_diff`` only renders the unstaged patch.  A request for all
    # uncommitted/pending work must include staged and untracked state too, so
    # choose the complete, non-executing repository status instead.
    _rule(r"^show\s+(?:me\s+)?(?:the\s+)?(?:uncommitted|pending)\s+"
          r"changes\s*[?!.]*$", _fixed("/repo_status")),

    # --- health / diagnostics (read-only) ---
    # "run a health check on the production database" carries a target and is
    # real work; only the bare, whole-turn self-check forms resolve.
    _rule(r"^(?:run\s+)?(?:a\s+)?(?:health[\s-]?check|self[\s-]?check|"
          r"diagnostics)\s*[?!.]*$", _fixed("/diagnostics")),
    _rule(r"^are\s+you\s+healthy\s*[?!.]*$", _fixed("/diagnostics")),

    # Test discovery remains explicit.  Its framework probes can import a
    # checkout's pytest modules/plugins or invoke project tooling, so it is
    # execution-capable despite a "collect"-style name.

    # --- run ---
    _rule(r"^(?:(?:please|can\s+you|could\s+you)\s+)?run"
          r"(?:\s+(?:it|that|this|(?:the|my|that|this)\s+(?:code|script|program)))?"
          r"\s+in\s+(?:a\s+)?(?:new\s+)?(?:window|console)\s*[?!.]*$",
          _fixed("/runwindow")),
    _rule(r"^run\s+the\s+project\b", _fixed("/runproject")),

    # --- generation ---
    _rule(r"^(?:create|make|start|scaffold|generate)\s+(?:a\s+|an\s+)?(?:new\s+)?"
          r"(?P<kind>[\w+#.-]+)\s+(?:console\s+)?project"
          r"(?:\s+(?:named|called)\s+(?P<name>[\w.-]+))?\s*$",
          _scaffold_action),
    _rule(r"^(?:generate|make|create|build)\s+a\s+game\b(?:\s+(?P<arg>.+))?",
          lambda m: ("/game %s" % (m.group("arg") or "")).strip()),
    _rule(r"^(?:game\s+)?(?:forge|reference\s+suite|game\s+suite)\b(?:\s+(?P<arg>.+))?",
          lambda m: ("/forge %s" % (m.group("arg") or "")).strip()),
    _rule(r"^(?:generate|make|create)\s+(?:an?\s+)?(?:asset|artifact|image)\b"
          r"(?:\s+(?P<arg>.+))?", lambda m: ("/asset %s" % (m.group("arg") or "")).strip()),

    # --- model / persona / thinking effort / sampling temperature ---
    _rule(r"^(?:switch\s+to|use|select|set)\s+(?:the\s+)?(?P<arg>(?!the\b|a\b)[\w.:-]+)\s+"
          r"(?:tier|model)\b", _with_arg("/model")),
    _rule(r"^(?:(?:please|can\s+you|could\s+you)\s+)?(?:set|switch|change)\s+"
          r"(?:the\s+|your\s+)?(?:persona|voice)\s+to\s+(?P<arg>[A-Za-z][A-Za-z0-9_-]{0,31})\s*[?!.]*$",
          _with_arg("/persona")),
    _rule(r"^(?:(?:please|can\s+you|could\s+you)\s+)?(?:switch\s+to|use)\s+(?:the\s+)?"
          r"(?P<arg>auto|off|default|coder|reviewer|teacher|architect|concise|creative|"
          r"security|tutor|mentor|debugger|brief|terse|compact|sec|secops|appsec|"
          r"writer|brainstorm|designer|systems)\s+(?:persona|mode|voice)\s*[?!.]*$",
          _with_arg("/persona")),
    _rule(r"^(?:(?:please|can\s+you|could\s+you)\s+)?(?:reset|clear)\s+"
          r"(?:the\s+|your\s+)?(?:persona|voice)(?:\s+to\s+auto)?\s*[?!.]*$",
          _fixed("/persona auto")),
    _rule(r"^(?:(?:please|can\s+you|could\s+you)\s+)?"
          r"(?:(?:show|what(?:'s|\s+is))\s+(?:the\s+|my\s+|your\s+)?(?:current\s+|active\s+)?persona|"
          r"(?:list|show)\s+(?:me\s+)?(?:the\s+|all\s+|available\s+)?personas)\s*[?!.]*$",
          _fixed("/persona")),
    _rule(r"^set\s+(?:the\s+)?model\s+to\s+(?P<arg>.+)$", _with_arg("/model")),
    _rule(r"^(?:(?:please|can\s+you|could\s+you)\s+)?(?:turn|switch)\s+"
          r"(?:extended\s+)?(?:thinking|reasoning)\s+(?P<arg>on|off)\s*[?!.]*$",
          _effort_action),
    _rule(r"^(?:(?:please|can\s+you|could\s+you)\s+)?(?P<arg>disable|enable)\s+"
          r"(?:extended\s+)?(?:thinking|reasoning)\s*[?!.]*$",
          _effort_action),
    _rule(r"^(?:(?:please|can\s+you|could\s+you)\s+)?(?:set|change|use)\s+"
          r"(?:the\s+|your\s+)?(?:(?:reasoning|thinking)\s+)?effort\s+(?:to\s+)?"
          r"(?P<arg>auto|default|off|none|minimal|low|medium|high|xhigh|max)\s*[?!.]*$",
          _effort_action),
    _rule(r"^(?:(?:please|can\s+you|could\s+you)\s+)?(?:set|change)\s+"
          r"(?:the\s+|your\s+)?(?:thinking|reasoning)(?:\s+level)?\s+to\s+"
          r"(?P<arg>auto|default|off|none|minimal|low|medium|high|xhigh|max)\s*[?!.]*$",
          _effort_action),
    _rule(r"^(?:(?:please|can\s+you|could\s+you)\s+)?(?:reset|clear)\s+"
          r"(?:the\s+|your\s+)?(?:(?:reasoning|thinking)\s+)?effort(?:\s+to\s+auto)?\s*[?!.]*$",
          _fixed("/effort auto")),
    _rule(r"^(?:(?:please|can\s+you|could\s+you)\s+)?(?:show|what(?:'s|\s+is))\s+"
          r"(?:the\s+|my\s+|your\s+)?(?:current\s+)?(?:reasoning|thinking)\s+effort\s*[?!.]*$",
          _fixed("/effort")),
    _rule(r"^(?:(?:please|can\s+you|could\s+you)\s+)?(?:set|change)\s+"
          r"(?:the\s+|my\s+|your\s+)?(?:sampling\s+|model\s+)?temp(?:erature)?\s+to\s+"
          r"(?P<arg>auto|default|\d+(?:\.\d+)?)\s*[?!.]*$",
          _temp_action),
    _rule(r"^(?:(?:please|can\s+you|could\s+you)\s+)?(?:reset|clear)\s+"
          r"(?:the\s+|my\s+|your\s+)?(?:sampling\s+|model\s+)?temp(?:erature)?"
          r"(?:\s+to\s+auto)?\s*[?!.]*$",
          _fixed("/temp auto")),
    _rule(r"^(?:(?:please|can\s+you|could\s+you)\s+)?(?:show|what(?:'s|\s+is))\s+"
          r"(?:the\s+|my\s+|your\s+)?(?:current\s+)?(?:sampling|model)\s+temp(?:erature)?\s*[?!.]*$",
          _fixed("/temp")),
    _rule(r"^(?:(?:please|can\s+you|could\s+you)\s+)?(?:set|change)\s+"
          r"(?:the\s+|my\s+|your\s+)?(?:sampling\s+|model\s+)?top[\s-]?k\s+to\s+"
          r"(?P<arg>auto|default|\d+)\s*[?!.]*$",
          _topk_action),
    _rule(r"^(?:(?:please|can\s+you|could\s+you)\s+)?(?:reset|clear)\s+"
          r"(?:the\s+|my\s+|your\s+)?(?:sampling\s+|model\s+)?top[\s-]?k"
          r"(?:\s+to\s+auto)?\s*[?!.]*$",
          _fixed("/topk auto")),
    _rule(r"^(?:(?:please|can\s+you|could\s+you)\s+)?(?:show|what(?:'s|\s+is))\s+"
          r"(?:the\s+|my\s+|your\s+)?(?:current\s+)?(?:sampling\s+|model\s+)?top[\s-]?k\s*[?!.]*$",
          _fixed("/topk")),

    # --- capability / self-report discovery (read-only) ---
    #
    # "What am I talking to, and how is it doing" -- the questions people
    # actually open a session with. Each target is catalogued ``safe``: it
    # reads runtime state and returns text, and none of them writes a file,
    # runs a command, or reaches the network. Their mutating neighbours are
    # deliberately absent: ``/update_system_profile`` rewrites the standing
    # instructions and ``/runtime_policy_update`` rewrites model mappings, so
    # neither has a phrase rule. The catalog fallback can still reach them:
    # ``/runtime_policy_update`` (``dangerous``) only under the adjacency rule
    # for ``_RISKY`` commands; ``/update_system_profile`` is graded ``ask``, so
    # a loose turn can resolve to it and the permission prompt gates it.
    #
    # Every pattern is a complete turn (``resolve`` uses ``fullmatch``) and
    # captures no prose, so "what tools do you have for editing images and can
    # you use one on logo.png" is work and falls through untouched, and a
    # quoted "list your tools" copied out of a page never dispatches.
    #
    # This block sits last among the hand-written rules on purpose: an earlier
    # rule that already claims a phrase keeps it, so nothing above moves. What
    # does move is the *generic* reading of two turns -- "show me your tools"
    # and "show me the tools" used to fall through to the catalog and land on
    # ``/activity`` (recent tool activity) when they are asking for the tool
    # list. An anchored rule is the right place to settle that.
    _rule(r"^(?:what|which)\s+tools?\s+do\s+you\s+have\s*[?!.]*$",
          _fixed("/tool_manifest")),
    _rule(r"^(?:show|list)\s+(?:me\s+)?(?:your\s+|the\s+)?tools\s*[?!.]*$",
          _fixed("/tool_manifest")),
    _rule(r"^(?:show|check|inspect)\s+(?:the\s+)?(?:NPU|neural\s+processing\s+unit)"
          r"(?:\s+status)?\s*[?!.]*$", _fixed("/npu_status")),
    _rule(r"^(?:show|list|inspect)\s+(?:the\s+)?workspace\s+inventory\s*[?!.]*$",
          _fixed("/inventory")),
    _rule(r"^(?:show|list|inspect)\s+(?:the\s+)?workspace\s+tree\s*[?!.]*$",
          _fixed("/tree")),

    # Read-only tools with a required path/query argument.  These are exact
    # whole-turn forms so a larger request still belongs to the normal agent
    # path.  Keep the captured value to one contiguous token: it preserves
    # guarded path prefixes while avoiding a free-form prompt becoming a tool
    # argument by accident.
    _rule(r"^(?:inspect|check|scan)\s+(?:the\s+)?artifact\s+risk"
          r"(?:\s+(?:at|in))?\s+(?P<arg>\S+?)[?!.]*$",
          _with_arg("/artifact_risk_inspect")),
    _rule(r"^(?:verify|check)\s+(?:the\s+)?artifact\s+file"
          r"(?:\s+(?:integrity|signature|manifest))?\s+(?P<arg>\S+)\s*[?!.]*$",
          _with_arg("/verify_artifact")),
    _rule(r"^(?:probe|check)\s+(?:the\s+)?local\s+service\s+"
          r"(?P<arg>https?://(?:localhost|127\.0\.0\.1|\[::1\])"
          r":\d{1,5}(?:[/?#]\S*)?)\s*[?!.]*$",
          _with_arg("/local_service_probe")),
    _rule(r"^(?:inspect|check)\s+(?:the\s+)?process\s+(?P<arg>\d+)"
          r"\s+memory\s+risk\s*[?!.]*$",
          _with_arg("/process_memory_risk_inspect")),
    _rule(r"^(?:inspect|check|show)\s+(?:the\s+)?image\s+(?P<arg>\S+)\s*[?!.]*$",
          _with_arg("/image_inspect")),
    _rule(r"^(?:inspect|preview|show)\s+(?:the\s+)?data\s+(?P<arg>\S+)\s*[?!.]*$",
          _with_arg("/data_inspect")),
    _rule(r"^(?:inspect|list|show)\s+(?:the\s+)?archive\s+(?P<arg>\S+)\s*[?!.]*$",
          _with_arg("/archive_list")),
    _rule(r"^(?:inspect|check|show)\s+(?:the\s+)?log\s+(?P<arg>\S+)\s*[?!.]*$",
          _with_arg("/log_inspect")),
    _rule(r"^(?:show|get|check)\s+(?:the\s+)?file\s+(?:digest|hash)\s+(?P<arg>\S+)\s*[?!.]*$",
          _with_arg("/file_digest")),
    _rule(r"^(?:show|get|check)\s+(?:the\s+)?directory\s+(?:digest|hash)\s+(?P<arg>\S+)\s*[?!.]*$",
          _with_arg("/directory_digest")),
    _rule(r"^(?:discover|find|list)\s+(?:the\s+)?tests\s+(?:in|under|at)\s+(?P<arg>\S+)\s*[?!.]*$",
          _with_arg("/test_discover")),
    _rule(r"^(?:search|find)\s+(?:the\s+)?web\s+(?:for\s+)?(?P<arg>.+?)\s*[?!.]*$",
          _web_search_action),
    _rule(r"^(?:fetch|open|read)\s+(?:the\s+)?url\s+(?P<arg>\S+)\s*[?!.]*$",
          _with_arg("/web_fetch")),
    _rule(r"^(?:show|inspect|explain)\s+(?:the\s+)?policy\s+(?:for\s+)?(?P<arg>[A-Za-z][A-Za-z0-9_.:-]{0,127})\s*[?!.]*$",
          _with_arg("/policy_explain")),
    _rule(r"^(?:show|inspect)\s+(?:the\s+)?task\s+ledger\s+(?P<arg>[A-Za-z0-9_-]+)\s*[?!.]*$",
          _with_arg("/task_ledger")),
    _rule(r"^(?:show|inspect)\s+(?:the\s+)?task\s+(?P<arg>(?!progress\b|list\b|ledger\b|plan\b|status\b)[A-Za-z0-9_-]+)\s*[?!.]*$",
          _with_arg("/task_show")),
    _rule(r"^(?:show|inspect)\s+(?:the\s+)?checklist\s+(?P<arg>[A-Za-z0-9_-]+)\s*[?!.]*$",
          _with_arg("/checklist_show")),
    _rule(r"^(?:show|inspect)\s+(?:the\s+)?evaluation\s+history\s*[?!.]*$",
          _fixed("/evaluation_history_status")),

    # The local-model report, not the model *switch*: "/model <tier>" keeps
    # its own rules above and stays the way to change anything.
    _rule(r"^(?:what|which)\s+models?\s+(?:are\s+you\s+|is\s+|are\s+)?"
          r"(?:running|loaded)\s*[?!.]*$", _fixed("/status")),
    _rule(r"^model\s+status\s*[?!.]*$", _fixed("/status")),

    _rule(r"^how\s+(?:reliable|accurate|well[\s-]?calibrated)\s+are\s+you"
          r"\s*[?!.]*$", _fixed("/calibration_status")),
    _rule(r"^(?:show|list)\s+(?:me\s+)?(?:your\s+|the\s+)?calibration"
          r"(?:\s+status)?\s*[?!.]*$", _fixed("/calibration_status")),

    _rule(r"^(?:(?:show|list)\s+(?:me\s+)?(?:your\s+|the\s+)?)?learning\s+"
          r"health(?:\s+status)?\s*[?!.]*$", _fixed("/learning_health_status")),
    _rule(r"^how\s+(?:is|are)\s+(?:your\s+)?learning\s+(?:going|doing)"
          r"\s*[?!.]*$", _fixed("/learning_health_status")),

    _rule(r"^(?:show\s+(?:me\s+)?(?:the\s+)?)?mcp\s+(?:runtime\s+)?status"
          r"\s*[?!.]*$", _fixed("/mcp_runtime_status")),

    # Reading the standing instructions. Editing them is /update_system_profile
    # and is never reached from here -- "update your standing instructions to
    # prefer tabs" matches nothing below.
    _rule(r"^(?:show|list)\s+(?:me\s+)?(?:your\s+|the\s+)?"
          r"(?:standing\s+instructions|system\s+profile)\s*[?!.]*$",
          _fixed("/system_profile_text")),
    _rule(r"^what(?:'s|\s+is|\s+are)\s+(?:your\s+|the\s+)?"
          r"(?:standing\s+instructions|system\s+profile)\s*[?!.]*$",
          _fixed("/system_profile_text")),

    # --- help ---
    # Per-command help. The bare-name form needs a help preposition ("help
    # with the todo command"), so prose such as "help me with my homework"
    # never fits -- the pattern is a complete turn and "my homework" is not
    # one command token. The explain/usage forms require the explicit slash
    # so "explain the parser" stays a real question.
    _rule(r"^(?:show\s+)?help\s+(?:for|on|with|about)\s+(?:the\s+)?"
          r"(?P<arg>/?[A-Za-z][A-Za-z0-9_-]*)(?:\s+command)?\s*[?!.]*$",
          _with_arg("/help")),
    _rule(r"^(?:what\s+does|explain)\s+(?:the\s+)?(?P<arg>/[A-Za-z][A-Za-z0-9_-]*)"
          r"(?:\s+command)?(?:\s+do)?\s*[?!.]*$", _with_arg("/help")),
    _rule(r"^how\s+do\s+i\s+use\s+(?P<arg>/[A-Za-z][A-Za-z0-9_-]*)\s*[?!.]*$",
          _with_arg("/help")),
    _rule(r"^(?:help|what\s+can\s+you\s+do|show\s+help)\b\s*[?!.]*$", _fixed("/help")),
]


# --- generic catalog fallback ---------------------------------------------
#
# The hand-written rules above cover ~40 commands; the catalog exposes 265.
# Rather than hand-write 225 more patterns (which would rot the moment a tool
# is added), the rest are matched generically against their own names, aliases
# and summaries. Everything below exists to keep that from firing on prose.
#
# A turn has to clear four independent gates to resolve generically:
#
# 1. OPENING. It must start with an imperative/request verb ("scan for
#    secrets") or name a multi-word command outright ("what's my task
#    progress" contains "task progress"). A question or a statement that does
#    neither is left alone, which is what keeps "how do I cache a parse
#    result" and "the build is broken, any idea why" out.
# 2. NAME. Every token of the command's name (or of one alias) must be
#    present, so a single word shared with a summary can never elect a
#    command. Summary words only break ties and, in the narrow second stage,
#    stand in for a partly-named command ("scan for leaked api keys").
# 3. COVERAGE. Every remaining content word in the turn must be accounted for
#    by that command's name or summary. This is what distinguishes "read the
#    file notes.txt" (a command) from "read the file notes.txt and summarize
#    it" (work): the leftover words prove the turn is asking for more than the
#    command does. One trailing leftover is allowed as an argument, and only
#    for a multi-word name that was matched in full.
# 4. UNIQUENESS. If two commands score identically the turn is ambiguous and
#    resolves to nothing, rather than to whichever happened to sort first.
#
# Mutation and dangerous commands additionally have to be named -- their name
# tokens must appear adjacent in the turn -- and can never be reached from the
# summary-only stage. "delete task abc" names /task_delete; "clean up" names
# nothing.

_WORD = re.compile(r"[A-Za-z0-9]+")  # the catalog stage reads ASCII words only

# The three vocabularies are written as plain prose here and normalized into
# _STOPWORDS / _OPENERS / _POLITE below, once _norm_token exists: they have to
# live in the same token space as the turn or "status" never finds itself.

_RAW_STOPWORDS = """
a an the this that these those my your our their his her
is are was were be been being am do does did done doing has have had
to for of in on at by with from about into onto over under out up off
and or but not no nor so then than if when while as at
please just let lets us me i you we they it he she
all any some every each other another there here now again really very
what whats which who whom whose how why where whether
s t m d re ve ll
"""

# An explicit imperative/request opening. Deliberately excludes the verbs that
# introduce work rather than a command -- fix, write, implement, refactor,
# explain, reset -- because those open real requests ("fix the failing API
# tests", "reset the session token when it expires") far more often than they
# open a command.
_RAW_OPENERS = """
run rerun execute launch start stop restart pause resume retry cancel kill
show display print tell list ls dump export
check inspect audit review verify validate diagnose
scan search find locate grep look
get fetch pull read open view load
create make generate build compile scaffold add
delete remove drop clear
format lint typecheck test benchmark profile
commit diff compare status count measure
update set switch enable disable
"""

# Dropped from the front before looking for an opener, so "can you list the
# workflows" is still an imperative opening.
_RAW_POLITE = """
please can could would will you i we want need to like d lets let us
hey ok okay kindly pls go ahead and now just
"""

_MAX_POLITE_PREFIX = 4

# A summary word is "distinctive" only if few other commands use it, which is
# what stops "file", "run" or "code" from electing a command on their own.
_MAX_DISTINCTIVE_DF = 3

# "execution" runs host code (builds, tests, scripts), so it gets the same
# naming, adjacency and read-verb guards as file-changing commands.
_RISKY = frozenset({"mutation", "execution", "dangerous"})

# A one-word command name is weaker evidence than a compound name.  Permit it
# generically only when the catalog summary says that the command reports or
# inspects state.  This reaches useful native forms such as "show the agents"
# without turning "show the exit" or "show the strict" into lifecycle actions.
_SINGLE_WORD_READ_MARKERS = frozenset("""
audit check describe display find ground health inspect list measure preview
read report review scan search show status summarize forecast
""".split())

_ARG_FILLERS = frozenset("for in at on named called path file".split())

# Verbs that ask to be shown something. Naming a command is normally enough to
# reach it even when it mutates, but a read verb contradicts that: "list the
# git branches" names /git_branch, which CREATES one. When the opening verb
# asks to look and the command would change something, the turn is asking for
# a different thing than it named, so route nothing.
_READ_VERBS = frozenset("""
show display print tell list ls view read open get fetch pull
inspect review audit check count measure status
compare diff describe
""".split())

_INDEX_CACHE = {"key": None, "entries": ()}


_ES_STEMS = ("s", "x", "z", "ch", "sh")


def _norm_token(token):
    """Fold a trivial plural so "secrets" matches ``secret_scan``.

    The ``-es`` case matters more than it looks: without it "list processes"
    never reaches ``/process_list``.
    """
    if len(token) > 4 and token.endswith("es"):
        stem = token[:-2]
        if stem.endswith(_ES_STEMS):
            return stem
    if len(token) > 3 and token.endswith("s") and not token.endswith("ss"):
        return token[:-1]
    return token


def _tokenize(text):
    return [_norm_token(t.lower()) for t in _WORD.findall(str(text or ""))]


def _word_set(raw):
    """The vocabularies live in the same normalized space as the turn.

    Without this a bare "status" tokenizes to "statu" and then fails to find
    itself in the opener list.
    """
    return frozenset(_norm_token(word) for word in raw.split())


_STOPWORDS = _word_set(_RAW_STOPWORDS)
_OPENERS = _word_set(_RAW_OPENERS)
_POLITE = _word_set(_RAW_POLITE)


def _index():
    """Per-command token sets, rebuilt when the catalog itself changes.

    ``command_catalog.catalog()`` is memoised and returns a new tuple after a
    live reload adds tools, so identity on that tuple is the cache key.
    """
    try:
        commands = command_catalog.catalog()
    except Exception:  # a half-initialised server must not break plain chat
        return ()
    if _INDEX_CACHE["key"] is commands:
        return _INDEX_CACHE["entries"]

    rows = []
    frequency = {}
    for command in commands:
        variants = []
        for name in command.all_names:
            tokens = tuple(_tokenize(name))
            if tokens and tokens not in variants:
                variants.append(tokens)
        summary = frozenset(
            t for t in _tokenize(command.summary) if t not in _STOPWORDS
        )
        for token in summary:
            frequency[token] = frequency.get(token, 0) + 1
        rows.append({"command": command, "variants": tuple(variants),
                     "summary": summary})
    for row in rows:
        row["distinctive"] = frozenset(
            t for t in row["summary"]
            if len(t) >= 3 and frequency.get(t, 0) <= _MAX_DISTINCTIVE_DF
        )
    entries = tuple(rows)
    _INDEX_CACHE["key"] = commands
    _INDEX_CACHE["entries"] = entries
    return entries


def _opening(tokens):
    """(imperative the turn opens with, tokens from that verb on).

    The politeness a request is wrapped in is dropped rather than ignored:
    "can you list the workflows" has to reduce to "list the workflows" or the
    coverage check counts "can" as an unexplained word and refuses the turn.
    """
    for index, token in enumerate(tokens[:_MAX_POLITE_PREFIX + 1]):
        if token in _OPENERS:
            return token, tokens[index:]
        if token not in _POLITE:
            return None, tokens
    return None, tokens


def _names_a_command(tokens, entries):
    """True when a multi-word command name appears verbatim in the turn.

    Only multi-word names count. A one-word name ("/build", "/status",
    "/loop") is an ordinary English word, and letting one open the gate would
    hand every sentence mentioning a build to the router.
    """
    for entry in entries:
        for variant in entry["variants"]:
            width = len(variant)
            if width < 2:
                continue
            for start in range(len(tokens) - width + 1):
                if tuple(tokens[start:start + width]) == variant:
                    return True
    return False


def _adjacent(tokens, variant):
    """The name's tokens sit together, allowing one filler word inside."""
    wanted = set(variant)
    for width in (len(variant), len(variant) + 1):
        for start in range(max(0, len(tokens) - width + 1)):
            if wanted <= set(tokens[start:start + width]):
                return True
    return False


def _in_order(tokens, variant):
    """The name's tokens appear in the turn contiguously and in their own order."""
    width = len(variant)
    return any(tuple(tokens[start:start + width]) == tuple(variant)
               for start in range(max(0, len(tokens) - width + 1)))


def _score(entry, present, content_set, tokens=()):
    """(stage, strength) for one command, or None when it is not a candidate.

    Stage 2 is a full name match -- every word of the command's name (or an
    alias) is in the turn. Stage 1 is the narrow summary fallback: part of the
    name plus two or more distinctive summary words, which is what lets "scan
    for leaked api keys" find ``/secret_scan``.

    Two commands can share a name's tokens in a different order
    (``ground_artifact`` and ``artifact_ground`` are different tools). A full
    match ranks the name spoken in its own order above the permutation, so
    "ground artifact" runs ``/ground_artifact`` and never its namesake;
    summary words only break the tie after that.
    """
    full = 0
    partial = 0
    matched = ()
    ordered = 0
    for variant in entry["variants"]:
        hits = sum(1 for token in variant if token in present)
        partial = max(partial, hits)
        if hits == len(variant):
            in_order = 1 if _in_order(tokens, variant) else 0
            if (len(variant), in_order) > (full, ordered):
                full, ordered, matched = len(variant), in_order, variant
    summary_hits = len(content_set & entry["summary"])
    if full:
        return 2, (full, ordered, summary_hits), matched
    if partial and entry["command"].risk not in _RISKY:
        distinctive = len(content_set & entry["distinctive"])
        if distinctive >= 2:
            return 1, (distinctive, summary_hits), ()
    return None


def _bare_noarg_is_safe_read(command) -> bool:
    """True when bare ``command.name`` (no args) narrows to safe/ask read stand-ins."""
    if any(p.required for p in command.params):
        return False
    try:
        return bool(command_catalog.bare_noarg_is_safe_read(command.name))
    except Exception:
        return False


def _single_word_readable(command):
    """Whether a one-word command can safely be inferred from a read request."""
    if command.risk not in ("safe", "ask") and not _bare_noarg_is_safe_read(command):
        return False
    if command.name.lstrip("/") in {"clear", "exit", "new", "resume", "strict", "trace"}:
        return False
    summary = set(_tokenize(command.summary))
    return bool(summary & _SINGLE_WORD_READ_MARKERS)


def _canonical_single_name_present(value, command):
    """Prefer a canonical plural over a singular alias when they tie."""
    name = command.name.lstrip("/")
    if len(_tokenize(name)) != 1:
        return False
    return name.lower() in [t.lower() for t in _WORD.findall(str(value))]


def _single_word_argument(value, matched):
    """Return one contiguous argument following a one-word command name.

    The generic resolver deliberately accepts only one raw token.  This keeps
    free-form prompts and extra work in the normal agent path, while retaining
    useful forms such as ``get weather in Chicago`` and
    ``inspect artifactcheck report.json``.  Dots, slashes, and hyphens remain
    part of a path-like token even though the coverage tokenizer splits them.
    """
    wanted = _norm_token(str(matched[0]))
    token_re = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/\\-]*")
    for token in token_re.finditer(str(value)):
        if _norm_token(token.group(0).lower()) != wanted:
            continue
        suffix = str(value)[token.end():].strip()
        while suffix:
            parts = suffix.split(None, 1)
            if _norm_token(parts[0].lower()) not in _ARG_FILLERS:
                break
            suffix = parts[1].strip() if len(parts) == 2 else ""
        if not suffix:
            return None
        argument = re.fullmatch(
            r"(?:~[\\/]|\.{1,2}[\\/]|[A-Za-z]:[\\/]|[\\/])?"
            r"[A-Za-z0-9_.:/\\-]+",
            suffix,
        )
        if not argument or argument.group(0).lower() in {"and", "then"}:
            return None
        return argument.group(0)
    return None


# Punctuation that may wrap the trailing argument without being part of it:
# the end of a sentence, quotes and brackets ("delete task abc?").
_ARGUMENT_EDGES = "?!,;:\"'`()[]{}<>"


def _unreadable_by_catalog(value):
    """True when the turn holds a letter, digit, mark or invisible character
    outside ASCII.

    The catalog stage reads ASCII words and skips everything else. Skipping
    punctuation, symbols and spaces loses nothing, but skipping a letter
    changes the words: "delete task caf\u00e9" would name the task "caf".
    Such a turn is refused here and stays reachable through the hand-written
    rules and chat.
    """
    if value.isascii():
        return False
    return any(ord(ch) > 127 and unicodedata.category(ch)[0] not in "PSZ"
               for ch in value)


def _typed_last_word(value):
    """The last whitespace-delimited word of the turn, without edge punctuation."""
    words = str(value).split()
    return words[-1].strip(_ARGUMENT_EDGES) if words else ""


def _note(trace, reason, **extra):
    """Record why the catalog stage stopped, when a trace dict was passed."""
    if trace is not None:
        trace["reason"] = reason
        trace.update(extra)


def _catalog_match(value, trace=None):
    """Resolve `value` against the whole command catalog, or return None.

    Conservative by construction: see the gate list at the top of this
    section. Returning None is always the safe answer -- the caller falls
    through to normal chat, which can still run the command itself.

    ``trace``, when given, is a dict this function fills with the refusal
    reason (or the match) for ``explain``. It never changes what resolves.
    """
    if _unreadable_by_catalog(str(value)):
        _note(trace, "non-ascii-text")
        return None
    entries = _index()
    if not entries:
        _note(trace, "catalog-unavailable")
        return None
    tokens = _tokenize(value)
    if not tokens:
        _note(trace, "no-words")
        return None
    lead, body = _opening(tokens)
    if lead is None and not _names_a_command(tokens, entries):
        _note(trace, "no-imperative-opening")
        return None

    content = [t for t in body if t not in _STOPWORDS]
    if not content:
        _note(trace, "no-content")
        return None
    present = set(body)
    content_set = set(content)

    ranked = []
    for entry in entries:
        scored = _score(entry, present, content_set, body)
        if scored:
            ranked.append((scored[0], scored[1], entry, scored[2]))
    if not ranked:
        _note(trace, "no-candidate")
        return None

    # If the first content word is itself a required one-word command, treat
    # later command-looking words as arguments.  Without this, "inspect
    # artifactcheck report.json" can elect /report because "report" also
    # appears in the path, even though artifactcheck is the explicit target.
    target_content = [t for t in content if t != lead]
    first_named = [
        rank for rank in ranked
        if rank[0] == 2 and len(rank[3]) == 1
        and rank[3][0] == (target_content[0] if target_content else None)
    ]
    first_required = [
        rank for rank in first_named
        if any(param.required for param in rank[2]["command"].params)
    ]
    if len(first_named) == 1 and first_required:
        finalists = first_required
    else:
        top = max(rank[:2] for rank in ranked)
        finalists = [rank for rank in ranked if rank[:2] == top]
    if len(finalists) != 1:
        # Plural folding intentionally makes "agents" match the /agent alias
        # as well as /agents. When only one finalist owns the exact canonical
        # spelling, retain that useful distinction; genuine ties still refuse.
        canonical = [
            rank for rank in finalists
            if _canonical_single_name_present(value, rank[2]["command"])
        ]
        if len(canonical) != 1:
            # A tie means the turn does not pick a command out; guessing here
            # is exactly the failure this fallback must not have.
            _note(
                trace, "ambiguous",
                candidates=sorted(rank[2]["command"].name for rank in finalists),
            )
            return None
        finalists = canonical
    stage, _strength, entry, matched = finalists[0]
    command = entry["command"]

    # Single-word names need an extra semantic guard: unlike ``task progress``
    # or ``repo status``, a bare word is common prose.  Read-style catalog
    # summaries are strong enough for exact requests, and a required one-token
    # parameter is accepted only when it follows the named command directly.
    if stage == 2 and len(matched) == 1:
        if (lead not in _READ_VERBS or lead == "check"
                or not _single_word_readable(command)):
            _note(trace, "single-word-name-refused", command=command.name)
            return None
        required = [p for p in command.params if p.required]
        if required:
            if len(required) != 1:
                _note(trace, "single-word-name-refused", command=command.name)
                return None
            argument = _single_word_argument(value, matched)
            if argument is None:
                _note(trace, "single-word-name-refused", command=command.name)
                return None
            _note(trace, "matched", command=command.name)
            return "%s %s" % (command.name, argument)

    if command.risk in _RISKY and (stage != 2 or not _adjacent(tokens, matched)):
        # Destructive and file-changing commands are never inferred from a
        # loose match; the turn has to name them.
        _note(trace, "risky-not-named", command=command.name)
        return None
    bare_safe = (
        stage == 2
        and len(matched) == 1
        and not any(p.required for p in command.params)
        and _bare_noarg_is_safe_read(command)
    )
    if command.risk in _RISKY and lead in _READ_VERBS and not bare_safe:
        # Asked to be shown something, but the named command would change it.
        _note(trace, "read-verb-on-mutation", command=command.name)
        return None

    explained = set(entry["summary"])
    for variant in entry["variants"]:
        explained.update(variant)
    if lead and (len(matched) >= 2 or (stage == 2 and len(matched) == 1)):
        # The request verb frames the ask rather than adding content -- but
        # only once the turn has named a multi-word command. A one-word name
        # is weak evidence and has to account for the whole turn, verb
        # included, or "create a file" would resolve to /files.
        explained.add(lead)
    leftover = [t for t in content if t not in explained]
    if not leftover:
        _note(trace, "matched", command=command.name)
        return command.name
    required = any(p.required for p in command.params)
    if (len(leftover) == 1 and len(matched) >= 2 and required
            and leftover[0] == content[-1]):
        # One trailing word after a fully named multi-word command that wants
        # an argument is that argument ("delete task abc"). Anything more, a
        # bare one-word name, or a command that takes nothing, means the turn
        # is asking for more than the command does.
        # The argument is passed on exactly as typed or not at all: a word
        # the tokenizer had to trim to read ("task/abc", ".env") is refused.
        words = re.findall(r"[A-Za-z0-9][A-Za-z0-9_.\-]*", str(value))
        if (words and words[-1] == _typed_last_word(value)
                and _norm_token(words[-1].lower()) == leftover[0]):
            _note(trace, "matched", command=command.name)
            return "%s %s" % (command.name, words[-1])
    _note(trace, "unexplained-words", command=command.name, leftover=leftover)
    return None


def _resolve_value(value, trace):
    """The shared pipeline behind ``resolve`` and ``explain``.

    ``value`` is already whitespace-normalized, non-empty, and not a slash
    line. ``trace`` is None on the dispatch path (no bookkeeping) or a dict
    ``explain`` fills; it never changes what resolves.
    """
    # The tier-aware trio owns its argument extraction; reuse it so there is one
    # source of truth for "second opinion on X" / "which model for Y" / "improve
    # fn in file". Its arg is already in the slash form's shape.
    tier = intents.classify_command(value)
    if tier and tier.get("command") in _TIER_COMMANDS:
        if trace is not None:
            trace["source"] = "tier"
            trace["detail"] = {"command": tier["command"]}
        return ("/%s %s" % (tier["command"], tier["arg"])).strip()

    structured = _structured_catalog_match(value)
    if structured:
        if trace is not None:
            trace["source"] = "structured"
            trace["detail"] = {"command": structured.split()[0]}
        return structured.strip()

    for index, (pattern, action) in enumerate(_RULES):
        # A natural-language command must consume the whole turn. Prefix
        # matches turned prose such as "reset the session token when it
        # expires" into destructive lifecycle commands and silently discarded
        # everything after a file path.
        match = pattern.fullmatch(value)
        if match:
            result = action(match)
            if result:
                if trace is not None:
                    trace["source"] = "rule"
                    trace["detail"] = {
                        "index": index, "pattern": pattern.pattern,
                    }
                return result.strip()
            if trace is not None:
                # A rule claimed the shape but its action declined (a follow-on
                # clause, an unknown scaffold kind). resolve() keeps scanning,
                # so record it without stopping.
                trace.setdefault("declined_rules", []).append(index)

    # Nothing hand-written claimed the turn: fall back to the catalog so the
    # commands nobody wrote a pattern for are still reachable in plain
    # language. This runs last so the rules above keep their argument
    # extraction and their precedence.
    catalog_trace = {} if trace is not None else None
    generic = _catalog_match(value, catalog_trace)
    if trace is not None:
        if generic:
            trace["source"] = "catalog"
        trace["detail"] = catalog_trace
    return generic.strip() if generic else None


def _resolve_turn(value, trace):
    """``_resolve_value``, unless the turn holds a fold character.

    Such a character is ambiguous: Python's case folding takes it for an ASCII
    letter (U+212A for "k"), and the person may have typed it as data (a place
    name with a Turkish dotless i). The turn is resolved under both readings
    and accepted only when they give the same line, which then carries the
    characters as typed. So a fold character can sit in an argument but can
    never spell, or complete, a command keyword.
    """
    if not _command_text.has_fold_character(value):
        return _resolve_value(value, trace)
    refusal = {"reason": "fold-character"}
    as_data = _command_text.opaque_reading(value)
    data_trace = {} if trace is not None else None
    resolved = _resolve_value(as_data, data_trace) if as_data is not None else None
    if resolved is not None:
        resolved = _command_text.restore_fold_characters(resolved)
        as_letters = _resolve_value(_command_text.ascii_reading(value), None)
        if as_letters == _command_text.ascii_reading(resolved):
            if trace is not None:
                trace.update(data_trace)
            return resolved
    if trace is not None:
        trace["detail"] = refusal
    return None


def resolve(text):
    """Return a synthesized slash-command line for `text`, or None.

    None means "not a command" -- the caller should fall through to its normal
    natural-language handling. A returned string is a slash line the caller can
    dispatch exactly as if the user had typed it.
    """
    value = re.sub(r"\s+", " ", str(text or "")).strip()
    if not value or value.startswith("/"):
        return None
    return _resolve_turn(value, None)


def explain(text):
    """Report how ``resolve`` would treat ``text``, without dispatching it.

    Returns a dict::

        {"input": <normalized turn>,
         "resolved": <the slash line resolve() returns, or None>,
         "source": "empty" | "slash" | "tier" | "structured" | "rule"
                   | "catalog" | "none",
         "detail": {...}}

    ``detail`` carries the stage-specific evidence: the winning rule's index
    and pattern, or the catalog stage's refusal ``reason`` -- including the
    tied ``candidates`` for an ambiguous turn, and the ``leftover`` words that
    proved a turn was asking for more than a command does. ``declined_rules``
    lists hand-written rules that matched the shape but declined the turn.

    This is a diagnostic seam for tests, tracing, and "why didn't that run"
    answers. It is guaranteed to agree with ``resolve`` because both run
    ``_resolve_turn``; only the bookkeeping differs. A turn refused because a
    fold character's two readings disagree reports the ``fold-character``
    ``reason``.
    """
    value = re.sub(r"\s+", " ", str(text or "")).strip()
    report = {"input": value, "resolved": None, "source": "none", "detail": {}}
    if not value:
        report["source"] = "empty"
        return report
    if value.startswith("/"):
        report["source"] = "slash"
        return report
    trace = {}
    report["resolved"] = _resolve_turn(value, trace)
    report["source"] = trace.get("source", "none")
    report["detail"] = trace.get("detail", {})
    if "declined_rules" in trace:
        report["detail"] = dict(report["detail"])
        report["detail"]["declined_rules"] = trace["declined_rules"]
    return report
