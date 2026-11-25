"""product-core/主图/内容寻址媒体 → 可选属性建议输入的渠道 Adapter（S7-01af）。

把权威商品 Revision 与主图版本只读投影为
``OptionalAttributeInputSnapshot``：商品/变体/安全事实经 ``WorkspaceProductQuery``
（真实对象 = ``MediaWorkspaceQueryService``：``runtime.revision_metadata_repository``
+ ``ProductCoreRevisionAdapter(runtime.revision_files)``）查询，复用严格 Product
解码与安全 ``product_facts``/styles/variants；主图版本经 ``HeroVersionCatalog``
（= ``runtime.hero_versions``）：显式 ``hero_version_id`` 优先（须属于该 Product 且
READY/ARCHIVED），否则取最新 READY；主图字节经 ``ImmutableMediaSource``
（= ``ContentAddressedMediaBlobSource``：``runtime.media_blob_files`` +
``PillowGalleryImageProbe``）按 ``media_id == sha256`` 读取并复核哈希/MIME。

边界（fail-closed；message 静态、details 只含固定 field + reason，不回显商品文本/
路径/哈希/版本 ID）：Revision 漂移或 Product 身份不一致、无活动变体、缺主图绑定、
显式版本不存在/未批准/归属漂移、无 READY 版本、媒体缺失/形状违约、唯一主图数超过
``MAX_MEDIA_COUNT``（读媒体之前）一律拒绝；同一 sha256 只读/只发一次，context 保留
变体到图片的关联（``media`` 顺序 = ``images[].position``）。商品事实在进入 context 前
逐个按归一 field 键经 ``is_decision_or_sensitive_key`` **显式过滤**（price/cost/stock/
inventory/publish 复合名与 api_key 等凭证键一律不出现在模型输入）；上下文不含账号
配置、凭证、价格/库存/成本或存储路径。
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Final, Protocol, runtime_checkable

from commerce_ops.adapters.channel.media_blob_source import ContentAddressedMediaBlob
from commerce_ops.application.ai import AiRunMedia
from commerce_ops.application.ai.contracts import MAX_MEDIA_COUNT
from commerce_ops.application.channel._common import (
    clean_identity_token,
    clean_optional_identity_token,
)
from commerce_ops.application.channel.optional_attributes import (
    OptionalAttributeInputSnapshot,
    is_decision_or_sensitive_key,
)
from commerce_ops.application.contracts import (
    CommerceOpsError,
    Capability,
    PermissionDeniedError,
    ExecutionContext,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
)
from commerce_ops.application.media.hero import HeroVersion, HeroVersionStatus
from commerce_ops.application.media.workspace_query_service import (
    MediaWorkspaceStyleView,
    MediaWorkspaceVariantView,
    MediaWorkspaceView,
)

__all__ = [
    "HeroVersionCatalog",
    "ImmutableMediaSource",
    "ProductCoreOptionalAttributeInput",
    "WorkspaceProductQuery",
]

#: 稳定 reason（固定 token；错误不回显任何输入正文）。
_REASON_DEPENDENCY_INVALID: Final[str] = "dependency_invalid"
_REASON_DEPENDENCY_FAILURE: Final[str] = "dependency_failure"
_REASON_WORKSPACE_INVALID: Final[str] = "workspace_invalid"
_REASON_REVISION_DRIFT: Final[str] = "revision_drift"
_REASON_PRODUCT_KEY_MISMATCH: Final[str] = "product_key_mismatch"
_REASON_NO_ACTIVE_VARIANTS: Final[str] = "no_active_variants"
_REASON_HERO_VERSION_NOT_FOUND: Final[str] = "hero_version_not_found"
_REASON_HERO_VERSION_INVALID: Final[str] = "hero_version_invalid"
_REASON_HERO_VERSION_PRODUCT_MISMATCH: Final[str] = "hero_version_product_mismatch"
_REASON_HERO_VERSION_NOT_APPROVED: Final[str] = "hero_version_not_approved"
_REASON_HERO_VERSION_UNAVAILABLE: Final[str] = "hero_version_unavailable"
_REASON_HERO_BINDING_MISSING: Final[str] = "hero_binding_missing"
_REASON_TOO_MANY_MEDIA: Final[str] = "too_many_media"
_REASON_MEDIA_MISSING: Final[str] = "media_missing"
_REASON_MEDIA_INVALID: Final[str] = "media_invalid"


def _invalid(field: str, reason: str, message: str) -> InvalidArgumentError:
    return InvalidArgumentError(message, details={"field": field, "reason": reason})


def _state(field: str, reason: str, message: str) -> InvalidStateError:
    return InvalidStateError(message, details={"field": field, "reason": reason})


@runtime_checkable
class WorkspaceProductQuery(Protocol):
    """媒体工作区只读查询最小消费面（真实对象 = ``MediaWorkspaceQueryService``）。"""

    def query(self, product_key: str, context: ExecutionContext) -> MediaWorkspaceView:
        """该 Product 最新 Revision 的媒体工作区公开投影。"""


@runtime_checkable
class HeroVersionCatalog(Protocol):
    """Hero 主图版本只读目录（真实对象 = ``runtime.hero_versions``；只读）。"""

    def list(self, product_key: str) -> Sequence[HeroVersion]:
        """列出指定 Product 的全部 Hero 版本快照（created_at 升序）。"""

    def get(self, hero_version_id: str) -> HeroVersion | None:
        """按 id 读取一个 Hero 版本快照；不存在返回 None。"""


@runtime_checkable
class ImmutableMediaSource(Protocol):
    """内容寻址不可变媒体读 Source（真实对象 = ``ContentAddressedMediaBlobSource``）。"""

    def read(self, *, media_id: str, sha256: str) -> ContentAddressedMediaBlob | None:
        """按内容地址读取媒体字节；不存在返回 None。"""


class ProductCoreOptionalAttributeInput:
    """只读输入投影 Adapter（三个注入 Port；``load`` 确定性、无写路径）。"""

    __slots__ = ("_workspace", "_heroes", "_media", "_source_descriptions")

    def __init__(self, *, workspace: object, heroes: object, media: object,
                 source_descriptions: object | None = None) -> None:
        for value, protocol, field in (
            (workspace, WorkspaceProductQuery, "workspace"),
            (heroes, HeroVersionCatalog, "heroes"),
            (media, ImmutableMediaSource, "media"),
        ):
            if not isinstance(value, protocol):
                raise _invalid(field, _REASON_DEPENDENCY_INVALID,
                               "the optional attribute input requires a conforming dependency")
        if source_descriptions is not None and not callable(getattr(source_descriptions, "get", None)):
            raise _invalid("source_descriptions", _REASON_DEPENDENCY_INVALID,
                           "the source description query is invalid")
        self._source_descriptions = source_descriptions
        self._workspace: WorkspaceProductQuery = workspace  # type: ignore[assignment]
        self._heroes: HeroVersionCatalog = heroes  # type: ignore[assignment]
        self._media: ImmutableMediaSource = media  # type: ignore[assignment]

    # ------------------------------------------------------------ 入口

    def load(
        self, context: ExecutionContext, *, product_key: object,
        source_revision_id: object, hero_version_id: object = None,
    ) -> OptionalAttributeInputSnapshot:
        """清洗身份 → workspace 查询 → 身份核验 → 主图版本 → 全变体绑定 → 读图。"""
        key = clean_identity_token(product_key, field="product_key")
        revision = clean_identity_token(source_revision_id, field="source_revision_id")
        hero_ref = clean_optional_identity_token(hero_version_id, field="hero_version_id")

        view = self._call(self._workspace.query, key, context, field="workspace")
        if not isinstance(view, MediaWorkspaceView):
            raise _state("workspace", _REASON_WORKSPACE_INVALID,
                         "the product workspace query returned an invalid value")
        if view.product_key != key:
            raise _state("product", _REASON_PRODUCT_KEY_MISMATCH,
                         "the projected product identity does not match the requested product")
        if view.revision_id != revision:
            raise _state("revision", _REASON_REVISION_DRIFT,
                         "the projected product revision does not match the requested revision")

        active = tuple(
            (style, variant)
            for style in view.styles if style.status == "active"
            for variant in style.variants if variant.status == "active"
        )
        if not active:
            raise _state("variants", _REASON_NO_ACTIVE_VARIANTS, "the product has no active variants")
        version = self._select_hero_version(key, hero_ref)
        sha_by_variant = _variant_bindings(active, version)
        # dict.fromkeys 去重并保持首次出现顺序：同一内容只发一次。
        ordered_shas = tuple(dict.fromkeys(sha_by_variant.values()))
        if len(ordered_shas) > MAX_MEDIA_COUNT:
            raise _invalid("media", _REASON_TOO_MANY_MEDIA,
                           "the product has too many distinct hero images")
        media = tuple(self._read_media(sha) for sha in ordered_shas)
        return OptionalAttributeInputSnapshot(
            source_revision_id=view.revision_id,
            hero_version_id=version.hero_version_id,
            context=_build_context(view, active, sha_by_variant, ordered_shas),
            media=media,
        )

    def load_text(
        self, context: ExecutionContext, *, product_key: object,
        source_revision_id: object, hero_version_id: object = None,
    ) -> OptionalAttributeInputSnapshot:
        """文本研究输入；原始备注留在私有字段，绝不读主图或媒体。"""
        from commerce_ops.application.product.source_description import SourceDescriptionView

        if not isinstance(context, ExecutionContext) or not context.has_capability(Capability.READ):
            raise PermissionDeniedError("read capability is required", details={"reason": "read_required"})
        key = clean_identity_token(product_key, field="product_key")
        revision = clean_identity_token(source_revision_id, field="source_revision_id")
        hero_ref = clean_optional_identity_token(hero_version_id, field="hero_version_id")
        view = self._call(self._workspace.query, key, context, field="workspace")
        if not isinstance(view, MediaWorkspaceView) or view.product_key != key:
            raise _state("workspace", _REASON_WORKSPACE_INVALID, "the product workspace is invalid")
        if view.revision_id != revision:
            raise _state("revision", _REASON_REVISION_DRIFT, "the product revision has changed")
        active = tuple((style, variant) for style in view.styles if style.status == "active"
                       for variant in style.variants if variant.status == "active")
        if not active:
            raise _state("variants", _REASON_NO_ACTIVE_VARIANTS, "the product has no active variants")
        source = None
        if self._source_descriptions is not None:
            source_view = self._call(self._source_descriptions.get, key, context, field="source_descriptions")
            if not isinstance(source_view, SourceDescriptionView) or source_view.product_key != key:
                raise _state("source_descriptions", _REASON_WORKSPACE_INVALID, "the source projection is invalid")
            if source_view.revision_id != revision:
                raise _state("source_descriptions", _REASON_REVISION_DRIFT, "the source revision has changed")
            source = source_view.source_description
        # Reuse the existing key filter; image placeholders never leave this method.
        projected = _build_context(view, active, {v.variant_id: "" for _, v in active}, ())
        for row in projected["variants"]:
            row.pop("image_id", None)
        return OptionalAttributeInputSnapshot(
            source_revision_id=revision, hero_version_id=hero_ref or "",
            context=projected, media=(), source_description=source)

    # ------------------------------------------------------------ 依赖调用

    def _call(self, fn: Callable[..., Any], *args: object, field: str, **kwargs: object) -> Any:
        """既有稳定 ``CommerceOpsError`` 透传；其余异常 fail-closed（经 __cause__）。"""
        try:
            return fn(*args, **kwargs)
        except CommerceOpsError:
            raise
        except Exception as exc:
            raise _state(field, _REASON_DEPENDENCY_FAILURE,
                         "the optional attribute input dependency failed") from exc

    def _select_hero_version(self, product_key: str, hero_version_id: str | None) -> HeroVersion:
        """显式版本优先（归属 + READY/ARCHIVED）；否则确定性取最新 READY。"""
        if hero_version_id is not None:
            version = self._call(self._heroes.get, hero_version_id, field="heroes")
            if version is None:
                raise NotFoundError(
                    "the selected hero version does not exist",
                    details={"field": "heroes", "reason": _REASON_HERO_VERSION_NOT_FOUND})
            if not isinstance(version, HeroVersion):
                raise _state("heroes", _REASON_HERO_VERSION_INVALID,
                             "the hero version catalog returned an invalid value")
            if version.product_key != product_key:
                raise _state("heroes", _REASON_HERO_VERSION_PRODUCT_MISMATCH,
                             "the selected hero version belongs to another product")
            if version.status not in (HeroVersionStatus.READY, HeroVersionStatus.ARCHIVED):
                raise _state("heroes", _REASON_HERO_VERSION_NOT_APPROVED,
                             "the selected hero version is not approved")
            return version
        versions = self._call(self._heroes.list, product_key, field="heroes")
        if isinstance(versions, (str, bytes)) or not isinstance(versions, Sequence):
            raise _state("heroes", _REASON_HERO_VERSION_INVALID,
                         "the hero version catalog returned an invalid value")
        ready: list[HeroVersion] = []
        for item in versions:
            if not isinstance(item, HeroVersion):
                raise _state("heroes", _REASON_HERO_VERSION_INVALID,
                             "the hero version catalog returned an invalid value")
            if item.product_key == product_key and item.status is HeroVersionStatus.READY:
                ready.append(item)
        if not ready:
            raise NotFoundError(
                "the product has no ready hero version",
                details={"field": "heroes", "reason": _REASON_HERO_VERSION_UNAVAILABLE})
        ready.sort(key=lambda item: (item.created_at, item.hero_version_id))
        return ready[-1]

    def _read_media(self, sha256: str) -> AiRunMedia:
        """按内容地址读取唯一主图一次；形状/哈希违约 fail-closed。"""
        blob = self._call(self._media.read, field="media", media_id=sha256, sha256=sha256)
        if blob is None:
            raise _state("media", _REASON_MEDIA_MISSING,
                         "a hero image for an active variant is unavailable")
        data = getattr(blob, "data", None)
        mime_type = getattr(blob, "mime_type", None)
        if not isinstance(data, bytes) or not isinstance(mime_type, str) \
                or getattr(blob, "sha256", None) != sha256 \
                or hashlib.sha256(data).hexdigest() != sha256:
            raise _state("media", _REASON_MEDIA_INVALID,
                         "the hero image source returned an invalid value")
        try:
            return AiRunMedia(sha256, mime_type, sha256, data)
        except CommerceOpsError:
            raise
        except Exception as exc:
            raise _state("media", _REASON_MEDIA_INVALID,
                         "the hero image source returned an invalid value") from exc


def _variant_bindings(
    active: tuple[tuple[MediaWorkspaceStyleView, MediaWorkspaceVariantView], ...],
    version: HeroVersion,
) -> dict[str, str]:
    """活动变体 → 主图 sha256（缺绑定拒绝；额外绑定不参与，不猜归属）。"""
    groups = {variant.variant_id: variant.media_group_id for _, variant in active if variant.media_group_id is not None}
    bindings = {binding.variant_id: binding.sha256 for binding in version.resolved_bindings(groups)}
    result: dict[str, str] = {}
    for _style, variant in active:
        sha = bindings.get(variant.variant_id)
        if not isinstance(sha, str):
            raise _state("heroes", _REASON_HERO_BINDING_MISSING,
                         "an active variant has no hero binding in the selected hero version")
        result[variant.variant_id] = sha
    return result


def _build_context(
    view: MediaWorkspaceView,
    active: tuple[tuple[MediaWorkspaceStyleView, MediaWorkspaceVariantView], ...],
    sha_by_variant: Mapping[str, str],
    ordered_shas: tuple[str, ...],
) -> dict[str, Any]:
    """安全上下文：商品事实/变体/图片映射；无账号配置、凭证、价格类字段或路径。"""
    variant_keys = {variant.variant_id: variant.variant_key for _style, variant in active}
    return {
        "product": {
            "product_key": view.product_key,
            "product_name": view.product_name,
            "product_type_key": view.product_type_key,
            "product_status": view.product_status,
            # 逐个按归一 field 键显式过滤决策/凭证类事实后才转为 field/value 列表；
            # 转列表会绕过 AiRunRequest 的 dict 键敏感检查，故过滤必须在本地完成。
            "facts": [
                {"field": key, "value": value} for key, value in view.product_facts
                if not is_decision_or_sensitive_key(key)
            ],
        },
        "variants": [
            {
                "variant_key": variant.variant_key,
                "style_key": style.style_key,
                "style_name": style.name,
                "dimensions": dict(variant.dimensions),
                "image_id": sha_by_variant[variant.variant_id],
            }
            for style, variant in active
        ],
        # 与 media / AiRunMedia 顺序一一对应；重复内容只发一次但关联完整。
        "images": [
            {
                "position": index + 1,
                "image_id": sha,
                "variant_keys": [
                    variant_key for variant_id, variant_key in variant_keys.items()
                    if sha_by_variant[variant_id] == sha
                ],
            }
            for index, sha in enumerate(ordered_shas)
        ],
    }
