"""Tiny source-file live reload helper for long-running sonder processes.

This is deliberately conservative: it reloads already-imported helper modules at
request/tool boundaries when their source file's mtime changes. It does not try
to mutate active stack frames or native extensions. ``reloadable_mcp.py`` owns
the separate atomic whole-server/tool-registry refresh boundary.
"""
import ast
import importlib
import importlib.util
import os
import sys
import threading
import types


_LOCK = threading.RLock()
_MTIMES = {}
_SIGNATURES = {}
_ERRORS = {}


def enabled():
    return os.environ.get("SONDER_LIVE_RELOAD", "1").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


def _source_path(module):
    path = getattr(module, "__file__", None)
    if not path:
        return None
    if path.endswith((".pyc", ".pyo")):
        path = os.path.splitext(path)[0] + ".py"
    if not path.endswith(".py"):
        return None
    return os.path.abspath(path)


def _mtime(module):
    path = _source_path(module)
    if not path or not os.path.exists(path):
        return None
    return os.path.getmtime(path)


def _signature(module):
    path = _source_path(module)
    if not path or not os.path.exists(path):
        return None
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return stat.st_mtime_ns, stat.st_size


def prime_modules(module_names):
    """Record helper source state immediately after the host imports it.

    Without this startup boundary, the first request after an on-disk edit can
    mistake the edited file for the baseline even though ``sys.modules`` still
    contains the older code.  Existing baselines are never overwritten.
    """
    if not enabled():
        return
    with _LOCK:
        for name in module_names:
            module = sys.modules.get(name)
            if module is None:
                continue
            signature = _signature(module)
            if signature is None:
                continue
            _SIGNATURES.setdefault(name, signature)
            _MTIMES.setdefault(name, signature[0] / 1_000_000_000)


def reload_changed_modules(module_names):
    """Reload named modules whose source mtime changed.

    Returns a dict of name -> module for names that were imported/reloaded. The
    first observation records the mtime without reloading, so calling this at
    startup is harmless.
    """
    if not enabled():
        return {}
    changed = {}
    with _LOCK:
        for name in module_names:
            module = sys.modules.get(name)
            if module is None:
                try:
                    module = importlib.import_module(name)
                except Exception:
                    continue
            signature = _signature(module)
            if signature is None:
                continue
            mtime = signature[0] / 1_000_000_000
            old = _MTIMES.get(name)
            old_signature = _SIGNATURES.get(name)
            if old is None or old_signature is None:
                _MTIMES[name] = mtime
                _SIGNATURES[name] = signature
                changed[name] = module
                continue
            if signature == old_signature:
                # Unchanged: do NOT report it as changed. This branch used to
                # add the module to `changed`, contradicting the function's name
                # and its docstring ("names that were imported/reloaded") and
                # making every caller rebind every watched module on every
                # request. Rebinding an unchanged module to itself is harmless,
                # so the bug was latent, but the returned set was wrong.
                continue
            try:
                module = _stage_module_reload(module)
            except Exception as exc:
                _ERRORS[name] = "%s: %s" % (exc.__class__.__name__, exc)
                changed[name] = module
                continue
            _ERRORS.pop(name, None)
            refreshed_signature = _signature(module) or signature
            _SIGNATURES[name] = refreshed_signature
            _MTIMES[name] = refreshed_signature[0] / 1_000_000_000
            changed[name] = module
    return changed


def _stage_module_reload(module):
    """Execute replacement source before publishing a module to callers.

    ``importlib.reload`` deliberately preserves a module dictionary.  That is
    convenient for interactive sessions, but it makes source removal unsafe in
    a long-running service: deleting a permission check or a deprecated helper
    from a deployed file leaves the old symbol callable in the live module.

    Build a fresh module object instead.  Its source executes without changing
    ``sys.modules``; only a fully initialized candidate replaces every alias
    that referred to the old object.  A syntax/import/runtime failure therefore
    leaves the old module and all of its aliases exactly as they were.
    """
    spec = getattr(module, "__spec__", None)
    loader = getattr(spec, "loader", None)
    if spec is None or loader is None:
        raise ImportError("module has no reloadable import specification")
    candidate = importlib.util.module_from_spec(spec)
    # A helper may deliberately preserve a process-owned resource with the
    # established ``if "_STATE" not in globals()`` guard.  A clean module is
    # still required to make source removals effective, so carry over only
    # those private names which the *new* source explicitly retains.  Removed
    # guards/resources are not inherited and public retired symbols never are.
    for name in _reload_preserved_state_names(spec):
        if name in module.__dict__:
            candidate.__dict__[name] = module.__dict__[name]
    loader.exec_module(candidate)
    # Compatibility aliases (for example ``workflow_store`` pointing at its
    # packaged adapter) must move together.  Publish only after execution has
    # succeeded so no alias observes a half-executed candidate.
    # Modules that used ``import helper`` keep the old module object in their
    # globals even after sys.modules moves.  Rebind those direct references
    # before publication so unchanged importers cannot execute stale helpers.
    for importer in tuple(sys.modules.values()):
        if not isinstance(importer, types.ModuleType) or importer is module:
            continue
        for attr, value in tuple(vars(importer).items()):
            if value is module:
                setattr(importer, attr, candidate)
    aliases = [name for name, value in tuple(sys.modules.items()) if value is module]
    for alias in aliases:
        sys.modules[alias] = candidate
    return candidate


def _reload_preserved_state_names(spec):
    """Return private globals the replacement source explicitly preserves."""
    try:
        source = spec.loader.get_source(spec.name)
        tree = ast.parse(source or "")
    except (AttributeError, OSError, SyntaxError, TypeError):
        return ()
    names = []
    for statement in tree.body:
        if not isinstance(statement, ast.If):
            continue
        test = statement.test
        if not (
            isinstance(test, ast.Compare)
            and len(test.ops) == 1
            and isinstance(test.ops[0], ast.NotIn)
            and len(test.comparators) == 1
            and isinstance(test.left, ast.Constant)
            and isinstance(test.left.value, str)
            and test.left.value.startswith("_")
        ):
            continue
        target = test.comparators[0]
        if not (
            isinstance(target, ast.Call)
            and isinstance(target.func, ast.Name)
            and target.func.id == "globals"
            and not target.args
            and not target.keywords
        ):
            continue
        names.append(test.left.value)
        # A guard keyed on one name usually initializes several siblings
        # (``_OWNER_ID`` plus ``_OWNER_REGISTERED``, ``_HEARTBEAT_THREAD`` ...).
        # Carrying only the tested name made the guard skip on reload while
        # the siblings were never bound, so the first use raised NameError.
        # Carry every private name the guarded block itself binds.
        for inner in statement.body:
            if isinstance(inner, ast.Assign):
                targets = inner.targets
            elif isinstance(inner, ast.AnnAssign):
                targets = [inner.target]
            else:
                continue
            for target_node in targets:
                for node in ast.walk(target_node):
                    if (
                        isinstance(node, ast.Name)
                        and node.id.startswith("_")
                        and node.id not in names
                    ):
                        names.append(node.id)
    return tuple(names)


def watched_modules():
    """Names of the modules this process reloads when their source changes."""
    with _LOCK:
        return sorted(_SIGNATURES)


def snapshot(module_names):
    rows = []
    with _LOCK:
        for name in module_names:
            module = sys.modules.get(name)
            path = _source_path(module) if module is not None else None
            rows.append({
                "name": name,
                "path": path or "",
                "mtime": _MTIMES.get(name),
                "loaded": module is not None,
                "error": _ERRORS.get(name, ""),
            })
    return rows


def deploy_health_command(executable=None):
    """Build the post-deploy health probe command for ``/selfmod deploy``.

    Under ``python -m sonder_runtime``, ``runtime/`` is added only to the
    parent process's ``sys.path``, not to ``PYTHONPATH``.  Prepend the deployed
    repository root and its ``runtime/`` and ``scripts/`` directories so the
    child imports the deployed ``server`` module in both ``runtime/`` and flat
    test layouts.
    """
    return [
        executable or sys.executable,
        "-c",
        "import os, sys; root = os.getcwd(); "
        "sys.path[:0] = [root, os.path.join(root, 'runtime'), os.path.join(root, 'scripts')]; "
        "import server; print(server.status())",
    ]


def module_names_for_paths(paths, watched=None, repo_root=None):
    """Map repository-relative Python paths to live-reloadable module names."""
    candidates = set()
    resolved_targets = set()
    base = os.path.abspath(os.fspath(repo_root)) if repo_root is not None else None
    for raw in paths or ():
        rel = str(raw or "").replace("\\", "/").strip()
        while rel.startswith("./"):
            rel = rel[2:]
        rel = rel.lstrip("/")
        if not rel.endswith(".py"):
            continue
        if base is not None:
            resolved_targets.add(os.path.normcase(os.path.abspath(os.path.join(base, rel))))
        stem = rel[:-len("/__init__.py")] if rel.endswith("/__init__.py") else rel[:-3]
        if stem and stem != "__init__":
            candidates.add(stem.replace("/", "."))
        if rel.startswith("runtime/"):
            sub = rel[len("runtime/"):]
            sub_stem = sub[:-len("/__init__.py")] if sub.endswith("/__init__.py") else sub[:-3]
            if sub_stem and sub_stem != "__init__":
                candidates.add(sub_stem.replace("/", "."))
    if watched is None:
        return candidates
    watched_set = set(watched)
    matched = candidates & watched_set
    if resolved_targets:
        for name in watched_set - matched:
            source = _source_path(sys.modules.get(name))
            if source and os.path.normcase(source) in resolved_targets:
                matched.add(name)
    return matched
