"""V2 S3-01 确定性 Intake 公共合同：frozen DTO、枚举与稳定问题码。

本模块只声明数据形状与稳定值（不做任何 I/O、不访问文件系统、不联网），
供 Application / S3-03 与 Web 层复用。manifest 与单文件结果中的“隔离区
相对路径”一律是相对路径，绝不包含服务器绝对路径或文件 bytes。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum

# ── 确定性门禁常量（plans/2026-09-05-v2-stage3-intake-ai-interface-contract.md §2）──

MIN_SIDE_PIXELS: int = 800
"""应用 EXIF 方向后最短边下限（px），允许等于 800。"""

ALLOWED_EXTENSIONS: frozenset[str] = frozenset({".jpg", ".jpeg", ".png", ".webp"})
EXTENSION_TO_MIME: dict[str, str] = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}
ALLOWED_MIMES: frozenset[str] = frozenset(EXTENSION_TO_MIME.values())
FORMAT_TO_MIME: dict[str, str] = {
    "JPEG": "image/jpeg",
    "PNG": "image/png",
    "WEBP": "image/webp",
}

NEAR_DUPLICATE_HAMMING_THRESHOLD: int = 10
"""dHash 汉明距离 <= 阈值视为“可能重复”（只 warning，不删除素材）。"""

MANIFEST_KIND: str = "product_ingest.intake.v1"
MANIFEST_SCHEMA_VERSION: int = 1
MANIFEST_FILE_NAME: str = "canonical.manifest.json"
"""写入隔离根的 canonical manifest 文件名。"""

_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")


# ── 枚举 ──


class ItemStatus(str, Enum):
    """单文件结果状态（稳定线上值）。"""

    ACCEPTED = "ACCEPTED"
    REJECTED = "REJECTED"


class ProblemCode(str, Enum):
    """稳定问题码：值即线上标识，改名必须同步冻结合同。"""

    # 批次级致命错误（raise，非单文件结果）
    STAGING_ROOT_INVALID = "STAGING_ROOT_INVALID"
    # 客户端相对路径门禁
    PATH_EMPTY = "PATH_EMPTY"
    PATH_ABSOLUTE = "PATH_ABSOLUTE"
    PATH_BACKSLASH = "PATH_BACKSLASH"
    PATH_NUL = "PATH_NUL"
    PATH_DOT = "PATH_DOT"
    PATH_DOTDOT = "PATH_DOTDOT"
    PATH_EMPTY_SEGMENT = "PATH_EMPTY_SEGMENT"
    PATH_DUPLICATE = "PATH_DUPLICATE"
    PATH_ESCAPE = "PATH_ESCAPE"
    # 类型 / 解码门禁
    TYPE_EMPTY = "TYPE_EMPTY"
    TYPE_EXTENSION_UNSUPPORTED = "TYPE_EXTENSION_UNSUPPORTED"
    TYPE_MIME_EXTENSION_MISMATCH = "TYPE_MIME_EXTENSION_MISMATCH"
    TYPE_FORMAT_MISMATCH = "TYPE_FORMAT_MISMATCH"
    TYPE_UNSUPPORTED = "TYPE_UNSUPPORTED"
    TYPE_UNDECODABLE = "TYPE_UNDECODABLE"
    # 几何门禁
    GEOMETRY_LANDSCAPE = "GEOMETRY_LANDSCAPE"
    GEOMETRY_MIN_SIDE = "GEOMETRY_MIN_SIDE"
    # 批次限制
    LIMIT_FILE_COUNT = "LIMIT_FILE_COUNT"
    LIMIT_FILE_BYTES = "LIMIT_FILE_BYTES"
    LIMIT_TOTAL_BYTES = "LIMIT_TOTAL_BYTES"
    # 内部处理失败（编码 / 写盘）
    MEDIA_ENCODE_FAILED = "MEDIA_ENCODE_FAILED"
    STAGING_WRITE_FAILED = "STAGING_WRITE_FAILED"


PROBLEM_DETAILS: dict[ProblemCode, str] = {
    ProblemCode.STAGING_ROOT_INVALID: "staging root must be an existing, non-symlink, empty directory",
    ProblemCode.PATH_EMPTY: "client path is empty",
    ProblemCode.PATH_ABSOLUTE: "client path must be relative (no absolute or drive path)",
    ProblemCode.PATH_BACKSLASH: "client path must use forward slashes only",
    ProblemCode.PATH_NUL: "client path contains a NUL byte",
    ProblemCode.PATH_DOT: "client path must not contain dot segments",
    ProblemCode.PATH_DOTDOT: "client path must not contain parent traversal segments",
    ProblemCode.PATH_EMPTY_SEGMENT: "client path must not contain empty segments",
    ProblemCode.PATH_DUPLICATE: "client path is duplicated within the same batch",
    ProblemCode.PATH_ESCAPE: "staged target would escape the isolation root",
    ProblemCode.TYPE_EMPTY: "file content is empty",
    ProblemCode.TYPE_EXTENSION_UNSUPPORTED: "file extension is not jpg/jpeg/png/webp",
    ProblemCode.TYPE_MIME_EXTENSION_MISMATCH: "declared MIME type does not match the file extension",
    ProblemCode.TYPE_FORMAT_MISMATCH: "decoded image format does not match the extension and declared MIME",
    ProblemCode.TYPE_UNSUPPORTED: "decoded image format is not JPEG/PNG/WebP",
    ProblemCode.TYPE_UNDECODABLE: "file cannot be fully decoded as an image",
    ProblemCode.GEOMETRY_LANDSCAPE: "image must be square or portrait (width <= height)",
    ProblemCode.GEOMETRY_MIN_SIDE: f"image shortest side must be at least {MIN_SIDE_PIXELS} px",
    ProblemCode.LIMIT_FILE_COUNT: "batch file count limit exceeded",
    ProblemCode.LIMIT_FILE_BYTES: "file exceeds the per-file byte limit",
    ProblemCode.LIMIT_TOTAL_BYTES: "batch total byte limit exceeded",
    ProblemCode.MEDIA_ENCODE_FAILED: "could not re-encode the normalized image",
    ProblemCode.STAGING_WRITE_FAILED: "could not write the staged file atomically",
}


# ── 输入 DTO ──


@dataclass(frozen=True)
class UploadItem:
    """单个上传输入：客户端相对路径、声明 MIME、文件 bytes。"""

    relative_path: str
    declared_mime: str
    content: bytes

    def __post_init__(self) -> None:
        if not isinstance(self.relative_path, str):
            raise TypeError("UploadItem.relative_path must be a str")
        if not isinstance(self.declared_mime, str):
            raise TypeError("UploadItem.declared_mime must be a str")
        if not isinstance(self.content, bytes):
            raise TypeError("UploadItem.content must be bytes")


@dataclass(frozen=True)
class BatchLimits:
    """批次限制：文件数、单文件 bytes、总 bytes。

    max_files / max_total_bytes 是整批上传门禁：超限时整批拒绝且不写任何
    文件（见 IntakeService.process）；max_file_bytes 是单文件逐项门禁。
    """

    max_files: int = 40
    max_file_bytes: int = 20 * 1024 * 1024
    max_total_bytes: int = 300 * 1024 * 1024

    def __post_init__(self) -> None:
        for name in ("max_files", "max_file_bytes", "max_total_bytes"):
            value = getattr(self, name)
            # bool 是 int 子类，不得当作整数 limit；float/str/None 同样拒绝
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError(f"BatchLimits.{name} must be an int (bool is rejected)")
            if value <= 0:
                raise ValueError(f"BatchLimits.{name} must be positive")


DEFAULT_BATCH_LIMITS = BatchLimits()


# ── 结果 DTO ──


@dataclass(frozen=True)
class FileResult:
    """单文件结果（按输入顺序，一个输入对应一条）。"""

    index: int
    status: ItemStatus
    original_path: str
    media_id: str | None
    raw_sha256: str | None
    normalized_sha256: str | None
    detected_mime: str | None
    width: int | None  # 应用 EXIF 方向后的宽
    height: int | None
    staging_relative_path: str | None
    duplicate_of: str | None
    problem_code: ProblemCode | None
    problem_detail: str | None


@dataclass(frozen=True)
class ControlledMediaEntry:
    """供 AI 使用的受控媒体清单条目（只含通过全部确定性门禁的独立文件）。"""

    index: int  # 在原始输入顺序中的位置
    media_id: str
    original_path: str
    staging_relative_path: str
    detected_mime: str
    width: int
    height: int
    raw_sha256: str
    normalized_sha256: str


@dataclass(frozen=True)
class ExactDuplicateRecord:
    """SHA-256 完全重复映射：重复文件只保留一份。"""

    kept_media_id: str
    kept_original_path: str
    duplicate_original_paths: tuple[str, ...]


@dataclass(frozen=True)
class NearDuplicateWarning:
    """感知哈希相近 warning：两份都保留，不自动删除。"""

    left_media_id: str
    right_media_id: str
    hamming_distance: int


@dataclass(frozen=True)
class BatchResult:
    """批次结果：per-file 结果 + 去重/warning + AI 清单 + canonical manifest。"""

    results: tuple[FileResult, ...]
    exact_duplicates: tuple[ExactDuplicateRecord, ...]
    near_duplicates: tuple[NearDuplicateWarning, ...]
    controlled_media: tuple[ControlledMediaEntry, ...]
    manifest: bytes  # canonical JSON manifest（utf-8 bytes）
