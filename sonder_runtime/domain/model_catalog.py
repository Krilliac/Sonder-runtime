"""Pure parsing of Ollama's tag catalog into canonical model records.

The catalog payload is the only cheap metadata available for every model.
These helpers deduplicate names case-insensitively, keep unknown records
eligible, read a tag's immutable digest and resolve a selector (exactly, or
an untagged name to its ``:latest`` record); the HTTP fetch itself stays with
the caller. Moved from ``server.py`` in the WP1 Three-Hundred-Twenty-Ninth
Slice with its behaviour intact; the ``:latest`` reading of an untagged
selector was added later.
"""
from __future__ import annotations

from collections.abc import Mapping

_KNOWN_TOOL_POSTURE_MODES = frozenset({
    "backend_native",
    "server_prompt_injected",
    "native",
    "prompt_injected",
    "disabled",
    "none",
    "unsupported",
})


def normalize_tool_calling_posture(raw: object) -> dict[str, object] | None:
    """Return bounded, sanitized ``mode``/``structured_grammar`` posture metadata."""
    if not isinstance(raw, Mapping):
        return None
    out: dict[str, object] = {}
    raw_mode = raw.get("mode")
    if type(raw_mode) is str:
        cleaned = raw_mode.strip().lower().replace(" ", "_")
        if cleaned in _KNOWN_TOOL_POSTURE_MODES:
            out["mode"] = cleaned
    raw_grammar = raw.get("structured_grammar")
    if type(raw_grammar) is bool:
        out["structured_grammar"] = raw_grammar
    return out or None


def _raw_catalog_rows(payload) -> list[dict]:
    if not isinstance(payload, dict):
        return []
    raw = payload.get("data")
    if not isinstance(raw, list):
        raw = payload.get("models")
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, dict)]


def _normalize_catalog_row(item: dict) -> tuple[str, dict]:
    name = str(item.get("name") or item.get("model") or item.get("id") or "").strip()
    if not name:
        return "", item
    if item.get("name") == name and item.get("model") == name:
        return name, item
    normalized = dict(item)
    normalized.setdefault("name", name)
    normalized.setdefault("model", name)
    return name, normalized


def catalog_names(payload):
    """Return the catalog as canonical, deduplicated model names."""
    names, seen = [], set()
    for item in _raw_catalog_rows(payload):
        name, _ = _normalize_catalog_row(item)
        key = name.casefold()
        if name and key not in seen:
            names.append(name)
            seen.add(key)
    return sorted(names, key=str.casefold)


def catalog_records(payload):
    """Return canonical catalog records, sorted, without probing or selecting."""
    records, seen = [], set()
    for item in _raw_catalog_rows(payload):
        name, normalized = _normalize_catalog_row(item)
        key = name.casefold()
        if not name or key in seen:
            continue
        seen.add(key)
        records.append((name, normalized))
    return sorted(records, key=lambda row: row[0].casefold())


def installed_records(payload) -> tuple[tuple[str, dict], ...]:
    """Return one coherent catalog snapshot, in catalog order, for policy validation."""
    records, seen = [], set()
    for item in _raw_catalog_rows(payload):
        name, normalized = _normalize_catalog_row(item)
        key = name.casefold()
        if name and key not in seen:
            seen.add(key)
            records.append((name, normalized))
    return tuple(records)


def catalog_revision(model, records):
    """Return the immutable catalog digest for one local model tag, or ``""``.

    Ollama tags are mutable, so the deterministic request cache treats an
    absent digest as an admission failure; an untagged model also matches its
    ``:latest`` record.
    """
    requested = str(model or "").strip().casefold()
    if not requested:
        return ""
    candidates = {requested}
    if ":" not in requested:
        candidates.add(requested + ":latest")
    for name, record in records:
        advertised = str(name or "").strip().casefold()
        if advertised not in candidates:
            continue
        record = record if isinstance(record, dict) else {}
        details = record.get("details") if isinstance(record.get("details"), dict) else {}
        digest = str(record.get("digest") or details.get("digest") or "").strip()
        if digest:
            return digest
    return ""


def untagged(name):
    """True when the model part of ``name`` (after the last ``/``) carries no tag."""
    return ":" not in name.rsplit("/", 1)[-1]


def resolve_record(selector, records):
    """Resolve a catalog record case-insensitively, or return None.

    An exact name always wins. A selector without a tag also matches its
    ``:latest`` record, which is how Ollama itself reads an untagged name (and
    what ``catalog_revision`` already does). No other tag is ever inferred, a
    tagged selector never matches an untagged record, and the name returned is
    always the catalog's own, so callers keep judging the model that answers.
    """
    wanted = str(selector or "").strip().casefold()
    if not wanted:
        return None
    latest = wanted + ":latest" if untagged(wanted) else None
    fallback = None
    for name, record in records:
        advertised = name.casefold()
        if advertised == wanted:
            return name, record
        if fallback is None and advertised == latest:
            fallback = (name, record)
    return fallback
