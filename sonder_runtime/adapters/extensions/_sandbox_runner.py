"""Bootstrap wrapper that installs an unremovable CPython audit sandbox for extensions."""
from __future__ import annotations

import json
import os
import runpy
import sys
import threading

_ENV_KEY = "_SONDER_EXT_SANDBOX"
_TLS = threading.local()

_NET_EVENTS = frozenset({
    "socket.__new__",
    "socket.bind",
    "socket.connect",
    "socket.sendto",
    "socket.sendmsg",
    "socket.getaddrinfo",
    "socket.gethostbyname",
    "socket.gethostbyaddr",
    "socket.getnameinfo",
    "urllib.Request",
})
_SUBPROCESS_EVENTS = frozenset({
    "subprocess.Popen",
    "os.system",
    "os.exec",
    "os.spawn",
    "os.posix_spawn",
    "os.fork",
    "os.forkpty",
})
_NATIVE_EVENTS = frozenset({
    "ctypes.dlopen",
    "ctypes.dlsym",
    "ctypes.cdata",
})
_FS_SINGLE_WRITE_EVENTS = frozenset({
    "os.mkdir",
    "os.rmdir",
    "os.remove",
    "os.unlink",
    "os.chmod",
    "os.chown",
    "os.lchown",
    "os.truncate",
    "os.utime",
})
_FS_PAIR_WRITE_EVENTS = frozenset({
    "os.rename",
    "os.replace",
})
_FS_LINK_EVENTS = frozenset({
    "os.symlink",
    "os.link",
})
_FS_DIR_READ_EVENTS = frozenset({
    "os.listdir",
    "os.scandir",
})
_WRITE_FLAGS = (
    os.O_WRONLY
    | os.O_RDWR
    | os.O_CREAT
    | os.O_TRUNC
    | os.O_APPEND
)


def _norm_root(path: str) -> str:
    return os.path.normcase(os.path.realpath(path))


def _stdlib_roots() -> tuple[str, ...]:
    candidates = {
        sys.prefix,
        sys.base_prefix,
        sys.exec_prefix,
        sys.base_exec_prefix,
        os.path.dirname(os.__file__),
    }
    roots: list[str] = []
    for item in candidates:
        if item:
            try:
                roots.append(_norm_root(item))
            except OSError:
                continue
    return tuple(sorted(set(roots)))


def _inside_prefixes(path_value: object, prefixes: tuple[str, ...]) -> bool:
    if not prefixes:
        return False
    try:
        raw = os.fsdecode(path_value)  # type: ignore[arg-type]
    except TypeError:
        return False
    if not raw or "\x00" in raw:
        return False
    try:
        resolved = _norm_root(raw)
    except OSError:
        return False
    for prefix in prefixes:
        sep = "" if prefix.endswith(os.sep) else os.sep
        if resolved == prefix or resolved.startswith(prefix + sep):
            return True
    return False


def _is_pseudo_device(path_value: object) -> bool:
    try:
        raw = os.fsdecode(path_value)  # type: ignore[arg-type]
    except TypeError:
        return False
    norm = os.path.normcase(raw)
    return norm in {os.path.normcase(os.devnull), "/dev/urandom", "/dev/random"}


def _install_sandbox(sandbox_cwd: str, permissions: frozenset[str]) -> None:
    allow_net = "network" in permissions
    allow_fs_read = bool({"filesystem", "filesystem.read", "read"} & permissions)
    allow_fs_write = bool({"filesystem", "filesystem.write", "write"} & permissions)
    allow_subprocess = "subprocess" in permissions
    allow_native = "native" in permissions

    sandbox_prefixes = (_norm_root(sandbox_cwd),) if sandbox_cwd else ()
    read_prefixes = tuple(dict.fromkeys((*sandbox_prefixes, *_stdlib_roots())))

    def _audit(event: str, args: tuple[object, ...]) -> None:
        if getattr(_TLS, "busy", False):
            return
        _TLS.busy = True
        try:
            if event in _NET_EVENTS:
                if not allow_net:
                    raise PermissionError("extension permission 'network' is not granted")
                return
            if event in _SUBPROCESS_EVENTS:
                if not allow_subprocess:
                    raise PermissionError("extension permission 'subprocess' is not granted")
                return
            if event in _NATIVE_EVENTS:
                if not allow_native:
                    raise PermissionError("extension permission 'native' is not granted")
                return
            if event == "open":
                path_arg, mode, flags = args[0], args[1], args[2]
                if isinstance(path_arg, int):
                    return
                if isinstance(path_arg, str) and path_arg.startswith("<") and path_arg.endswith(">"):
                    return
                flag_int = flags if isinstance(flags, int) else 0
                is_write = bool(flag_int & _WRITE_FLAGS) or (
                    isinstance(mode, str) and any(ch in mode for ch in ("w", "a", "+", "x"))
                )
                if is_write:
                    if not allow_fs_write and not _inside_prefixes(path_arg, sandbox_prefixes):
                        raise PermissionError(
                            "extension permission 'filesystem.write' is not granted"
                        )
                elif (
                    not allow_fs_read
                    and not _is_pseudo_device(path_arg)
                    and not _inside_prefixes(path_arg, read_prefixes)
                ):
                    raise PermissionError(
                        "extension permission 'filesystem.read' is not granted"
                    )
                return
            if event in _FS_SINGLE_WRITE_EVENTS:
                target = args[0]
                if isinstance(target, int):
                    if not allow_fs_write and not sandbox_prefixes:
                        raise PermissionError(
                            "extension permission 'filesystem.write' is not granted"
                        )
                elif not allow_fs_write and not _inside_prefixes(target, sandbox_prefixes):
                    raise PermissionError(
                        "extension permission 'filesystem.write' is not granted"
                    )
                return
            if event in _FS_PAIR_WRITE_EVENTS:
                src, dst = args[0], args[1]
                if not allow_fs_write and (
                    not _inside_prefixes(src, sandbox_prefixes)
                    or not _inside_prefixes(dst, sandbox_prefixes)
                ):
                    raise PermissionError(
                        "extension permission 'filesystem.write' is not granted"
                    )
                return
            if event in _FS_LINK_EVENTS:
                if not allow_fs_write:
                    raise PermissionError(
                        "extension permission 'filesystem.write' is not granted"
                    )
                return
            if event in _FS_DIR_READ_EVENTS:
                target = args[0] if args else None
                if target is None:
                    if not allow_fs_read and not _inside_prefixes(".", read_prefixes):
                        raise PermissionError(
                            "extension permission 'filesystem.read' is not granted"
                        )
                elif (
                    not isinstance(target, int)
                    and not allow_fs_read
                    and not _inside_prefixes(target, read_prefixes)
                ):
                    raise PermissionError(
                        "extension permission 'filesystem.read' is not granted"
                    )
        finally:
            _TLS.busy = False

    sys.addaudithook(_audit)


def _main() -> None:
    raw_cfg = os.environ.pop(_ENV_KEY, None)
    if not raw_cfg:
        raise RuntimeError("missing extension sandbox configuration")
    cfg = json.loads(raw_cfg)
    sandbox_cwd = str(cfg.get("cwd") or "")
    permissions = frozenset(str(item) for item in cfg.get("permissions", ()))

    rest = list(sys.argv[1:])
    while rest and rest[0] in {"-u", "-B", "-O", "-OO", "-E", "-s", "-S", "-I"}:
        rest.pop(0)
    if not rest:
        raise RuntimeError("missing extension entrypoint")

    if rest[0] == "-c":
        if len(rest) < 2:
            raise RuntimeError("missing -c payload")
        code_text = rest[1]
        sys.argv = ["-c", *rest[2:]]
        compiled = compile(code_text, "<string>", "exec")
        _install_sandbox(sandbox_cwd, permissions)
        exec(compiled, {"__name__": "__main__", "__builtins__": __builtins__})  # noqa: S102
        return

    if rest[0] == "-m":
        if len(rest) < 2:
            raise RuntimeError("missing -m module")
        module_name = rest[1]
        sys.argv = [module_name, *rest[2:]]
        _install_sandbox(sandbox_cwd, permissions)
        runpy.run_module(module_name, run_name="__main__", alter_sys=True)
        return

    script_path = rest[0]
    with open(script_path, "rb") as handle:
        source = handle.read()
    compiled = compile(source, script_path, "exec")
    sys.argv = rest
    _install_sandbox(sandbox_cwd, permissions)
    exec(  # noqa: S102
        compiled,
        {"__name__": "__main__", "__file__": script_path, "__builtins__": __builtins__},
    )


if __name__ == "__main__":
    _main()
