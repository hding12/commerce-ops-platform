"""MediaBlobFileRepository 测试（S1-03；V2 10.1 内容寻址媒体存储）。

覆盖：put 由内容计算哈希 / 同内容幂等 / 只接受 bytes；同 hash 路径内容不符视为存储
损坏且不覆盖；get/contains 参数校验与实际内容哈希校验；符号链接 / 未初始化根
fail-closed；故障注入不留半文件；并发同内容写。本阶段无 delete。测试只用 tmp_path。
"""

from __future__ import annotations

import hashlib
import os
from concurrent.futures import ThreadPoolExecutor

import pytest

from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConfigurationError,
    InvalidArgumentError,
)
from commerce_ops.config import RuntimeConfig
from commerce_ops.infrastructure.files import MediaBlobFileRepository
from commerce_ops.infrastructure.paths import DataPaths

BLOB_ONE = b"first media payload"
BLOB_TWO = b"second media payload, different bytes"


def _sha(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


@pytest.fixture()
def repo(tmp_path):
    config = RuntimeConfig(
        data_root=str(tmp_path / "data"),
        secrets_root=str(tmp_path / "secrets"),
    )
    paths = DataPaths(config)
    paths.initialize()
    return paths, MediaBlobFileRepository(paths)


def _blob_path(paths: DataPaths, digest: str) -> str:
    return os.path.join(paths.media_blobs_root, digest)


def test_put_returns_content_hash_and_roundtrips(repo) -> None:
    paths, repository = repo
    digest = repository.put(BLOB_ONE)
    assert digest == _sha(BLOB_ONE)
    assert len(digest) == 64
    assert all(char in "0123456789abcdef" for char in digest)
    stored = _blob_path(paths, digest)
    assert os.path.isfile(stored)
    assert repository.get(digest) == BLOB_ONE
    assert repository.contains(digest) is True


def test_put_empty_bytes_is_allowed(repo) -> None:
    _, repository = repo
    digest = repository.put(b"")
    assert digest == hashlib.sha256(b"").hexdigest()
    assert repository.get(digest) == b""


def test_put_same_content_is_idempotent_single_file(repo) -> None:
    paths, repository = repo
    first = repository.put(BLOB_ONE)
    second = repository.put(BLOB_ONE)
    assert first == second == _sha(BLOB_ONE)
    assert os.listdir(paths.media_blobs_root) == [first]


def test_put_distinct_blobs_are_single_copies(repo) -> None:
    paths, repository = repo
    first = repository.put(BLOB_ONE)
    second = repository.put(BLOB_TWO)
    assert first != second
    assert set(os.listdir(paths.media_blobs_root)) == {first, second}
    assert repository.get(first) == BLOB_ONE
    assert repository.get(second) == BLOB_TWO


def test_put_rejects_non_bytes(repo) -> None:
    _, repository = repo
    with pytest.raises(TypeError):
        repository.put("text")  # type: ignore[arg-type]


def test_put_missing_blob_path_does_not_exist(repo) -> None:
    _, repository = repo
    digest = _sha(b"never-written")
    assert repository.get(digest) is None
    assert repository.contains(digest) is False


def test_sha_argument_normalization_and_validation(repo) -> None:
    _, repository = repo
    digest = repository.put(BLOB_ONE)
    # 大写输入归一为小写
    assert repository.contains(digest.upper()) is True
    assert repository.get(digest.upper()) == BLOB_ONE
    for bad in ("", "not-a-sha", "a" * 63, "z" * 64, None, 42, b"a" * 64):
        with pytest.raises(InvalidArgumentError):
            repository.get(bad)  # type: ignore[arg-type]
        with pytest.raises(InvalidArgumentError):
            repository.contains(bad)  # type: ignore[arg-type]


def test_tampered_blob_is_detected_as_corruption(repo) -> None:
    paths, repository = repo
    digest = repository.put(BLOB_ONE)
    target = _blob_path(paths, digest)
    with open(target, "wb") as handle:
        handle.write(BLOB_TWO)  # 同 hash 路径下内容不符 → 存储损坏
    with pytest.raises(CommerceOpsError) as exc_info:
        repository.get(digest)
    assert exc_info.value.public_code == "internal_error"
    assert exc_info.value.details["reason"] == "corrupt_blob"
    with pytest.raises(CommerceOpsError):
        repository.contains(digest)
    # put 幂等分支同样检测损坏且不得覆盖
    with pytest.raises(CommerceOpsError):
        repository.put(BLOB_ONE)
    with open(target, "rb") as handle:
        assert handle.read() == BLOB_TWO  # 未覆盖


def test_symlinked_blob_is_refused_without_following(repo, tmp_path) -> None:
    paths, repository = repo
    digest = repository.put(BLOB_ONE)
    target = _blob_path(paths, digest)
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"outside secret-ish bytes")
    os.unlink(target)
    os.symlink(str(outside), target)
    for operation in (
        lambda: repository.get(digest),
        lambda: repository.contains(digest),
        lambda: repository.put(BLOB_ONE),
    ):
        with pytest.raises(CommerceOpsError):
            operation()
    assert outside.read_bytes() == b"outside secret-ish bytes"
    assert os.path.islink(target)


def test_put_failure_injection_leaves_no_file(repo, monkeypatch) -> None:
    paths, repository = repo

    def boom(fd, *args, **kwargs):  # type: ignore[no-untyped-def]
        raise OSError("injected fsync failure")

    monkeypatch.setattr(os, "fsync", boom)
    with pytest.raises(CommerceOpsError):
        repository.put(BLOB_ONE)
    monkeypatch.undo()
    digest = _sha(BLOB_ONE)
    assert not os.path.lexists(_blob_path(paths, digest))
    assert os.listdir(paths.media_blobs_root) == []  # 无临时文件残留
    # 重试成功
    assert repository.put(BLOB_ONE) == digest


def test_repo_fails_closed_before_initialize(tmp_path) -> None:
    config = RuntimeConfig(
        data_root=str(tmp_path / "data"),
        secrets_root=str(tmp_path / "secrets"),
    )
    paths = DataPaths(config)  # 未 initialize()
    repository = MediaBlobFileRepository(paths)
    digest = _sha(BLOB_ONE)
    for operation in (
        lambda: repository.put(BLOB_ONE),
        lambda: repository.get(digest),
        lambda: repository.contains(digest),
    ):
        with pytest.raises(ConfigurationError) as exc_info:
            operation()
        assert exc_info.value.details["reason"] == "not_initialized"


def test_concurrent_put_same_content(repo) -> None:
    paths, repository = repo

    def put_once(_: int) -> str:
        return repository.put(BLOB_ONE)

    with ThreadPoolExecutor(max_workers=8) as pool:
        digests = list(pool.map(put_once, range(16)))
    assert set(digests) == {_sha(BLOB_ONE)}
    assert os.listdir(paths.media_blobs_root) == [_sha(BLOB_ONE)]
    assert repository.get(_sha(BLOB_ONE)) == BLOB_ONE


def test_concurrent_put_distinct_contents(repo) -> None:
    paths, repository = repo
    blobs = [f"blob-{index}".encode() * 512 for index in range(12)]

    def put_blob(blob: bytes) -> str:
        return repository.put(blob)

    with ThreadPoolExecutor(max_workers=8) as pool:
        digests = list(pool.map(put_blob, blobs))
    expected = {_sha(blob) for blob in blobs}
    assert set(digests) == expected
    assert set(os.listdir(paths.media_blobs_root)) == expected
    for blob, digest in zip(blobs, digests):
        assert repository.get(digest) == blob


def test_no_delete_method_is_exposed(repo) -> None:
    _, repository = repo
    assert not hasattr(repository, "delete")
    digest = repository.put(BLOB_ONE)
    # 手动移除后读取侧表现为不存在（无删除 API 的语义）
    os.unlink(_blob_path(repo[0], digest))
    assert repository.contains(digest) is False
    assert repository.get(digest) is None


def test_errors_never_leak_input_values(repo) -> None:
    _, repository = repo
    with pytest.raises(InvalidArgumentError) as exc_info:
        repository.get("../../etc/passwd")
    text = f"{exc_info.value} {exc_info.value.to_public()}"
    assert "etc" not in text and "passwd" not in text
