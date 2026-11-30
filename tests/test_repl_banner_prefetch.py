"""Banner prefetch: one value per REPL session, and no imports on the worker."""
import threading

from sonder_runtime.interfaces.repl import repl


def test_late_discarded_prefetch_cannot_overwrite_the_next_sessions_value(monkeypatch):
    release_old = threading.Event()
    old_started = threading.Event()
    calls = []

    def fake_read(reader=None):
        calls.append(None)
        if len(calls) == 1:
            old_started.set()
            release_old.wait(5)
            return {"session": "old"}
        return {"session": "new"}

    monkeypatch.setattr(repl, "_read_banner_source", fake_read)
    repl.discard_banner_prefetch()
    try:
        old_thread = repl.prefetch_banner_source()
        assert old_started.wait(5)
        repl.discard_banner_prefetch()

        new_thread = repl.prefetch_banner_source()
        new_thread.join(5)
        release_old.set()
        old_thread.join(5)
        assert not old_thread.is_alive()

        assert repl._banner_source() == {"session": "new"}
    finally:
        release_old.set()
        repl.discard_banner_prefetch()


def test_prefetched_value_is_consumed_once(monkeypatch):
    monkeypatch.setattr(repl, "_read_banner_source", lambda reader=None: {"n": 1})
    repl.discard_banner_prefetch()
    repl.prefetch_banner_source().join(5)
    assert repl._banner_source() == {"n": 1}
    monkeypatch.setattr(repl, "_read_banner_source", lambda reader=None: {"n": 2})
    assert repl._banner_source() == {"n": 2}


class _ThreadRecordingRuntime:
    """Stands in for the lazy legacy proxy, whose first access imports ``server``.

    Every attribute lookup records the thread it ran on; the status call
    records its own thread separately.
    """

    def __init__(self, fail_lookup=False):
        self.lookup_threads = []
        self.call_threads = []
        self.fail_lookup = fail_lookup

    def __getattr__(self, name):
        self.lookup_threads.append(threading.current_thread())
        if self.fail_lookup:
            raise ImportError("legacy runtime import failed")
        if name != "runtime_source_update_status_data":
            raise AttributeError(name)

        def status(refresh=True):
            self.call_threads.append(threading.current_thread())
            return {"refresh": refresh}

        return status


def test_prefetch_resolves_the_runtime_on_the_caller_thread(monkeypatch):
    # Regression for the Python 3.14 REPL startup _DeadlockError: the worker
    # imported ``server`` through the proxy while the main thread was
    # importing ``bootstrap.app``. Resolution must finish before the worker
    # starts, so the worker never triggers an import.
    runtime = _ThreadRecordingRuntime()
    monkeypatch.setattr(repl, "_legacy_runtime", runtime)
    repl.discard_banner_prefetch()
    caller = threading.current_thread()
    try:
        worker = repl.prefetch_banner_source()
        assert runtime.lookup_threads == [caller]
        worker.join(5)
        assert not worker.is_alive()
        assert runtime.lookup_threads == [caller]
        assert runtime.call_threads == [worker]
        assert repl._banner_source() == {"refresh": False}
    finally:
        repl.discard_banner_prefetch()


def test_failed_resolution_leaves_the_worker_off_the_runtime(monkeypatch):
    runtime = _ThreadRecordingRuntime(fail_lookup=True)
    monkeypatch.setattr(repl, "_legacy_runtime", runtime)
    repl.discard_banner_prefetch()
    caller = threading.current_thread()
    try:
        worker = repl.prefetch_banner_source()
        worker.join(5)
        assert not worker.is_alive()
        assert runtime.lookup_threads == [caller]
        assert runtime.call_threads == []
        assert repl._banner_source() == {}
    finally:
        repl.discard_banner_prefetch()
