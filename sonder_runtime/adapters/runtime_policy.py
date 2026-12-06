"""Shared, hot-reloadable policy adapter for local models and execution lanes.

Every Sonder Runtime surface uses the same per-user file. The policy intentionally
cannot configure cloud models for local tiers, permissions, roots, credentials,
or cloud consent; ``provider_models`` only picks the model an already-bound,
already-consented hosted provider serves per tier.

The pure validation/normalization rules live in
``sonder_runtime.domain.runtime_policy.rules`` and the atomic-write/lock
primitives to ``sonder_runtime.adapters.filesystem.atomic_json``. This
The adapter owns the
policy file's location, locking discipline, and load/update workflows.
"""
from __future__ import annotations

import contextlib
import copy
import hmac
import json
import os
import threading
import time
from pathlib import Path

import sonder_runtime.adapters.model_tool_grants as _model_tool_grants
import sonder_runtime.adapters.model_tool_policy as _model_tool_policy
import sonder_runtime.adapters.reference_lookup_state as _lookup_state
from sonder_runtime.adapters.filesystem import atomic_json as _atomic_json
from sonder_runtime.domain.reference_lookup.applies import AppliesRule
from sonder_runtime.domain.runtime_policy import rules as _rules
from sonder_runtime.platform import feature_gates
from sonder_runtime.platform import paths as runtime_paths
import sonder_runtime.adapters.model_lists as _model_lists

VERSION = _rules.VERSION
LOCAL_TIERS = _rules.LOCAL_TIERS
BASE_LOCAL_TIERS = _rules.BASE_LOCAL_TIERS
OPTIONAL_LOCAL_TIERS = _rules.OPTIONAL_LOCAL_TIERS
ROUTING_LANES = _rules.ROUTING_LANES
def __getattr__(name):
    keys = {"DEFAULT_MODELS": "default_local_models", "DEFAULT_EMBEDDING_MODEL": "default_embedding_model",
            "RESERVED_PERSONAL_MODEL": "reserved_personal_model", "DEFAULT_ROUTING": "default_routing"}
    if name not in keys:
        raise AttributeError(name)
    return _model_lists.load().document()[keys[name]]
NPU_MODES = _rules.NPU_MODES
NPU_CAPABILITIES = _rules.NPU_CAPABILITIES
DEFAULT_NPU = _rules.DEFAULT_NPU
DEFAULT_LONG_CONTEXT_OVERFLOW = _rules.DEFAULT_LONG_CONTEXT_OVERFLOW
PROVIDER_MODEL_PROVIDERS = _rules.PROVIDER_MODEL_PROVIDERS
LONG_CONTEXT_TIER_KEY = _rules.LONG_CONTEXT_TIER_KEY
_MODEL_RE = _rules._MODEL_RE
_LOCK = threading.RLock()
_CACHE: tuple[tuple[object, ...], dict] | None = None


def clear_cache() -> None:
    """Forget the cached runtime policy so the next load reads from disk."""
    global _CACHE
    with _LOCK:
        _CACHE = None


def _file_identity(path: Path) -> tuple[str, int, int, int] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return (str(path), stat.st_mtime_ns, stat.st_size, stat.st_ino)


def _cache_key(path: Path) -> tuple[object, ...] | None:
    file_id = _file_identity(path)
    if file_id is None:
        return None
    lists_key = _model_lists.identity_key()
    tool_policy_key = _model_tool_policy.identity_key()
    if lists_key is None or tool_policy_key is None:
        return None
    return (file_id, lists_key, tool_policy_key)


def tool_lane_deny_list(policy):
    """The deny list in force: shipped floor, overlay file, then the legacy policy section.

    The ``tool_lane_denied_models`` section of ``runtime_policy.json`` is
    deprecated in favour of the operator overlay (``model_tool_policy.json``)
    but still read and unioned (add-only).  An overlay that exists but cannot
    be used refuses every model in tool lanes (``overlay_problem``).
    """
    config = _model_tool_policy.load()
    return _rules.tool_lane_deny_list(
        policy, floor=config.floor, extra=config.overlay_section(),
        extra_readable=config.readable_overlay, overlay_problem=config.overlay_problem,
    )


def reference_lookup_rule(policy: object) -> AppliesRule:
    """The lookup rule for a loaded policy (the shipped floor always included)."""
    return _rules.reference_lookup_rule(policy, floor=_model_tool_policy.shipped_floor())


@contextlib.contextmanager
def _policy_file_lock(timeout=10.0, path=None):
    """Serialize policy read/check/replace across independent processes."""
    policy = (policy_path() if path is None else Path(path)).resolve()
    try:
        with _atomic_json.file_lock(policy, timeout=timeout):
            yield
    except RuntimeError as exc:
        if "timed out" in str(exc):
            raise RuntimeError(
                "timed out waiting for runtime policy lock"
            ) from exc
        raise


def policy_path() -> Path:
    override = os.environ.get("SONDER_RUNTIME_POLICY", "").strip()
    if override:
        return Path(override).expanduser()
    return Path(runtime_paths.state_path("runtime_policy.json"))


def transition_path(path=None) -> Path:
    """Return the deployment-transition marker unique to one policy file."""
    path = (policy_path() if path is None else Path(path)).resolve()
    return path.with_name(path.name + ".transition.json")


# Pure rules delegate to the SPEC-3 domain module; names are preserved for
# existing callers and tests.
_is_cloud_name = _rules.is_cloud_name
def _is_reserved_personal_alias(value):
    return _rules.is_reserved_personal_alias(value, _model_lists.load().values["reserved_personal_model"])


def _model(value, fallback, *, allow_unset=False):
    return _rules.validate_model(value, fallback, allow_unset=allow_unset,
                                 reserved_personal_model=_model_lists.load().values["reserved_personal_model"])


def _seed_embedding_model(env):
    return _rules.seed_embedding_model(env, lists=_model_lists.load().values)


_normalize_npu = _rules.normalize_npu
bound_tiers = _rules.bound_tiers
_write_json_atomic = _atomic_json.write_json_atomic


def _seed_model(env, tier: str) -> str:
    return _rules.seed_model(env, tier, floor=_model_tool_policy.shipped_floor(), lists=_model_lists.load().values)


def normalize(payload, defaults=None) -> dict:
    return _rules.normalize(payload, defaults, floor=_model_tool_policy.shipped_floor(), lists=_model_lists.load().values)


def _disk_payload(policy: dict) -> dict:
    return _rules.disk_payload(policy, floor=_model_tool_policy.shipped_floor())


def configured_tiers(policy, bindings) -> tuple:
    """Local tiers ``policy`` binds that the live tier map ``bindings`` also holds.

    This is the ``available`` set of the default route's escalation plan
    (``server._configured_local_tiers``) and the set the tool-lane guard
    judges for a lane on the default route, so the two cannot drift.
    """
    return tuple(tier for tier in bound_tiers(policy) if tier in bindings)


def default_policy(env=None) -> dict:
    return _rules.default_policy(
        os.environ if env is None else env, floor=_model_tool_policy.shipped_floor(), lists=_model_lists.load().values,
    )


def long_context_overflow(policy=None, env=None) -> dict:
    """Overflow settings in force: the policy section plus env overrides."""
    policy = load(create=False) if policy is None else policy
    return _rules.effective_long_context_overflow(
        policy, os.environ if env is None else env,
    )


def long_context_tier(policy=None, env=None) -> dict:
    """The context-fit target tier in force: ``{tier, source, error}``."""
    policy = load(create=False) if policy is None else policy
    return _rules.effective_long_context_tier(policy, os.environ if env is None else env)


def npu_mode(capability, policy=None) -> str:
    """Effective accelerator mode for one capability; unknown means off."""
    if not feature_gates.enabled(feature_gates.NPU):
        return "off"
    policy = load(create=False) if policy is None else policy
    return _rules.npu_mode(capability, policy)


def _write(policy: dict, path=None) -> Path:
    path = policy_path() if path is None else Path(path)
    written = _write_json_atomic(path, _disk_payload(policy))
    clear_cache()
    return written


def _load_unlocked(path, create=True) -> dict:
    """Read one policy path while the caller owns any required locks."""
    global _CACHE
    path = Path(path)
    if not path.exists():
        policy = default_policy()
        if create:
            _write(policy, path)
        return {**policy, "path": str(path), "error": ""}
    key = _cache_key(path)
    cached = _CACHE
    if key is not None and cached is not None and cached[0] == key:
        return copy.deepcopy(cached[1])
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        policy = normalize(raw)
        error = ""
    except (OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
        policy = default_policy(env={})
        error = "%s: %s" % (type(exc).__name__, exc)
    result = {**policy, "path": str(path), "error": error}
    if not error and key is not None and _cache_key(path) == key:
        _CACHE = (key, copy.deepcopy(result))
    return result


def load(create=True) -> dict:
    _model_lists.load()  # fail before creating/locking a policy without defaults
    path = policy_path().resolve()
    with _LOCK:
        if create and not path.exists():
            # Recheck under the process-shared lock so simultaneous first loads
            # all observe the one policy that actually won creation.
            with _policy_file_lock(path=path):
                return _load_unlocked(path, create=True)
        return _load_unlocked(path, create=False)


def reserve_transition(payload) -> tuple[dict, dict]:
    """Atomically reserve one policy's model-deployment transition."""
    if not isinstance(payload, dict):
        raise ValueError("deployment transition payload must be a JSON object")
    path = policy_path().resolve()
    marker = transition_path(path)
    with _LOCK, _policy_file_lock(path=path):
        if marker.exists():
            raise RuntimeError("runtime policy already has an active model deployment")
        current = _load_unlocked(path, create=True)
        if current.get("error"):
            raise ValueError(
                "runtime policy is invalid; deployment transition was not reserved: %s"
                % current["error"]
            )
        revision = int(current.get("revision") or 0)
        journal = {
            **payload,
            "policy_path": str(path.resolve()),
            "prior_models": dict(current["local_models"]),
            "prior_policy_revision": revision,
            "last_policy_revision": revision,
        }
        _write_json_atomic(marker, journal)
        return current, journal


def finish_transition(transition_id, token) -> bool:
    """Remove only the exact transition marker owned by the caller."""
    if not isinstance(transition_id, str) or not transition_id:
        raise ValueError("transition_id must be a non-empty string")
    if not isinstance(token, str) or not token:
        raise ValueError("transition token must be a non-empty string")
    path = policy_path().resolve()
    marker = transition_path(path)
    with _LOCK, _policy_file_lock(path=path):
        if not marker.exists():
            raise RuntimeError("runtime policy has no active model deployment")
        try:
            journal = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise RuntimeError("runtime policy deployment transition is unreadable") from exc
        if not isinstance(journal, dict):
            raise RuntimeError("runtime policy deployment transition is invalid")
        recorded_id = journal.get("transition_id") or journal.get("deployment_id")
        recorded_token = journal.get("policy_token")
        recorded_path = journal.get("policy_path")
        expected_path = str(path.resolve())
        if not isinstance(recorded_id, str) or not hmac.compare_digest(
            recorded_id, transition_id
        ):
            raise RuntimeError("runtime policy deployment transition id does not match")
        if not isinstance(recorded_token, str) or not hmac.compare_digest(
            recorded_token, token
        ):
            raise RuntimeError("runtime policy deployment transition token does not match")
        if not isinstance(recorded_path, str) or not hmac.compare_digest(
            recorded_path, expected_path
        ):
            raise RuntimeError("runtime policy deployment transition belongs to another policy")
        marker.unlink()
        return True


def update(
    local_models=None, embedding_model=None, routing=None, npu=None, reset=False,
    source="user update", expected_revision=None, transition_token=None,
    long_context_overflow=None, provider_models=None,
) -> dict:
    """Apply one guarded policy change under the cross-process lock.

    ``provider_models`` is ``{provider: {tier: model}}`` for a hosted
    provider's per-tier model choice (an empty model clears that tier).  It
    never binds a tier to the provider or enables cloud; see
    ``domain.runtime_policy.rules``.
    """
    path = policy_path().resolve()
    with _LOCK, _policy_file_lock(path=path):
        journal_path = transition_path(path)
        transition_authorized = False
        if journal_path.exists():
            try:
                journal = json.loads(journal_path.read_text(encoding="utf-8"))
            except (OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
                raise RuntimeError("runtime policy is blocked by an unreadable deployment transition") from exc
            journal_policy = str(journal.get("policy_path") or "") if isinstance(journal, dict) else ""
            current_policy = str(path.resolve())
            if not journal_policy or os.path.normcase(journal_policy) != os.path.normcase(current_policy):
                raise RuntimeError("runtime policy update blocked by deployment for another policy")
            expected_token = str(journal.get("policy_token") or "") if isinstance(journal, dict) else ""
            supplied = str(transition_token or "")
            if not expected_token or not hmac.compare_digest(expected_token, supplied):
                raise RuntimeError("runtime policy update blocked by active model deployment")
            transition_authorized = True
        current = _load_unlocked(path, create=True)
        if current.get("error") and not reset:
            raise ValueError(
                "runtime policy is invalid; use reset before updating: %s"
                % current["error"]
            )
        if expected_revision is not None:
            try:
                expected_revision_value = int(expected_revision)
            except (TypeError, ValueError) as exc:
                raise ValueError("expected_revision must be an integer") from exc
            if int(current.get("revision") or 0) != expected_revision_value:
                raise RuntimeError(
                    "runtime policy changed concurrently: expected revision %s, found %s"
                    % (expected_revision, current.get("revision", 0))
                )
        base = default_policy(env={}) if reset else current
        candidate = {
            **base,
            "local_models": dict(base["local_models"]),
            "routing": dict(base["routing"]),
            "npu": dict(base.get("npu") or DEFAULT_NPU),
            "long_context_overflow": dict(
                base.get("long_context_overflow") or DEFAULT_LONG_CONTEXT_OVERFLOW
            ),
            "provider_models": {
                name: dict(tiers)
                for name, tiers in (base.get("provider_models") or {}).items()
            },
        }
        # The tool-lane deny list is add-only and has no update parameter: the
        # loaded section is carried through unchanged, even across ``reset``.
        # (An invalid file loads as built-in defaults, so resetting one keeps
        # only those.)
        candidate["tool_lane_denied_models"] = dict(
            current.get("tool_lane_denied_models")
            or base.get("tool_lane_denied_models")
            or {}
        )
        # Likewise the reference-lookup section: file-only, carried through.
        candidate["reference_lookup"] = dict(
            current.get("reference_lookup")
            or base.get("reference_lookup")
            or _rules.default_reference_lookup()
        )
        if provider_models:
            if not isinstance(provider_models, dict):
                raise ValueError("provider_models update must be a JSON object")
            for name, tiers in provider_models.items():
                if not isinstance(tiers, dict):
                    raise ValueError("provider_models.%s update must be a JSON object" % name)
                merged = candidate["provider_models"].setdefault(str(name).strip().lower(), {})
                merged.update(tiers)
            candidate["provider_models"] = _rules.normalize_provider_models(
                candidate["provider_models"],
            )
        if embedding_model is not None:
            candidate["embedding_model"] = embedding_model
        if local_models:
            if not isinstance(local_models, dict):
                raise ValueError("local_models update must be a JSON object")
            unknown = set(local_models) - set(LOCAL_TIERS)
            if unknown:
                raise ValueError("unknown local tier(s): %s" % ", ".join(sorted(unknown)))
            if (
                any(
                    _is_reserved_personal_alias(value)
                    for value in local_models.values()
                )
                and not transition_authorized
            ):
                raise ValueError(
                    "sonder-personal:latest is reserved for an active validated deployment"
                )
            # An explicit request to bind a blocked model is refused outright;
            # only a file that already names one loads with that tier dropped.
            deny = tool_lane_deny_list(candidate)
            if not deny.floor.available:
                # Without the shipped floor no binding can be judged, so none is written.
                raise ValueError(
                    "runtime policy local_models cannot be changed while the shipped "
                    "model tool policy is unavailable: %s" % deny.floor.detail
                )
            if deny.overlay_problem:
                # Nor without a usable overlay: it may restrict the model asked for.
                raise ValueError(
                    "runtime policy local_models cannot be changed while the operator "
                    "model tool policy overlay cannot be used: %s" % deny.overlay_problem
                )
            blocked = _rules.denied_local_bindings(local_models, deny)
            if blocked:
                tier, model = blocked[0]
                raise ValueError(
                    f"runtime policy local_models.{tier} names a model blocked from "
                    f"tool-using lanes: {model!r}"
                )
            candidate["local_models"].update(local_models)
        if routing:
            if not isinstance(routing, dict):
                raise ValueError("routing update must be a JSON object")
            unknown = set(routing) - set(ROUTING_LANES) - {LONG_CONTEXT_TIER_KEY}
            if unknown:
                raise ValueError("unknown routing lane(s): %s" % ", ".join(sorted(unknown)))
            candidate["routing"].update(routing)
        if npu:
            if not isinstance(npu, dict):
                raise ValueError("npu update must be a JSON object")
            if any(str(value or "").strip().lower() not in ("", "off") for value in npu.values()):
                feature_gates.require(feature_gates.NPU, "enabling NPU acceleration")
            unknown = set(npu) - ({"mode"} | set(NPU_CAPABILITIES))
            if unknown:
                raise ValueError(
                    "unknown npu key(s): %s" % ", ".join(sorted(unknown))
                )
            candidate["npu"] = _normalize_npu(
                {**candidate["npu"], **npu}, candidate["npu"],
            )
        if long_context_overflow:
            if not isinstance(long_context_overflow, dict):
                raise ValueError("long_context_overflow update must be a JSON object")
            candidate["long_context_overflow"] = _rules.normalize_long_context_overflow(
                {**candidate["long_context_overflow"], **long_context_overflow},
            )
        candidate["revision"] = int(current.get("revision") or 0) + 1
        candidate["updated_ts"] = int(time.time())
        candidate["source"] = str(source or "user update")[:120]
        normalized = normalize(candidate, defaults=default_policy(env={}))
        _write(normalized, path)
        return _load_unlocked(path, create=False)


def route_tier(lane: str, policy=None, fallback="code") -> str:
    lane = str(lane or "").strip().lower()
    policy = load(create=True) if policy is None else policy
    tier = str((policy.get("routing") or {}).get(lane) or fallback).strip().lower()
    return tier if tier in BASE_LOCAL_TIERS else fallback


def format_policy(policy=None) -> str:
    policy = load(create=True) if policy is None else policy
    lines = [
        "Sonder Runtime local model policy",
        "  path: %s" % policy.get("path", policy_path()),
        "  revision: %s | source: %s" % (
            policy.get("revision", 0), policy.get("source", ""),
        ),
    ]
    if policy.get("error"):
        lines.append("  ERROR: %s (safe defaults active)" % policy["error"])
    for notice in policy.get("tool_lane_notices") or ():
        lines.append(f"  WARNING: {notice}")
    lines.append("  local models:")
    for tier in LOCAL_TIERS:
        model = policy["local_models"].get(tier) or ""
        if not model:
            lines.append(
                "    %s: (unset - capability routing falls back to a base tier)"
                % tier
            )
            continue
        lines.append("    %s: %s" % (tier, model))
    lines.append("  embeddings: %s" % policy.get("embedding_model", _model_lists.load().values["default_embedding_model"]))
    lines.append("  execution lanes:")
    for lane in ROUTING_LANES:
        tier = policy["routing"][lane]
        lines.append("    %s: %s -> %s" % (
            lane, tier, policy["local_models"][tier],
        ))
    npu = policy.get("npu") or DEFAULT_NPU
    if feature_gates.enabled(feature_gates.NPU):
        npu_text = "mode=%s (routing=%s, embeddings=%s)" % (
            npu.get("mode", "off"), npu.get("routing") or "-", npu.get("embeddings") or "-",
        )
    else:
        npu_text = "mode=off (%s; stored mode=%s)" % (
            feature_gates.effective_npu_note(), npu.get("mode", "off"),
        )
    lines.append("  npu accelerator: " + npu_text)
    lines.append("  " + format_long_context_overflow(policy))
    for provider, tiers in sorted((policy.get("provider_models") or {}).items()):
        lines.append("  %s tier models (used only where that provider is bound): %s" % (
            provider, ", ".join("%s=%s" % item for item in tiers.items()) or "-",
        ))
    lines.extend("  " + line for line in _context_fit_lines(policy))
    lines.append("  " + format_tool_lane_denied_models(policy))
    lines.extend("  " + line for line in _model_lists.describe())
    lines.extend("  " + line for line in _model_tool_policy.describe())
    lines.extend("  " + line for line in _model_tool_grants.describe_lines(
        legacy_section=policy.get("tool_lane_denied_models"),
    ))
    lines.append("  " + format_reference_lookup(policy))
    lines.append("  cloud tiers remain separate explicit opt-in configuration")
    return "\n".join(lines)


def _context_fit_lines(policy) -> list:
    """Long-context tier plus each tier's effective context (caches only, no I/O)."""
    try:
        from sonder_runtime.adapters.inference.context_fit_route import tier_context_lines

        return tier_context_lines(policy)
    except Exception as exc:  # noqa: BLE001 - status must render
        return ["context fit: status unavailable (%s)" % type(exc).__name__]


def format_tool_lane_denied_models(policy=None) -> str:
    """One status line for the models blocked from tool-using lanes."""
    policy = load(create=True) if policy is None else policy
    deny = tool_lane_deny_list(policy)
    source = "defaults plus policy file" if deny.extended else "defaults only"
    line = "tool-lane blocked models (chat by name only; %s): names=%s prefixes=%s" % (
        source, ", ".join(sorted(deny.names)) or "-", ", ".join(deny.prefixes) or "-",
    )
    if not deny.floor.available:
        line += " [shipped model tool policy unavailable: every tool-using lane refuses every model]"
    elif deny.overlay_problem:
        line += " [operator overlay unusable: every tool-using lane refuses every model]"
    elif not deny.readable:
        line += " [policy file unreadable: caller-named models refused in tool lanes]"
    return line


def format_reference_lookup(policy=None) -> str:
    """One status line for the reference lookup (see the lookup service)."""
    policy = load(create=True) if policy is None else policy
    return "reference lookup: " + _lookup_state.status_line(reference_lookup_rule(policy))


def diagnostics_lines(policy) -> list:
    """The ``runtime policy`` and ``reference lookup`` lines of ``diagnostics``."""
    state = f"ERROR {policy['error']}" if policy.get("error") else "ok"
    return [
        f"  runtime policy: revision={policy.get('revision', 0)} {state} ({policy.get('path', policy_path())})",
        f"  reference lookup: {_lookup_state.status_line(reference_lookup_rule(policy))}",
    ]


def format_long_context_overflow(policy=None, env=None) -> str:
    """One status line for the long-context overflow settings in force."""
    policy = load(create=True) if policy is None else policy
    settings = long_context_overflow(policy, env)
    model = settings["model"] or (
        (policy.get("local_models") or {}).get("reasoning") or ""
    )
    model_text = (
        "%s (reasoning tier)" % model if model and not settings["model"]
        else model or "(unset: bind a reasoning tier or set a model)"
    )
    line = "long-context overflow: %s (threshold %d tokens -> %s on the %s pool)" % (
        "on" if settings["enabled"] else "off",
        settings["threshold_tokens"], model_text, settings["provider"],
    )
    if settings["overrides"]:
        line += " [environment overrides: %s]" % ", ".join(settings["overrides"])
    if settings["error"]:
        line += " [ignored invalid environment: %s]" % settings["error"]
    return line


OVERFLOW_USAGE = (
    "usage: /runtime overflow [status|on|off|threshold <tokens>|model <local-model>]\n"
    "  on/off          switch a turn whose estimated prompt exceeds the threshold\n"
    "                  from its local tier to the overflow model on the Ollama pool\n"
    "  threshold <n>   estimated prompt tokens that trigger it (at least %d)\n"
    "  model <name>    the overflow model; 'model' alone uses the reasoning tier's\n"
    "Cloud models are never accepted. SONDER_LONG_CONTEXT_OVERFLOW, "
    "SONDER_LONG_CONTEXT_THRESHOLD and SONDER_LONG_CONTEXT_MODEL override the policy."
    % _rules.OVERFLOW_MIN_THRESHOLD
)


def overflow_command(text: str) -> str:
    """``/runtime overflow on|off|status|threshold <tokens>|model <name>``."""
    words = str(text or "").split()
    action = words[0].lower() if words else "status"
    if action in ("status", "show") and len(words) <= 1:
        return format_long_context_overflow()
    if action == "on" and len(words) == 1:
        change = {"enabled": True}
    elif action == "off" and len(words) == 1:
        change = {"enabled": False}
    elif action == "threshold" and len(words) == 2:
        change = {"threshold_tokens": words[1]}
    elif action == "model" and len(words) <= 2:
        change = {"model": words[1] if len(words) == 2 else ""}
    else:
        return OVERFLOW_USAGE
    try:
        policy = update(long_context_overflow=change, source="/runtime overflow")
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        return "long-context overflow not changed: %s" % exc
    return format_long_context_overflow(policy)
