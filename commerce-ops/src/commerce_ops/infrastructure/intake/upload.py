"""Intake 临时上传/暂存 Adapter（S3-04C；product-ingest 适配）。

实现 ``application.intake`` 冻结的两个最小 Port：

- ``IntakeUploadPort``（``application.intake.workflow_upload``）：一次处理一个
  ``session_id`` 下的一批显式上传 bytes，经注入的 ``product_ingest.IntakeService``
  做确定性门禁并把合格媒体暂存到受管隔离根 ``staging/intake/<session_id>/``，
  返回带 canonical manifest 与逐文件结果的 ``PreparedUpload``。
- ``IntakeTemporaryStorage``（``application.intake.apply``）：``read_media`` 读取
  一条已暂存媒体；``cleanup_session`` 幂等清理整个 Session。

物理布局与安全边界（全部位于真实 data_root 之下，经 ``DataPaths`` 派生）：

- 会话隔离根：``staging/intake/<session_id>/``（``session_id`` 为不透明 token，
  ``DataPaths.intake_session_root`` / ``validate_opaque_ref`` 校验；本模块经
  ``require_ready(STAGING_INTAKE_RELATIVE)`` 确认受管根就绪后再拼接）。
- 会话目录内容由 ``product_ingest.IntakeService.process`` 权威产生：
  ``canonical.manifest.json`` + ``media/<media_id><ext>``（normalized bytes）。
  本模块**不猜测**内容/文件名：以 manifest 的 ``media[]``（``media_id`` /
  ``staging_relative_path`` / ``normalized_sha256``）为唯一读取/清理依据。

确定性门禁委托：本模块不复制解码/格式/方向/尺寸/去重逻辑。它只负责把每个
``UploadFileInput`` 映射为**唯一且保留 client_filename 的安全相对名**（固定短序号
前缀 + 原名，作为 ``product_ingest.UploadItem.relative_path``；声明 MIME 与 bytes
**原样**传入），把 ``IntakeService.process`` 返回的 ``BatchResult`` 按输入
**index/file_ref**（不信任路径文本）完整映射回 ``PreparedUpload``。

写入/清理纪律（与 ``infrastructure/paths`` / ``files`` 一致）：

- ``upload`` 先 ``require_ready(staging/intake)``，再以 O_EXCL 语义创建 ``0o700``
  的 session 目录；已存在/符号链接/竞态一律 fail-closed（``conflict``），**绝不
  覆盖或复用旧目录**。
- ``IntakeService.process`` 恰调用一次；任何异常（含 process 部分写入后失败）都会
  best-effort 清理本次新建目录并抛出**稳定脱敏**错误（不回显路径/文件名/bytes）。
- **无受控媒体的纯文本/全拒绝上传不保留空临时目录**：process 即使在无合格媒体时
  也会写入一个空 ``canonical.manifest.json``，本模块在 ``controlled_media`` 为空时
  立即移除该空会话目录，避免在 ``staging/intake/`` 累积空目录。
- ``read_media`` 只从受管 Session 的 manifest/已知媒体文件读取普通非符号链接文件，
  校验路径边界（解析结果保持在会话根内）与 SHA-256；不存在返回 None；
  损坏/多匹配/越界稳定拒绝；**不遍历其它 Session**。
- ``cleanup_session`` 幂等清理整个 Session：先**完整验证**只含
  ``canonical.manifest.json``、``media/`` 与已知普通媒体文件（无符号链接/未知
  条目），验证通过后才删除；验证失败不删除任何条目（无部分清理）。

公开错误不携带路径或输入值；details 只含稳定 ``reason``。本模块只使用 Python
标准库 + 已冻结 ``application.intake`` public API + ``paths`` 原语 +
``product_ingest``（``IntakeService``/DTO/常量），不实现 AI、SQLite 或组合根。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import fcntl
import tempfile
from pathlib import Path
import stat
from collections.abc import Sequence

from product_ingest import (
    MANIFEST_FILE_NAME,
    MANIFEST_KIND,
    MANIFEST_SCHEMA_VERSION,
    ItemStatus,
    IntakeService,
    ProblemCode,
    UploadItem,
    atomic_write_staged,
)

from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConflictError,
    ErrorCode,
    InvalidArgumentError,
    InvalidStateError,
)
from commerce_ops.application.intake.compile import MediaFact
from commerce_ops.application.intake.workflow_upload import (
    AcceptedUpload,
    DuplicateUpload,
    PreparedUpload,
    RejectedUpload,
    UploadFileInput,
    UploadIssueCode,
    UploadWarning,
)
from commerce_ops.infrastructure.paths import (
    STAGING_INTAKE_RELATIVE,
    DataPaths,
    list_directory_entries,
    read_regular_file,
    require_within,
    validate_opaque_ref,
)

__all__ = [
    "IntakeUploadAdapter",
    "IntakeStagingError",  # 本包统一稳定错误基类（再导出，便于上层按类型收敛）
]

#: media 文件在会话根内的目录名（product-ingest 权威布局）。
_MEDIA_DIR = "media"
#: session 目录权限：private（进程所有者仅读写执行）。
_SESSION_DIR_MODE = 0o700
#: 映射 UploadFileInput → product-ingest 相对名的固定短序号前缀宽度。
#: 保留 client_filename 原名且保证同批内路径唯一（即使原名相同）。
_INDEX_PREFIX_WIDTH = 4

# 稳定 reason（本模块冻结；追加须 Codex 审核；错误不回显输入/路径）。
REASON_SESSION_EXISTS = "session_exists"
REASON_INTAKE_PROCESS_FAILED = "intake_process_failed"
REASON_UPLOADS_INVALID = "uploads_invalid"
REASON_MANIFEST_UNREADABLE = "intake_manifest_unreadable"
REASON_MANIFEST_CORRUPT = "intake_manifest_corrupt"
REASON_MEDIA_UNSAFE = "intake_media_unsafe"
REASON_MEDIA_MISSING = "intake_media_missing"
REASON_MEDIA_HASH_MISMATCH = "intake_media_hash_mismatch"
REASON_UNEXPECTED_ENTRY = "unexpected_entry"
REASON_CLEANUP_FAILED = "cleanup_failed"
REASON_STORAGE_FAILURE = "storage_failure"
REASON_RECOVERY_MEDIA_CONFLICT = "recovery_media_conflict"

#: 声明 MIME → MediaFact.image_format（小写稳定码；product-ingest 门禁已保证
#: detected_mime 只可能是这三种之一）。
_MIME_TO_FORMAT = {
    "image/jpeg": "jpeg",
    "image/png": "png",
    "image/webp": "webp",
}

#: product-ingest 单文件拒绝码 → commerce UploadIssueCode（逐文件稳定展示码）。
_PROBLEM_TO_ISSUE: dict[ProblemCode, UploadIssueCode] = {
    ProblemCode.TYPE_EMPTY: UploadIssueCode.EMPTY,
    ProblemCode.TYPE_UNDECODABLE: UploadIssueCode.DECODE_FAILED,
    ProblemCode.TYPE_UNSUPPORTED: UploadIssueCode.FORMAT_UNSUPPORTED,
    ProblemCode.MEDIA_ENCODE_FAILED: UploadIssueCode.PROCESSING_FAILED,
    ProblemCode.TYPE_EXTENSION_UNSUPPORTED: UploadIssueCode.FORMAT_UNSUPPORTED,
    ProblemCode.TYPE_MIME_EXTENSION_MISMATCH: UploadIssueCode.FORMAT_UNSUPPORTED,
    ProblemCode.STAGING_WRITE_FAILED: UploadIssueCode.PROCESSING_FAILED,
    ProblemCode.PATH_ESCAPE: UploadIssueCode.PROCESSING_FAILED,
    ProblemCode.TYPE_FORMAT_MISMATCH: UploadIssueCode.FORMAT_UNSUPPORTED,
    ProblemCode.GEOMETRY_LANDSCAPE: UploadIssueCode.ORIENTATION_INVALID,
    ProblemCode.GEOMETRY_MIN_SIDE: UploadIssueCode.DIMENSIONS_TOO_SMALL,
    ProblemCode.LIMIT_FILE_BYTES: UploadIssueCode.TOO_LARGE,
    ProblemCode.LIMIT_TOTAL_BYTES: UploadIssueCode.BATCH_TOO_LARGE,
    ProblemCode.LIMIT_FILE_COUNT: UploadIssueCode.TOO_MANY_FILES,
}


# ── 稳定错误构造（不回显输入/路径） ──


class IntakeStagingError(CommerceOpsError):
    """Intake 暂存域内部错误基类（code=internal_error，details 只含 reason）。"""

    default_code = ErrorCode.INTERNAL_ERROR


def _internal(reason: str, message: str) -> IntakeStagingError:
    return IntakeStagingError(message, details={"reason": reason})


def _storage_failure() -> IntakeStagingError:
    return _internal(REASON_STORAGE_FAILURE, "intake filesystem storage operation failed")


def _issue_code(code: object) -> UploadIssueCode:
    """product-ingest ProblemCode → commerce UploadIssueCode（未知回退 PROCESSING_FAILED）。"""
    if isinstance(code, ProblemCode) and code in _PROBLEM_TO_ISSUE:
        return _PROBLEM_TO_ISSUE[code]
    return UploadIssueCode.PROCESSING_FAILED


def _format_from_mime(mime: object) -> str:
    """detected_mime → MediaFact.image_format 小写码。"""
    if isinstance(mime, str) and mime in _MIME_TO_FORMAT:
        return _MIME_TO_FORMAT[mime]
    # 不应发生（accepted 必经 product-ingest 门禁）；fail-closed 交由调用方清理。
    raise _internal(REASON_INTAKE_PROCESS_FAILED,
                    "an accepted media carried an unrecognized mime type")


def _clean_uploads(uploads: object) -> tuple[UploadFileInput, ...]:
    """fail-closed 形状门禁：uploads 必须是 UploadFileInput 序列（可空）。"""
    if isinstance(uploads, (str, bytes)) or not isinstance(uploads, Sequence):
        raise InvalidArgumentError(
            "uploads must be a sequence of UploadFileInput",
            details={"field": "uploads", "reason": REASON_UPLOADS_INVALID},
        )
    cleaned = tuple(uploads)
    for index, item in enumerate(cleaned):
        if not isinstance(item, UploadFileInput):
            raise InvalidArgumentError(
                f"uploads[{index}] must be an UploadFileInput",
                details={"field": "uploads", "reason": REASON_UPLOADS_INVALID},
            )
    return cleaned


def _safe_relative_name(index: int, client_filename: str) -> str:
    """把单个 UploadFileInput 映射为唯一且保留原名(product-ingest 相对名)。

    ``<固定序号前缀>-<client_filename>``：前缀保证同批内唯一（即使原名相同或形如
    ``.``/``..``）；client_filename 已由 ``UploadFileInput`` 清洗（无路径分隔符/控制
    字符，UTF-8 <= 180 bytes），组合后仍是无分隔符的单路径组件，通过
    ``product_ingest.validate_client_path``。
    """
    return f"{index:0{_INDEX_PREFIX_WIDTH}d}-{client_filename}"


# ── manifest 读取/解析（product-ingest canonical manifest v1） ──


#: product-ingest v1 canonical manifest 顶层精确键集合（不允许缺/多/未知顶层键）。
_MANIFEST_TOP_KEYS = frozenset({
    "schema_version",
    "manifest_kind",
    "media",
    "exact_duplicates",
    "near_duplicates",
})
#: ``ControlledMediaEntry`` v1 精确字段集合（adapter 只消费 media_id / staging /
#: normalized_sha256，但按权威 v1 精确集合校验整条 entry，防字段漂移）。
_MEDIA_ENTRY_KEYS = frozenset({
    "index",
    "media_id",
    "original_path",
    "staging_relative_path",
    "detected_mime",
    "width",
    "height",
    "raw_sha256",
    "normalized_sha256",
})
#: 不透明 token 与 64 位小写 hex（与 ``application.intake`` 一致）。
_OPAQUE_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class _StrictManifestError(Exception):
    """strict JSON 违约内部哨兵（统一映射 intake_manifest_corrupt）。"""


def _reject_constant_literal(constant: str) -> None:
    raise _StrictManifestError()


def _unique_object_hook(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """任意层级重复键拒绝（JSONDecoder object_pairs_hook）。"""
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise _StrictManifestError()
        result[key] = value
    return result


def _reject_binary_float(token: str) -> None:
    raise _StrictManifestError()


def _corrupt_manifest() -> InvalidStateError:
    """稳定脱敏 manifest 结构违约错误（统一 reason）。"""
    return InvalidStateError(
        "the intake session manifest violates the strict v1 contract",
        details={"reason": REASON_MANIFEST_CORRUPT},
    )


def _decode_strict_object(text: str) -> dict[str, object]:
    """严格 JSON object 解码（非 UTF-8 已在调用方拒绝）。

    拒绝任意层级重复键、NaN/Infinity/-Infinity、binary float（含 ``1e999`` 溢出
    形态）、非法 JSON 与顶层非 object；全部统一 ``intake_manifest_corrupt``，错误
    不回显文档内容。
    """
    try:
        parsed = json.loads(
            text,
            object_pairs_hook=_unique_object_hook,
            parse_constant=_reject_constant_literal,
            parse_float=_reject_binary_float,
        )
    except (_StrictManifestError, ValueError, RecursionError):
        # ValueError 覆盖 JSONDecodeError（其子类）与 Python 超长整数字面量等
        # json.loads 可能抛出的内建 ValueError；统一映射，不让内建异常外逸。
        raise _corrupt_manifest() from None
    if not isinstance(parsed, dict):
        raise _corrupt_manifest()
    return parsed


def _extract_controlled_media(document: dict[str, object]) -> tuple[tuple[str, str, str], ...]:
    """按 product-ingest v1 权威合同校验顶层与每条 media entry，返回
    ``(media_id, staging_relative_path, normalized_sha256)``（按 manifest 顺序）。

    顶层：键集合精确为 5 个、``manifest_kind == MANIFEST_KIND``、``schema_version``
    为与 ``MANIFEST_SCHEMA_VERSION`` 相等的整数、``media``/``exact_duplicates``/
    ``near_duplicates`` 均为 list。

    每条 media entry：键集合精确为 ``ControlledMediaEntry`` v1 的 9 个字段且类型安全
    （index/width/height 为非 bool 的非负 int、media_id 为不透明 token 且唯一、
    raw/normalized sha256 恰为 64 位小写 hex、detected_mime/original_path 非空 str、
    staging_relative_path 恰为 ``media/<单段文件名>``）。任何违约统一
    ``intake_manifest_corrupt``。不做重序列化/改写 manifest bytes。
    """
    if set(document.keys()) != _MANIFEST_TOP_KEYS:
        raise _corrupt_manifest()
    if document.get("manifest_kind") != MANIFEST_KIND:
        raise _corrupt_manifest()
    schema_version = document.get("schema_version")
    if isinstance(schema_version, bool) or not isinstance(schema_version, int) \
            or schema_version != MANIFEST_SCHEMA_VERSION:
        raise _corrupt_manifest()
    for field in ("media", "exact_duplicates", "near_duplicates"):
        if not isinstance(document.get(field), list):
            raise _corrupt_manifest()
    seen: set[str] = set()
    entries: list[tuple[str, str, str]] = []
    for entry in document["media"]:
        if not isinstance(entry, dict) or set(entry.keys()) != _MEDIA_ENTRY_KEYS:
            raise _corrupt_manifest()
        index = entry["index"]
        if isinstance(index, bool) or not isinstance(index, int) or index < 0:
            raise _corrupt_manifest()
        media_id = entry["media_id"]
        if not isinstance(media_id, str) or not _OPAQUE_TOKEN_RE.fullmatch(media_id):
            raise _corrupt_manifest()
        if media_id in seen:
            raise _corrupt_manifest()
        seen.add(media_id)
        original = entry["original_path"]
        detected_mime = entry["detected_mime"]
        if not isinstance(original, str) or not original \
                or not isinstance(detected_mime, str) or not detected_mime:
            raise _corrupt_manifest()
        for key in ("width", "height"):
            value = entry[key]
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise _corrupt_manifest()
        for key in ("raw_sha256", "normalized_sha256"):
            sha = entry[key]
            if not isinstance(sha, str) or not _SHA256_RE.fullmatch(sha):
                raise _corrupt_manifest()
        rel = entry["staging_relative_path"]
        # staging_relative_path 必须为非空 str 且恰为 ``media/<单段文件名>``
        # （POSIX 相对路径：无多余分隔符、点段或反斜杠逃逸）。
        if not isinstance(rel, str) or not rel:
            raise _corrupt_manifest()
        parts = rel.split("/")
        basename = parts[1] if len(parts) == 2 else ""
        if parts[0] != _MEDIA_DIR or not basename or basename in (".", "..") \
                or "\\" in basename:
            raise _corrupt_manifest()
        entries.append((media_id, rel, entry["normalized_sha256"]))
    return tuple(entries)


def _parse_manifest_entries(root: str) -> tuple[tuple[str, str, str], ...]:
    """读取并校验会话根 ``canonical.manifest.json``，返回
    ``(media_id, staging_relative_path, normalized_sha256)`` 元组（按 manifest 顺序）。

    拒绝：manifest 缺失/非普通文件/非 UTF-8/strict JSON 违约（重复键、binary float、
    NaN/Infinity、非法 JSON、顶层非 object）/顶层不符合 product-ingest v1 权威合同/
    media 条目缺/多/非法字段或非法 hash/重复 ``media_id``/``staging_relative_path``
    越出 ``media/`` 单段。任何结构违约统一抛 ``InvalidStateError``
    （``intake_manifest_corrupt``）。本模块只做边界收口，不重序列化 manifest bytes。
    """
    manifest_path = os.path.join(root, MANIFEST_FILE_NAME)
    try:
        info = os.lstat(manifest_path)
    except FileNotFoundError as exc:
        raise InvalidStateError(
            "the intake session manifest is missing",
            details={"reason": REASON_MANIFEST_UNREADABLE},
        ) from exc
    except OSError as exc:
        raise _storage_failure() from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise InvalidStateError(
            "the intake session manifest is not a regular file",
            details={"reason": REASON_MANIFEST_CORRUPT},
        )
    raw = read_regular_file(manifest_path)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise InvalidStateError(
            "the intake session manifest is not valid UTF-8",
            details={"reason": REASON_MANIFEST_CORRUPT},
        ) from exc
    document = _decode_strict_object(text)
    return _extract_controlled_media(document)


# ── 目录原语（本模块范围） ──


def _is_missing(path: str) -> bool:
    try:
        os.lstat(path)
        return False
    except FileNotFoundError:
        return True
    except OSError:
        return False


def _remove_tree(root: str) -> None:
    """递归删除真实目录（拒绝符号链接；只删常规文件/真实目录）。

    用于清理本实现/process 刚写入的受控内容；符号链接视为不安全的未知条目，
    ``unlink``/``rmdir`` 失败按存储失败上抛（调用方决定是否 best-effort 吞掉）。
    """
    try:
        children = os.scandir(root)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise _storage_failure() from exc
    with children as it:
        for child in it:
            path = os.path.join(root, child.name)
            try:
                info = os.lstat(path)
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise _storage_failure() from exc
            if stat.S_ISLNK(info.st_mode):
                raise InvalidStateError(
                    "refusing to remove a symbolic link entry",
                    details={"reason": REASON_UNEXPECTED_ENTRY},
                )
            if stat.S_ISDIR(info.st_mode):
                # 递归会连同该子目录自身一起 rmdir，此处不再重复删除。
                _remove_tree(path)
            else:
                try:
                    os.unlink(path)
                except OSError as exc:
                    raise _storage_failure() from exc
    try:
        os.rmdir(root)
    except OSError as exc:
        raise _storage_failure() from exc


def _best_effort_remove(root: str) -> None:
    """best-effort 删除（供 upload 失败/空批次回滚）；异常不掩盖原始错误。"""
    try:
        _remove_tree(root)
    except (CommerceOpsError, OSError):
        pass


def _write_new_file(path: str, content: bytes) -> None:
    """写入受控新文件；O_EXCL 防止 clone 过程覆盖既有内容。"""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError as exc:
        raise ConflictError(
            "recovery media clone encountered an existing file",
            details={"reason": REASON_RECOVERY_MEDIA_CONFLICT},
        ) from exc
    except OSError as exc:
        raise _storage_failure() from exc
    try:
        offset = 0
        while offset < len(content):
            written = os.write(fd, content[offset:])
            if written <= 0:
                raise OSError("short write")
            offset += written
        os.fsync(fd)
    except OSError as exc:
        raise _storage_failure() from exc
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


class IntakeUploadAdapter:
    """Intake 临时上传/暂存 Adapter（实现 ``IntakeUploadPort`` + ``IntakeTemporaryStorage``）。

    显式注入 ``DataPaths`` 与 ``product_ingest.IntakeService``：

    - ``paths``：受管数据根真实布局；构造时类型校验。
    - ``intake``：确定性门禁服务；为 None 时默认 ``IntakeService()``（测试可用自定
      ``BatchLimits`` 的实例验证批次限制）。构造只校验类型，**零文件系统副作用**。

    前置条件：``DataPaths.initialize()`` 已执行（各方法经 ``require_ready`` 复核，
    未初始化 → ``configuration_error``）。本类不实现 AI/SQLite/组合根。
    """

    __slots__ = ("_paths", "_intake")

    def __init__(
        self,
        paths: DataPaths,
        intake: IntakeService | None = None,
    ) -> None:
        if not isinstance(paths, DataPaths):
            raise TypeError("paths must be a DataPaths instance")
        if intake is None:
            intake = IntakeService()
        elif not isinstance(intake, IntakeService):
            raise TypeError("intake must be a product_ingest.IntakeService or None")
        self._paths = paths
        self._intake = intake

    # ------------------------------------------------------------ 路径派生

    def _session_root(self, session_id: object) -> str:
        """校验 session_id 为不透明 token，require_ready 受管根，返回会话目录路径。

        ``session_id`` 非法 → ``InvalidArgumentError``；受管根未初始化/符号链接 →
        ``ConfigurationError``（均来自 paths 原语，公开错误不回显输入/路径）。
        零写副作用。
        """
        token = validate_opaque_ref(session_id, field="session_id")
        base = self._paths.require_ready(STAGING_INTAKE_RELATIVE)
        return os.path.join(base, token)

    def _session_real_root(self, root: str) -> str:
        """断言 ``root``（含中间组件）解析后仍保持在真实 data_root 内。

        供读取收口：即便 media 子目录被换成指向同 data_root 其它会话的符号链接，
        realpath 也会解析出会话根之外并在此拒绝（不跨 Session 读取）。
        """
        return require_within(self._paths.real_data_root, root)

    # ------------------------------------------------------------ 上传

    def upload(
        self,
        session_id: str,
        uploads: tuple[UploadFileInput, ...],
    ) -> PreparedUpload:
        """处理 ``session_id`` 下的一批上传；返回 ``PreparedUpload``。

        固定流程：require_ready → 以 O_EXCL 语义创建 0700 session 目录（已存在/符号
        链接/竞态 → ``ConflictError``）→ 映射为 product-ingest ``UploadItem`` →
        ``IntakeService.process`` **恰一次** → 完整映射回 ``PreparedUpload``。任何
        异常清理本次新建目录并抛稳定脱敏错误；无受控媒体（纯文本/全拒绝）不保留
        空临时目录。
        """
        cleaned = _clean_uploads(uploads)
        root = self._session_root(session_id)
        self._exclusive_create(root)
        created = True
        try:
            items = tuple(
                UploadItem(
                    relative_path=_safe_relative_name(index, item.client_filename),
                    declared_mime=item.declared_mime,
                    content=item.content,
                )
                for index, item in enumerate(cleaned)
            )
            batch = self._intake.process(items, root)
            prepared = self._build_prepared(batch, cleaned)
            if not batch.controlled_media:
                # 无受控媒体：process 只写了空 manifest；不保留空临时目录。
                _best_effort_remove(root)
                created = False
            return prepared
        except Exception as exc:
            if created:
                _best_effort_remove(root)
            if isinstance(exc, (InvalidArgumentError, InvalidStateError,
                                ConflictError, CommerceOpsError)):
                raise
            raise _internal(REASON_INTAKE_PROCESS_FAILED,
                            "intake media processing failed") from exc

    def append(
        self,
        session_id: str,
        uploads: tuple[UploadFileInput, ...],
    ) -> PreparedUpload:
        """追加处理既有 Session 的媒体，并原子合并 canonical manifest。

        product-ingest 要求每次处理从空目录开始，因此追加批次在同一受管父目录
        的隐藏临时目录中处理，成功后把内容寻址媒体移动到既有 Session，再原子替换
        manifest。已存在的 media_id 复用既有文件，不重复写入媒体文件。
        """
        cleaned = _clean_uploads(uploads)
        root = self._session_root(session_id)
        try:
            root_info = os.lstat(root)
            if stat.S_ISLNK(root_info.st_mode) or not stat.S_ISDIR(root_info.st_mode):
                raise InvalidStateError(
                    "the intake session path is not a safe real directory",
                    details={"reason": REASON_MEDIA_UNSAFE},
                )
            # 追加前完整复用既有 manifest 的严格边界校验，避免把损坏/越界
            # 的旧条目与新批次拼接后落盘。
            _parse_manifest_entries(root)
            manifest_path = os.path.join(root, MANIFEST_FILE_NAME)
            old_manifest = read_regular_file(manifest_path)
            old_doc = json.loads(old_manifest.decode("utf-8"))
            old_media = list(old_doc.get("media", []))
        except (FileNotFoundError, KeyError, TypeError, ValueError, UnicodeDecodeError) as exc:
            raise InvalidStateError(
                "the intake session manifest is corrupt",
                details={"reason": REASON_MANIFEST_CORRUPT},
            ) from exc
        except CommerceOpsError:
            raise
        except OSError as exc:
            raise _storage_failure() from exc

        token = validate_opaque_ref(session_id, field="session_id")
        base = self._paths.require_ready(STAGING_INTAKE_RELATIVE)
        temp_root = os.path.join(base, f".{token}.append")
        self._exclusive_create(temp_root)
        moved: list[str] = []
        try:
            items = tuple(
                UploadItem(
                    relative_path=_safe_relative_name(index, item.client_filename),
                    declared_mime=item.declared_mime,
                    content=item.content,
                )
                for index, item in enumerate(cleaned)
            )
            batch = self._intake.process(items, Path(temp_root))
            prepared = self._build_prepared(batch, cleaned)
            new_doc = json.loads(prepared.manifest_json.decode("utf-8"))
            old_ids = {entry["media_id"] for entry in old_media}
            merged_media = list(old_media)
            accepted: list[AcceptedUpload] = []
            duplicates = list(prepared.duplicates)
            for item in prepared.accepted:
                media_id = item.fact.media_id
                if media_id in old_ids:
                    # ``PreparedUpload`` 的 duplicates 必须引用本批 accepted。
                    # 既有 Session 中的内容寻址媒体已在物理根内，直接把本次输入
                    # 作为可绑定的 accepted 结果返回（不重复搬运文件）；同批后续
                    # 完全重复仍由 product-ingest 的 duplicates 显式返回。
                    accepted.append(item)
                    continue
                entry = next((row for row in new_doc.get("media", []) if row.get("media_id") == media_id), None)
                if not isinstance(entry, dict):
                    raise _internal(REASON_INTAKE_PROCESS_FAILED, "the append manifest is malformed")
                relative = entry.get("staging_relative_path")
                if not isinstance(relative, str) or not relative.startswith("media/"):
                    raise _internal(REASON_INTAKE_PROCESS_FAILED, "the append manifest path is malformed")
                source = os.path.join(temp_root, relative)
                target = os.path.join(root, relative)
                require_within(self._session_real_root(root), target)
                os.makedirs(os.path.dirname(target), mode=_SESSION_DIR_MODE, exist_ok=True)
                os.replace(source, target)
                moved.append(target)
                entry = dict(entry)
                entry["index"] = len(merged_media)
                merged_media.append(entry)
                old_ids.add(media_id)
                accepted.append(item)
            merged_doc = dict(old_doc)
            merged_doc["media"] = merged_media
            merged_doc["exact_duplicates"] = list(old_doc.get("exact_duplicates", [])) + list(new_doc.get("exact_duplicates", []))
            merged_doc["near_duplicates"] = list(old_doc.get("near_duplicates", [])) + list(new_doc.get("near_duplicates", []))
            merged_manifest = (json.dumps(merged_doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            atomic_write_staged(Path(root), (MANIFEST_FILE_NAME,), merged_manifest)
            _best_effort_remove(temp_root)
            return PreparedUpload(
                manifest_json=merged_manifest,
                accepted=accepted,
                duplicates=duplicates,
                rejected=prepared.rejected,
                warnings=prepared.warnings,
            )
        except Exception as exc:
            _best_effort_remove(temp_root)
            for target in moved:
                try:
                    os.unlink(target)
                except OSError:
                    pass
            if isinstance(exc, (InvalidArgumentError, InvalidStateError, ConflictError, CommerceOpsError)):
                raise
            raise _internal(REASON_INTAKE_PROCESS_FAILED, "intake media append failed") from exc

    # ------------------------------------------------------------ failed Apply recovery

    def clone_session_media(
        self,
        source_session_id: str,
        target_session_id: str,
        *,
        expected_manifest: bytes,
    ) -> None:
        """复制已校验的 Intake 媒体到确定性 child Session。

        此方法是恢复流程的独立最小适配器能力，不改变 ``IntakeTemporaryStorage``
        Protocol。源会话只读；目标目录先在唯一临时目录中完成逐项校验，再以单次
        原子目录 rename 安装，任何中途失败都只清理由本调用新建的临时目录。相同
        目标且内容逐字节一致时幂等，目标已有不同内容或未知条目时拒绝。
        """
        if not isinstance(expected_manifest, bytes) or not expected_manifest:
            raise InvalidArgumentError(
                "expected_manifest must be non-empty bytes",
                details={"field": "expected_manifest", "reason": "invalid_manifest"},
            )
        try:
            expected_document = _decode_strict_object(expected_manifest.decode("utf-8"))
            expected_entries = _extract_controlled_media(expected_document)
        except (UnicodeDecodeError, CommerceOpsError):
            raise InvalidStateError(
                "the recovery source manifest is corrupt",
                details={"reason": REASON_MANIFEST_CORRUPT},
            ) from None
        source_root = self._session_root(source_session_id)
        target_root = self._session_root(target_session_id)
        if source_root == target_root:
            raise InvalidArgumentError(
                "recovery media source and target must differ",
                details={"field": "target_session_id", "reason": "same_session"},
            )
        try:
            source_info = os.lstat(source_root)
        except FileNotFoundError:
            # Pure-text / all-rejected uploads intentionally remove their empty
            # staging directory.  A missing root is valid only when the
            # frozen Session manifest also declares no media.
            if expected_entries:
                raise InvalidStateError(
                    "the recovery media source session is missing",
                    details={"reason": REASON_MEDIA_MISSING},
                ) from None
            return
        except OSError as exc:
            raise _storage_failure() from exc
        if stat.S_ISLNK(source_info.st_mode) or not stat.S_ISDIR(source_info.st_mode):
            raise InvalidStateError(
                "the recovery media source session is not a safe directory",
                details={"reason": REASON_MEDIA_UNSAFE},
            )
        entries = _parse_manifest_entries(source_root)
        source_manifest = read_regular_file(os.path.join(source_root, MANIFEST_FILE_NAME))
        if source_manifest != expected_manifest or entries != expected_entries:
            raise InvalidStateError(
                "the recovery media source manifest drifted",
                details={"reason": REASON_MEDIA_HASH_MISMATCH},
            )
        source_blobs: dict[str, bytes] = {}
        for media_id, _relative, expected_sha256 in entries:
            blob = self.read_media(source_session_id, media_id)
            if blob is None or hashlib.sha256(blob).hexdigest() != expected_sha256:
                raise InvalidStateError(
                    "the recovery media source is incomplete",
                    details={"reason": REASON_MEDIA_HASH_MISMATCH},
                )
            source_blobs[media_id] = blob

        if not _is_missing(target_root):
            try:
                target_info = os.lstat(target_root)
            except OSError as exc:
                raise _storage_failure() from exc
            if stat.S_ISLNK(target_info.st_mode) or not stat.S_ISDIR(target_info.st_mode):
                raise ConflictError(
                    "the recovery media target is occupied",
                    details={"reason": REASON_RECOVERY_MEDIA_CONFLICT},
                )
            try:
                target_manifest = read_regular_file(
                    os.path.join(target_root, MANIFEST_FILE_NAME)
                )
                target_entries = _parse_manifest_entries(target_root)
                _validate_cleanup(target_root)
            except CommerceOpsError:
                raise ConflictError(
                    "the recovery media target is not an exact clone",
                    details={"reason": REASON_RECOVERY_MEDIA_CONFLICT},
                ) from None
            if target_manifest != source_manifest or target_entries != entries:
                raise ConflictError(
                    "the recovery media target differs from the source",
                    details={"reason": REASON_RECOVERY_MEDIA_CONFLICT},
                )
            for media_id, _relative, _expected_sha256 in entries:
                try:
                    target_blob = self.read_media(target_session_id, media_id)
                except (CommerceOpsError, OSError):
                    raise ConflictError(
                        "the recovery media target differs from the source",
                        details={"reason": REASON_RECOVERY_MEDIA_CONFLICT},
                    ) from None
                if target_blob != source_blobs[media_id]:
                    raise ConflictError(
                        "the recovery media target differs from the source",
                        details={"reason": REASON_RECOVERY_MEDIA_CONFLICT},
                    )
            return

        staging_base = self._paths.require_ready(STAGING_INTAKE_RELATIVE)
        target_token = validate_opaque_ref(target_session_id, field="target_session_id")
        # A persistent per-target flock serializes clones across processes while
        # the final directory is installed with one atomic rename.
        lock_path = os.path.join(staging_base, f".{target_token}.clone.lock")
        lock_fd: int | None = None
        try:
            lock_fd = os.open(
                lock_path,
                os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
            lock_stat = os.fstat(lock_fd)
            if not stat.S_ISREG(lock_stat.st_mode):
                raise OSError("clone lock is not a regular file")
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
        except OSError as exc:
            if lock_fd is not None:
                os.close(lock_fd)
            raise _storage_failure() from exc
        temp_root: str | None = None
        try:
            # Build and validate a private sibling directory first.  The final
            # session directory is installed only after every byte and the
            # manifest pass the existing cleanup validator.
            temp_root = tempfile.mkdtemp(prefix=f".{target_token}.clone-", dir=staging_base)
            os.chmod(temp_root, _SESSION_DIR_MODE)
            if entries:
                media_dir = os.path.join(temp_root, _MEDIA_DIR)
                os.mkdir(media_dir, _SESSION_DIR_MODE)
                for media_id, relative, _expected_sha256 in entries:
                    target = os.path.join(temp_root, relative)
                    require_within(self._session_real_root(temp_root), target)
                    _write_new_file(target, source_blobs[media_id])
                media_fd = os.open(os.path.join(temp_root, _MEDIA_DIR), os.O_RDONLY)
                try:
                    os.fsync(media_fd)
                finally:
                    os.close(media_fd)
            _write_new_file(
                os.path.join(temp_root, MANIFEST_FILE_NAME), source_manifest
            )
            _validate_cleanup(temp_root)
            dir_fd = os.open(temp_root, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
            if not _is_missing(target_root):
                try:
                    target_info = os.lstat(target_root)
                    if stat.S_ISLNK(target_info.st_mode) or not stat.S_ISDIR(target_info.st_mode):
                        raise ConflictError(
                            "the recovery media target is occupied",
                            details={"reason": REASON_RECOVERY_MEDIA_CONFLICT},
                        )
                    target_manifest = read_regular_file(os.path.join(target_root, MANIFEST_FILE_NAME))
                    target_entries = _parse_manifest_entries(target_root)
                    _validate_cleanup(target_root)
                    exact = target_manifest == expected_manifest and target_entries == expected_entries
                    if exact:
                        for media_id, _relative, _expected_sha256 in entries:
                            if self.read_media(target_session_id, media_id) != source_blobs[media_id]:
                                exact = False
                                break
                    if not exact:
                        raise ConflictError(
                            "the recovery media target differs from the source",
                            details={"reason": REASON_RECOVERY_MEDIA_CONFLICT},
                        )
                except ConflictError:
                    raise
                except (CommerceOpsError, OSError):
                    raise ConflictError(
                        "the recovery media target is not an exact clone",
                        details={"reason": REASON_RECOVERY_MEDIA_CONFLICT},
                    ) from None
                _best_effort_remove(temp_root)
                temp_root = None
                return
            # The target is absent while the per-target lock is held.  Install
            # the complete validated tree in one rename; no target file is
            # replaced or exposed half-copied.
            os.rename(temp_root, target_root)
            temp_root = None
            parent_fd = os.open(staging_base, os.O_RDONLY)
            try:
                os.fsync(parent_fd)
            finally:
                os.close(parent_fd)
        except Exception:
            if temp_root is not None:
                _best_effort_remove(temp_root)
            raise
        finally:
            try:
                assert lock_fd is not None
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(lock_fd)

    def _exclusive_create(self, root: str) -> None:
        """以 O_EXCL 语义创建 0700 session 目录；已存在/竞态/非空占位 fail-closed。

        已存在的任意条目（真实目录/文件/符号链接）一律 ``ConflictError``（绝不覆盖
        或复用旧目录）；并发竞态 mkdir 返回 ``FileExistsError`` 同判冲突；创建后显式
        ``chmod`` 保证 0700（无视 umask）。
        """
        try:
            os.mkdir(root, _SESSION_DIR_MODE)
        except FileExistsError as exc:
            raise ConflictError(
                "an intake session staging directory already exists; not reusing it",
                details={"reason": REASON_SESSION_EXISTS},
            ) from exc
        except OSError as exc:
            raise _storage_failure() from exc
        try:
            os.chmod(root, _SESSION_DIR_MODE)
        except OSError:
            # 无法收紧到 0700：删除刚建目录，绝不留 0700 之外的暴露空目录。
            _best_effort_remove(root)
            raise _storage_failure()

    def _build_prepared(
        self,
        batch: object,
        uploads: tuple[UploadFileInput, ...],
    ) -> PreparedUpload:
        """把 ``BatchResult`` 完整映射回 ``PreparedUpload``。

        逐文件结果按输入 **index/file_ref** 对齐（不信任 ``original_path`` 文本）；
        accepted 携带脱敏 ``MediaFact``（sha256 = 暂存归一化 bytes 的
        ``normalized_sha256``）；``duplicate_of`` 生成 ``DuplicateUpload``；拒绝码、
        近似重复整数距离与 manifest 原样进入结果。``PreparedUpload`` 构造即校验
        （manifest strict object / 媒体 ID 唯一 / file_ref 唯一 / 引用一致）。
        """
        # 依赖 product-ingest BatchResult 的最小形状（避免构造期强耦合对象身份）。
        results = getattr(batch, "results", None)
        near = getattr(batch, "near_duplicates", None)
        manifest = getattr(batch, "manifest", None)
        controlled = getattr(batch, "controlled_media", None)
        if not isinstance(results, (tuple, list)) or not isinstance(manifest, bytes) \
                or not isinstance(controlled, (tuple, list)) \
                or not isinstance(near, (tuple, list)):
            raise _internal(REASON_INTAKE_PROCESS_FAILED,
                            "the intake service returned a malformed batch result")
        if len(results) != len(uploads):
            raise _internal(REASON_INTAKE_PROCESS_FAILED,
                            "the intake service returned a per-file result count mismatch")
        accepted: list[AcceptedUpload] = []
        duplicates: list[DuplicateUpload] = []
        rejected: list[RejectedUpload] = []
        for index, result in enumerate(results):
            item = uploads[index]
            status = getattr(result, "status", None)
            media_id = getattr(result, "media_id", None)
            duplicate_of = getattr(result, "duplicate_of", None)
            if status is ItemStatus.ACCEPTED and media_id is not None:
                accepted.append(AcceptedUpload(
                    file_ref=item.file_ref,
                    fact=MediaFact(
                        media_id=media_id,
                        sha256=getattr(result, "normalized_sha256", None),
                        filename=item.client_filename,
                        image_format=_format_from_mime(
                            getattr(result, "detected_mime", None)),
                        width=getattr(result, "width", None),
                        height=getattr(result, "height", None),
                    ),
                ))
            elif status is ItemStatus.ACCEPTED and duplicate_of is not None:
                duplicates.append(DuplicateUpload(
                    file_ref=item.file_ref,
                    media_id=duplicate_of,
                ))
            else:
                rejected.append(RejectedUpload(
                    file_ref=item.file_ref,
                    issues=(_issue_code(getattr(result, "problem_code", None)),),
                ))
        warnings = [
            UploadWarning(
                left_media_id=w.left_media_id,
                right_media_id=w.right_media_id,
                distance=w.hamming_distance,
            )
            for w in near
        ]
        return PreparedUpload(
            manifest_json=manifest,
            accepted=accepted,
            duplicates=duplicates,
            rejected=rejected,
            warnings=warnings,
        )

    # ------------------------------------------------------------ read_media

    def read_media(self, session_id: str, media_id: str) -> bytes | None:
        """读取 ``session_id`` 下 ``media_id`` 的暂存媒体 bytes；不存在返回 None。

        只从受管 Session 的 manifest/已知媒体文件读取普通非符号链接文件，校验路径
        边界（解析结果保持在会话根内）与内容 SHA-256。损坏 manifest、重复 media_id
        匹配、路径越界、非常规文件或内容哈希漂移一律稳定拒绝；不遍历其它 Session。
        """
        media_token = _opaque_media_id(media_id)
        root = self._session_root(session_id)
        if _is_missing(root):
            return None
        try:
            root_info = os.lstat(root)
        except OSError as exc:
            raise _storage_failure() from exc
        if stat.S_ISLNK(root_info.st_mode) or not stat.S_ISDIR(root_info.st_mode):
            raise InvalidStateError(
                "the intake session path is not a safe real directory",
                details={"reason": REASON_MEDIA_UNSAFE},
            )
        # manifest 缺失视为“无已知受控媒体”（该 media_id 不存在 → None）。
        if _is_missing(os.path.join(root, MANIFEST_FILE_NAME)):
            return None
        entries = _parse_manifest_entries(root)
        # 解析已保证 media_id 唯一（重复 → intake_manifest_corrupt）；此处只查缺。
        match = next((e for e in entries if e[0] == media_token), None)
        if match is None:
            return None
        _, rel_path, normalized_sha256 = match
        target = os.path.join(root, rel_path)
        # 边界收口：解析（含符号链接）必须保持在会话根真实路径内。
        session_real = self._session_real_root(root)
        require_within(session_real, target)
        try:
            info = os.lstat(target)
        except FileNotFoundError as exc:
            raise InvalidStateError(
                "a declared intake media file is missing",
                details={"reason": REASON_MEDIA_MISSING},
            ) from exc
        except OSError as exc:
            raise _storage_failure() from exc
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise InvalidStateError(
                "a declared intake media file is not a regular file",
                details={"reason": REASON_MEDIA_UNSAFE},
            )
        blob = read_regular_file(target)
        if hashlib.sha256(blob).hexdigest() != normalized_sha256:
            raise InvalidStateError(
                "a declared intake media file does not match its manifest hash",
                details={"reason": REASON_MEDIA_HASH_MISMATCH},
            )
        return blob

    # ------------------------------------------------------------ cleanup

    def cleanup_session(self, session_id: str) -> None:
        """幂等清理整个 Session 临时命名空间。

        先**完整验证**会话根只含 ``canonical.manifest.json``、``media/`` 与 manifest
        声明的已知普通媒体文件（无符号链接/未知/多余条目），验证通过才删除；任何验证
        违约不删除任何条目（无部分清理）。会话根不存在时幂等成功（已清理过）。
        """
        root = self._session_root(session_id)
        if _is_missing(root):
            return
        try:
            root_info = os.lstat(root)
        except OSError as exc:
            raise _storage_failure() from exc
        if stat.S_ISLNK(root_info.st_mode) or not stat.S_ISDIR(root_info.st_mode):
            raise InvalidStateError(
                "the intake session path is not a safe real directory",
                details={"reason": REASON_UNEXPECTED_ENTRY},
            )
        _validate_cleanup(root)
        try:
            _remove_tree(root)
        except (CommerceOpsError, OSError):
            # 删除阶段失败（磁盘/竞态）：不冒充已清空；交由上层记为 cleanup_warning。
            if _is_missing(root):
                return
            raise InvalidStateError(
                "the intake session cleanup could not be completed",
                details={"reason": REASON_CLEANUP_FAILED},
            )


def _opaque_media_id(media_id: object) -> str:
    """media_id 门禁：不透明 token（拒绝路径/分隔符）；非法 → InvalidArgumentError。"""
    return validate_opaque_ref(media_id, field="media_id")


def _validate_cleanup(root: str) -> None:
    """验证会话根只含 manifest + media/ 中的已知普通媒体文件；违约抛 InvalidStateError。

    不修改/删除任何内容（无部分清理）；验证通过后由调用方整体删除。
    """
    try:
        top = list_directory_entries(root)
    except CommerceOpsError:
        raise
    allowed = {MANIFEST_FILE_NAME, _MEDIA_DIR}
    for name in top:
        if name not in allowed:
            raise InvalidStateError(
                "the intake session contains an unexpected entry",
                details={"reason": REASON_UNEXPECTED_ENTRY},
            )
    # manifest 必须存在且为普通文件（本会话受控内容的唯一权威）。
    try:
        manifest_info = os.lstat(os.path.join(root, MANIFEST_FILE_NAME))
    except OSError as exc:
        raise _storage_failure() from exc
    if stat.S_ISLNK(manifest_info.st_mode) or not stat.S_ISREG(manifest_info.st_mode):
        raise InvalidStateError(
            "the intake session manifest is not a regular file",
            details={"reason": REASON_UNEXPECTED_ENTRY},
        )
    entries = _parse_manifest_entries(root)
    expected_basenames = {
        rel.split("/", 1)[1] for _, rel, _ in entries
    }
    media_dir = os.path.join(root, _MEDIA_DIR)
    if not expected_basenames:
        # 无受控媒体：media/ 必须缺席（否则有未知/多余媒体文件）。
        if not _is_missing(media_dir):
            raise InvalidStateError(
                "the intake session has media files but the manifest declares none",
                details={"reason": REASON_UNEXPECTED_ENTRY},
            )
        return
    try:
        media_info = os.lstat(media_dir)
    except FileNotFoundError as exc:
        raise InvalidStateError(
            "the intake session manifest declares media but the media directory is missing",
            details={"reason": REASON_MEDIA_MISSING},
        ) from exc
    except OSError as exc:
        raise _storage_failure() from exc
    if stat.S_ISLNK(media_info.st_mode) or not stat.S_ISDIR(media_info.st_mode):
        raise InvalidStateError(
            "the intake media directory is not a safe real directory",
            details={"reason": REASON_UNEXPECTED_ENTRY},
        )
    present = set(list_directory_entries(media_dir))
    if present != expected_basenames:
        # 多余（未知）或缺失（声明但不在盘）媒体文件 → 拒绝清理。
        if present - expected_basenames:
            raise InvalidStateError(
                "the intake media directory contains unknown files",
                details={"reason": REASON_UNEXPECTED_ENTRY},
            )
        raise InvalidStateError(
            "declared intake media files are missing from the media directory",
            details={"reason": REASON_MEDIA_MISSING},
        )
    for name in present:
        info = os.lstat(os.path.join(media_dir, name))
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise InvalidStateError(
                "a declared intake media file is not a regular file",
                details={"reason": REASON_UNEXPECTED_ENTRY},
            )
