"""Revision 快照文件侧 Repository 实现（S1-03）。

实现 ``application.contracts.files.RevisionSnapshotRepository`` Port 的两阶段语义
（stage → promote → discard_staged，加权威 get）：

物理布局（全部位于真实 data_root 之下；V2 6.3 / 10.1）：

- 权威：``revisions/<product_key>/<revision_id>/{product.json, media-manifest.json}``
- 暂存：``staging/revisions/<payload_ref>/{artifact.json, product.json, media-manifest.json}``

``payload_ref`` 由 ``(product_key, revision_id)`` 稳定派生（``plan`` 与 ``stage``
共用同一规则）：``stage-`` + sha256(product_key + NUL + revision_id) 的小写 hex。
它是合同定义的真正不透明 token（不含路径分隔符），因此同一对的 plan/stage 幂等映射
同一引用、不同对的引用碰撞可忽略。

不变量（与合同 files.py 一致；实现细节冻结于本模块）：

- ``plan`` 零 IO / 无副作用地预计算 artifact：不创建/读取/写入任何目录或文件，不
  调用 ``require_ready``，不要求 data root 已初始化；payload_ref 与哈希完全由已校验
  snapshot 决定。``stage`` 复用 ``plan`` 作为**唯一 artifact 规则**，返回与
  ``plan(snapshot)`` 完全相同的 artifact。
- ``stage`` 只写非权威暂存区，不触碰权威 revisions；同 (product_key, revision_id)
  内容相同幂等返回同 artifact，内容不同 ``ConflictError``。
- ``get_staged`` 读取并校验 artifact 元数据、两份文档与哈希；不存在返回 None；
  损坏 / 缺失 / 额外条目 / 符号链接一律 fail-closed（``internal_error``）。
- ``promote``：先验证暂存内容与传入 artifact 完全一致（缺失 → ``NotFoundError``；
  不一致 → ``InvalidStateError``），再在权威目标同级构造完整临时目录 + fsync 后原子
  ``os.replace``；目标已存在且内容相同 → 幂等成功，内容不同 → ``ConflictError``；
  任何失败不留下可见半 Revision（要么旧完整状态，要么新完整状态）。
- ``promote`` 成功后暂存区**保留**（promote 不触碰 staging），使「promote 成功但
  journal 未 completed」的崩溃窗口可由 get_staged + get 判定幂等；调用方在 journal
  completed 之后才 ``discard_staged``。
- ``discard_staged`` 只删除本实现创建的三个已知文件并移除空目录；幂等；拒绝符号
  链接与未知条目，不做任意递归删除。
- ``get`` 只返回两份完整且由内容计算哈希自洽的 ``RevisionSnapshot``；不存在返回
  None；部分目录 / 额外 / 缺失文件 / 符号链接 / 非法 JSON 一律按存储损坏
  fail-closed，不静默返回半内容。
- 未经 ``DataPaths.initialize()`` 时受管根缺失 → ``ConfigurationError``
  （``not_initialized``）。

公开错误不携带路径或输入值；只含稳定 message + reason。
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import stat
from dataclasses import dataclass
from typing import Any

from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConflictError,
    ErrorCode,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
)
from commerce_ops.application.contracts.files import (
    RevisionSnapshot,
    StagedRevisionArtifact,
)
from commerce_ops.infrastructure.paths import (
    REVISIONS_RELATIVE,
    STAGING_REVISIONS_RELATIVE,
    DataPaths,
    create_directory,
    fsync_directory,
    list_directory_entries,
    make_private_temp_directory,
    read_regular_file,
    remove_private_directory,
    require_within,
    validate_opaque_ref,
    validate_single_component,
    write_file_synced,
)

_PRODUCT_DOC = "product.json"
_MEDIA_MANIFEST_DOC = "media-manifest.json"
_ARTIFACT_DOC = "artifact.json"

_STAGED_FILES = frozenset({_PRODUCT_DOC, _MEDIA_MANIFEST_DOC, _ARTIFACT_DOC})
_REVISION_FILES = frozenset({_PRODUCT_DOC, _MEDIA_MANIFEST_DOC})
_ARTIFACT_FIELDS = (
    "payload_ref",
    "product_key",
    "revision_id",
    "product_sha256",
    "media_manifest_sha256",
)

# 稳定 reason（冻结；新增须 Codex 审核）
REASON_STAGED_CONFLICT = "staged_conflict"
REASON_STAGED_NOT_FOUND = "staged_not_found"
REASON_STAGED_MISMATCH = "staged_mismatch"
REASON_REVISION_CONFLICT = "revision_conflict"
REASON_CORRUPT_STAGED = "corrupt_staged_revision"
REASON_CORRUPT_REVISION = "corrupt_revision"
REASON_UNEXPECTED_ENTRY = "unexpected_entry"
REASON_UNSAFE_ENTRY = "unsafe_entry"


def _corrupt_staged() -> CommerceOpsError:
    return CommerceOpsError(
        "a staged revision could not be interpreted",
        code=ErrorCode.INTERNAL_ERROR,
        details={"reason": REASON_CORRUPT_STAGED},
    )


def _corrupt_revision() -> CommerceOpsError:
    return CommerceOpsError(
        "an authoritative revision could not be interpreted",
        code=ErrorCode.INTERNAL_ERROR,
        details={"reason": REASON_CORRUPT_REVISION},
    )


class _Corrupt(Exception):
    """内部：暂存/权威内容解析失败（携带子原因；不外泄）。"""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _decode_strict_json_object(content: bytes) -> dict[str, Any]:
    """严格解析内部 JSON object（拒绝非 UTF-8、重复键、非有限常量、顶层非 object）。"""
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _Corrupt("invalid_utf8") from exc

    def reject_constant(_: str) -> Any:
        raise _Corrupt("non_finite_number")

    def unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise _Corrupt("duplicate_key")
            result[key] = value
        return result

    try:
        parsed = json.loads(text, parse_constant=reject_constant, object_pairs_hook=unique_keys)
    except _Corrupt:
        raise
    except json.JSONDecodeError as exc:
        raise _Corrupt("invalid_json") from exc
    if not isinstance(parsed, dict):
        raise _Corrupt("not_object")
    return parsed


def _derive_payload_ref(product_key: str, revision_id: str) -> str:
    """由 (product_key, revision_id) 稳定派生不透明 payload_ref（不包含路径内容）。"""
    digest = hashlib.sha256(f"{product_key}\x00{revision_id}".encode("utf-8")).hexdigest()
    return f"stage-{digest}"


def _is_regular_lstat(path: str) -> bool:
    """path 存在且为常规文件（非符号链接/目录）时返回 True，缺失返回 False。"""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise _corrupt_io_from(exc) from exc
    return stat.S_ISREG(info.st_mode)


def _corrupt_io_from(exc: OSError) -> CommerceOpsError:
    return CommerceOpsError(
        "filesystem storage operation failed",
        code=ErrorCode.INTERNAL_ERROR,
        details={"reason": "storage_failure"},
    )


def _read_doc_bytes(directory: str, filename: str, *, corrupt: CommerceOpsError) -> bytes:
    """读取目录内文档文件：非常规（缺失/符号链接/目录）→ 存储损坏；IO 失败同上。"""
    path = os.path.join(directory, filename)
    try:
        info = os.lstat(path)
    except FileNotFoundError as exc:
        raise corrupt from exc
    except OSError as exc:
        raise corrupt from exc
    if not stat.S_ISREG(info.st_mode):
        raise corrupt
    return read_regular_file(path)


@dataclass(frozen=True, slots=True)
class _StagedContent:
    """一份已完整校验的暂存内容（artifact + 两份文档原始字节）。"""

    artifact: StagedRevisionArtifact
    product_json: bytes
    media_manifest_json: bytes


class RevisionFileRepository:
    """Revision 快照文件侧 Repository（实现 ``RevisionSnapshotRepository`` Port）。

    前置条件：``DataPaths.initialize()`` 已执行（未初始化时所有公开方法 fail-closed
    抛 ``ConfigurationError`` / ``not_initialized``）。
    """

    def __init__(self, paths: DataPaths) -> None:
        if not isinstance(paths, DataPaths):
            raise TypeError("paths must be a DataPaths instance")
        self._paths = paths

    # ------------------------------------------------------------ 暂存区读取

    def _read_staged(self, payload_ref: str) -> _StagedContent | None:
        """按 payload_ref 读取并完整校验暂存内容；目录不存在返回 None。"""
        root = self._paths.require_ready(STAGING_REVISIONS_RELATIVE)
        target = os.path.join(root, payload_ref)
        try:
            info = os.lstat(target)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise _corrupt_io_from(exc) from exc
        if not stat.S_ISDIR(info.st_mode):  # 符号链接/文件占位一律按损坏处理
            raise _corrupt_staged()
        if set(list_directory_entries(target)) != _STAGED_FILES:
            raise _corrupt_staged()
        # artifact 元数据
        try:
            metadata_bytes = _read_doc_bytes(target, _ARTIFACT_DOC, corrupt=_corrupt_staged())
            data = _decode_strict_json_object(metadata_bytes)
        except _Corrupt as exc:
            raise _corrupt_staged() from exc
        if set(data) != set(_ARTIFACT_FIELDS):
            raise _corrupt_staged()
        for field in _ARTIFACT_FIELDS:
            if not isinstance(data.get(field), str):
                raise _corrupt_staged()
        try:
            artifact = StagedRevisionArtifact(
                payload_ref=str(data["payload_ref"]),
                product_key=str(data["product_key"]),
                revision_id=str(data["revision_id"]),
                product_sha256=str(data["product_sha256"]),
                media_manifest_sha256=str(data["media_manifest_sha256"]),
            )
        except (InvalidArgumentError, TypeError, ValueError) as exc:
            raise _corrupt_staged() from exc
        if artifact.payload_ref != payload_ref:
            raise _corrupt_staged()
        # 存储的 product_key / revision_id 必须是安全单路径组件，且与 payload_ref
        # 的稳定派生完全一致；否则视为损坏（拒绝换 key / 保留旧 payload_ref 的伪装）
        try:
            stored_product_key = validate_single_component(
                artifact.product_key, field="product_key"
            )
            stored_revision_id = validate_single_component(
                artifact.revision_id, field="revision_id"
            )
        except InvalidArgumentError as exc:
            raise _corrupt_staged() from exc
        if _derive_payload_ref(stored_product_key, stored_revision_id) != payload_ref:
            raise _corrupt_staged()
        # 两份文档
        try:
            product_json = _read_doc_bytes(target, _PRODUCT_DOC, corrupt=_corrupt_staged())
            media_manifest_json = _read_doc_bytes(
                target, _MEDIA_MANIFEST_DOC, corrupt=_corrupt_staged()
            )
            # 复用 RevisionSnapshot 构造做严格 JSON object 校验与确定性哈希
            snapshot = RevisionSnapshot(
                product_key=artifact.product_key,
                revision_id=artifact.revision_id,
                product_json=product_json,
                media_manifest_json=media_manifest_json,
            )
        except _Corrupt as exc:
            raise _corrupt_staged() from exc
        except InvalidArgumentError as exc:
            raise _corrupt_staged() from exc
        if (
            snapshot.product_sha256 != artifact.product_sha256
            or snapshot.media_manifest_sha256 != artifact.media_manifest_sha256
        ):
            raise _corrupt_staged()
        return _StagedContent(
            artifact=artifact,
            product_json=product_json,
            media_manifest_json=media_manifest_json,
        )

    # ------------------------------------------------------------ 权威读取

    def _read_authoritative(self, product_key: str, revision_id: str) -> RevisionSnapshot | None:
        """读取权威 Revision 快照（结构/文档/哈希自洽校验）；不存在返回 None。"""
        root = self._paths.require_ready(REVISIONS_RELATIVE)
        product_dir = os.path.join(root, product_key)
        try:
            product_info = os.lstat(product_dir)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise _corrupt_io_from(exc) from exc
        if not stat.S_ISDIR(product_info.st_mode):  # 符号链接/文件占位 → 损坏
            raise _corrupt_revision()
        revision_dir = os.path.join(product_dir, revision_id)
        try:
            revision_info = os.lstat(revision_dir)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise _corrupt_io_from(exc) from exc
        if not stat.S_ISDIR(revision_info.st_mode):
            raise _corrupt_revision()
        if set(list_directory_entries(revision_dir)) != _REVISION_FILES:
            raise _corrupt_revision()
        try:
            product_json = _read_doc_bytes(revision_dir, _PRODUCT_DOC, corrupt=_corrupt_revision())
            media_manifest_json = _read_doc_bytes(
                revision_dir, _MEDIA_MANIFEST_DOC, corrupt=_corrupt_revision()
            )
            snapshot = RevisionSnapshot(
                product_key=product_key,
                revision_id=revision_id,
                product_json=product_json,
                media_manifest_json=media_manifest_json,
            )
        except _Corrupt as exc:
            raise _corrupt_revision() from exc
        except InvalidArgumentError as exc:
            raise _corrupt_revision() from exc
        return snapshot

    # ------------------------------------------------------------ Port：plan

    def plan(self, snapshot: RevisionSnapshot) -> StagedRevisionArtifact:
        """零 IO / 无副作用地预计算 snapshot 的 artifact（stage 的唯一 artifact 规则）。

        纯函数：**不创建目录、不读取或写入任何文件、不调用 require_ready、不要求
        data root 已初始化**，也不触碰任何受管布局；同一 snapshot 重复调用返回
        严格相等的 artifact（确定性）。payload_ref 由 (product_key, revision_id)
        稳定派生（product_key + NUL + revision_id 的 SHA-256，``stage-`` 前缀
        opaque token，不含路径内容），哈希只来自 snapshot 内容。
        ``stage(snapshot)`` 必须返回与 ``plan(snapshot)`` 完全相同的 artifact。
        """
        if not isinstance(snapshot, RevisionSnapshot):
            raise TypeError("snapshot must be a RevisionSnapshot")
        product_key = validate_single_component(snapshot.product_key, field="product_key")
        revision_id = validate_single_component(snapshot.revision_id, field="revision_id")
        payload_ref = _derive_payload_ref(product_key, revision_id)
        return StagedRevisionArtifact(
            payload_ref=payload_ref,
            product_key=product_key,
            revision_id=revision_id,
            product_sha256=snapshot.product_sha256,
            media_manifest_sha256=snapshot.media_manifest_sha256,
        )

    # ------------------------------------------------------------ Port：stage

    def stage(self, snapshot: RevisionSnapshot) -> StagedRevisionArtifact:
        """把 snapshot 写入非权威暂存区并返回可恢复引用（幂等同内容）。

        复用 ``plan`` 作为唯一 artifact 规则：先零 IO 确定 artifact，再做实际写入，
        因此返回的 artifact 与 ``plan(snapshot)`` 完全一致（同内容幂等命中时也相同）。
        """
        artifact = self.plan(snapshot)
        root = self._paths.require_ready(STAGING_REVISIONS_RELATIVE)
        target = os.path.join(root, artifact.payload_ref)
        require_within(self._paths.real_data_root, target)

        existing = self._read_staged(artifact.payload_ref)
        if existing is not None:
            if (
                existing.artifact.product_sha256 == artifact.product_sha256
                and existing.artifact.media_manifest_sha256 == artifact.media_manifest_sha256
            ):
                return artifact
            raise ConflictError(
                "a staged revision already exists with different content for this product_key/revision_id",
                details={"reason": REASON_STAGED_CONFLICT},
            )

        metadata = {
            "payload_ref": artifact.payload_ref,
            "product_key": artifact.product_key,
            "revision_id": artifact.revision_id,
            "product_sha256": artifact.product_sha256,
            "media_manifest_sha256": artifact.media_manifest_sha256,
        }
        metadata_bytes = json.dumps(metadata, sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
        # 私有临时目录整体构造 → 原子 rename 到 payload_ref（读取面只见 None 或完整）
        tmp_dir = make_private_temp_directory(root)
        installed = False
        try:
            write_file_synced(os.path.join(tmp_dir, _PRODUCT_DOC), snapshot.product_json)
            write_file_synced(os.path.join(tmp_dir, _MEDIA_MANIFEST_DOC), snapshot.media_manifest_json)
            write_file_synced(os.path.join(tmp_dir, _ARTIFACT_DOC), metadata_bytes)
            fsync_directory(tmp_dir)
            try:
                os.replace(tmp_dir, target)
                installed = True
            except OSError as exc:
                if exc.errno not in (errno.EEXIST, errno.ENOTEMPTY):
                    raise
            if installed:
                fsync_directory(root)
        except CommerceOpsError:
            raise
        except OSError as exc:
            raise _corrupt_io_from(exc) from exc
        finally:
            if not installed:
                remove_private_directory(tmp_dir)
        if not installed:
            # 并发 stage 先落位：重读后按幂等/冲突判定
            winner = self._read_staged(artifact.payload_ref)
            if winner is None:
                raise CommerceOpsError(
                    "concurrent stage did not leave a complete staged revision",
                    code=ErrorCode.INTERNAL_ERROR,
                    details={"reason": REASON_STAGED_NOT_FOUND},
                )
            if (
                winner.artifact.product_sha256 == artifact.product_sha256
                and winner.artifact.media_manifest_sha256 == artifact.media_manifest_sha256
            ):
                return artifact
            raise ConflictError(
                "a staged revision already exists with different content for this product_key/revision_id",
                details={"reason": REASON_STAGED_CONFLICT},
            )
        return artifact

    # ------------------------------------------------------------ Port：get_staged

    def get_staged(self, payload_ref: str) -> StagedRevisionArtifact | None:
        """按不透明 payload_ref 取回暂存引用；不存在返回 None（损坏 fail-closed）。"""
        ref = validate_opaque_ref(payload_ref, field="payload_ref")
        staged = self._read_staged(ref)
        return staged.artifact if staged is not None else None

    # ------------------------------------------------------------ Port：promote

    def promote(self, artifact: StagedRevisionArtifact) -> None:
        """把暂存内容提升为权威 Revision（原子 + 幂等同内容 + 冲突拒绝）。"""
        if not isinstance(artifact, StagedRevisionArtifact):
            raise TypeError("artifact must be a StagedRevisionArtifact")
        product_key = validate_single_component(artifact.product_key, field="product_key")
        revision_id = validate_single_component(artifact.revision_id, field="revision_id")
        # 1) 暂存必须存在且与 artifact 完全一致
        staged = self._read_staged(artifact.payload_ref)
        if staged is None:
            raise NotFoundError(
                "staged revision payload is missing; stage it before promoting",
                details={"reason": REASON_STAGED_NOT_FOUND},
            )
        stored = staged.artifact
        if not (
            stored.product_key == artifact.product_key
            and stored.revision_id == artifact.revision_id
            and stored.product_sha256 == artifact.product_sha256
            and stored.media_manifest_sha256 == artifact.media_manifest_sha256
        ):
            raise InvalidStateError(
                "staged content does not match the supplied artifact",
                details={"reason": REASON_STAGED_MISMATCH},
            )
        # 2) 权威目标检查：同内容幂等 / 异内容冲突
        self._paths.require_ready(REVISIONS_RELATIVE)
        root = self._paths.revisions_root
        product_dir = os.path.join(root, product_key)
        revision_dir = os.path.join(product_dir, revision_id)
        require_within(self._paths.real_data_root, revision_dir)
        existing = self._read_authoritative(product_key, revision_id)
        if existing is not None:
            if (
                existing.product_sha256 == artifact.product_sha256
                and existing.media_manifest_sha256 == artifact.media_manifest_sha256
            ):
                return  # 幂等同内容：不重复写正式数据
            raise ConflictError(
                "an authoritative revision already exists with different content",
                details={"reason": REASON_REVISION_CONFLICT},
            )
        # 3) 权威目标同级构造完整临时目录 → fsync → 原子 rename
        create_directory(product_dir)
        tmp_dir = make_private_temp_directory(product_dir)
        installed = False
        try:
            write_file_synced(os.path.join(tmp_dir, _PRODUCT_DOC), staged.product_json)
            write_file_synced(
                os.path.join(tmp_dir, _MEDIA_MANIFEST_DOC), staged.media_manifest_json
            )
            fsync_directory(tmp_dir)
            try:
                os.replace(tmp_dir, revision_dir)
                installed = True
            except OSError as exc:
                if exc.errno not in (errno.EEXIST, errno.ENOTEMPTY):
                    raise
            if installed:
                fsync_directory(product_dir)
        except CommerceOpsError:
            raise
        except OSError as exc:
            raise _corrupt_io_from(exc) from exc
        finally:
            if not installed:
                remove_private_directory(tmp_dir)
        if not installed:
            # 并发 promote 先落位：按幂等/冲突判定
            winner = self._read_authoritative(product_key, revision_id)
            if winner is None:
                raise CommerceOpsError(
                    "concurrent promote did not leave a complete revision",
                    code=ErrorCode.INTERNAL_ERROR,
                    details={"reason": REASON_CORRUPT_REVISION},
                )
            if (
                winner.product_sha256 == artifact.product_sha256
                and winner.media_manifest_sha256 == artifact.media_manifest_sha256
            ):
                return
            raise ConflictError(
                "an authoritative revision already exists with different content",
                details={"reason": REASON_REVISION_CONFLICT},
            )

    # ------------------------------------------------------------ Port：discard_staged

    def discard_staged(self, payload_ref: str) -> None:
        """丢弃暂存内容与解析记录（幂等；只删三个已知文件与空目录）。"""
        ref = validate_opaque_ref(payload_ref, field="payload_ref")
        root = self._paths.require_ready(STAGING_REVISIONS_RELATIVE)
        target = os.path.join(root, ref)
        try:
            info = os.lstat(target)
        except FileNotFoundError:
            return  # 幂等：不存在视为已清理
        except OSError as exc:
            raise _corrupt_io_from(exc) from exc
        if not stat.S_ISDIR(info.st_mode):
            raise InvalidStateError(
                "refusing to discard a staged path that is not a real directory",
                details={"reason": REASON_UNSAFE_ENTRY},
            )
        entries = set(list_directory_entries(target))
        unknown = entries - _STAGED_FILES
        if unknown:
            raise InvalidStateError(
                "staged directory contains unexpected entries; refusing to delete",
                details={"reason": REASON_UNEXPECTED_ENTRY},
            )
        # 已知文件必须都是常规文件（拒绝符号链接）
        for name in _STAGED_FILES:
            if name in entries and not _is_regular_lstat(os.path.join(target, name)):
                raise InvalidStateError(
                    "refusing to delete an unsafe staged entry",
                    details={"reason": REASON_UNSAFE_ENTRY},
                )
        for name in sorted(_STAGED_FILES):
            try:
                os.unlink(os.path.join(target, name))
            except FileNotFoundError:
                pass  # 并发 discard：幂等
            except OSError as exc:
                raise _corrupt_io_from(exc) from exc
        try:
            os.rmdir(target)
        except FileNotFoundError:
            pass
        except OSError as exc:
            if exc.errno in (errno.ENOTEMPTY, errno.EEXIST):
                raise InvalidStateError(
                    "staged directory could not be removed; it is no longer empty",
                    details={"reason": REASON_UNEXPECTED_ENTRY},
                ) from exc
            raise _corrupt_io_from(exc) from exc

    # ------------------------------------------------------------ Port：get

    def get(self, product_key: str, revision_id: str) -> RevisionSnapshot | None:
        """读取已提交的权威 Revision 快照；不存在返回 None，损坏 fail-closed。"""
        pk = validate_single_component(product_key, field="product_key")
        rid = validate_single_component(revision_id, field="revision_id")
        return self._read_authoritative(pk, rid)
