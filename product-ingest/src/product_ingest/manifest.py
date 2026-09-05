"""V2 S3-01 canonical manifest：确定性 JSON 序列化。

manifest 只引用隔离区*相对*路径与哈希/尺寸等元数据，绝不包含服务器绝对
staging 路径、文件 bytes 或时间戳，序列化结果字节级确定。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from product_ingest.contracts import (
    MANIFEST_KIND,
    MANIFEST_SCHEMA_VERSION,
    ControlledMediaEntry,
    ExactDuplicateRecord,
    NearDuplicateWarning,
)

_MEDIA_KEYS = (
    "index",
    "media_id",
    "original_path",
    "staging_relative_path",
    "detected_mime",
    "width",
    "height",
    "raw_sha256",
    "normalized_sha256",
)
_DUP_KEYS = ("kept_media_id", "kept_original_path", "duplicate_original_paths")
_NEAR_KEYS = ("left_media_id", "right_media_id", "hamming_distance")


@dataclass(frozen=True)
class ManifestDocument:
    """canonical manifest 的内存模型与确定性序列化。"""

    media: tuple[ControlledMediaEntry, ...] = ()
    exact_duplicates: tuple[ExactDuplicateRecord, ...] = ()
    near_duplicates: tuple[NearDuplicateWarning, ...] = ()
    schema_version: int = field(default=MANIFEST_SCHEMA_VERSION)

    def to_dict(self) -> dict[str, Any]:
        media = [
            {key: getattr(entry, key) for key in _MEDIA_KEYS}
            for entry in self.media
        ]
        duplicates = [
            {key: getattr(record, key) for key in _DUP_KEYS}
            for record in self.exact_duplicates
        ]
        near = [
            {key: getattr(warning, key) for key in _NEAR_KEYS}
            for warning in self.near_duplicates
        ]
        return {
            "schema_version": self.schema_version,
            "manifest_kind": MANIFEST_KIND,
            "media": media,
            "exact_duplicates": duplicates,
            "near_duplicates": near,
        }

    def to_json_bytes(self) -> bytes:
        text = json.dumps(
            self.to_dict(),
            ensure_ascii=False,
            indent=2,
            sort_keys=False,
        )
        return (text + "\n").encode("utf-8")
