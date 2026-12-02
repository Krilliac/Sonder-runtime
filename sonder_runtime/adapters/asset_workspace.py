"""The asset workspace: where generated packs live, and the one way to read them.

Generated asset packs, forge games and mesh output live in the asset
workspace (``<Sonder workspaces root>/assetgen`` by default), never in the
source checkout.  The workspace is writable by the model's file tools, so this
module also owns the single read chokepoint, :func:`require_read`: it rebases a
relative ``artifacts/generated/...`` path onto the workspace and runs the
ordinary secret/control-plane read guard on that same rebased path, with a
read-only grant of the workspace for the duration of the call.  Nothing here
adds the workspace to ``allowed_roots()`` for other tools.

State: none beyond the late-binding root provider registered by ``assetgen``.
Thread affinity: none; every function is stateless apart from that provider.
"""

from __future__ import annotations

import contextlib
import os
from collections.abc import Callable, Iterator
from pathlib import Path

import sonder_runtime.adapters.filesystem.file_ops as file_ops
from sonder_runtime.platform import paths


class AssetWorkspaceError(ValueError):
    """The asset workspace cannot be established safely (tools report it as ERROR)."""


def _is_within(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _inside_checkout(path: str) -> bool:
    """True inside this checkout, or inside any ancestor carrying Sonder markers.

    A plain git repository elsewhere does not count: only a directory with a
    ``.git`` entry AND a Sonder marker (``sonder_runtime/`` or a runtime
    ``server.py``) is a source checkout.  This mirrors
    ``creation_workspace._under_source_checkout`` without importing it (that
    module sits in an import cycle with the file tools).
    """
    resolved = Path(path).resolve(strict=False)
    here = Path(str(file_ops.workspace_root())).resolve(strict=False)
    if _is_within(resolved, here):
        return True
    for candidate in (resolved, *resolved.parents):
        if not (candidate / ".git").exists():
            continue
        if (
            (candidate / "sonder_runtime").is_dir()
            or (candidate / "runtime" / "server.py").is_file()
            or (candidate / "server.py").is_file()
        ):
            return True
    return False


def _is_link(path: Path) -> bool:
    is_junction = getattr(os.path, "isjunction", lambda value: False)
    return bool(
        path.is_symlink()
        or is_junction(str(path))
        or file_ops._is_reparse_point(path)
    )


def _link_component(path: str) -> str | None:
    """First link, junction or reparse point in ``path``, checked before resolving.

    The anchor is the user's home: links at or above it (a home moved behind a
    junction, a OneDrive placeholder, Silverblue's /home) are the user's own
    arrangement and are tolerated; every component below it, and the leaf, is
    checked. Outside home the anchor is the drive or filesystem root, and only
    a link directly under it (macOS /tmp, /var) is tolerated; the leaf is
    always checked.
    """
    current = os.path.abspath(path)
    home = os.path.abspath(os.path.expanduser("~"))
    try:
        under_home = (
            not home.startswith("~")
            and os.path.commonpath([os.path.normcase(home), os.path.normcase(current)])
            == os.path.normcase(home)
        )
    except ValueError:
        under_home = False
    if under_home:
        start, tolerate_first = home, False
    else:
        drive, _rest = os.path.splitdrive(current)
        start, tolerate_first = drive + os.sep, True
    parts = [piece for piece in os.path.relpath(current, start).split(os.sep) if piece and piece != "."]
    candidate = start
    for index, part in enumerate(parts):
        candidate = os.path.join(candidate, part)
        if tolerate_first and index == 0 and index != len(parts) - 1:
            continue
        if _is_link(Path(candidate)):
            return candidate
    return None


def _inside_projects_root(candidate: str) -> bool:
    """True when ``candidate`` is, or is inside, ``<default workspace root>/projects``."""
    base = paths.default_workspace_root()
    if base is None:
        return False
    projects = file_ops._resolve_best_effort(Path(base) / "projects")
    target = file_ops._resolve_best_effort(Path(candidate))
    return target == projects or file_ops._is_inside(target, projects)


def _check_override_breadth(candidate: str, label: str) -> None:
    """Refuse an override that is too broad to be a read grant.

    SONDER_ASSET_WORKSPACE grants read access to the five asset tools, so it
    may not be a drive or filesystem root, the user's home directory itself,
    or a folder that contains ``<default workspace root>/projects``.
    """
    resolved = file_ops._resolve_best_effort(Path(candidate))
    if resolved.parent == resolved:
        raise AssetWorkspaceError("%s cannot be a drive or filesystem root: %s" % (label, candidate))
    homes = {os.path.expanduser("~")}
    for name in ("USERPROFILE", "HOME"):
        value = os.environ.get(name, "").strip()
        if value:
            homes.add(value)
    for home in homes:
        if home != "~" and file_ops._resolve_best_effort(Path(home)) == resolved:
            raise AssetWorkspaceError("%s cannot be the user home directory: %s" % (label, candidate))
    base = paths.default_workspace_root()
    if base is not None:
        projects = file_ops._resolve_best_effort(Path(base) / "projects")
        if projects == resolved or file_ops._is_inside(projects, resolved):
            raise AssetWorkspaceError(
                "%s cannot contain the projects folder: %s" % (label, candidate)
            )


def _check_root(candidate: str, label: str) -> str:
    """Absolute, link-free below the anchor, outside any checkout; creates nothing.

    Also refused: a network spelling (before any filesystem call), a path
    containing ``os.pathsep`` (read roots are split on it), a credential-store
    component, and anything inside the projects folder.
    """
    try:
        candidate = file_ops._reject_network_path(candidate)
    except (PermissionError, ValueError) as exc:
        raise AssetWorkspaceError("%s is a network path: %s" % (label, exc)) from exc
    if not os.path.isabs(candidate):
        raise AssetWorkspaceError("%s must be an absolute path: %s" % (label, candidate))
    if os.pathsep in candidate:
        raise AssetWorkspaceError("%s may not contain %r: %s" % (label, os.pathsep, candidate))
    if file_ops.credential_part(Path(candidate).parts[1:]):
        raise AssetWorkspaceError("%s names a credential store location: %s" % (label, candidate))
    candidate = os.path.abspath(candidate)
    link = _link_component(candidate)
    if link:
        raise AssetWorkspaceError("%s uses a link, junction or reparse point: %s" % (label, link))
    if _inside_checkout(candidate):
        raise AssetWorkspaceError("%s cannot be inside a Sonder source checkout: %s" % (label, candidate))
    if _inside_projects_root(candidate):
        raise AssetWorkspaceError("%s cannot be inside the projects folder: %s" % (label, candidate))
    return candidate


def _default_workspace() -> str:
    """App-owned default: <Sonder workspaces root>/assetgen; nothing is created."""
    base = paths.default_workspace_root()
    if base is None:
        raise AssetWorkspaceError(
            "no user home is known to hold the asset workspace; "
            "set SONDER_DEFAULT_WORKSPACE_ROOT or SONDER_ASSET_WORKSPACE"
        )
    label = "default asset workspace"
    base_text = _check_root(str(base), label)
    return _check_root(os.path.join(base_text, "assetgen"), label)


def workspace_root(*, create: bool = True) -> str:
    r"""Root that generated asset packs must stay inside.

    Defaults to ``<Sonder workspaces root>/assetgen``
    (``%USERPROFILE%/Sonder/workspaces/assetgen`` on Windows,
    ``~/Sonder/workspaces/assetgen`` elsewhere), created on first use unless
    ``create`` is false (reads never create it); never inside the runtime
    checkout. It fails closed when no user home is known, or when the default
    root is relative, a link, or inside a checkout.
    SONDER_ASSET_WORKSPACE overrides it. A set override must be an existing
    absolute directory, with no component below the user home (or below the
    drive root) that is a symlink, junction or reparse point, outside this
    checkout and any Sonder source checkout (a plain git repository elsewhere
    is fine), and clear of credential-store names, the projects folder (neither
    inside it nor containing it), network spellings and ``os.pathsep``, and may
    not be a drive or filesystem root or the user home itself. The override is
    a read grant for the five asset tools, so it is kept narrow. An invalid override raises
    AssetWorkspaceError naming the variable; it never falls back to the
    default, so a typo cannot silently move or widen where packs are written.
    """
    override = os.environ.get("SONDER_ASSET_WORKSPACE", "").strip()
    if override:
        label = "SONDER_ASSET_WORKSPACE"
        candidate = _check_root(os.path.expanduser(override), label)
        _check_override_breadth(candidate, label)
        if not os.path.isdir(candidate):
            raise AssetWorkspaceError("%s is not an existing directory: %s" % (label, override))
        return candidate
    default = _default_workspace()
    if create:
        try:
            os.makedirs(default, exist_ok=True)
        except OSError as exc:
            raise AssetWorkspaceError(
                "cannot create the default asset workspace %s: %s" % (default, exc)
            ) from exc
    return default


_PROVIDER: Callable[[], str] | None = None


def register_root_provider(provider: Callable[[], str] | None) -> None:
    """Register the callable returning the workspace root (late binding for tests)."""
    global _PROVIDER
    _PROVIDER = provider


def read_root(root_fn: Callable[[], str] | None = None) -> str:
    """The workspace root for a read: never creates anything.

    ``root_fn``/the registered provider must be the non-creating variant
    (``assetgen.read_workspace_root``); with neither, ``workspace_root(create=False)``.
    """
    source = root_fn or _PROVIDER
    return source() if source is not None else workspace_root(create=False)


def rebase(path: object, root_fn: Callable[[], str] | None = None) -> str:
    """Rebase a relative ``artifacts/generated/...`` path onto the asset workspace.

    Absolute paths and every other relative path are returned unchanged.  When
    the workspace is unavailable this raises (fail closed); it never returns the
    path unchanged for an ``artifacts/generated`` spelling.
    """
    text = str(path or "").strip()
    if not text or os.path.isabs(os.path.expanduser(text)):
        return text
    normalized = os.path.normpath(text)
    posix = os.path.normcase(normalized).replace(os.sep, "/")
    if posix != "artifacts/generated" and not posix.startswith("artifacts/generated/"):
        return text
    return os.path.join(read_root(root_fn), normalized)


@contextlib.contextmanager
def read_reach(root_fn: Callable[[], str] | None = None) -> Iterator[None]:
    """Grant read-only reach into the asset workspace for the calls in the body."""
    try:
        root = read_root(root_fn)
    except ValueError:
        root = ""  # no workspace: no extra reach
    with file_ops.reach_scope(lambda: root):
        yield


def require_read(
    path: object,
    *,
    extra_roots: str = "",
    bypass: bool = False,
    developer_authorized: bool = False,
    root_fn: Callable[[], str] | None = None,
) -> Path:
    """The single read chokepoint: rebase, then guard the rebased path.

    The guard and the read use the same rebased string, and ``reach_scope``
    makes the workspace readable for this call only (it is not an allowed
    root, so nothing can write there through the file tools).
    """
    raw = file_ops._reject_network_path(str(path or ""))
    text = rebase(raw, root_fn)
    with read_reach(root_fn):
        resolved = file_ops.require_read_access(
            text,
            extra_roots=extra_roots,
            bypass=bypass,
            developer_authorized=developer_authorized,
        )
    if text != raw.strip() and not resolved.exists():
        legacy = Path(str(file_ops.workspace_root())) / os.path.normpath(raw.strip())
        if legacy.exists():
            raise AssetWorkspaceError(
                "not found in the asset workspace (%s); an older pack is at %s: "
                "pass that absolute path or move it" % (read_root(root_fn), legacy)
            )
    return resolved
