"""ChannelAdapter Bridge 通用基础（S6-03D；V2 3.2/13.5）。

定位：commerce-ops 组合根与独立渠道包（``mercado-ops``/``paris-ops`` v2 Adapter）
之间的**显式装配与类型转换层**。渠道包实现的是同一窄 Port 语义，但成功结果与
失败异常各有其包内形态（Mercado 镜像 DTO + 自有异常；Paris 直接使用平台合同 DTO
并以自有异常包装），Bridge 统一归一为平台冻结 DTO / 平台错误数据。

边界与纪律（本模块 docstring 即契约）：

1. **只做跨包装配与类型转换**：不复制类目、图片、价格、库存或发布规则；不新增
   生产 API 写入口；不读取 Repository / 不做本地 IO / 不重编译冻结 payload。
   平台 ``ChannelAccount``/``ListingPlan``/``ChannelListing``/``FrozenPayload``
   只读透传给渠道 Adapter。
2. **成功结果重新构造**：渠道返回对象必须提供 ``to_public()``（其公开结构形状与
   平台冻结 DTO 一致，Mercado 镜像与 Paris 平台 DTO 均满足）；Bridge 按平台
   构造器逐字段重建平台 DTO，时间（ISO-8601 → tz-aware datetime）、枚举、Mapping
   全部经平台构造器**再次校验**。镜像 DTO 对象在转换后即被丢弃，不泄漏给
   Application/Worker。
3. **已分类失败**：渠道抛出的**注册过的**确定性失败异常 → 读取其 ``to_public()``
   安全结构（kind/code/message/details/occurred_at；不读取异常正文/args）→
   重建平台 ``ChannelError`` 数据 → 以 ``ChannelBridgeError`` 抛出。scope 由平台
   kind→scope 映射确定性派生（无法分类按全局风险）。重建失败（如敏感 details、
   未知 kind）**原样抛出**平台校验错误，不吞掉。
4. **不确定传输**：渠道抛出的**注册过的**传输异常 → 读取 ``to_public()`` 的
   ``reason`` token（平台 ``UncertainReason`` 精确 token，或
   ``disconnect``/``malformed_response`` 两个渠道别名）→ 映射平台
   ``UncertainReason`` → 以 ``ChannelBridgeTransportError`` 抛出（固定安全文案；
   Worker 唯一映射 Submission UNKNOWN，禁止自动重试）。
5. **fail-closed**：未知渠道 token 拒绝；Adapter 对象缺 8 方法面在构造期拒绝；
   未注册的未知异常**原样传播**（编程错误不吞、不确定写不误报 FAILED）；
   镜像泄漏防御：Bridge 永远不把渠道包异常/DTO 实例放入返回值或公开结构。

本模块只依赖平台纯合同层（``commerce_ops.application.channel`` 只读导入）与标准
库；**不导入任何渠道包**。渠道包的真实异常类型由接线子模块（``mercado.py``/
``paris.py``）在构造时注册。测试用同接口 fake Adapter / fake 异常（同构
``to_public()``），不访问网络与真实凭证。
"""

from __future__ import annotations
from commerce_ops.application.api_usage import metered

from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any

from commerce_ops.application.channel.accounts import Channel, ChannelAccount, parse_channel
from commerce_ops.application.channel.adapter import (
    AccountCheckResult,
    AttributeSchemaResult,
    CategoryAttribute,
    CategoryAttributeValueLabel,
    CategoryCandidate,
    CategorySearchResult,
    CategoryTreeNode,
    CategoryTreeResult,
    MercadoCategoryTreeResult,
    ParisPricingOption,
    ParisPricingOptionsResult,
    SizeGrid,
    SizeGridResult,
    SizeGridRow,
    ListingPublishResult,
    ListingStatusResult,
    ListingUpdateResult,
    PreflightItemResult,
    PreflightResult,
)
from commerce_ops.application.channel.attempts import UncertainReason, parse_uncertain_reason
from commerce_ops.application.channel.descriptions import (
    DescriptionStatusResult,
    DescriptionWriteResult,
)
from commerce_ops.application.channel.errors import ChannelError
from commerce_ops.application.channel.listings import ChannelListing
from commerce_ops.application.channel.payload import FrozenPayload
from commerce_ops.application.channel.plans import ListingPlan
from commerce_ops.application.contracts.errors import InvalidArgumentError

# 冻结 Port 的 8 个方法面（构造期门禁；与 application/channel/adapter.py 一致）。
_PORT_METHODS: tuple[str, ...] = (
    "check_account",
    "search_categories",
    "get_attribute_schema",
    "preflight",
    "publish",
    "update",
    "sync_status",
    "read_listing",
)

# 渠道包传输 reason → 平台 UncertainReason 的**渠道别名**映射（非别名 token 走
# 平台精确解析：timeout/connection_dropped/response_parse_failed/response_lost）。
_TRANSPORT_REASON_ALIASES: Mapping[str, UncertainReason] = {
    "disconnect": UncertainReason.CONNECTION_DROPPED,
    "malformed_response": UncertainReason.RESPONSE_PARSE_FAILED,
}

# 语言中性固定文案（平台 Bridge 自有；不回显渠道原文/请求内容）。
_TRANSPORT_MESSAGES: Mapping[UncertainReason, str] = {
    UncertainReason.TIMEOUT: "channel request timed out; outcome unknown",
    UncertainReason.CONNECTION_DROPPED: "channel connection was lost; outcome unknown",
    UncertainReason.RESPONSE_PARSE_FAILED: "channel response could not be parsed; outcome unknown",
    UncertainReason.RESPONSE_LOST: "channel response was lost; outcome unknown",
}


def _invalid(message: str, *, field: str, reason: str) -> InvalidArgumentError:
    """构造带稳定 details（field+reason）的 InvalidArgumentError。"""
    return InvalidArgumentError(message, details={"field": field, "reason": reason})


def _iso_to_aware(value: object) -> datetime | None:
    """把 ``to_public()`` 的 ISO-8601 时间字符串解析为 tz-aware datetime。

    None 原样返回；非字符串/解析失败属渠道结果契约违背，抛出清晰错误
    （不携带内容回显）。解析出的 naive 时间由平台构造器拒绝。
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str) or not value.strip():
        raise _invalid(
            "channel result timestamp must be an ISO-8601 string or null",
            field="timestamp",
            reason="invalid_type",
        )
    try:
        return datetime.fromisoformat(value)
    except ValueError as exc:
        raise _invalid(
            "channel result timestamp is not valid ISO-8601",
            field="timestamp",
            reason="invalid_timestamp",
        ) from exc


def _doc(result: object) -> Mapping[str, Any]:
    """读取渠道结果/异常的公开结构（``to_public()`` 必须是 Mapping）。

    失败抛清晰错误，不回显对象内容。
    """
    public = getattr(result, "to_public", None)
    if not callable(public):
        raise TypeError("channel result must expose a to_public() mapping")
    doc = public()
    if not isinstance(doc, Mapping):
        raise TypeError("channel result to_public() must return a mapping")
    return doc


# ---------------------------------------------------------------------------
# 成功结果重建（平台构造器再次校验；镜像 DTO 不泄漏）
# ---------------------------------------------------------------------------


def _rebuild_account_check_result(doc: Mapping[str, Any]) -> AccountCheckResult:
    return AccountCheckResult(
        ok=doc["ok"],
        authorized=doc.get("authorized", True),
        credential_expires_at=_iso_to_aware(doc.get("credential_expires_at")),
        message=doc.get("message"),
        publishing_model=doc.get("publishing_model"),
    )


def _rebuild_category_candidate(doc: Mapping[str, Any]) -> CategoryCandidate:
    raw_path = doc.get("path_from_root")
    path = None
    if raw_path is not None:
        if not isinstance(raw_path, (list, tuple)):
            raise TypeError("category path must be a sequence")
        path_entries: list[tuple[str, str]] = []
        for item in raw_path:
            if not isinstance(item, Mapping):
                raise TypeError("category path entries must be objects")
            path_entries.append((item.get("id"), item.get("name")))
        path = tuple(path_entries)
    return CategoryCandidate(
        category_id=doc["category_id"],
        name=doc["name"],
        path_from_root=path,
        path_status=doc.get("path_status", "unavailable"),
    )


def _rebuild_category_search_result(doc: Mapping[str, Any]) -> CategorySearchResult:
    candidates = doc.get("candidates") or ()
    if isinstance(candidates, str) or not isinstance(candidates, (list, tuple)):
        raise TypeError("channel search result candidates must be a sequence")
    return CategorySearchResult(
        search_term=doc.get("search_term", ""),
        candidates=tuple(_rebuild_category_candidate(item) for item in candidates),
        searched_at=_iso_to_aware(doc.get("searched_at")),
    )


def _rebuild_category_tree_result(doc: Mapping[str, Any]) -> CategoryTreeResult:
    categories = doc.get("categories") or ()
    if isinstance(categories, str) or not isinstance(categories, (list, tuple)):
        raise TypeError("channel category tree categories must be a sequence")
    rebuilt = []
    for item in categories:
        if not isinstance(item, Mapping):
            raise TypeError("channel category tree node must be an object")
        rebuilt.append(CategoryTreeNode(
            category_id=item["category_id"],
            name=item["name"],
            path=item.get("path"),
            is_selectable=item.get("is_selectable"),
        ))
    return CategoryTreeResult(
        family_id=doc["family_id"],
        categories=tuple(rebuilt),
        retrieved_at=_iso_to_aware(doc.get("retrieved_at")),
    )


def _rebuild_mercado_category_tree_result(doc: Mapping[str, Any]) -> MercadoCategoryTreeResult:
    current = doc.get("current_category")
    if current is not None and not isinstance(current, Mapping):
        raise TypeError("invalid current category")
    children = doc.get("children")
    if not isinstance(children, (list, tuple)) or any(not isinstance(item, Mapping) for item in children):
        raise TypeError("invalid category children")
    return MercadoCategoryTreeResult(site_id=doc["site_id"], current_category=current,
        children=tuple((item["category_id"], item["name"]) for item in children),
        retrieved_at=_iso_to_aware(doc.get("retrieved_at")))


def _rebuild_paris_pricing_options_result(doc: Mapping[str, Any]) -> ParisPricingOptionsResult:
    def options(field: str) -> tuple[ParisPricingOption, ...]:
        values = doc.get(field) or ()
        if isinstance(values, str) or not isinstance(values, (list, tuple)):
            raise TypeError(f"channel pricing {field} must be a sequence")
        if any(not isinstance(item, Mapping) for item in values):
            raise TypeError(f"channel pricing {field} item must be an object")
        return tuple(ParisPricingOption(
            id=item["id"], name=item["name"], channel_id=item.get("channel_id"),
            channel_name=item.get("channel_name"), channel_url=item.get("channel_url"),
        ) for item in values)

    return ParisPricingOptionsResult(
        stores=options("stores"),
        price_types=options("price_types"),
        retrieved_at=_iso_to_aware(doc.get("retrieved_at")),
        category_id=doc.get("category_id"),
        eligible_channel_ids=doc.get("eligible_channel_ids"),
        eligibility_source=doc.get("eligibility_source"),
    )


def _rebuild_category_attribute(doc: Mapping[str, Any]) -> CategoryAttribute:
    """逐字段重建平台 ``CategoryAttribute``（含变体维度事实逐项保留）。

    ``allow_variations`` 在渠道 doc 中缺失时按平台向后兼容默认 ``False``（旧渠道
    结果不拒绝）；显式给出但非 bool（坏渠道 DTO）时由平台构造器 fail-closed 拒绝，
    不静默回落为 False。
    """
    return CategoryAttribute(
        attribute_id=doc["attribute_id"],
        required=doc.get("required", False),
        name=doc.get("name"),
        value_labels=(
            tuple(CategoryAttributeValueLabel(value_id=item["value_id"], label=item["label"])
                  for item in doc["value_labels"])
            if doc.get("value_labels") is not None else None
        ),
        allowed_units=doc.get("allowed_units"),
        default_unit=doc.get("default_unit"),
        value_max_length=doc.get("value_max_length"),
        conditional_required=doc.get("conditional_required", False),
        allow_variations=doc.get("allow_variations", False),
        read_only=doc.get("read_only", False),
        value_type=doc.get("value_type"),
        allow_custom_value=doc.get("allow_custom_value", False),
        hierarchy=doc.get("hierarchy"),
        domain=doc.get("domain"),
    )


def _rebuild_attribute_schema_result(doc: Mapping[str, Any]) -> AttributeSchemaResult:
    attributes = doc.get("attributes") or ()
    if isinstance(attributes, str) or not isinstance(attributes, (list, tuple)):
        raise TypeError("channel schema attributes must be a sequence")
    return AttributeSchemaResult(
        category_id=doc["category_id"],
        attributes=tuple(_rebuild_category_attribute(item) for item in attributes),
        retrieved_at=_iso_to_aware(doc.get("retrieved_at")),
    )


def _rebuild_size_grid_result(doc: Mapping[str, Any]) -> SizeGridResult:
    grids = doc.get("grids") or ()
    if isinstance(grids, str) or not isinstance(grids, (list, tuple)):
        raise TypeError("channel size grids must be a sequence")
    rebuilt = []
    for grid in grids:
        if not isinstance(grid, Mapping):
            raise TypeError("channel size grid must be an object")
        rows = grid.get("rows") or ()
        if isinstance(rows, str) or not isinstance(rows, (list, tuple)):
            raise TypeError("channel size grid rows must be a sequence")
        rebuilt.append(SizeGrid(
            grid_id=grid["grid_id"], name=grid["name"], domain_id=grid["domain_id"],
            site_id=grid["site_id"], measure_type=grid.get("measure_type"),
            filters=dict(grid.get("filters") or {}),
            rows=tuple(SizeGridRow(
                row_id=row["row_id"], size=row["size"],
                filtrable_size=row.get("filtrable_size"),
                measurements=dict(row.get("measurements") or {}),
            ) for row in rows),
        ))
    return SizeGridResult(
        category_id=doc["category_id"], domain_id=doc.get("domain_id"),
        enabled=doc["enabled"], required=doc["required"],
        static_required_attribute_ids=tuple(doc.get("static_required_attribute_ids") or ()),
        grids=tuple(rebuilt), retrieved_at=_iso_to_aware(doc.get("retrieved_at")),
    )


def _rebuild_preflight_item_result(doc: Mapping[str, Any]) -> PreflightItemResult:
    return PreflightItemResult(
        ok=doc["ok"],
        check=doc["check"],
        internal_sku=doc.get("internal_sku"),
        message=doc.get("message"),
    )


def _rebuild_preflight_result(doc: Mapping[str, Any]) -> PreflightResult:
    items = doc.get("items") or ()
    if isinstance(items, str) or not isinstance(items, (list, tuple)):
        raise TypeError("channel preflight items must be a sequence")
    return PreflightResult(
        items=tuple(_rebuild_preflight_item_result(item) for item in items),
        performed_at=_iso_to_aware(doc.get("performed_at")),
        supported_packaging_attributes=tuple(
            doc.get("supported_packaging_attributes") or ()
        ),
    )


def _rebuild_listing_publish_result(doc: Mapping[str, Any]) -> ListingPublishResult:
    variant_ids = doc.get("external_variant_ids") or {}
    if not isinstance(variant_ids, Mapping):
        raise TypeError("channel publish external_variant_ids must be a mapping")
    return ListingPublishResult(
        external_listing_id=doc["external_listing_id"],
        # 键/值必须已是字符串：非字符串键由平台构造器拒绝（不静默强制转换）。
        external_variant_ids=dict(variant_ids),
        platform_status=doc.get("platform_status"),
    )


def _rebuild_listing_update_result(doc: Mapping[str, Any]) -> ListingUpdateResult:
    return ListingUpdateResult(
        external_listing_id=doc["external_listing_id"],
        platform_status=doc.get("platform_status"),
    )


def _rebuild_listing_status_result(doc: Mapping[str, Any]) -> ListingStatusResult:
    values = doc.get("values")
    if values is None:
        values = {}
    if not isinstance(values, Mapping):
        raise TypeError("channel status values must be a mapping or null")
    return ListingStatusResult(
        found=doc["found"],
        external_listing_id=doc["external_listing_id"],
        observed_at=_iso_to_aware(doc.get("observed_at")),
        values=dict(values),
    )


def _rebuild_description_status_result(doc: Mapping[str, Any]) -> DescriptionStatusResult:
    return DescriptionStatusResult(
        found=doc["found"],
        external_listing_id=doc["external_listing_id"],
        plain_text=doc.get("plain_text"),
        observed_at=_iso_to_aware(doc.get("observed_at")),
    )


def _rebuild_description_write_result(doc: Mapping[str, Any]) -> DescriptionWriteResult:
    return DescriptionWriteResult(
        external_listing_id=doc["external_listing_id"],
        plain_text=doc["plain_text"],
        changed=doc["changed"],
        observed_at=_iso_to_aware(doc.get("observed_at")),
    )


# 方法名 → 平台结果重建函数（成功路径统一入口；平台构造器再次校验）。
_SUCCESS_REBUILDERS: Mapping[str, Callable[[Mapping[str, Any]], Any]] = {
    "check_account": _rebuild_account_check_result,
    "search_categories": _rebuild_category_search_result,
    "get_category_tree": _rebuild_category_tree_result,
    "get_mercado_category_tree": _rebuild_mercado_category_tree_result,
    "get_attribute_schema": _rebuild_attribute_schema_result,
    "get_variant_attribute_schema": _rebuild_attribute_schema_result,
    "get_pricing_options": _rebuild_paris_pricing_options_result,
    "get_size_grid_schema": _rebuild_size_grid_result,
    "preflight": _rebuild_preflight_result,
    "publish": _rebuild_listing_publish_result,
    "update": _rebuild_listing_update_result,
    "sync_status": _rebuild_listing_status_result,
    "read_listing": _rebuild_listing_status_result,
    # 描述独立写步骤（2026-09-14 紧急修复；可选方法面，不进入构造期门禁）
    "write_description": _rebuild_description_write_result,
    "read_description": _rebuild_description_status_result,
}


# ---------------------------------------------------------------------------
# Bridge 异常（Application/Worker 可见的失败/不确定面）
# ---------------------------------------------------------------------------


class ChannelBridgeError(Exception):
    """**确定性已分类**渠道失败（Bridge 统一异常；Worker → Submission FAILED）。

    携带平台 ``ChannelError`` 数据（kind/code/safe details/scope 语义冻结在平台
    构造器）。``str``/``repr``/``to_public()`` 只含安全字段，不携带原异常正文、
    渠道原文或凭证值。
    """

    channel_error: ChannelError

    def __init__(self, channel_error: ChannelError) -> None:
        if not isinstance(channel_error, ChannelError):
            raise TypeError("channel_error must be a platform ChannelError")
        super().__init__(channel_error.message)
        self.channel_error = channel_error

    @property
    def kind(self) -> object:
        return self.channel_error.kind

    @property
    def is_global(self) -> bool:
        return self.channel_error.is_global

    def to_public(self) -> dict[str, Any]:
        return self.channel_error.to_public()

    def __str__(self) -> str:
        return self.channel_error.message

    def __repr__(self) -> str:
        return f"ChannelBridgeError(kind={self.channel_error.kind.value!r}, code={self.channel_error.code!r})"


class ChannelBridgeTransportError(Exception):
    """**不确定传输**失败（Bridge 统一异常；Worker 唯一映射 Submission UNKNOWN）。

    携带平台 ``UncertainReason``（``timeout``/``connection_dropped``/
    ``response_parse_failed``/``response_lost``）；message 为语言中性固定文案，
    不回显渠道原文。禁止自动重试（先只读对账）。
    """

    reason: UncertainReason
    message: str

    def __init__(self, reason: UncertainReason) -> None:
        parsed = parse_uncertain_reason(reason)
        try:
            text = _TRANSPORT_MESSAGES[parsed]
        except KeyError as exc:  # 平台只允许四个传输 reason 进入本异常
            raise _invalid(
                "unsupported uncertain transport reason",
                field="reason",
                reason="unknown_reason",
            ) from exc
        super().__init__(text)
        self.reason = parsed
        self.message = text

    def to_public(self) -> dict[str, Any]:
        return {"reason": self.reason.value, "message": self.message}

    def __repr__(self) -> str:
        return f"ChannelBridgeTransportError(reason={self.reason.value!r})"


def _channel_error_from_doc(doc: Mapping[str, Any]) -> ChannelError:
    """把渠道已分类失败的安全结构重建为平台 ``ChannelError`` 数据。

    只读取公开结构（kind/code/message/details/occurred_at），不读取异常正文；
    平台构造器再次校验 kind token、message、details（递归拒绝敏感键）。
    校验失败原样抛出（不吞掉契约违背）。
    """
    return ChannelError(
        kind=doc["kind"],
        message=doc["message"],
        code=doc.get("code"),
        details=doc.get("details"),
        occurred_at=_iso_to_aware(doc.get("occurred_at")),
        no_remote_side_effect=doc.get("no_remote_side_effect", False),
    )


def _uncertain_reason_from_doc(doc: Mapping[str, Any]) -> UncertainReason:
    """读取渠道传输异常的 reason token → 平台 ``UncertainReason``。

    精确解析平台 token（``timeout``/``connection_dropped``/
    ``response_parse_failed``/``response_lost``）；另接受 Mercado 渠道别名
    ``disconnect``/``malformed_response``。未知 token fail-closed：抛出清晰
    校验错误（不猜测、不把不确定写误报为 FAILED）。
    """
    raw = doc.get("reason")
    if isinstance(raw, UncertainReason):
        return raw
    alias = _TRANSPORT_REASON_ALIASES.get(raw) if isinstance(raw, str) else None
    if alias is not None:
        return alias
    return parse_uncertain_reason(raw)


# ---------------------------------------------------------------------------
# Bridge 基础
# ---------------------------------------------------------------------------


class ChannelAdapterBridge:
    """实现平台 ``ChannelAdapter`` Port 的通用 Bridge（S6-03D）。

    构造参数：

    - ``adapter``：已注入的渠道 Adapter 实例（真实渠道包 Adapter 或同接口
      fake）；必须暴露冻结 Port 的全部 8 个方法面，否则构造期拒绝。
    - ``channel``：平台 ``Channel`` token（首版只接受 ``mercado_libre``/
      ``paris``；``parse_channel`` 精确匹配，未知渠道构造期拒绝）。
    - ``failure_types``/``transport_types``：该渠道包的**已分类失败异常类型**
      与**不确定传输异常类型**（由接线子模块提供真实类型；测试提供同构 fake
      类型）。默认空——不注册任何类型时未知异常一律原样传播（fail-closed）。

    调用语义：成功 → 重建后的平台冻结 DTO；已分类失败 → ``ChannelBridgeError``；
    不确定传输 → ``ChannelBridgeTransportError``；其余异常原样传播。
    """

    def __init__(
        self,
        *,
        adapter: object,
        channel: Channel | str,
        failure_types: tuple[type[BaseException], ...] = (),
        transport_types: tuple[type[BaseException], ...] = (),
    ) -> None:
        parsed_channel = parse_channel(channel)
        self._channel = parsed_channel
        if adapter is None:
            raise _invalid("channel adapter is required", field="adapter", reason="missing")
        for method_name in _PORT_METHODS:
            method = getattr(adapter, method_name, None)
            if not callable(method):
                raise _invalid(
                    "channel adapter must implement the full ChannelAdapter port",
                    field="adapter",
                    reason="missing_method",
                )
        self._adapter = adapter
        self._failure_types = failure_types
        self._transport_types = transport_types

    @property
    def channel(self) -> Channel:
        """本 Bridge 服务的渠道 token（平台冻结枚举）。"""
        return self._channel

    # -- 平台 ChannelAdapter Port 方法面（输入只读透传） --------------------

    @metered("商品刊登", "校验账号")
    def check_account(self, account: ChannelAccount) -> AccountCheckResult:
        return self._run("check_account", account)

    @metered("商品刊登", "刊登校验")
    def validate_item(self, account: ChannelAccount, document: Mapping[str, Any]) -> Mapping[str, Any]:
        method = getattr(self._adapter, "validate_item", None)
        if not callable(method):
            raise InvalidArgumentError("channel adapter lacks item validation", details={"field": "adapter", "reason": "missing_method"})
        result = method(account, document)
        if not isinstance(result, Mapping):
            raise InvalidArgumentError("channel validation returned an invalid result", details={"field": "validation", "reason": "invalid_result"})
        return dict(result)

    @metered("商品刊登", "搜索类目")
    def search_categories(self, account: ChannelAccount, search_term: str) -> CategorySearchResult:
        return self._run("search_categories", account, search_term)

    def get_category_tree(self, account: ChannelAccount, family_id: str) -> CategoryTreeResult:
        method = getattr(self._adapter, "get_category_tree", None)
        if not callable(method):
            raise _invalid("channel adapter does not implement category tree query", field="adapter", reason="missing_method")
        return self._run("get_category_tree", account, family_id)

    @metered("商品刊登", "类目树")
    def get_mercado_category_tree(self, account: ChannelAccount, category_id: str | None = None) -> MercadoCategoryTreeResult:
        method = getattr(self._adapter, "get_mercado_category_tree", None)
        if not callable(method):
            raise InvalidArgumentError("channel adapter lacks category tree query", details={"field": "adapter", "reason": "missing_method"})
        return self._run("get_mercado_category_tree", account, category_id)

    @metered("商品刊登", "查询属性")
    def get_attribute_schema(self, account: ChannelAccount, category_id: str) -> AttributeSchemaResult:
        return self._run("get_attribute_schema", account, category_id)

    def get_variant_attribute_schema(self, account: ChannelAccount, family_id: str) -> AttributeSchemaResult:
        method = getattr(self._adapter, "get_variant_attribute_schema", None)
        if not callable(method):
            raise _invalid("channel adapter does not implement variant attribute schema query", field="adapter", reason="missing_method")
        return self._run("get_variant_attribute_schema", account, family_id)

    def get_pricing_options(self, account: ChannelAccount, category_id: str | None = None) -> ParisPricingOptionsResult:
        method = getattr(self._adapter, "get_pricing_options", None)
        if not callable(method):
            raise _invalid("channel adapter does not implement pricing options query", field="adapter", reason="missing_method")
        if category_id is None:
            return self._run("get_pricing_options", account)
        return self._run("get_pricing_options", account, category_id)

    @metered("商品刊登", "尺码属性")
    def get_size_grid_schema(self, account: ChannelAccount, category_id: str, gender: str | None = None, grid_id: str | None = None) -> SizeGridResult:
        method = getattr(self._adapter, "get_size_grid_schema", None)
        if not callable(method):
            raise _invalid("channel adapter does not implement size grid query", field="adapter", reason="missing_method")
        return self._run("get_size_grid_schema", account, category_id, gender, grid_id)

    @metered("商品刊登", "查询尺码")
    def get_size_grid(self, account: ChannelAccount, category_id: str, gender: str | None = None, grid_id: str | None = None) -> SizeGridResult:
        """短别名，供 Web/Application 尺码行选择器使用。"""
        return self.get_size_grid_schema(account, category_id, gender, grid_id)

    @metered("商品刊登", "刊登预检")
    def preflight(self, account: ChannelAccount, plan: ListingPlan) -> PreflightResult:
        return self._run("preflight", account, plan)

    @metered("商品刊登", "发布商品")
    def publish(
        self, account: ChannelAccount, listing: ChannelListing, payload: FrozenPayload
    ) -> ListingPublishResult:
        return self._run("publish", account, listing, payload)

    @metered("商品刊登", "更新刊登")
    def update(
        self, account: ChannelAccount, listing: ChannelListing, payload: FrozenPayload
    ) -> ListingUpdateResult:
        return self._run("update", account, listing, payload)

    @metered("商品刊登", "同步刊登状态")
    def sync_status(self, account: ChannelAccount, listing: ChannelListing) -> ListingStatusResult:
        return self._run("sync_status", account, listing)

    def read_stock_batch(self, account, listings):
        try:
            rows = self._adapter.read_stock_batch(account, listings)
        except self._failure_types as exc:
            raise ChannelBridgeError(_channel_error_from_doc(_doc(exc))) from exc
        except self._transport_types as exc:
            raise ChannelBridgeTransportError(
                _uncertain_reason_from_doc(_doc(exc))
            ) from exc
        return {
            key: _rebuild_listing_status_result(_doc(row)) for key, row in rows.items()
        }

    @metered("商品刊登", "读取刊登")
    def read_listing(self, account: ChannelAccount, listing: ChannelListing) -> ListingStatusResult:
        return self._run("read_listing", account, listing)

    def search_products_by_seller_skus(self, account: ChannelAccount, seller_skus: tuple[str, ...]):
        return self._adapter.search_products_by_seller_skus(seller_skus)

    def search_products_by_seller_sku(self, account: ChannelAccount, seller_sku: str):
        """Paris diagnostics-only GET passthrough; result is a sanitized mapping."""
        return self._adapter.search_products_by_seller_sku(seller_sku)

    @metered("商品刊登", "查询图片")
    def public_picture_variants(self, account, listing, picture_id):
        return self._mapping_read("public_picture_variants", account, listing, picture_id)

    def paris_stock_repair_snapshot(self, account, listing):
        return self._mapping_read("paris_stock_repair_snapshot", account, listing)

    def public_media_repair_snapshot(self, account, listing):
        return self._mapping_read("public_media_repair_snapshot", account, listing)

    def _mapping_read(self, method_name, *args):
        try:
            result = getattr(self._adapter, method_name)(*args)
        except self._failure_types as exc:
            raise ChannelBridgeError(_channel_error_from_doc(_doc(exc))) from exc
        except self._transport_types as exc:
            raise ChannelBridgeTransportError(_uncertain_reason_from_doc(_doc(exc))) from exc
        if not isinstance(result, Mapping):
            raise _invalid("invalid read result", field="adapter", reason="invalid_result")
        return dict(result)

    # -- 描述独立写步骤（可选方法面；2026-09-14 紧急修复） ------------------

    @property
    def supports_description(self) -> bool:
        """被包装渠道 Adapter 是否提供描述读写方法面（能力探测，不触发调用）。"""
        return all(
            callable(getattr(self._adapter, name, None))
            for name in ("write_description", "read_description")
        )

    @metered("商品刊登", "提交描述")
    def write_description(
        self, account: ChannelAccount, listing: ChannelListing, payload: FrozenPayload
    ) -> DescriptionWriteResult:
        """描述写步骤（只发送已冻结描述 payload）；渠道不支持时 fail-closed。"""
        self._require_description_support()
        return self._run("write_description", account, listing, payload)

    @metered("商品刊登", "读取描述")
    def read_description(
        self, account: ChannelAccount, listing: ChannelListing
    ) -> DescriptionStatusResult:
        """描述只读查询（对账/读回）；渠道不支持时 fail-closed。"""
        self._require_description_support()
        return self._run("read_description", account, listing)

    def _require_description_support(self) -> None:
        if not self.supports_description:
            raise _invalid(
                "channel adapter does not implement description read/write",
                field="adapter",
                reason="description_unsupported",
            )

    # -- 内部执行 -----------------------------------------------------------

    def _run(self, method_name: str, *args: Any) -> Any:
        """执行一次渠道调用：异常归一 + 成功结果重建（平台构造器再次校验）。"""
        try:
            result = getattr(self._adapter, method_name)(*args)
        except self._failure_types as exc:
            raise ChannelBridgeError(_channel_error_from_doc(_doc(exc))) from exc
        except self._transport_types as exc:
            raise ChannelBridgeTransportError(_uncertain_reason_from_doc(_doc(exc))) from exc
        try:
            rebuilder = _SUCCESS_REBUILDERS[method_name]
        except KeyError as exc:  # 本 Bridge 只实现冻结 Port 方法面
            raise _invalid(
                "unsupported channel adapter method",
                field="method",
                reason="unsupported_method",
            ) from exc
        return rebuilder(_doc(result))
