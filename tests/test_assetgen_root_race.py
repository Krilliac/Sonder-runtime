"""Concurrent first-use of a fresh asset root must not be refused as unsafe."""
import os
import threading

import pytest

import assetgen


def _fresh_workspace(monkeypatch, tmp_path, n):
    ws = tmp_path / ("ws%d" % n)
    ws.mkdir()
    monkeypatch.setattr(assetgen, "workspace_root", lambda: str(ws))
    return ws


def test_concurrent_first_use_of_fresh_asset_root(monkeypatch, tmp_path):
    failures = []
    for n in range(30):
        ws = _fresh_workspace(monkeypatch, tmp_path, n)
        assert not (ws / "artifacts").exists()
        barrier = threading.Barrier(4)

        def worker(i, ws=ws, barrier=barrier):
            try:
                barrier.wait(timeout=10)
                for _ in range(20):
                    target = assetgen.resolve_pack_dir("pack-%d" % i)
                    os.makedirs(target, exist_ok=True)
            except Exception as exc:  # noqa: BLE001 - recorded and asserted below
                failures.append("%s: %s" % (type(exc).__name__, exc))

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    assert failures == []


def test_inside_asset_root_agrees_before_and_after_root_exists(monkeypatch, tmp_path):
    ws = _fresh_workspace(monkeypatch, tmp_path, 0)
    target = os.path.join(assetgen.default_asset_root(), "pack")
    assert assetgen._inside_asset_root(target)
    os.makedirs(target)
    assert assetgen._inside_asset_root(target)
    assert assetgen._inside_asset_root(assetgen.default_asset_root())
    assert not assetgen._inside_asset_root(str(ws))


def test_symlink_escaping_asset_root_is_refused(monkeypatch, tmp_path):
    ws = _fresh_workspace(monkeypatch, tmp_path, 0)
    outside = ws / "elsewhere"
    outside.mkdir()
    root = ws / "artifacts" / "generated"
    root.mkdir(parents=True)
    link = root / "escape"
    try:
        os.symlink(str(outside), str(link), target_is_directory=True)
    except (OSError, NotImplementedError):
        if os.name == "nt":
            import subprocess
            res = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)],
                                 capture_output=True)
            if res.returncode != 0:
                pytest.skip("cannot create symlink or junction")
        else:
            pytest.skip("cannot create symlink")
    assert not assetgen._inside_asset_root(str(link / "pack"))
    with pytest.raises(ValueError):
        assetgen.resolve_pack_dir("pack", output_dir=os.path.join("artifacts", "generated", "escape"))
