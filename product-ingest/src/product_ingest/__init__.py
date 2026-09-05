"""product-ingest V2 src 包：确定性 Intake 文件准备（S3-01）。

公开入口面向 commerce-ops Application 直接导入；本包不 shell 调用 legacy
根模块（raw_ingest / manifest_builder / ingest_pipeline 等仍保留在项目根，
仅供迁移兼容与旧测试使用），不访问正式数据根 / secrets / workspace。

模块职责：
- contracts: frozen DTO / 稳定问题码 / 门禁常量（公共合同）
- media:     确定性图片解码、EXIF 方向、几何校验、元数据剥离、dHash
- intake:    IntakeService 批次编排 + 客户端路径 / 隔离根门禁 + 原子写
- manifest:  canonical JSON manifest 确定性序列化
"""
from __future__ import annotations

__version__ = "0.1.0"

from product_ingest.contracts import (
    ALLOWED_EXTENSIONS,
    ALLOWED_MIMES,
    DEFAULT_BATCH_LIMITS,
    EXTENSION_TO_MIME,
    FORMAT_TO_MIME,
    MANIFEST_FILE_NAME,
    MANIFEST_KIND,
    MANIFEST_SCHEMA_VERSION,
    MIN_SIDE_PIXELS,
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
from product_ingest.intake import (
    IntakeService,
    InvalidStagingRootError,
    StagingWriteError,
    atomic_write_staged,
    validate_client_path,
    validate_staging_root,
)
from product_ingest.manifest import ManifestDocument
from product_ingest.media import (
    DecodedImage,
    MediaProcessingError,
    check_geometry,
    decode_image,
    hamming_distance,
    render_normalized,
)

__all__ = [
    "__version__",
    # 门禁常量
    "MIN_SIDE_PIXELS",
    "ALLOWED_EXTENSIONS",
    "ALLOWED_MIMES",
    "EXTENSION_TO_MIME",
    "FORMAT_TO_MIME",
    "NEAR_DUPLICATE_HAMMING_THRESHOLD",
    "MANIFEST_KIND",
    "MANIFEST_SCHEMA_VERSION",
    "MANIFEST_FILE_NAME",
    "DEFAULT_BATCH_LIMITS",
    # 枚举
    "ItemStatus",
    "ProblemCode",
    "PROBLEM_DETAILS",
    # DTO
    "UploadItem",
    "BatchLimits",
    "FileResult",
    "ControlledMediaEntry",
    "ExactDuplicateRecord",
    "NearDuplicateWarning",
    "BatchResult",
    "ManifestDocument",
    # 服务与门禁
    "IntakeService",
    "validate_client_path",
    "validate_staging_root",
    "atomic_write_staged",
    # 媒体
    "DecodedImage",
    "decode_image",
    "render_normalized",
    "check_geometry",
    "hamming_distance",
    # 异常
    "InvalidStagingRootError",
    "StagingWriteError",
    "MediaProcessingError",
]
