import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from commerce_ops.infrastructure.system import startup_integrity as checks


@pytest.mark.parametrize("mode", ["ok", "failed", "changed", "wal", "untrusted"])
def test_overlapping_only(tmp_path, monkeypatch, mode):
    path = tmp_path / "demo.db"
    path.write_bytes(b"synthetic")
    joined = threading.Event()
    monkeypatch.chdir(tmp_path)
    address = "ipc"  # 避免 macOS 的 Unix socket 路径长度限制
    def peer(sock):
        joined.set()
        return mode != "untrusted"
    monkeypatch.setattr(checks, "_address", lambda stamp: address)
    monkeypatch.setattr(checks, "_same_user", peer)
    started = threading.Event()
    calls = []
    def scan():
        calls.append(1)
        if len(calls) == 1:
            started.set()
            assert joined.wait(3)
            if mode == "changed":
                path.write_bytes(b"changed")
            if mode == "wal":
                (tmp_path / "demo.db-wal").touch()
        return mode != "failed"
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(checks.scan, str(path), scan)
        assert started.wait(3)
        second = pool.submit(checks.scan, str(path), scan)
        assert first.result() == second.result() == (mode != "failed")
    assert len(calls) == (1 if mode == "ok" else 2)
    before = len(calls)
    assert checks.scan(str(path), scan) == (mode != "failed")
    assert len(calls) == before + 1


def test_absent_source_and_unsupported_transport_do_not_skip_check(tmp_path, monkeypatch):
    monkeypatch.setattr(checks, "_address", lambda stamp: None)
    path = tmp_path / "source"
    assert checks.scan(str(path), lambda: False) is False
    path.touch()
    assert checks.scan(str(path), lambda: None) is None
