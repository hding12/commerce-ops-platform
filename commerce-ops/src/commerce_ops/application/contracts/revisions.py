"""Product Revision 元数据合同（S1-01，V2 设计 6.3）。

``RevisionMetadata`` 对应 ``product_revisions`` 的元数据行（V2 6.3 必填字段）：

- ``revision_id``：稳定修订 ID。
- ``product_key``：本地商品聚合体标识。
- ``revision_number``：商品内递增序号（>= 1）。
- ``parent_revision_id``：父修订（首版为 None）。
- ``product_sha256`` / ``media_manifest_sha256``：完整 JSON 快照与媒体 Blob Manifest
  的 SHA-256（小写 64 位十六进制）。
- ``mutation_id``：产生本修订的 Mutation 标识（审计/幂等链）。
- ``changed_by``：操作者（actor）。
- ``change_reason``：变更原因（普通编辑可选，正式动作必填；语义由 Use Case 强制）。
- ``restored_from_revision_id``：回滚链 —— 本修订是「复制旧快照生成新修订」的产物时
  记录被恢复的旧修订 ID（V2 6.3：回滚不倒退历史指针）。
- ``created_at``：timezone-aware 创建时间。

内容快照本身（product.json / media-manifest.json / media blobs）由 S1-03 Files 侧承载，
本 DTO 只描述元数据，不持有可变引用。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from ._tokens import clean_free_text, clean_optional_token, clean_required_token
from .dto import as_public, ensure_aware_datetime, utc_now
from .errors import InvalidArgumentError


def _normalize_sha256(value: object, *, field: str) -> str:
    token = clean_required_token(value, field=field)
    lowered = token.lower()
    if len(lowered) != 64 or any(char not in "0123456789abcdef" for char in lowered):
        raise InvalidArgumentError(
            f"{field} must be a 64-character lowercase hex sha256",
            details={"field": field, "reason": "invalid_sha256"},
        )
    return lowered


def _normalize_positive_int(value: object, *, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidArgumentError(
            f"{field} must be an integer",
            details={"field": field, "reason": "invalid_type"},
        )
    if value < 1:
        raise InvalidArgumentError(
            f"{field} must be >= 1",
            details={"field": field, "reason": "out_of_range"},
        )
    return value


@dataclass(frozen=True, slots=True)
class RevisionMetadata:
    """Product Revision 元数据（不可变；构造即校验）。"""

    revision_id: str
    product_key: str
    revision_number: int
    parent_revision_id: str | None
    product_sha256: str
    media_manifest_sha256: str
    mutation_id: str
    changed_by: str
    change_reason: str | None
    restored_from_revision_id: str | None
    created_at: datetime | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "revision_id", clean_required_token(self.revision_id, field="revision_id"))
        object.__setattr__(self, "product_key", clean_required_token(self.product_key, field="product_key"))
        object.__setattr__(
            self, "revision_number", _normalize_positive_int(self.revision_number, field="revision_number")
        )
        object.__setattr__(
            self,
            "parent_revision_id",
            clean_optional_token(self.parent_revision_id, field="parent_revision_id"),
        )
        object.__setattr__(self, "product_sha256", _normalize_sha256(self.product_sha256, field="product_sha256"))
        object.__setattr__(
            self,
            "media_manifest_sha256",
            _normalize_sha256(self.media_manifest_sha256, field="media_manifest_sha256"),
        )
        object.__setattr__(self, "mutation_id", clean_required_token(self.mutation_id, field="mutation_id"))
        object.__setattr__(self, "changed_by", clean_required_token(self.changed_by, field="changed_by"))
        object.__setattr__(self, "change_reason", clean_free_text(self.change_reason, field="change_reason"))
        object.__setattr__(
            self,
            "restored_from_revision_id",
            clean_optional_token(self.restored_from_revision_id, field="restored_from_revision_id"),
        )
        created_at = ensure_aware_datetime(self.created_at, field="created_at") if self.created_at is not None else utc_now()
        object.__setattr__(self, "created_at", created_at)

    def to_public(self) -> dict[str, Any]:
        return as_public(self)
