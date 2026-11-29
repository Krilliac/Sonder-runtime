"""Guarded, bounded, stdlib-only JSON Schema validator for JSON, JSONL, and TOML files.

Validates a guarded ``.json``, ``.jsonl``/``.ndjson``, or ``.toml`` file against either
a guarded ``.json`` schema file (``schema_path``) or an inline JSON schema string
(``schema_json``).

Supports Draft-7 / Draft 2020-12 core keywords:
``type``, ``const``, ``enum``, ``required``, ``properties``, ``additionalProperties``,
``minProperties``, ``maxProperties``, ``items``, ``minItems``, ``maxItems``,
``uniqueItems``, ``minimum``, ``maximum``, ``exclusiveMinimum``, ``exclusiveMaximum``,
``multipleOf``, ``minLength``, ``maxLength``, ``pattern``, ``allOf``, ``anyOf``,
``oneOf``, ``not``, and local JSON-pointer ``$ref`` (``#/$defs/...`` /
``#/definitions/...``) with cycle detection and depth ceilings.

Security invariants:
- Both data and schema files pass ``file_ops.require_read_access``, reparse-point
  refusal, sensitive-directory refusal, and byte ceilings.
- External/HTTP ``$ref`` URIs are always refused (local fragment refs only).
- Regex ``pattern`` length is bounded and statically screened for ReDoS before
  any data file is resolved or read (inline schemas: before any filesystem
  access), so a hazardous schema is refused at static-check speed; every
  match runs in a killable child process (``regex_worker``) under a per-match
  wall-clock limit, one regex-time budget shared by every match of the
  ``validate_schema`` call (so many near-limit matches across records or
  array items cannot add up to an unbounded run) and a wall-clock ceiling on
  the whole matching phase (so sheer volume of cheap matches is bounded too);
  a match that outlives any of them fails validation with an error.
- Strings under an array ``items`` schema with a ``pattern`` are matched in
  batches (one worker round trip per up to 100 values -- the room left under
  ``MAX_ERRORS`` -- so a failing value cannot be run past where the item loop
  would have stopped, unless values add several errors each) under the same
  per-match limit, budget and wall ceiling; a batch that fails is raised by the
  next match that has no stored answer.
"""
from __future__ import annotations

import json
import logging
import math
from pathlib import Path
import re
import time
import tomllib
from typing import Any

import sonder_runtime.adapters.filesystem.file_ops as file_ops
from sonder_runtime.adapters.inspection.regex_lab import detect_redos_hazards
from sonder_runtime.adapters.inspection.regex_worker import (
    MAX_BATCH_CHARS,
    MAX_BATCH_TEXTS,
    RegexExecWorker,
    RegexTimeout,
    RegexWorkerError,
)


_LOG = logging.getLogger(__name__)

MAX_DATA_BYTES = 16 * 1024 * 1024
MAX_SCHEMA_BYTES = 2 * 1024 * 1024
MAX_DEPTH = 48
MAX_ERRORS = 100
MAX_PATTERN_CHARS = 512
MAX_PATTERN_INPUT_CHARS = 65_536
MAX_MEDIUM_PATTERN_INPUT_CHARS = 4_096
MAX_JSONL_RECORDS = 10_000
# Wall-clock limit for a single ``pattern`` match.
PATTERN_MATCH_TIMEOUT_SECONDS = 2.0
# Regex execution time shared by every ``pattern`` match of one
# ``validate_schema`` call, as timed by the worker around each request (the
# pipe round trip is not counted). Same figure as ``regex_lab``'s per-call
# budget. Benign patterns run in microseconds, so the largest JSONL file
# (10,000 records x 3 pattern fields) spends a few hundredths of a second of
# it; near-limit backtracking matches (0.1-2s each) spend it within a few
# records, so such a call does at most this much regex work (plus one
# round-trip allowance).
PATTERN_MATCH_BUDGET_SECONDS = 3.0
# Wall-clock ceiling on the matching phase of one call, counted from the first
# match. Bounds what the regex budget does not count -- one worker round trip
# (measured 0.05-0.3ms, load dependent) per match -- so an array of millions
# of short strings cannot run for many minutes. The largest JSONL file with 3
# pattern fields took 2.6-10s of it on a 12-core desktop under varying load:
# a 6x margin or more.
PATTERN_MATCH_WALL_SECONDS = 60.0
# Wait allowed per match beyond the regex budget left, for the round trip
# itself; without it a near-empty budget would time out a benign match.
_ROUND_TRIP_ALLOWANCE_SECONDS = 0.25


class SchemaValidateError(ValueError):
    """Stable rejection from bounded schema validation."""


class _PatternMatcher:
    """Runs ``pattern`` keyword matches for one ``validate_schema`` call.

    Ownership: created and closed by ``validate_schema``, used from that call's
    thread only. Starts one ``RegexExecWorker`` child lazily on the first match
    and reuses it; ``close()`` stops it. Each match's regex time (the worker's
    own ``regex_seconds``, capped at the measured round trip) is charged to one
    ``PATTERN_MATCH_BUDGET_SECONDS`` budget; the first match also starts a
    ``PATTERN_MATCH_WALL_SECONDS`` deadline. Each match waits at most the
    smallest of the per-match limit, the regex budget left (plus a round-trip
    allowance) and the wall-clock time left. A timeout, a spent budget or
    ceiling, or a worker failure raises ``SchemaValidateError`` so a match that
    never finished cannot pass. Also memoises the static ReDoS screen per
    distinct pattern so it runs once per call rather than once per validated
    node.

    ``prefetch`` answers many values of one pattern in a few worker round trips
    (one per ``MAX_BATCH_TEXTS`` / ``MAX_BATCH_CHARS`` batch) and keeps the
    answers for ``search`` to hand back, so an array of hundreds of thousands
    of strings does not pay one pipe round trip per string. A batch is bounded
    exactly like single matches: the worker enforces the per-match limit for
    every text (and names the one that broke it), the batch's measured regex
    time is charged to the same budget, and the batch as a whole waits no
    longer than the regex budget left (plus the allowance) or the wall time
    left. A failed batch is remembered and raised by the next ``search`` that
    has no stored answer, so a catastrophic value cannot pass.
    """

    def __init__(self) -> None:
        self._worker: RegexExecWorker | None = None
        # Whether ``_worker`` was started with batch progress tracking (the
        # shared word is only created once a batch is wanted), and whether
        # batching is still possible (it is not if that could not be set up;
        # matching then simply stays one value at a time).
        self._worker_tracked = False
        self._batching = True
        self._wall_deadline: float | None = None
        self._regex_spent = 0.0
        self._matches = 0
        self._screens: dict[str, list[dict[str, str]]] = {}
        self._answers: dict[tuple[str, str], bool] = {}
        self._failure: SchemaValidateError | None = None

    def screen(self, pattern: str) -> list[dict[str, str]]:
        """Return the (cached) medium-hazard list for ``pattern``; see ``_screen_pattern``."""
        cached = self._screens.get(pattern)
        if cached is None:
            cached = self._screens[pattern] = _screen_pattern(pattern)
        return cached

    @staticmethod
    def _budget_error() -> SchemaValidateError:
        return SchemaValidateError(
            f"schema regex pattern matching exceeded the {PATTERN_MATCH_BUDGET_SECONDS:.1f}s "
            "per-call regex time budget (likely ReDoS / catastrophic backtracking)"
        )

    def _wall_error(self, *, running: bool) -> SchemaValidateError:
        """The wall ceiling was reached; ``running`` says a match was still in flight."""
        if running:
            return SchemaValidateError(
                f"schema regex pattern matching exceeded the {PATTERN_MATCH_WALL_SECONDS:.1f}s "
                f"per-call wall-clock limit while a pattern match was still running "
                f"({self._matches} matches had completed)"
            )
        return SchemaValidateError(
            f"schema regex pattern matching exceeded the {PATTERN_MATCH_WALL_SECONDS:.1f}s "
            f"per-call wall-clock limit after {self._matches} matches "
            "(too many pattern-checked values)"
        )

    @staticmethod
    def _match_error(where: str = "") -> SchemaValidateError:
        return SchemaValidateError(
            f"schema regex pattern match{where} exceeded the {PATTERN_MATCH_TIMEOUT_SECONDS:.1f}s "
            "time limit (likely ReDoS / catastrophic backtracking)"
        )

    def _start(self) -> tuple[RegexExecWorker, float, float]:
        """Return the worker plus the regex budget and wall time left, raising when either is spent."""
        if self._worker is None:
            self._worker = RegexExecWorker()
            self._worker_tracked = False
        now = time.monotonic()
        if self._wall_deadline is None:
            self._wall_deadline = now + PATTERN_MATCH_WALL_SECONDS
        wall_left = self._wall_deadline - now
        if wall_left <= 0:
            raise self._wall_error(running=False)
        regex_left = PATTERN_MATCH_BUDGET_SECONDS - self._regex_spent
        if regex_left <= 0:
            raise self._budget_error()
        return self._worker, regex_left, wall_left

    def _charge(self, reply: dict[str, Any], round_trip: float) -> None:
        measured = reply.get("regex_seconds")
        if (
            isinstance(measured, (int, float)) and not isinstance(measured, bool)
            and math.isfinite(measured) and measured >= 0
        ):
            # The child's figure excludes the pipe round trip; it can never
            # exceed the round trip it is part of.
            self._regex_spent += min(float(measured), round_trip)
        else:
            self._regex_spent += round_trip

    def search(self, pattern: str, value: str) -> bool:
        answer = self._answers.get((pattern, value))
        if answer is not None:
            return answer
        if self._failure is not None:
            raise self._failure
        bound = "match"
        try:
            worker, regex_left, wall_left = self._start()
            wait = PATTERN_MATCH_TIMEOUT_SECONDS
            if regex_left + _ROUND_TRIP_ALLOWANCE_SECONDS < wait:
                wait, bound = regex_left + _ROUND_TRIP_ALLOWANCE_SECONDS, "budget"
            if wall_left < wait:
                wait, bound = wall_left, "wall"
            # perf_counter, not monotonic: on Windows monotonic ticks every
            # ~15.6ms, which would round most round trips (and so, through the
            # cap in ``_charge``) down to zero.
            sent = time.perf_counter()
            reply = worker.execute(
                {"pattern": pattern, "flags": 0, "mode": "test", "text": value}, wait,
            )
            round_trip = time.perf_counter() - sent
        except RegexTimeout as exc:
            if bound == "budget":
                raise self._budget_error() from exc
            if bound == "wall":
                raise self._wall_error(running=True) from exc
            raise self._match_error() from exc
        except RegexWorkerError as exc:
            raise SchemaValidateError(f"schema regex pattern could not be evaluated: {exc}") from exc
        self._matches += 1
        self._charge(reply, round_trip)
        return bool(reply.get("matched"))

    def _batch_worker_ready(self) -> bool:
        """Make sure the worker can run batches, replacing an untracked one; False if it cannot."""
        if not self._batching:
            return False
        if self._worker is not None and self._worker_tracked:
            return True
        old, self._worker = self._worker, None
        if old is not None:
            old.close()
        try:
            self._worker = RegexExecWorker(track_progress=True)
        except RegexWorkerError as exc:
            self._batching = False
            # Once per matcher (``_batching`` stays False). Class only: the
            # message could carry paths, and the pattern/text are never logged.
            _LOG.debug("regex batching unavailable (%s); matching one value at a time", type(exc).__name__)
            return False
        self._worker_tracked = True
        return True

    def prefetch(self, pattern: str, entries: list[tuple[str, str]]) -> None:
        """Answer ``(pointer, value)`` entries for ``pattern`` ahead of ``search``.

        Never raises for a failed match: the error is kept and raised by the
        next ``search`` without a stored answer (see the class docstring).
        """
        if self._failure is not None or not entries or not self._batch_worker_ready():
            return
        if len(self._answers) > 2 * MAX_BATCH_TEXTS:
            self._answers.clear()
        position = 0
        while position < len(entries):
            stop = position
            chars = 0
            while (
                stop < len(entries) and stop - position < MAX_BATCH_TEXTS
                and (stop == position or chars + len(entries[stop][1]) <= MAX_BATCH_CHARS)
            ):
                chars += len(entries[stop][1])
                stop += 1
            batch = entries[position:stop]
            try:
                results = self._run_batch(pattern, batch)
            except SchemaValidateError as exc:
                self._failure = exc
                return
            for (_pointer, text), result in zip(batch, results, strict=True):
                self._answers[(pattern, text)] = result
            position = stop

    def _run_batch(self, pattern: str, batch: list[tuple[str, str]]) -> list[bool]:
        deadline_bound = ""
        try:
            worker, regex_left, wall_left = self._start()
            wait = regex_left + _ROUND_TRIP_ALLOWANCE_SECONDS
            deadline_bound = "budget"
            if wall_left < wait:
                wait, deadline_bound = wall_left, "wall"
            sent = time.perf_counter()
            reply = worker.execute_batch(
                pattern, 0, [text for _pointer, text in batch],
                per_match_limit=PATTERN_MATCH_TIMEOUT_SECONDS, timeout=wait,
            )
            round_trip = time.perf_counter() - sent
        except RegexTimeout as exc:
            if exc.per_match:
                where = ""
                if exc.index is not None and 0 <= exc.index < len(batch):
                    where = f" at {batch[exc.index][0]}"
                raise self._match_error(where) from exc
            if deadline_bound == "wall":
                raise self._wall_error(running=True) from exc
            raise self._budget_error() from exc
        except RegexWorkerError as exc:
            raise SchemaValidateError(f"schema regex pattern could not be evaluated: {exc}") from exc
        self._matches += len(batch)
        self._charge(reply, round_trip)
        return list(reply["results"])

    def close(self) -> None:
        if self._worker is not None:
            self._worker.close()
            self._worker = None
            self._worker_tracked = False


def _resolve_file(
    path: str,
    label: str,
    max_bytes: int,
    *,
    extra_roots: str = "",
    bypass: bool = False,
    developer_authorized: bool = False,
) -> Path:
    try:
        requested = file_ops._requested_path(str(path or ""))
        file_ops._require_no_reparse_components(requested)
    except PermissionError as exc:
        if "symlink or junction" in str(exc):
            raise SchemaValidateError("%s must not be a symlink or junction" % label) from exc
        raise SchemaValidateError("%s rejected: %s" % (label, exc)) from exc
    except (OSError, TypeError, ValueError) as exc:
        raise SchemaValidateError("%s rejected: %s" % (label, exc)) from exc
    try:
        target = file_ops.require_read_access(
            str(path or ""),
            extra_roots=extra_roots,
            bypass=bypass,
            developer_authorized=developer_authorized,
        )
    except (OSError, PermissionError, TypeError, ValueError) as exc:
        raise SchemaValidateError("%s rejected: %s" % (label, exc)) from exc
    if not target.exists() or not target.is_file():
        raise SchemaValidateError("%s must be an existing regular file" % label)
    for root in file_ops.allowed_roots(extra_roots if bypass else ""):
        resolved_root = file_ops._resolve_best_effort(root)
        if target == resolved_root or file_ops._is_inside(target, resolved_root):
            relative = target.relative_to(resolved_root)
            if any(
                part.lower() in file_ops.SENSITIVE_READ_DIRECTORIES
                for part in relative.parts
            ):
                raise SchemaValidateError("%s is secret or repository control state" % label)
            break
    size = target.stat().st_size
    if size > max_bytes:
        raise SchemaValidateError(
            "%s exceeds size ceiling (%d > %d bytes)" % (label, size, max_bytes)
        )
    return target


def _toml_to_jsonable(value: Any) -> Any:
    import datetime as _dt
    if isinstance(value, (_dt.datetime, _dt.date, _dt.time)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): _toml_to_jsonable(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_toml_to_jsonable(v) for v in value]
    return value


def _load_data(target: Path) -> tuple[str, Any]:
    suffix = target.suffix.lower()
    raw = target.read_text(encoding="utf-8")
    if suffix == ".json":
        try:
            return "json", json.loads(raw)
        except json.JSONDecodeError as exc:
            raise SchemaValidateError("invalid JSON data: %s" % exc) from exc
    if suffix in (".jsonl", ".ndjson"):
        records: list[Any] = []
        for idx, line in enumerate(raw.splitlines(), 1):
            if not line.strip():
                continue
            if len(records) >= MAX_JSONL_RECORDS:
                raise SchemaValidateError("JSONL exceeds record limit (%d)" % MAX_JSONL_RECORDS)
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise SchemaValidateError("invalid JSONL at line %d: %s" % (idx, exc)) from exc
        return "jsonl", records
    if suffix == ".toml":
        try:
            return "toml", _toml_to_jsonable(tomllib.loads(raw))
        except Exception as exc:
            raise SchemaValidateError("invalid TOML data: %s" % exc) from exc
    raise SchemaValidateError(
        "unsupported data extension %r (supported: .json, .jsonl, .ndjson, .toml)" % target.suffix
    )


def _matches_type(value: Any, expected: str) -> bool:
    if expected == "null":
        return value is None
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
    if expected == "string":
        return isinstance(value, str)
    if expected == "array":
        return isinstance(value, list)
    if expected == "object":
        return isinstance(value, dict)
    return False


def _resolve_local_ref(root_schema: dict[str, Any], ref: str) -> dict[str, Any]:
    if not isinstance(ref, str) or not ref.startswith("#"):
        raise SchemaValidateError("only local fragment $ref values starting with '#' are supported")
    if ref == "#":
        return root_schema
    if not ref.startswith("#/"):
        raise SchemaValidateError("unsupported $ref pointer: %s" % ref)
    current: Any = root_schema
    for part in ref[2:].split("/"):
        token = part.replace("~1", "/").replace("~0", "~")
        if isinstance(current, dict) and token in current:
            current = current[token]
        else:
            raise SchemaValidateError("unresolved local $ref: %s" % ref)
    if not isinstance(current, dict):
        raise SchemaValidateError("$ref target must be a schema object: %s" % ref)
    return current


def _screen_pattern(pat: str) -> list[dict[str, str]]:
    """Bound, compile and ReDoS-screen one ``pattern`` value; return its non-high hazards.

    Raises ``SchemaValidateError`` for an overlong or invalid pattern or any
    high-severity ReDoS hazard. Pure and in-process: never executes the regex.
    """
    if len(pat) > MAX_PATTERN_CHARS:
        raise SchemaValidateError("schema pattern exceeds length ceiling")
    try:
        re.compile(pat)
    except re.error as exc:
        raise SchemaValidateError("invalid schema regex pattern: %s" % exc) from exc
    hazards = detect_redos_hazards(pat)
    high_hazards = [h["kind"] for h in hazards if h.get("severity") == "high"]
    if high_hazards:
        raise SchemaValidateError(
            "schema regex pattern rejected due to ReDoS hazard (%s)" % ", ".join(high_hazards)
        )
    return hazards


_SUBSCHEMA_KEYWORDS = ("additionalProperties", "items", "not")
_SUBSCHEMA_LIST_KEYWORDS = ("allOf", "anyOf", "oneOf")
_SUBSCHEMA_MAP_KEYWORDS = ("properties", "$defs", "definitions")


def _prescreen_schema_patterns(root_schema: dict[str, Any]) -> None:
    """Screen every ``pattern`` reachable through schema keywords before any data I/O.

    Walks the subschema keywords ``_validate_node`` follows (plus ``$defs`` /
    ``definitions``) and local ``$ref`` targets, visiting each schema object
    once (cycles terminate) and stopping at ``MAX_DEPTH``. Unresolvable refs and
    non-object nodes are skipped here: the validation pass reports them with
    its own messages. The per-node check in ``_validate_node`` stays the
    authoritative one; this pass only makes static rejection independent of
    filesystem latency.
    """
    seen: set[int] = set()
    stack: list[tuple[Any, int]] = [(root_schema, 0)]
    while stack:
        node, depth = stack.pop()
        if not isinstance(node, dict) or depth > MAX_DEPTH or id(node) in seen:
            continue
        seen.add(id(node))
        pat = node.get("pattern")
        if isinstance(pat, str):
            _screen_pattern(pat)
        ref = node.get("$ref")
        if isinstance(ref, str):
            try:
                stack.append((_resolve_local_ref(root_schema, ref), depth + 1))
            except SchemaValidateError:
                pass
        for key in _SUBSCHEMA_KEYWORDS:
            if key in node:
                stack.append((node[key], depth + 1))
        for key in _SUBSCHEMA_LIST_KEYWORDS:
            subs = node.get(key)
            if isinstance(subs, list):
                stack.extend((sub, depth + 1) for sub in subs)
        for key in _SUBSCHEMA_MAP_KEYWORDS:
            subs = node.get(key)
            if isinstance(subs, dict):
                stack.extend((sub, depth + 1) for sub in subs.values())


# Most array items checked per ``prefetch`` call; also bounded by the room left
# under MAX_ERRORS (see ``_validate_node``), so prefetching does not run values
# the item loop would stop before.
_PREFETCH_WINDOW = 4_096


def _prefetch_item_patterns(
    item_schema: Any,
    items: list[Any],
    start: int,
    window: int,
    pointer: str,
    matcher: _PatternMatcher,
) -> int:
    """Batch-match the ``pattern`` of ``item_schema`` for ``items[start:start + window]``.

    Returns the index the window ends at (``len(items)`` when this node has
    nothing to prefetch, so the caller does not ask again).

    Only values ``_validate_node`` would itself hand to ``matcher.search`` for
    that node are sent: strings passing the node's ``type`` and within the
    node's input cap (an over-long value is left for the node to refuse).
    """
    if not isinstance(item_schema, dict) or "pattern" not in item_schema:
        return len(items)
    pat = str(item_schema["pattern"])
    expected = item_schema.get("type")
    types = [expected] if isinstance(expected, str) else list(expected) if isinstance(expected, list) else []
    if types and not any(_matches_type("", t) for t in types):
        return len(items)  # every string fails the node's ``type`` before reaching ``pattern``
    cap = MAX_MEDIUM_PATTERN_INPUT_CHARS if matcher.screen(pat) else MAX_PATTERN_INPUT_CHARS
    entries: list[tuple[str, str]] = []
    stop = min(start + window, len(items))
    for idx in range(start, stop):
        item = items[idx]
        if not isinstance(item, str) or len(item) > cap:
            continue
        entries.append((f"{pointer}[{idx}]", item))
    matcher.prefetch(pat, entries)
    return stop


def _validate_node(
    value: Any,
    schema: Any,
    root_schema: dict[str, Any],
    pointer: str,
    errors: list[dict[str, Any]],
    depth: int,
    active_refs: frozenset[str],
    matcher: _PatternMatcher,
) -> None:
    if len(errors) >= MAX_ERRORS:
        return
    if depth > MAX_DEPTH:
        errors.append({"path": pointer, "message": "schema nesting depth ceiling exceeded"})
        return
    if isinstance(schema, bool):
        if not schema:
            errors.append({"path": pointer, "message": "value disallowed by boolean false schema"})
        return
    if not isinstance(schema, dict):
        raise SchemaValidateError("schema node at %s must be an object or boolean" % pointer)

    if "$ref" in schema:
        ref = schema["$ref"]
        if ref in active_refs:
            raise SchemaValidateError("cyclic $ref detected: %s" % ref)
        target = _resolve_local_ref(root_schema, ref)
        _validate_node(value, target, root_schema, pointer, errors, depth + 1, active_refs | {ref}, matcher)

    if "type" in schema:
        expected = schema["type"]
        types = [expected] if isinstance(expected, str) else list(expected) if isinstance(expected, list) else []
        if types and not any(_matches_type(value, t) for t in types):
            errors.append({
                "path": pointer,
                "message": "expected type %s, got %s" % ("|".join(types), type(value).__name__),
            })
            return

    if "const" in schema and (value != schema["const"] or type(value) is not type(schema["const"])):
        errors.append({"path": pointer, "message": "value does not match const %r" % (schema["const"],)})

    if "enum" in schema:
        allowed = schema["enum"]
        if isinstance(allowed, list) and not any(
            value == item and (type(value) is type(item) or (
                isinstance(value, (int, float)) and not isinstance(value, bool)
                and isinstance(item, (int, float)) and not isinstance(item, bool)
            ))
            for item in allowed
        ):
            errors.append({"path": pointer, "message": "value %r not in enum" % (value,)})

    if isinstance(value, str):
        if "minLength" in schema and len(value) < int(schema["minLength"]):
            errors.append({"path": pointer, "message": "string length %d < minLength %d" % (len(value), int(schema["minLength"]))})
        if "maxLength" in schema and len(value) > int(schema["maxLength"]):
            errors.append({"path": pointer, "message": "string length %d > maxLength %d" % (len(value), int(schema["maxLength"]))})
        if "pattern" in schema:
            pat = str(schema["pattern"])
            hazards = matcher.screen(pat)
            input_cap = MAX_MEDIUM_PATTERN_INPUT_CHARS if hazards else MAX_PATTERN_INPUT_CHARS
            if len(value) > input_cap:
                raise SchemaValidateError(
                    "string exceeds regex validation length ceiling (%d > %d chars)" % (len(value), input_cap)
                )
            if not matcher.search(pat, value):
                errors.append({"path": pointer, "message": "string does not match pattern %r" % pat})

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            errors.append({"path": pointer, "message": "%r < minimum %r" % (value, schema["minimum"])})
        if "maximum" in schema and value > schema["maximum"]:
            errors.append({"path": pointer, "message": "%r > maximum %r" % (value, schema["maximum"])})
        if "exclusiveMinimum" in schema:
            ex_min = schema["exclusiveMinimum"]
            if isinstance(ex_min, (int, float)) and not isinstance(ex_min, bool) and value <= ex_min:
                errors.append({"path": pointer, "message": "%r <= exclusiveMinimum %r" % (value, ex_min)})
        if "exclusiveMaximum" in schema:
            ex_max = schema["exclusiveMaximum"]
            if isinstance(ex_max, (int, float)) and not isinstance(ex_max, bool) and value >= ex_max:
                errors.append({"path": pointer, "message": "%r >= exclusiveMaximum %r" % (value, ex_max)})
        if "multipleOf" in schema:
            mult = schema["multipleOf"]
            if isinstance(mult, (int, float)) and mult > 0:
                rem = abs(value / mult - round(value / mult))
                if rem > 1e-9:
                    errors.append({"path": pointer, "message": "%r is not a multiple of %r" % (value, mult)})

    if isinstance(value, list):
        if "minItems" in schema and len(value) < int(schema["minItems"]):
            errors.append({"path": pointer, "message": "array length %d < minItems %d" % (len(value), int(schema["minItems"]))})
        if "maxItems" in schema and len(value) > int(schema["maxItems"]):
            errors.append({"path": pointer, "message": "array length %d > maxItems %d" % (len(value), int(schema["maxItems"]))})
        if schema.get("uniqueItems") is True:
            seen_encoded: set[str] = set()
            for idx, item in enumerate(value):
                key = json.dumps(item, sort_keys=True, separators=(",", ":"))
                if key in seen_encoded:
                    errors.append({"path": f"{pointer}[{idx}]", "message": "duplicate item violates uniqueItems"})
                    break
                seen_encoded.add(key)
        if "items" in schema:
            item_schema = schema["items"]
            prefetched_to = 0
            for idx, item in enumerate(value):
                if len(errors) >= MAX_ERRORS:
                    break
                if idx >= prefetched_to:
                    # The window is the room left under MAX_ERRORS: every item
                    # that fails its pattern adds an error, so unless items add
                    # several errors each the loop reaches the whole window
                    # (an item adding several can make the window run a few
                    # values past where the loop would have stopped).
                    prefetched_to = _prefetch_item_patterns(
                        item_schema, value, idx,
                        max(1, min(_PREFETCH_WINDOW, MAX_ERRORS - len(errors))),
                        pointer, matcher,
                    )
                _validate_node(item, item_schema, root_schema, f"{pointer}[{idx}]", errors, depth + 1, active_refs, matcher)

    if isinstance(value, dict):
        if "minProperties" in schema and len(value) < int(schema["minProperties"]):
            errors.append({"path": pointer, "message": "object has %d properties < minProperties %d" % (len(value), int(schema["minProperties"]))})
        if "maxProperties" in schema and len(value) > int(schema["maxProperties"]):
            errors.append({"path": pointer, "message": "object has %d properties > maxProperties %d" % (len(value), int(schema["maxProperties"]))})
        for req_key in schema.get("required") or ():
            if req_key not in value:
                errors.append({"path": f"{pointer}.{req_key}", "message": "missing required property %r" % req_key})
        props = schema.get("properties") or {}
        additional = schema.get("additionalProperties", True)
        for k, v in value.items():
            if len(errors) >= MAX_ERRORS:
                break
            child_ptr = f"{pointer}.{k}"
            if k in props:
                _validate_node(v, props[k], root_schema, child_ptr, errors, depth + 1, active_refs, matcher)
            elif additional is False:
                errors.append({"path": child_ptr, "message": "unexpected additional property %r" % k})
            elif isinstance(additional, dict):
                _validate_node(v, additional, root_schema, child_ptr, errors, depth + 1, active_refs, matcher)

    if "allOf" in schema and isinstance(schema["allOf"], list):
        for sub in schema["allOf"]:
            _validate_node(value, sub, root_schema, pointer, errors, depth + 1, active_refs, matcher)

    if "anyOf" in schema and isinstance(schema["anyOf"], list):
        matched = False
        for sub in schema["anyOf"]:
            probe: list[dict[str, Any]] = []
            _validate_node(value, sub, root_schema, pointer, probe, depth + 1, active_refs, matcher)
            if not probe:
                matched = True
                break
        if not matched:
            errors.append({"path": pointer, "message": "value did not match any branch of anyOf"})

    if "oneOf" in schema and isinstance(schema["oneOf"], list):
        matches = 0
        for sub in schema["oneOf"]:
            probe = []
            _validate_node(value, sub, root_schema, pointer, probe, depth + 1, active_refs, matcher)
            if not probe:
                matches += 1
        if matches != 1:
            errors.append({"path": pointer, "message": "value matched %d branches of oneOf (expected 1)" % matches})

    if "not" in schema:
        probe = []
        _validate_node(value, schema["not"], root_schema, pointer, probe, depth + 1, active_refs, matcher)
        if not probe:
            errors.append({"path": pointer, "message": "value matched disallowed 'not' schema"})


def validate_schema(
    path: str,
    *,
    schema_path: str = "",
    schema_json: str = "",
    extra_roots: str = "",
    bypass: bool = False,
    developer_authorized: bool = False,
) -> dict[str, Any]:
    """Validate a guarded JSON, JSONL, or TOML file against a JSON Schema."""
    if bool(schema_path) == bool(schema_json):
        raise SchemaValidateError("provide exactly one of schema_path or schema_json")
    schema: Any = None
    if not schema_path:
        # Inline schemas are parsed and statically screened before any
        # filesystem access, so a hazardous pattern is refused at once.
        if len(str(schema_json).encode("utf-8")) > MAX_SCHEMA_BYTES:
            raise SchemaValidateError("inline schema_json exceeds size ceiling")
        try:
            schema = json.loads(schema_json)
        except json.JSONDecodeError as exc:
            raise SchemaValidateError("invalid inline schema_json: %s" % exc) from exc
        if not isinstance(schema, dict):
            raise SchemaValidateError("root JSON schema must be an object")
        _prescreen_schema_patterns(schema)
        schema_source = "inline"
    data_target = _resolve_file(
        path, "data path", MAX_DATA_BYTES,
        extra_roots=extra_roots, bypass=bypass, developer_authorized=developer_authorized,
    )
    if schema_path:
        s_target = _resolve_file(
            schema_path, "schema path", MAX_SCHEMA_BYTES,
            extra_roots=extra_roots, bypass=bypass, developer_authorized=developer_authorized,
        )
        try:
            schema = json.loads(s_target.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise SchemaValidateError("invalid JSON schema file: %s" % exc) from exc
        schema_source = str(s_target)
        if not isinstance(schema, dict):
            raise SchemaValidateError("root JSON schema must be an object")
        _prescreen_schema_patterns(schema)

    data_format, payload = _load_data(data_target)
    errors: list[dict[str, Any]] = []
    matcher = _PatternMatcher()
    try:
        if data_format == "jsonl":
            for idx, rec in enumerate(payload):
                if len(errors) >= MAX_ERRORS:
                    break
                _validate_node(rec, schema, schema, f"$[{idx}]", errors, 0, frozenset(), matcher)
            records_checked = len(payload)
        else:
            _validate_node(payload, schema, schema, "$", errors, 0, frozenset(), matcher)
            records_checked = 1
    finally:
        matcher.close()

    return {
        "ok": True,
        "valid": len(errors) == 0,
        "path": str(data_target),
        "data_format": data_format,
        "schema_source": schema_source,
        "records_checked": records_checked,
        "error_count": len(errors),
        "errors_truncated": len(errors) >= MAX_ERRORS,
        "errors": errors,
    }


def format_result(data: dict[str, Any]) -> str:
    verdict = "VALID" if data.get("valid") else "INVALID"
    lines = [
        f"schema validation ({verdict}): {data.get('path', '')}",
        f"  format: {data.get('data_format', '')}  schema: {data.get('schema_source', '')}  records: {data.get('records_checked', 0)}",
        f"  errors: {data.get('error_count', 0)}",
    ]
    for err in (data.get("errors") or [])[:25]:
        lines.append(f"  - {err.get('path', '$')}: {err.get('message', '')}")
    if data.get("errors_truncated"):
        lines.append("  (error list truncated at ceiling)")
    return "\n".join(lines)


__all__ = [
    "SchemaValidateError",
    "format_result",
    "validate_schema",
]
