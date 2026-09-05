"""V2 S3-01 Intake 服务：确定性文件准备（批次编排 + 隔离区写入）。

职责：对调用方显式提交的 (客户端相对路径, 声明 MIME, bytes) 做路径/类型/
解码/几何/去重门禁，把通过者以原子写落入调用方提供的空隔离根并产出
canonical manifest。本模块不遍历用户目录、不读取目录文本、不调用
shell/CLI/LLM、不访问正式数据根。

批次限制语义：
- max_files / max_total_bytes 是**整批上传门禁**：任一超限即整批拒绝，不写任何
  媒体/manifest，返回稳定、可解释的批次结果；max_total_bytes 统计所有提交
  content bytes（含重复与无效文件），不可由重复/无效/落盘失败绕过。
- max_file_bytes 是单文件逐项门禁：超限文件被拒，其余合格文件可继续入库。
"""
from __future__ import annotations

import hashlib
import os
import tempfile
from collections.abc import Sequence
from pathlib import Path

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
    非 str 输入以稳定 TypeError 拒绝（fail-closed）。
    """
    if not isinstance(relative_path, str):
        raise TypeError("relative_path must be a str")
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
    """隔离根必须是已存在、非符号链接、为空的目录，否则抛 InvalidStagingRootError。

    公共入口明确只接受 pathlib.Path；str/bytes/PathLike/数字等一律稳定 TypeError
    （str/PathLike 的统一转换发生在 IntakeService.process）。
    """
    if not isinstance(root, Path):
        raise TypeError("staging_root must be a pathlib.Path")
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


def _coerce_staging_root(value: object) -> Path:
    """把 staging_root 统一安全转换为 pathlib.Path（稳定 TypeError，fail-closed）。

    接受：pathlib.Path、非空 str、产出非空 str 的 os.PathLike。
    拒绝：bytes、产出 bytes 的 PathLike、None/数字/其它对象、空路径。
    """
    if isinstance(value, Path):
        return value
    if isinstance(value, str):
        if value == "":
            raise TypeError("staging_root must not be an empty string")
        return Path(value)
    if isinstance(value, os.PathLike):
        try:
            text = os.fspath(value)
        except TypeError as exc:
            raise TypeError("staging_root PathLike must expose a str path") from exc
        if not isinstance(text, str):
            raise TypeError("staging_root PathLike must expose a str path (bytes rejected)")
        if text == "":
            raise TypeError("staging_root PathLike must not expose an empty path")
        return Path(text)
    raise TypeError("staging_root must be a path (str or os.PathLike)")


def _require_uploads_sequence(uploads: object) -> None:
    """process() 入口门禁：uploads 必须是 UploadItem 序列（稳定 TypeError）。"""
    if isinstance(uploads, (str, bytes, bytearray)) or not isinstance(uploads, Sequence):
        raise TypeError("uploads must be a sequence of UploadItem")
    for item in uploads:
        if not isinstance(item, UploadItem):
            raise TypeError("every uploads item must be an UploadItem")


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
        if limits is None:
            self.limits = DEFAULT_BATCH_LIMITS
        elif isinstance(limits, BatchLimits):
            self.limits = limits
        else:
            # 只允许 None 或 BatchLimits；不把 falsy 伪对象当默认，也不接受其它类型
            raise TypeError("limits must be a BatchLimits instance or None")

    def process(
        self,
        uploads: Sequence[UploadItem],
        staging_root: Path,
    ) -> BatchResult:
        # 入口 fail-closed 类型门禁（稳定 TypeError，不泄露原生异常）
        _require_uploads_sequence(uploads)
        root_path = _coerce_staging_root(staging_root)
        validate_staging_root(root_path)

        # 整批上传门禁：文件数 / 总 bytes（统计所有提交 bytes，含重复与无效文件）
        total_bytes = sum(len(item.content) for item in uploads)
        batch_code: ProblemCode | None = None
        if len(uploads) > self.limits.max_files:
            batch_code = ProblemCode.LIMIT_FILE_COUNT
        elif total_bytes > self.limits.max_total_bytes:
            batch_code = ProblemCode.LIMIT_TOTAL_BYTES
        if batch_code is not None:
            # 任一超限：整批拒绝，不写任何媒体/manifest，返回稳定可解释结果
            results = tuple(
                _rejected(index, item.relative_path, batch_code)
                for index, item in enumerate(uploads)
            )
            manifest_bytes = ManifestDocument().to_json_bytes()
            return BatchResult(
                results=results,
                exact_duplicates=(),
                near_duplicates=(),
                controlled_media=(),
                manifest=manifest_bytes,
            )

        results: list[FileResult] = []
        kept: list[_KeptRecord] = []
        sha_to_record: dict[str, _KeptRecord] = {}
        seen_paths: set[str] = set()
        duplicate_paths_by_kept: dict[str, list[str]] = {}
        near_duplicates: list[NearDuplicateWarning] = []

        for index, item in enumerate(uploads):
            self._process_item(
                index=index,
                item=item,
                staging_root=root_path,
                results=results,
                kept=kept,
                sha_to_record=sha_to_record,
                seen_paths=seen_paths,
                duplicate_paths_by_kept=duplicate_paths_by_kept,
                near_duplicates=near_duplicates,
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
        atomic_write_staged(root_path, (MANIFEST_FILE_NAME,), manifest_bytes)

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
    ) -> None:
        """处理单个输入（整批文件数/总大小门禁已在 process() 通过后逐项处理）。"""
        path = item.relative_path

        code = validate_client_path(path)
        if code is not None:
            results.append(_rejected(index, path, code))
            return
        if path in seen_paths:
            results.append(_rejected(index, path, ProblemCode.PATH_DUPLICATE))
            return
        seen_paths.add(path)

        content = item.content
        if len(content) == 0:
            results.append(_rejected(index, path, ProblemCode.TYPE_EMPTY))
            return
        if len(content) > self.limits.max_file_bytes:
            results.append(_rejected(index, path, ProblemCode.LIMIT_FILE_BYTES))
            return

        # 类型门禁：扩展名 → 声明 MIME 一致性（解码前，廉价且 fail-closed）
        ext = Path(path).suffix.lower()
        if ext not in ALLOWED_EXTENSIONS:
            results.append(
                _rejected(index, path, ProblemCode.TYPE_EXTENSION_UNSUPPORTED)
            )
            return
        declared = item.declared_mime.strip().lower()
        if declared not in ALLOWED_MIMES or EXTENSION_TO_MIME[ext] != declared:
            results.append(
                _rejected(index, path, ProblemCode.TYPE_MIME_EXTENSION_MISMATCH)
            )
            return

        # 解码 + 检测格式一致性
        try:
            decoded = decode_image(content)
        except MediaProcessingError as exc:
            results.append(_rejected(index, path, exc.code))
            return
        if FORMAT_TO_MIME[decoded.format] != EXTENSION_TO_MIME[ext]:
            results.append(_rejected(index, path, ProblemCode.TYPE_FORMAT_MISMATCH))
            return

        # 几何门禁（按应用 EXIF 方向后的宽高）
        geometry_code = check_geometry(decoded.width, decoded.height)
        if geometry_code is not None:
            results.append(_rejected(index, path, geometry_code))
            return

        raw_sha256 = hashlib.sha256(content).hexdigest()
        existing = sha_to_record.get(raw_sha256)
        if existing is not None:
            # SHA-256 完全一致：只保留一份，本输入标记为副本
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
            return

        # 内容寻址 media_id = 完整 SHA-256（无截断，避免不同内容前缀碰撞）
        media_id = "m_" + raw_sha256
        try:
            encoded = render_normalized(decoded)
        except MediaProcessingError as exc:
            results.append(_rejected(index, path, exc.code))
            return
        normalized_sha256 = hashlib.sha256(encoded).hexdigest()

        staging_relative = "media/" + media_id + decoded.ext
        try:
            atomic_write_staged(
                staging_root, ("media", media_id + decoded.ext), encoded
            )
        except StagingWriteError as exc:
            results.append(_rejected(index, path, exc.code))
            return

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
        return
