"""原子文件 IO 原语测试（S1-03）。

覆盖 ``commerce_ops.infrastructure.paths`` 的原子写/读原语：O_EXCL 临时文件、
fsync 文件与父目录、os.replace 原子落位、异常清理且不覆盖旧目标、符号链接与目录
目标拒绝、并发同目标写、故障注入后旧/新完整状态不变量。测试只用 tmp_path。
"""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor

import pytest

from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    InvalidStateError,
)
from commerce_ops.infrastructure.paths import (
    atomic_write_bytes,
    fsync_directory,
    read_regular_file,
    write_file_synced,
)

BLOB_A = os.urandom(1 << 20)  # 1 MiB 便于并发交错
BLOB_B = os.urandom(1 << 20)


def _entries(directory: str) -> set[str]:
    return set(os.listdir(directory))


def test_atomic_write_creates_file_with_content_and_restrictive_mode(tmp_path) -> None:
    target = tmp_path / "out.bin"
    atomic_write_bytes(str(target), b"hello world")
    assert target.read_bytes() == b"hello world"
    assert _entries(str(tmp_path)) == {"out.bin"}  # 无临时文件残留


def test_atomic_write_overwrites_previous_complete_target(tmp_path) -> None:
    target = tmp_path / "out.bin"
    target.write_bytes(b"old content")
    atomic_write_bytes(str(target), b"new complete content")
    assert target.read_bytes() == b"new complete content"
    assert _entries(str(tmp_path)) == {"out.bin"}


def test_atomic_write_mode_is_restrictive(tmp_path) -> None:
    import stat

    target = tmp_path / "out.bin"
    atomic_write_bytes(str(target), b"x")
    assert stat.S_IMODE(os.stat(target).st_mode) & 0o077 == 0


def test_atomic_write_refuses_symlink_destination(tmp_path) -> None:
    real = tmp_path / "real.txt"
    real.write_bytes(b"precious")
    link = tmp_path / "link.txt"
    link.symlink_to(real.name)
    with pytest.raises(InvalidStateError) as exc_info:
        atomic_write_bytes(str(link), b"overwrite")
    assert exc_info.value.public_code == "invalid_state"
    assert real.read_bytes() == b"precious"  # 链接目标未被写入
    assert link.is_symlink()


def test_atomic_write_refuses_directory_destination(tmp_path) -> None:
    directory = tmp_path / "adir"
    directory.mkdir()
    with pytest.raises(InvalidStateError):
        atomic_write_bytes(str(directory), b"x")


def test_atomic_write_missing_parent_fails_closed(tmp_path) -> None:
    missing = tmp_path / "no" / "such" / "dir" / "out.bin"
    with pytest.raises(InvalidStateError):
        atomic_write_bytes(str(missing), b"x")
    assert not os.path.lexists(str(tmp_path / "no"))


def test_atomic_write_fsync_failure_leaves_old_target_and_no_temp(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "out.bin"
    target.write_bytes(b"old complete")

    def boom(fd, *args, **kwargs):  # type: ignore[no-untyped-def]
        raise OSError("injected fsync failure")

    monkeypatch.setattr(os, "fsync", boom)
    with pytest.raises(CommerceOpsError) as exc_info:
        atomic_write_bytes(str(target), b"new complete")
    assert exc_info.value.public_code == "internal_error"
    monkeypatch.undo()
    assert target.read_bytes() == b"old complete"  # 旧完整目标未被覆盖
    assert _entries(str(tmp_path)) == {"out.bin"}  # 临时文件已清理


def test_atomic_write_replace_failure_leaves_old_target_and_no_temp(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "out.bin"
    target.write_bytes(b"old complete")

    def boom(src, dst):  # type: ignore[no-untyped-def]
        raise OSError("injected replace failure")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(CommerceOpsError):
        atomic_write_bytes(str(target), b"new complete")
    monkeypatch.undo()
    assert target.read_bytes() == b"old complete"
    assert _entries(str(tmp_path)) == {"out.bin"}


def test_atomic_write_failure_on_new_target_leaves_nothing(tmp_path, monkeypatch) -> None:
    target = tmp_path / "out.bin"

    def boom(fd, *args, **kwargs):  # type: ignore[no-untyped-def]
        raise OSError("injected")

    monkeypatch.setattr(os, "fsync", boom)
    with pytest.raises(CommerceOpsError):
        atomic_write_bytes(str(target), b"data")
    monkeypatch.undo()
    assert not os.path.lexists(str(target))
    assert _entries(str(tmp_path)) == set()


def test_concurrent_atomic_writes_leave_a_complete_target(tmp_path) -> None:
    target = tmp_path / "out.bin"
    payloads = [BLOB_A, BLOB_B]

    def writer(index: int) -> None:
        for _ in range(8):
            atomic_write_bytes(str(target), payloads[index])

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(writer, [0, 1, 0, 1]))
    content = target.read_bytes()
    assert content in (BLOB_A, BLOB_B)  # 只能是旧/新完整状态之一，绝不混合


def test_write_file_synced_creates_fresh_file(tmp_path) -> None:
    fresh = tmp_path / "fresh.bin"
    write_file_synced(str(fresh), b"data")
    assert fresh.read_bytes() == b"data"
    with pytest.raises(CommerceOpsError):  # 已存在 → O_EXCL 失败（fail-closed）
        write_file_synced(str(fresh), b"again")


def test_read_regular_file_roundtrip_and_failures(tmp_path) -> None:
    target = tmp_path / "data.bin"
    target.write_bytes(b"abc")
    assert read_regular_file(str(target)) == b"abc"
    with pytest.raises(CommerceOpsError):
        read_regular_file(str(tmp_path / "missing.bin"))
    link = tmp_path / "link.bin"
    link.symlink_to(target.name)
    with pytest.raises(CommerceOpsError):  # O_NOFOLLOW：不跟随符号链接
        read_regular_file(str(link))


def test_fsync_directory_ok_and_missing_fails(tmp_path) -> None:
    fsync_directory(str(tmp_path))  # 已存在目录不抛错
    with pytest.raises(CommerceOpsError):
        fsync_directory(str(tmp_path / "missing-dir"))


def test_atomic_write_dir_fsync_failure_after_replace_leaves_new_complete_target(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """os.replace 成功后父目录 fsync 失败：错误上抛，但目标已是完整新内容（无半成品）。"""
    import commerce_ops.infrastructure.paths as paths_module

    target = tmp_path / "out.bin"
    target.write_bytes(b"old complete")
    original_fsync_directory = paths_module.fsync_directory
    raised = {"once": False}

    def raiser(directory: str) -> None:
        if not raised["once"]:
            raised["once"] = True
            raise CommerceOpsError(
                "filesystem storage operation failed",
                details={"reason": "storage_failure"},
            )
        original_fsync_directory(directory)

    monkeypatch.setattr(paths_module, "fsync_directory", raiser)
    with pytest.raises(CommerceOpsError) as exc_info:
        atomic_write_bytes(str(target), b"new complete")
    assert exc_info.value.public_code == "internal_error"
    monkeypatch.undo()
    # replace 已原子完成：读取面只能看到新完整内容
    assert target.read_bytes() == b"new complete"
    assert _entries(str(tmp_path)) == {"out.bin"}  # 无临时文件残留
    # 重试幂等成功（内容相同覆盖）
    atomic_write_bytes(str(target), b"new complete")
    assert target.read_bytes() == b"new complete"
    assert _entries(str(tmp_path)) == {"out.bin"}
