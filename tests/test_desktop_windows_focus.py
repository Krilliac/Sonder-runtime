"""Unit tests for Win32 window focus handling in gated desktop computer use."""
from __future__ import annotations

import contextlib
import types

import pytest

from sonder_runtime.adapters.desktop import windows


class _FakeUser32:
    def __init__(
        self,
        *,
        foreground_seq: list[int],
        thread_by_hwnd: dict[int, int] | None = None,
        attach_ok: bool = True,
        switch_sets_fg: bool = False,
        valid_hwnds: set[int] | None = None,
        iconic_hwnds: set[int] | None = None,
    ) -> None:
        self.calls: list[tuple[str, tuple[object, ...]]] = []
        self._fg = list(foreground_seq)
        self._thread_by_hwnd = dict(thread_by_hwnd or {})
        self._attach_ok = attach_ok
        self._switch_sets_fg = switch_sets_fg
        self._valid = set(valid_hwnds if valid_hwnds is not None else {100})
        self._iconic = set(iconic_hwnds or set())
        self.attached: set[tuple[int, int]] = set()
        self.raise_on_bring = False

    def IsWindow(self, hwnd: int) -> bool:
        return hwnd in self._valid

    def IsIconic(self, hwnd: int) -> bool:
        return hwnd in self._iconic

    def ShowWindow(self, hwnd: int, cmd: int) -> bool:
        self.calls.append(("ShowWindow", (hwnd, cmd)))
        if cmd == 9:
            self._iconic.discard(hwnd)
        return True

    def GetForegroundWindow(self) -> int:
        if len(self._fg) > 1:
            return self._fg.pop(0)
        return self._fg[0]

    def GetWindowThreadProcessId(self, hwnd: int, pid_ptr) -> int:
        return self._thread_by_hwnd.get(hwnd, 0)

    def AttachThreadInput(self, src: int, dst: int, attach: bool) -> bool:
        self.calls.append(("AttachThreadInput", (src, dst, attach)))
        if not self._attach_ok:
            return False
        if attach:
            self.attached.add((src, dst))
        else:
            self.attached.discard((src, dst))
        return True

    def BringWindowToTop(self, hwnd: int) -> bool:
        self.calls.append(("BringWindowToTop", (hwnd,)))
        return True

    def SetForegroundWindow(self, hwnd: int) -> bool:
        if self.raise_on_bring:
            raise OSError("ctypes call failed")
        self.calls.append(("SetForegroundWindow", (hwnd,)))
        return True

    def SwitchToThisWindow(self, hwnd: int, alt_tab: bool) -> None:
        self.calls.append(("SwitchToThisWindow", (hwnd, alt_tab)))
        if self._switch_sets_fg:
            self._fg = [hwnd]


def _patch_api(monkeypatch, user32: _FakeUser32, current_tid: int = 10) -> None:
    fake_api = types.SimpleNamespace(
        user32=user32,
        kernel32=types.SimpleNamespace(GetCurrentThreadId=lambda: current_tid),
    )

    @contextlib.contextmanager
    def _fake_pixels():
        yield fake_api

    monkeypatch.setattr(windows, "_physical_pixels", _fake_pixels)
    monkeypatch.setattr(windows.time, "sleep", lambda _s: None)


def test_focus_attaches_both_threads_and_detaches(monkeypatch):
    user32 = _FakeUser32(
        foreground_seq=[50, 100, 100],
        thread_by_hwnd={50: 20, 100: 30},
    )
    _patch_api(monkeypatch, user32, current_tid=10)

    windows.focus(100)

    assert not any(name == "ShowWindow" for name, _ in user32.calls)
    assert ("AttachThreadInput", (10, 20, True)) in user32.calls
    assert ("AttachThreadInput", (10, 30, True)) in user32.calls
    assert ("AttachThreadInput", (10, 30, False)) in user32.calls
    assert ("AttachThreadInput", (10, 20, False)) in user32.calls
    assert user32.attached == set()
    assert not any(name == "SwitchToThisWindow" for name, _ in user32.calls)


def test_focus_falls_back_to_switch_to_this_window_when_foreground_lock_holds(
    monkeypatch,
):
    user32 = _FakeUser32(
        foreground_seq=[50, 50],
        thread_by_hwnd={50: 20, 100: 30},
        attach_ok=False,
        switch_sets_fg=True,
    )
    _patch_api(monkeypatch, user32, current_tid=10)

    windows.focus(100)

    assert ("SwitchToThisWindow", (100, False)) in user32.calls
    assert user32.calls[-1] == ("SetForegroundWindow", (100,))
    assert not any(name == "AttachThreadInput" and args[2] is False for name, args in user32.calls)


def test_focus_still_raises_target_moved_when_windows_refuses_foreground(monkeypatch):
    user32 = _FakeUser32(
        foreground_seq=[50, 50, 50],
        thread_by_hwnd={50: 20, 100: 30},
        attach_ok=False,
        switch_sets_fg=False,
    )
    _patch_api(monkeypatch, user32, current_tid=10)

    with pytest.raises(windows.TargetMoved, match="refused to bring the window to the front"):
        windows.focus(100)


def test_focus_skips_second_attach_when_target_shares_foreground_thread(monkeypatch):
    user32 = _FakeUser32(foreground_seq=[50, 100, 100], thread_by_hwnd={50: 20, 100: 20})
    _patch_api(monkeypatch, user32, current_tid=10)

    windows.focus(100)

    attaches = [args for name, args in user32.calls if name == "AttachThreadInput" and args[2]]
    assert attaches == [(10, 20, True)]
    assert user32.attached == set()


def test_focus_skips_attach_for_own_thread(monkeypatch):
    user32 = _FakeUser32(foreground_seq=[50, 100, 100], thread_by_hwnd={50: 20, 100: 10})
    _patch_api(monkeypatch, user32, current_tid=10)

    windows.focus(100)

    attaches = [args for name, args in user32.calls if name == "AttachThreadInput" and args[2]]
    assert attaches == [(10, 20, True)]


def test_focus_without_switch_to_this_window_export_raises_target_moved(monkeypatch):
    user32 = _FakeUser32(foreground_seq=[50], thread_by_hwnd={50: 20, 100: 30}, attach_ok=False)
    _patch_api(monkeypatch, user32, current_tid=10)
    monkeypatch.setattr(_FakeUser32, "SwitchToThisWindow", property(lambda self: (_ for _ in ()).throw(AttributeError("gone"))))

    with pytest.raises(windows.TargetMoved, match="SwitchToThisWindow is unavailable"):
        windows.focus(100)


def test_focus_detaches_both_threads_when_foreground_call_raises(monkeypatch):
    user32 = _FakeUser32(foreground_seq=[50], thread_by_hwnd={50: 20, 100: 30})
    user32.raise_on_bring = True
    _patch_api(monkeypatch, user32, current_tid=10)

    with pytest.raises(OSError):
        windows.focus(100)

    assert ("AttachThreadInput", (10, 20, True)) in user32.calls
    assert ("AttachThreadInput", (10, 30, True)) in user32.calls
    assert ("AttachThreadInput", (10, 30, False)) in user32.calls
    assert ("AttachThreadInput", (10, 20, False)) in user32.calls
    assert user32.attached == set()
