"""V2 S3-01 Intake 服务：确定性文件准备（批次编排 + 隔离区写入）。

职责：对调用方显式提交的 (客户端相对路径, 声明 MIME, bytes) 做路径/类型/
解码/几何/去重门禁，把通过者以原子写落入调用方提供的空隔离根并产出
canonical manifest。本模块不遍历用户目录、不读取目录文本、不调用
shell/CLI/LLM、不访问正式数据根。

批次限制语义：
- max_files：输入条数上限（超出条目的输入被拒，码 LIMIT_FILE_COUNT）。
- max_file_bytes：单文件 content bytes 上限（码 LIMIT_FILE_BYTES）。
- max_total_bytes：实际*新增落盘*的原始内容 bytes 总上限，按输入顺序累计；
  完全重复项不占额度；在落盘决策点评估（码 LIMIT_TOTAL_BYTES）。
"""
from __future__ import annotations

import hashlib
import os
import tempfile
from pathlib import Path
from typing import Sequence

from product_ingest.contracts import (
    ALLOWED_EXTENSIONS,
    ALLOWED_MIMES,
    DEFAULT_BATCH_LIMITS,
    EXTENSION_TO_MIME,
    FORMAT_TO_MIME,
    MANIFEST_FILE_NAME,
    NEAR_DUPLICATE_HAMMING_THRESHOLD,
    PROBLEM_DETAILS,
    BatchLimits,
    BatchResult,
    ControlledMediaEntry,
    ExactDuplicateRecord,
    FileResult,
    ItemStatus,
    NearDuplicateWarning,
    ProblemCode,
    UploadItem,
)
from product_ingest.manifest import ManifestDocument
from product_ingest.media import (
    MediaProcessingError,
    check_geometry,
    decode_image,
    hamming_distance,
    render_normalized,
)


class InvalidStagingRootError(RuntimeError):
    """批次级致命错误：隔离根不可用（不存在/非目录/符号链接/非空）。"""


class StagingWriteError(RuntimeError):
    """写隔离区失败，携带稳定 ProblemCode（PATH_ESCAPE / STAGING_WRITE_FAILED）。"""

    def __init__(self, code: ProblemCode, message: str) -> None:
        super().__init__(message)
        self.code = code


# ── 纯函数门禁 ──


def validate_client_path(relative_path: str) -> ProblemCode | None:
    """客户端相对路径门禁；通过返回 None，否则返回稳定问题码。

    拒绝：空串、NUL、反斜杠、绝对/盘符路径、空段、`.`、`..` 段。
    """
    if relative_path == "":
        return ProblemCode.PATH_EMPTY
    if "\x00" in relative_path:
        return ProblemCode.PATH_NUL
    if "\\" in relative_path:
        return ProblemCode.PATH_BACKSLASH
    if relative_path.startswith("/"):
        return ProblemCode.PATH_ABSOLUTE
    if len(relative_path) >= 2 and relative_path[0].isalpha() and relative_path[1] == ":":
        # Windows drive prefix（如 C:/…）视为绝对路径
        return ProblemCode.PATH_ABSOLUTE
    for segment in relative_path.split("/"):
        if segment == "":
            return ProblemCode.PATH_EMPTY_SEGMENT
        if segment == ".":
            return ProblemCode.PATH_DOT
        if segment == "..":
            return ProblemCode.PATH_DOTDOT
    return None


def validate_staging_root(root: Path) -> None:
    """隔离根必须是已存在、非符号链接、为空的目录，否则抛 InvalidStagingRootError。"""
    error = PROBLEM_DETAILS[ProblemCode.STAGING_ROOT_INVALID]
    try:
        if not root.exists():
            raise InvalidStagingRootError(error)
        if not root.is_dir():
            raise InvalidStagingRootError(error)
        if root.is_symlink():
            raise InvalidStagingRootError(error)
        if next(root.iterdir(), None) is not None:
            raise InvalidStagingRootError(error)
    except InvalidStagingRootError:
        raise
    except OSError as exc:  # pragma: no cover - 防御性
        raise InvalidStagingRootError(error) from exc


def _check_segment(segment: str) -> None:
    if (
        not segment
        or segment in (".", "..")
        or "/" in segment
        or "\\" in segment
        or "\x00" in segment
    ):
        raise ValueError(f"unsafe staging segment: {segment!r}")


def atomic_write_staged(root: Path, segments: Sequence[str], data: bytes) -> None:
    """把 data 原子写入 root/<segments…>（同目录临时文件 + os.replace）。

    已存在组件不得是符号链接；最终 resolved 路径不得逃逸 root；失败时清理
    临时文件，不留下部分文件。
    Raises: ValueError(非法段), StagingWriteError(PATH_ESCAPE/STAGING_WRITE_FAILED)
    """
    if not segments:
        raise ValueError("no staging segments")
    for segment in segments:
        _check_segment(segment)

    root_abs = os.path.abspath(os.fspath(root))
    parent = root_abs
    for segment in segments[:-1]:
        parent = os.path.join(parent, segment)
        if os.path.lexists(parent):
            if os.path.islink(parent):
                raise StagingWriteError(
                    ProblemCode.PATH_ESCAPE,
                    PROBLEM_DETAILS[ProblemCode.PATH_ESCAPE],
                )
            if not os.path.isdir(parent):
                raise StagingWriteError(
                    ProblemCode.STAGING_WRITE_FAILED,
                    PROBLEM_DETAILS[ProblemCode.STAGING_WRITE_FAILED],
                )
        else:
            try:
                os.mkdir(parent)
            except OSError as exc:
                raise StagingWriteError(
                    ProblemCode.STAGING_WRITE_FAILED,
                    PROBLEM_DETAILS[ProblemCode.STAGING_WRITE_FAILED],
                ) from exc

    target = os.path.join(parent, segments[-1])
    if os.path.islink(target) or os.path.isdir(target):
        raise StagingWriteError(
            ProblemCode.PATH_ESCAPE,
            PROBLEM_DETAILS[ProblemCode.PATH_ESCAPE],
        )
    # resolved 逃逸复核（防符号链接竞态）
    if not os.path.realpath(target).startswith(os.path.realpath(root_abs) + os.sep):
        raise StagingWriteError(
            ProblemCode.PATH_ESCAPE,
            PROBLEM_DETAILS[ProblemCode.PATH_ESCAPE],
        )

    tmp_path: str | None = None
    try:
        fd, tmp_path = tempfile.mkstemp(prefix=".tmp-", dir=parent)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
        tmp_path = None
    except OSError as exc:
        raise StagingWriteError(
            ProblemCode.STAGING_WRITE_FAILED,
            PROBLEM_DETAILS[ProblemCode.STAGING_WRITE_FAILED],
        ) from exc
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


# ── 内部状态 ──


class _KeptRecord:
    """一个已落盘（独立内容）的受控媒体记录。"""

    __slots__ = (
        "index",
        "media_id",
        "original_path",
        "staging_relative_path",
        "mime",
        "width",
        "height",
        "raw_sha256",
        "normalized_sha256",
        "dhash",
    )

    def __init__(
        self,
        index: int,
        media_id: str,
        original_path: str,
        staging_relative_path: str,
        mime: str,
        width: int,
        height: int,
        raw_sha256: str,
        normalized_sha256: str,
        dhash: int,
    ) -> None:
        self.index = index
        self.media_id = media_id
        self.original_path = original_path
        self.staging_relative_path = staging_relative_path
        self.mime = mime
        self.width = width
        self.height = height
        self.raw_sha256 = raw_sha256
        self.normalized_sha256 = normalized_sha256
        self.dhash = dhash


def _rejected(index: int, path: str, code: ProblemCode) -> FileResult:
    return FileResult(
        index=index,
        status=ItemStatus.REJECTED,
        original_path=path,
        media_id=None,
        raw_sha256=None,
        normalized_sha256=None,
        detected_mime=None,
        width=None,
        height=None,
        staging_relative_path=None,
        duplicate_of=None,
        problem_code=code,
        problem_detail=PROBLEM_DETAILS[code],
    )


# ── 批次服务 ──


class IntakeService:
    """确定性 Intake 批次服务（每批次对应一个空隔离根）。"""

    def __init__(self, limits: BatchLimits | None = None) -> None:
        self.limits = limits or DEFAULT_BATCH_LIMITS

    def process(
        self,
        uploads: Sequence[UploadItem],
        staging_root: Path,
    ) -> BatchResult:
        validate_staging_root(staging_root)

        results: list[FileResult] = []
        kept: list[_KeptRecord] = []
        sha_to_record: dict[str, _KeptRecord] = {}
        seen_paths: set[str] = set()
        duplicate_paths_by_kept: dict[str, list[str]] = {}
        near_duplicates: list[NearDuplicateWarning] = []
        staged_bytes = 0

        for index, item in enumerate(uploads):
            staged_bytes = self._process_item(
                index=index,
                item=item,
                staging_root=staging_root,
                results=results,
                kept=kept,
                sha_to_record=sha_to_record,
                seen_paths=seen_paths,
                duplicate_paths_by_kept=duplicate_paths_by_kept,
                near_duplicates=near_duplicates,
                staged_bytes=staged_bytes,
            )

        exact_duplicates = tuple(
            ExactDuplicateRecord(
                kept_media_id=record.media_id,
                kept_original_path=record.original_path,
                duplicate_original_paths=tuple(
                    duplicate_paths_by_kept[record.media_id]
                ),
            )
            for record in kept
            if record.media_id in duplicate_paths_by_kept
        )
        controlled_media = tuple(
            ControlledMediaEntry(
                index=record.index,
                media_id=record.media_id,
                original_path=record.original_path,
                staging_relative_path=record.staging_relative_path,
                detected_mime=record.mime,
                width=record.width,
                height=record.height,
                raw_sha256=record.raw_sha256,
                normalized_sha256=record.normalized_sha256,
            )
            for record in kept
        )
        manifest_doc = ManifestDocument(
            media=controlled_media,
            exact_duplicates=exact_duplicates,
            near_duplicates=tuple(near_duplicates),
        )
        manifest_bytes = manifest_doc.to_json_bytes()
        # canonical manifest 也原子落盘到隔离根，便于后续校验器复核
        atomic_write_staged(staging_root, (MANIFEST_FILE_NAME,), manifest_bytes)

        return BatchResult(
            results=tuple(results),
            exact_duplicates=exact_duplicates,
            near_duplicates=tuple(near_duplicates),
            controlled_media=controlled_media,
            manifest=manifest_bytes,
        )

    def _process_item(
        self,
        index: int,
        item: UploadItem,
        staging_root: Path,
        results: list[FileResult],
        kept: list[_KeptRecord],
        sha_to_record: dict[str, _KeptRecord],
        seen_paths: set[str],
        duplicate_paths_by_kept: dict[str, list[str]],
        near_duplicates: list[NearDuplicateWarning],
        staged_bytes: int,
    ) -> int:
        """处理单个输入，返回已落盘原始内容 bytes 累计（可能不变）。"""
        path = item.relative_path

        code = validate_client_path(path)
        if code is not None:
            results.append(_rejected(index, path, code))
            return staged_bytes
        if index >= self.limits.max_files:
            results.append(_rejected(index, path, ProblemCode.LIMIT_FILE_COUNT))
            return staged_bytes
        if path in seen_paths:
            results.append(_rejected(index, path, ProblemCode.PATH_DUPLICATE))
            return staged_bytes
        seen_paths.add(path)

        content = item.content
        if len(content) == 0:
            results.append(_rejected(index, path, ProblemCode.TYPE_EMPTY))
            return staged_bytes
        if len(content) > self.limits.max_file_bytes:
            results.append(_rejected(index, path, ProblemCode.LIMIT_FILE_BYTES))
            return staged_bytes

        # 类型门禁：扩展名 → 声明 MIME 一致性（解码前，廉价且 fail-closed）
        ext = Path(path).suffix.lower()
        if ext not in ALLOWED_EXTENSIONS:
            results.append(
                _rejected(index, path, ProblemCode.TYPE_EXTENSION_UNSUPPORTED)
            )
            return staged_bytes
        declared = item.declared_mime.strip().lower()
        if declared not in ALLOWED_MIMES or EXTENSION_TO_MIME[ext] != declared:
            results.append(
                _rejected(index, path, ProblemCode.TYPE_MIME_EXTENSION_MISMATCH)
            )
            return staged_bytes

        # 解码 + 检测格式一致性
        try:
            decoded = decode_image(content)
        except MediaProcessingError as exc:
            results.append(_rejected(index, path, exc.code))
            return staged_bytes
        if FORMAT_TO_MIME[decoded.format] != EXTENSION_TO_MIME[ext]:
            results.append(_rejected(index, path, ProblemCode.TYPE_FORMAT_MISMATCH))
            return staged_bytes

        # 几何门禁（按应用 EXIF 方向后的宽高）
        geometry_code = check_geometry(decoded.width, decoded.height)
        if geometry_code is not None:
            results.append(_rejected(index, path, geometry_code))
            return staged_bytes

        raw_sha256 = hashlib.sha256(content).hexdigest()
        existing = sha_to_record.get(raw_sha256)
        if existing is not None:
            # SHA-256 完全一致：只保留一份，本输入标记为副本（不占 total 额度）
            duplicate_paths_by_kept.setdefault(existing.media_id, []).append(path)
            results.append(
                FileResult(
                    index=index,
                    status=ItemStatus.ACCEPTED,
                    original_path=path,
                    media_id=None,
                    raw_sha256=raw_sha256,
                    normalized_sha256=None,
                    detected_mime=existing.mime,
                    width=existing.width,
                    height=existing.height,
                    staging_relative_path=None,
                    duplicate_of=existing.media_id,
                    problem_code=None,
                    problem_detail=None,
                )
            )
            return staged_bytes

        # 总大小限制在“新增落盘”决策点评估（输入顺序）
        if staged_bytes + len(content) > self.limits.max_total_bytes:
            results.append(_rejected(index, path, ProblemCode.LIMIT_TOTAL_BYTES))
            return staged_bytes
        staged_bytes += len(content)

        media_id = "m_" + raw_sha256[:16]
        try:
            encoded = render_normalized(decoded)
        except MediaProcessingError as exc:
            results.append(_rejected(index, path, exc.code))
            return staged_bytes
        normalized_sha256 = hashlib.sha256(encoded).hexdigest()

        staging_relative = "media/" + media_id + decoded.ext
        try:
            atomic_write_staged(
                staging_root, ("media", media_id + decoded.ext), encoded
            )
        except StagingWriteError as exc:
            results.append(_rejected(index, path, exc.code))
            return staged_bytes

        record = _KeptRecord(
            index=index,
            media_id=media_id,
            original_path=path,
            staging_relative_path=staging_relative,
            mime=decoded.mime,
            width=decoded.width,
            height=decoded.height,
            raw_sha256=raw_sha256,
            normalized_sha256=normalized_sha256,
            dhash=decoded.dhash,
        )
        kept.append(record)
        sha_to_record[raw_sha256] = record

        # 感知哈希近似：只 warning，两份都保留，不自动删除
        for prior in kept[:-1]:
            distance = hamming_distance(prior.dhash, record.dhash)
            if distance <= NEAR_DUPLICATE_HAMMING_THRESHOLD:
                near_duplicates.append(
                    NearDuplicateWarning(
                        left_media_id=prior.media_id,
                        right_media_id=record.media_id,
                        hamming_distance=distance,
                    )
                )

        results.append(
            FileResult(
                index=index,
                status=ItemStatus.ACCEPTED,
                original_path=path,
                media_id=media_id,
                raw_sha256=raw_sha256,
                normalized_sha256=normalized_sha256,
                detected_mime=decoded.mime,
                width=decoded.width,
                height=decoded.height,
                staging_relative_path=staging_relative,
                duplicate_of=None,
                problem_code=None,
                problem_detail=None,
            )
        )
        return staged_bytes
