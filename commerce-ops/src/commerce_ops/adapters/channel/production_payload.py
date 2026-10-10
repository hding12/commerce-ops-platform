"""生产 Channel 组合的 PlanPayloadComposer（S7-01aa；只读、无 IO / 网络 / 凭证）。

定位：把「已通过确认前校验的 DRAFT（或已确认）ListingPlan + 只读 READY 媒体
状态」确定性编译为**整组逐 Listing payload**（``ComposedPlanPayloads``）。本模块
是渠道 composer（``mercado_payload`` / ``paris_payload``）之上的**生产组合编排
薄层**：

- **复用既有渠道 composer，不复制字段映射**：逐 Listing 文档全部由
  ``mercado_payload.compose_mercado_publish_document`` /
  ``paris_payload.compose_paris_publish_document`` 两个 document 级纯入口编译
  （S7-01aa 提取：允许确认前已校验 DRAFT 生成文档；``compose_*_publish_payload``
  的 CONFIRMED 门禁与 FrozenPayload 语义保持不变）。本模块只做计划门禁、媒体
  状态门禁、组合方式 → 逐 Listing 的派生与 ``ComposedPlanPayloads`` 包裹。
- **注入面最小且只读**：构造只注入一个符合 ``inspect(plan)`` 的只读媒体准备
  服务（真实对象 = ``application.channel.media_preparation_service`` 的
  ``ChannelMediaPreparationService``；其 ``inspect`` 纯只读、不 claim/settle/
  上传/写库）。``compose(plan)`` 对该服务**恰调用一次** ``inspect``，并严格要求
  ``overall_ready=true``、``mapping`` 非空且与 plan/source/account 完全绑定，
  否则稳定 fail-closed（绝不返回部分映射 / 部分 payload 集合）。
- **不改写领域状态**：不修改计划（不做 ``dataclasses.replace``、不伪造 CONFIRMED
  计划绕过领域不变量）、不写 Repository / SQLite / Files、不上传媒体、不读凭证、
  不访问网络、不读运行时路径。

计划门禁（fail-closed；任一失败即抛稳定 ``CommerceOpsError``，不回显业务值）：

- ``plan`` 必须是 ``ListingPlan``、**非 stale**、``status ∈ {draft, confirmed}``
  且 ``validation.all_ok``（已确认计划在领域迁移上必然满足；DRAFT 必须是已通过
  确认前校验的草稿）；
- 其余组合/内容/member/mapping 纪律由渠道 document composer 在逐 Listing 编译
  时再次校验（双重防线），本模块不复制渠道字段映射。

媒体门禁（对注入服务恰一次 ``inspect``）：

- 返回必须是 ``ChannelMediaPreparationStatus`` 且身份（plan_id /
  source_revision_id / channel_account_key）与计划完全一致；
- ``overall_ready=true`` 且 ``mapping`` 非空，mapping 身份再次与计划复核，SKU
  覆盖与计划 member 完全一致 —— 否则以稳定 reason 阻断。

组合方式 → 整组逐 Listing payload（与 S7-01w ``_derive_listing_keys`` 语义一致）：

- ``one_listing_with_variations``：**恰一项** ``ListingPayload(internal_sku=None)``
  —— Mercado 为整组多变体 item（variation_combinations 只由
  ``plan.content.variation_attributes`` 逐 member 转成 ``MercadoCombinationValue``，
  必须精确覆盖全部 member、每 SKU 维度集合一致且非空；不从 variant_key/title/
  图片猜测颜色尺码）；Paris 为整组建品文档（variants = 全部 member）。
- ``one_listing_per_sku``：按 ``plan.members`` 顺序每 SKU **一份独立文档**
  （Mercado 单 item / Paris 单 member 建品文档），逐项归属 member SKU。

MODEL 默认（Mercado；仅在计划 ``content.attributes`` **未**显式携带 MODEL 时）：

- 合并 Listing（variations）→ ``plan.product_key``（商品编码）；
- 独立 Listing（per-sku）→ 每个文档用对应 ``member.internal_sku``（SKU 编码）——
  绝不让多个独立 Listing 共用同一个默认 MODEL；
- 计划已冻结 MODEL（人工输入/商品事实，含手动值与默认值相同的情形）→ 一律
  原样保留，**不把人工相同值误判为自动默认替换**。

稳定 reason（本模块新增，details 只含固定 ``field`` + ``reason``，不回显输入值；
追加须 Codex 审核）：

- 计划：``invalid_plan`` / ``plan_stale`` / ``plan_not_composable`` /
  ``plan_validation_failed`` / ``unsupported_channel``。
- 依赖与媒体：``dependency_invalid``（构造注入违约）/
  ``dependency_drift``（inspect 返回类型或身份漂移）/
  ``dependency_failure``（依赖抛未知异常，收敛为稳定错误）/
  ``media_not_ready``（未全部 READY 或无编译映射）/
  ``media_identity_mismatch``（状态/mapping 身份与计划绑定漂移）/
  ``mapping_unknown_sku`` / ``mapping_missing_sku``（覆盖漂移）。
- 组合/渠道文档失败由渠道 document composer 的既有稳定 reason 原样传播。

本模块只用 Python 标准库、既有 ``commerce_ops.application.channel`` 纯合同与
同包两个 composer 模块（均只依赖 stdlib + commerce_ops 纯合同）；不导入渠道包 /
Repository / SQLite / Files / Web / CLI / Worker。测试用内存 fake，不访问网络、
凭证、正式运行态。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final, Protocol, runtime_checkable

from commerce_ops.application.channel.accounts import Channel
from commerce_ops.application.channel.media_preparation import (
    ChannelMediaPreparationStatus,
    ExternalPictureMapping,
)
from commerce_ops.application.channel.payload import ComposedPlanPayloads
from commerce_ops.application.channel.plans import (
    MODEL_ATTRIBUTE_ID,
    MODEL_MODE_AUTO,
    ListingMode,
    ListingPlan,
    ListingPlanStatus,
    model_mode_of,
)
from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    InvalidArgumentError,
    InvalidStateError,
)

from .mercado_payload import (
    MercadoCombinationValue,
    compose_mercado_publish_document,
)
from .paris_payload import compose_paris_publish_document

# ---------------------------------------------------------------------------
# 稳定 reason（新增须 Codex 审核；错误不回显任何输入正文）
# ---------------------------------------------------------------------------

_REASON_DEPENDENCY_INVALID: Final[str] = "dependency_invalid"
_REASON_DEPENDENCY_DRIFT: Final[str] = "dependency_drift"
_REASON_DEPENDENCY_FAILURE: Final[str] = "dependency_failure"
_REASON_PLAN_STALE: Final[str] = "plan_stale"
_REASON_PLAN_NOT_COMPOSABLE: Final[str] = "plan_not_composable"
_REASON_PLAN_VALIDATION_FAILED: Final[str] = "plan_validation_failed"
_REASON_UNSUPPORTED_CHANNEL: Final[str] = "unsupported_channel"
_REASON_MEDIA_NOT_READY: Final[str] = "media_not_ready"
_REASON_MEDIA_IDENTITY_MISMATCH: Final[str] = "media_identity_mismatch"
_REASON_MAPPING_UNKNOWN_SKU: Final[str] = "mapping_unknown_sku"
_REASON_MAPPING_MISSING_SKU: Final[str] = "mapping_missing_sku"

#: 兼容别名：Mercado MODEL 官方属性 id（唯一来源在 ``application.channel.plans``）。
_MODEL_ATTRIBUTE_ID: Final[str] = MODEL_ATTRIBUTE_ID

_MSG_DEPENDENCY_INVALID: Final[str] = (
    "the production payload composer requires a conforming media preparation service"
)
_MSG_DEPENDENCY_DRIFT: Final[str] = (
    "the media preparation service returned an invalid value"
)
_MSG_DEPENDENCY_FAILURE: Final[str] = "the media preparation service failed"
_MSG_PLAN_NOT_COMPOSABLE: Final[str] = (
    "production payload composition requires a draft or confirmed listing plan"
)
_MSG_PLAN_NOT_VALIDATED: Final[str] = (
    "draft plans must pass every pre-confirmation check before production composition"
)
_MSG_UNSUPPORTED_CHANNEL: Final[str] = (
    "the plan channel is not supported by the production payload composer"
)
_MSG_MEDIA_NOT_READY: Final[str] = (
    "every plan media content must be READY before production composition"
)
_MSG_MEDIA_IDENTITY_MISMATCH: Final[str] = (
    "the media status does not belong to this listing plan"
)
_MSG_MAPPING_UNKNOWN_SKU: Final[str] = (
    "the picture mapping references skus outside the plan members"
)
_MSG_MAPPING_MISSING_SKU: Final[str] = (
    "the picture mapping must cover every plan member sku"
)


def _invalid(field: str, reason: str, message: str) -> InvalidArgumentError:
    """稳定 InvalidArgumentError（details 只含固定 field + reason，不回显值）。"""
    return InvalidArgumentError(message, details={"field": field, "reason": reason})


def _state(field: str, reason: str, message: str) -> InvalidStateError:
    """稳定 InvalidStateError（依赖返回类型/归属漂移/门禁阻断；fail-closed）。"""
    return InvalidStateError(message, details={"field": field, "reason": reason})


def _require_dependency(value: object) -> None:
    """构造期注入校验（runtime_checkable Protocol；稳定错误，不回显输入值）。"""
    if not isinstance(value, MediaPreparationInspector):
        raise _invalid("media", _REASON_DEPENDENCY_INVALID, _MSG_DEPENDENCY_INVALID)


def _with_mercado_model(document: Any, *, model_value: str) -> Any:
    """在确认冻结之前把 MODEL 确定性落到一份 Mercado item 文档（只读纯函数）。

    - 仅在文档已带 item 级 ``attributes`` 列表（``{"id", "value_name"}``）时处理；
    - 文档已携带 MODEL（计划显式冻结的人工/商品事实值）时**原样返回**，不替换；
    - 否则追加 ``{"id": "MODEL", "value_name": model_value}`` 并保持按 id 排序的
      canonical 顺序（与 ``mercado_payload`` 的 attributes 排序纪律一致）。
    - ``model_value`` 为空/非法时不注入（绝不写空属性值）。
    """
    if not isinstance(document, dict):
        return document
    attributes = document.get("attributes")
    if not isinstance(attributes, list):
        return document
    if any(
        isinstance(entry, Mapping) and entry.get("id") == _MODEL_ATTRIBUTE_ID
        for entry in attributes
    ):
        return document
    value = model_value.strip() if isinstance(model_value, str) else ""
    if not value:
        return document
    updated = dict(document)
    updated["attributes"] = sorted(
        [dict(entry) for entry in attributes if isinstance(entry, Mapping)]
        + [{"id": _MODEL_ATTRIBUTE_ID, "value_name": value}],
        key=lambda entry: str(entry.get("id", "")),
    )
    return updated


# ---------------------------------------------------------------------------
# 注入 Port（只读；真实对象 = application 媒体准备服务的 inspect 只读面）
# ---------------------------------------------------------------------------


@runtime_checkable
class MediaPreparationInspector(Protocol):
    """只读媒体准备检查 Port（S7-01aa）。

    真实对象：``application.channel.media_preparation_service`` 的
    ``ChannelMediaPreparationService`` —— ``inspect(plan)`` 纯只读（不 claim /
    不 settle / 不上传 / 不写库），返回绑定的 ``ChannelMediaPreparationStatus``。
    ``compose(plan)`` 对本 Port **恰调用一次**；返回类型 / 身份 / READY 纪律由
    composer 复核（fail-closed）。
    """

    def inspect(self, plan: ListingPlan) -> ChannelMediaPreparationStatus:
        """读取计划媒体准备状态（只读；全部 READY 时携带编译完整映射）。"""


# ---------------------------------------------------------------------------
# 生产 PlanPayloadComposer
# ---------------------------------------------------------------------------


class ProductionPlanPayloadComposer:
    """生产 PlanPayloadComposer（S7-01aa；只读编排、无副作用）。

    从**已通过确认前校验**的 DRAFT（或已确认）``ListingPlan`` + 注入只读媒体
    准备服务的 READY 映射，确定性编译整组逐 Listing payload（
    ``ComposedPlanPayloads``）：不修改计划、不写库、不上传、不读凭证、不访问
    网络。逐 Listing 文档全部由既有 Mercado/Paris composer 的 document 级纯入口
    编译（不复制字段映射）；失败一律 fail-closed，**绝不返回部分集合**。
    """

    __slots__ = ("_media",)

    def __init__(self, *, media: MediaPreparationInspector) -> None:
        """注入只读媒体准备服务（构造只做类型校验；零 IO / 环境 / 网络访问）。"""
        _require_dependency(media)
        self._media = media

    # ------------------------------------------------------------ 公开入口

    def compose(self, plan: ListingPlan) -> ComposedPlanPayloads:
        """把计划编译为整组逐 Listing payload（只读、确定性）。

        门禁顺序（fail-closed）：计划类型 / stale / 状态（draft 或 confirmed）/
        ``validation.all_ok`` → 对注入媒体服务**恰调用一次** ``inspect`` → 媒体
        状态类型与身份复核 → ``overall_ready`` 与完整 mapping 复核 → 按渠道 /
        组合方式逐 Listing 编译。返回 ``ComposedPlanPayloads``（variations 恰一
        项无归属；per-sku 逐 member 一份且顺序 = ``plan.members``）。任何失败抛
        稳定 ``CommerceOpsError``；本方法不修改计划、不产生任何存储/网络副作用。
        """
        if not isinstance(plan, ListingPlan):
            raise _invalid("plan", "invalid_plan", "plan must be a ListingPlan")
        if plan.stale:
            raise _state("stale", _REASON_PLAN_STALE, "stale plans cannot be composed")
        if plan.status not in (
            ListingPlanStatus.DRAFT,
            ListingPlanStatus.CONFIRMED,
        ):
            raise _state("status", _REASON_PLAN_NOT_COMPOSABLE, _MSG_PLAN_NOT_COMPOSABLE)
        if not plan.validation.all_ok:
            raise _state(
                "validation", _REASON_PLAN_VALIDATION_FAILED, _MSG_PLAN_NOT_VALIDATED
            )
        status = self._inspect_once(plan)
        mapping = self._require_ready_mapping(plan, status)
        if plan.channel is Channel.MERCADO_LIBRE:
            return self._compose_mercado(plan, mapping)
        if plan.channel is Channel.PARIS:
            return self._compose_paris(plan, mapping)
        raise _state("channel", _REASON_UNSUPPORTED_CHANNEL, _MSG_UNSUPPORTED_CHANNEL)

    # ------------------------------------------------------------ 媒体门禁

    def _inspect_once(self, plan: ListingPlan) -> ChannelMediaPreparationStatus:
        """对注入媒体服务恰调用一次 ``inspect`` 并复核返回类型。

        既有稳定 ``CommerceOpsError`` 原样透传；其余任何异常（编程/运行时错误）
        收敛为固定稳定 ``InvalidStateError``（details 只含 field + reason，不回显
        底层异常正文），原异常经 ``__cause__`` 保留给受控日志。
        """
        try:
            status = self._media.inspect(plan)
        except CommerceOpsError:
            raise
        except Exception as exc:
            raise InvalidStateError(
                _MSG_DEPENDENCY_FAILURE,
                details={"field": "media", "reason": _REASON_DEPENDENCY_FAILURE},
            ) from exc
        if not isinstance(status, ChannelMediaPreparationStatus):
            raise _state("media", _REASON_DEPENDENCY_DRIFT, _MSG_DEPENDENCY_DRIFT)
        return status

    def _require_ready_mapping(
        self,
        plan: ListingPlan,
        status: ChannelMediaPreparationStatus,
    ) -> ExternalPictureMapping:
        """媒体状态纪律复核：身份绑定 → overall_ready → 完整 mapping。

        - 状态身份（plan_id / source_revision_id / channel_account_key）与计划
          完全一致，否则 ``media_identity_mismatch``；
        - ``overall_ready`` 必须为真且携带 ``mapping``（服务契约：mapping 为
          None ⟺ 未全部 READY，两者都 fail-closed；构造校验已保证「全 READY 必
          带 mapping」）；
        - mapping 身份再次与计划复核、SKU 覆盖与计划 member 精确一致（绝不接受
          部分映射 / 映射外 SKU）。
        """
        if status.plan_id != plan.plan_id:
            raise _state("media", _REASON_MEDIA_IDENTITY_MISMATCH, _MSG_MEDIA_IDENTITY_MISMATCH)
        if status.source_revision_id != plan.source_revision_id:
            raise _state("media", _REASON_MEDIA_IDENTITY_MISMATCH, _MSG_MEDIA_IDENTITY_MISMATCH)
        if status.channel_account_key != plan.channel_account_key:
            raise _state("media", _REASON_MEDIA_IDENTITY_MISMATCH, _MSG_MEDIA_IDENTITY_MISMATCH)
        if not status.overall_ready:
            raise _state("media", _REASON_MEDIA_NOT_READY, _MSG_MEDIA_NOT_READY)
        mapping = status.mapping
        if not isinstance(mapping, ExternalPictureMapping):
            # 服务契约违约：overall_ready 必须携带编译完整映射（防御；正常不会到）。
            raise _state("media", _REASON_MEDIA_NOT_READY, _MSG_MEDIA_NOT_READY)
        if mapping.plan_id != plan.plan_id:
            raise _state("media", _REASON_MEDIA_IDENTITY_MISMATCH, _MSG_MEDIA_IDENTITY_MISMATCH)
        if mapping.source_revision_id != plan.source_revision_id:
            raise _state("media", _REASON_MEDIA_IDENTITY_MISMATCH, _MSG_MEDIA_IDENTITY_MISMATCH)
        if mapping.channel_account_key != plan.channel_account_key:
            raise _state("media", _REASON_MEDIA_IDENTITY_MISMATCH, _MSG_MEDIA_IDENTITY_MISMATCH)
        plan_sale_keys = {member.sale_key for member in plan.members}
        mapping_skus = set(mapping.pictures_by_sku)
        unknown = mapping_skus - plan_sale_keys
        if unknown:
            raise _state("picture_mapping", _REASON_MAPPING_UNKNOWN_SKU, _MSG_MAPPING_UNKNOWN_SKU)
        missing = plan_sale_keys - mapping_skus
        if missing:
            raise _state("picture_mapping", _REASON_MAPPING_MISSING_SKU, _MSG_MAPPING_MISSING_SKU)
        return mapping

    # ------------------------------------------------------------ Mercado

    def _compose_mercado(
        self,
        plan: ListingPlan,
        mapping: ExternalPictureMapping,
    ) -> ComposedPlanPayloads:
        """Mercado：variations → 恰一项多变体 item；per-sku → 每 member 一份单 item。

        MODEL 默认在**确认冻结之前**落到逐 Listing 文档（见 ``_with_mercado_model``）：
        合并 Listing 用 ``product_key``；独立 Listing 每个输出用对应 ``internal_sku``。
        显式语义由计划内容内部键 ``MODEL_MODE`` 决定（见 ``application.channel.plans``）：
        ``auto``（缺省）= 未填 → 物化默认；``manual`` / 计划显式携带 MODEL = 人工
        或商品事实值 → 一律原样保留（即使值与默认相同）；``none`` = 用户显式清空 →
        不注入、不伪造（视为缺失）。
        """
        attributes = plan.content.attributes
        mode = model_mode_of(attributes)
        has_model = MODEL_ATTRIBUTE_ID in attributes
        # 只在 auto 语义且 MODEL 缺失时注入；manual/none/未知一律不注入（不静默改写）。
        inject_model = (not has_model) and mode == MODEL_MODE_AUTO
        if plan.members[0].packaging_kind == "fixed_bundle":
            # One fixed-bundle identity is one standalone sale listing. Its
            # physical components remain inventory facts and never become
            # separate payload members or a synthetic SKU.
            if len(plan.members) != 1:
                raise _state(
                    "listing_mode",
                    "fixed_bundle_listing_mode_invalid",
                    "a fixed bundle must compile as one standalone listing",
                )
            document = compose_mercado_publish_document(
                plan=plan,
                picture_mapping=mapping,
                internal_sku=None,
            )
            if inject_model:
                document = _with_mercado_model(document, model_value=plan.product_key)
            return ComposedPlanPayloads.single(document)
        if plan.listing_mode is ListingMode.ONE_LISTING_WITH_VARIATIONS:
            combos = self._combos_from_plan_variation_attributes(plan)
            size_grid_rows = self._size_grid_rows_from_plan_variation_attributes(plan)
            document = compose_mercado_publish_document(
                plan=plan,
                picture_mapping=mapping,
                variation_combinations=combos,
                variation_size_grid_rows=size_grid_rows,
            )
            if inject_model:
                document = _with_mercado_model(document, model_value=plan.product_key)
            return ComposedPlanPayloads.single(document)
        if plan.listing_mode is ListingMode.ONE_LISTING_PER_SKU:
            documents: list[tuple[str, Any]] = []
            for member in plan.members:
                document = compose_mercado_publish_document(
                    plan=plan,
                    picture_mapping=mapping,
                    internal_sku=member.internal_sku,
                )
                if inject_model:
                    document = _with_mercado_model(
                        document,
                        model_value=(
                            plan.product_key
                            if plan.account_config_snapshot.get("publishing_model") == "user_product"
                            else member.internal_sku
                        ),
                    )
                documents.append((member.internal_sku, document))
            return ComposedPlanPayloads.per_sku(documents)
        raise _state(
            "listing_mode",
            "unsupported_mode",
            "unsupported listing mode for production payload composition",
        )

    def _combos_from_plan_variation_attributes(
        self,
        plan: ListingPlan,
    ) -> dict[str, tuple[MercadoCombinationValue, ...]]:
        """把计划内冻结的销售身份变体属性转成 Mercado 组合值（唯一来源）。

        只读取 ``plan.content.variation_attributes``（普通销售身份为 SKU，固定组合
        为 ``sale_identity``；``sale_key → attribute_id → 值``；ListingContent
        构造已清洗/拒绝未知销售身份与重复属性），按 ``plan.members`` 顺序逐 member
        构造 ``MercadoCombinationValue``。
        **不从 variant_key / title / 图片猜测颜色尺码**；成员覆盖 / 每 SKU 组合
        非空 / 维度一致性由渠道 document composer 的 combos 门禁稳定阻断
        （``combos_missing_sku`` / ``combos_empty`` / ``combos_dimension_mismatch``
        等），本方法只做转换。
        """
        raw = plan.content.variation_attributes
        combos: dict[str, tuple[MercadoCombinationValue, ...]] = {}
        if not raw:
            return combos
        for member in plan.members:
            per_sku = raw.get(member.sale_key)
            if per_sku is None:
                continue
            values: list[MercadoCombinationValue] = []
            for attribute_id, value in per_sku.items():
                # SIZE_GRID_ROW_ID is a structural value on the variation, not
                # a Mercado combination dimension (COLOR/SIZE/etc.).
                if attribute_id == "SIZE_GRID_ROW_ID":
                    continue
                values.append(
                    MercadoCombinationValue(attribute_id=attribute_id, value_name=value)
                )
            combos[member.sale_key] = tuple(
                sorted(values, key=lambda item: item.attribute_id)
            )
        return combos

    def _size_grid_rows_from_plan_variation_attributes(
        self,
        plan: ListingPlan,
    ) -> dict[str, str]:
        """Extract explicit official size-grid row IDs for variation attributes."""
        rows: dict[str, str] = {}
        for member in plan.members:
            per_sku = plan.content.variation_attributes.get(member.sale_key, {})
            row_id = per_sku.get("SIZE_GRID_ROW_ID")
            if row_id is not None:
                rows[member.sale_key] = row_id
        return rows

    # ------------------------------------------------------------ Paris

    def _compose_paris(
        self,
        plan: ListingPlan,
        mapping: ExternalPictureMapping,
    ) -> ComposedPlanPayloads:
        """Paris：variations → 恰一项整组建品文档；per-sku → 每 member 一份文档。

        生产编译**总是**携带 READY 映射（HTTPS URL 编译为 ``medias``）；不提供
        映射/无图兼容路径在本组合层不存在（无图只在渠道 composer document 入口
        显式无图调用中保留）。
        """
        if plan.members[0].packaging_kind == "fixed_bundle":
            raise _state(
                "channel",
                "fixed_bundle_channel_unsupported",
                "fixed bundles are not supported by this channel payload composer",
            )
        if plan.listing_mode is ListingMode.ONE_LISTING_WITH_VARIATIONS:
            document = compose_paris_publish_document(
                plan=plan,
                picture_mapping=mapping,
            )
            return ComposedPlanPayloads.single(document)
        if plan.listing_mode is ListingMode.ONE_LISTING_PER_SKU:
            documents: list[tuple[str, Any]] = []
            for member in plan.members:
                document = compose_paris_publish_document(
                    plan=plan,
                    picture_mapping=mapping,
                    internal_sku=member.internal_sku,
                )
                documents.append((member.internal_sku, document))
            return ComposedPlanPayloads.per_sku(documents)
        raise _state(
            "listing_mode",
            "unsupported_mode",
            "unsupported listing mode for production payload composition",
        )


__all__ = [
    "MediaPreparationInspector",
    "ProductionPlanPayloadComposer",
]
