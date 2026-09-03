"""媒体 Blob 内容寻址文件侧 Repository 实现（S1-03；V2 10.1）。

实现 ``application.contracts.files.MediaBlobRepository`` Port：

- 以 blob 字节的 SHA-256（小写 64 位 hex）为寻址键，物理布局
  ``media-blobs/<sha256>``（真实 data_root 下，单份存储、内容去重）。
- ``put`` 只接受 bytes，哈希由内容计算；同内容重复 put 幂等；同 hash 路径已存在但
  内容不符视为存储损坏（``internal_error`` / ``corrupt_blob``）且**不覆盖**。
- 写入使用 ``atomic_write_bytes``：同目录 O_EXCL 临时文件 + fsync 文件与父目录 +
  ``os.replace``，异常清理临时文件。
- ``get`` / ``contains`` 校验参数（非法 sha256 → ``InvalidArgumentError``）与**实际
  内容哈希**：文件缺失时分别返回 None / False；存在但非常规（符号链接/目录）或内容
  哈希不符 → fail-closed 存储损坏。
- 本阶段**不提供 delete**。
- 未经 ``DataPaths.initialize()`` 时受管根缺失 → ``ConfigurationError``。

公开错误不携带路径或输入值。媒体格式/尺寸校验属上层确定性门禁，不在本 Port。
"""

from __future__ import annotations

import hashlib
import os
import stat

from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ErrorCode,
    InvalidArgumentError,
)
from commerce_ops.infrastructure.paths import (
    MEDIA_BLOBS_RELATIVE,
    DataPaths,
    atomic_write_bytes,
    read_regular_file,
)

REASON_CORRUPT_BLOB = "corrupt_blob"


def _corrupt_blob() -> CommerceOpsError:
    return CommerceOpsError(
        "a stored media blob does not match its content hash",
        code=ErrorCode.INTERNAL_ERROR,
        details={"reason": REASON_CORRUPT_BLOB},
    )


def _normalize_sha256(value: object, *, field: str = "sha256") -> str:
    """sha256 参数校验：必填字符串 → 小写 → 64 位十六进制（大写输入归一）。"""
    if not isinstance(value, str):
        raise InvalidArgumentError(
            f"{field} must be a string",
            details={"field": field, "reason": "invalid_type"},
        )
    token = value.strip()
    if not token:
        raise InvalidArgumentError(
            f"{field} must not be empty",
            details={"field": field, "reason": "empty"},
        )
    lowered = token.lower()
    if len(lowered) != 64 or any(char not in "0123456789abcdef" for char in lowered):
        raise InvalidArgumentError(
            f"{field} must be a 64-character lowercase hex sha256",
            details={"field": field, "reason": "invalid_sha256"},
        )
    return lowered


class MediaBlobFileRepository:
    """媒体 Blob 内容寻址文件仓库（实现 ``MediaBlobRepository`` Port）。

    前置条件：``DataPaths.initialize()`` 已执行。
    """

    def __init__(self, paths: DataPaths) -> None:
        if not isinstance(paths, DataPaths):
            raise TypeError("paths must be a DataPaths instance")
        self._paths = paths

    def _blob_path(self, digest: str) -> str:
        root = self._paths.require_ready(MEDIA_BLOBS_RELATIVE)
        return os.path.join(root, digest)

    # ------------------------------------------------------------ Port：put

    def put(self, blob: bytes) -> str:
        """写入 blob 并返回由内容计算的小写 SHA-256（幂等；损坏不覆盖）。"""
        if not isinstance(blob, bytes):
            raise TypeError("blob must be bytes")
        digest = hashlib.sha256(blob).hexdigest()
        path = self._blob_path(digest)
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise CommerceOpsError(
                "filesystem storage operation failed",
                code=ErrorCode.INTERNAL_ERROR,
                details={"reason": "storage_failure"},
            ) from exc
        else:
            if not stat.S_ISREG(info.st_mode):
                raise _corrupt_blob()  # 符号链接/目录占位
            existing = read_regular_file(path)
            if hashlib.sha256(existing).hexdigest() != digest:
                raise _corrupt_blob()  # 同 hash 内容不符：存储损坏，不覆盖
            return digest
        atomic_write_bytes(path, blob)
        return digest

    # ------------------------------------------------------------ Port：get

    def get(self, sha256: str) -> bytes | None:
        """按 sha256 取回 blob；不存在返回 None；实际内容哈希不符 → 存储损坏。"""
        digest = _normalize_sha256(sha256)
        path = self._blob_path(digest)
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise CommerceOpsError(
                "filesystem storage operation failed",
                code=ErrorCode.INTERNAL_ERROR,
                details={"reason": "storage_failure"},
            ) from exc
        if not stat.S_ISREG(info.st_mode):
            raise _corrupt_blob()
        content = read_regular_file(path)
        if hashlib.sha256(content).hexdigest() != digest:
            raise _corrupt_blob()
        return content

    # ------------------------------------------------------------ Port：contains

    def contains(self, sha256: str) -> bool:
        """判断给定 sha256 的 blob 是否已存在（同时校验实际内容哈希）。"""
        digest = _normalize_sha256(sha256)
        path = self._blob_path(digest)
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            return False
        except OSError as exc:
            raise CommerceOpsError(
                "filesystem storage operation failed",
                code=ErrorCode.INTERNAL_ERROR,
                details={"reason": "storage_failure"},
            ) from exc
        if not stat.S_ISREG(info.st_mode):
            raise _corrupt_blob()
        content = read_regular_file(path)
        if hashlib.sha256(content).hexdigest() != digest:
            raise _corrupt_blob()
        return True
