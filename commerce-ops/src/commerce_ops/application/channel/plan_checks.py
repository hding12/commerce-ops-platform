"""Listing Plan 确认前的**只读确定性检查服务**（S6-05F，V2 12.3/13.1）。

定位：为 Web/CLI 确认流程提供 ``run(plan) -> PlanValidation`` 的可审核校验面，
**结构兼容 Web ``ChannelPlanChecksService.run(plan)``**（Web 只以运行时
Protocol 依赖本对象：构造期/调用期均不导入本模块以外实现）。每次 ``run`` 对该
计划执行**一次**只读校验并返回**恰好四行** ``PlanCheck``（固定顺序与固定 token）：

1. ``category_schema``：官方类目/必填属性实时校验结果——来自**同一次** Adapter
   ``preflight`` 返回的 ``PreflightResult.items``（不单独调用官方查询）；
2. ``prices_set``：本地正式售价检查（每个 member 当前 CLP 售价必须存在且与计划
   冻结 ``price_clp`` 精确一致）；
3. ``hero_selected``：已选主图版本检查（``hero_version_refs`` 非空 + 注入 Port
   确认每个活动 member 具备有效主图）；
4. ``final_preflight``：最终检查 = 每 SKU 本地库存可用量足够 ``required_base_units``
   且 Adapter 实时 Preflight 的**其余**（非类目）检查项全部通过。

**Adapter 调用纪律（本次合同修正，V2 13.1「进入最终 Preflight 实时查询一次」）**：

- 每次 ``run`` 对匹配渠道的 Adapter **恰调用一次 ``preflight(account, plan)``**；
  preflight 内部实时查询目标官方类目/必填属性等（Mercado/Paris 已含账号能力检查）。
- **不调用** ``get_attribute_schema``/``search_categories``/``check_account`` 等
  其它 Adapter 方法（避免与 preflight 重复官方 API 调用）；失败**不重试**。
- ``category_schema`` 与渠道侧 ``final_preflight`` 都由**同一次** preflight 的
  ``PreflightResult.items`` 确定性聚合而来（分类规则见下）。

**Preflight item 分类契约**（本模块冻结；渠道 Adapter/Bridge 须遵守）：

- preflight 必须包含**至少一项** ``check`` token 恰为 ``category_schema`` 的 item，
  表示本次实时官方类目/必填属性/值域校验结论（缺失即 Adapter 契约违约 →
  fail-closed ``InvalidStateError``）。该项/项群聚合为 ``category_schema`` PlanCheck。
- 其余 item（账号能力、组合方式、SKU 级条件等，token 自由）聚合为渠道侧
  ``final_preflight`` PlanCheck。
- ``PreflightResult.ok`` 之外不依赖任何单项 ``message`` 正文（不回显渠道原文）。

**Adapter 失败接缝（与 Worker ``classify_execution_failure`` 同一 duck 判定）**：

- **已分类失败**（异常携带平台 ``ChannelError`` 数据，如 ``channel_error`` 属性或
  异常自身 kind/message 形态）与**不确定传输**（``reason``/``uncertain_reason`` 为
  平台 ``UncertainReason``，或 ``TimeoutError``/``ConnectionError``/``OSError``/
  ``JSONDecodeError``/``UnicodeDecodeError`` 传输异常族）→ 转为对应 failed
  PlanCheck（安全中文 message），**不重试**。
- **未知异常**（编程错误/未注册异常）→ **fail-closed 原样传播**（不吞、不伪装成
  检查结论），与 Bridge「未注册异常原样传播」一致。

其余边界与纪律（本模块 docstring 即契约）：

- **只读、无存储、AI 不参与**：本服务不写任何存储、不修改/生成价格、库存、
  数量、正式 category ID 或计划内容；不调用 AI；不导入 Repository / SQLite /
  Files / Web / Worker / 渠道 SDK / 渠道包（``mercado-ops``/``paris-ops``）。
  只调用注入的最小 runtime_checkable Port（见下）与既有 S6-01 纯合同。
- **入口前置（fail-closed）**：只接受 ``DRAFT`` 且**非 stale** 的 ``ListingPlan``；
  其余输入/状态在**任何 Port 调用之前**抛稳定 ``CommerceOpsError``（不回显输入
  值）。stale 或已确认计划禁止执行检查（源数据已变化，检查结果会误导确认）。
- **调用纪律（恰一次、失败不重试）**：preflight 每次 run **恰一次**；售价/库存
  Port 每 member 恰一次、主图 Port 恰一次、账号/Adapter 解析各恰一次；四行检查
  不相互短路（preflight 只调一次，prices/hero/inventory 本地检查照常执行）。
- **失败映射**：preflight 的已分类/传输失败 → failed 行（安全中文，不重试，不回
  显渠道原文/请求 payload/凭证）；本地只读 Port 返回缺失/坏类型/身份归属漂移 →
  稳定 ``CommerceOpsError``（``NotFoundError``/``InvalidStateError``，
  fail-closed，不回显值）；返回类型/契约违约（如 preflight 缺 ``category_schema``
  item）→ ``InvalidStateError``。
- **时间确定性**：``checked_at`` 来自**一次**注入时钟读取，四行共用同一时间戳。
  行内安全 message 只可指出 ``internal_sku``/结构标识，不包含 credential、渠道
  原始正文或请求 payload。

注入 Port（全部为 runtime_checkable Protocol，构造期 fail-closed 校验）：

- ``accounts: AccountPort``：按 ``channel_account_key`` 返回当前 ``ChannelAccount``
  （不存在返回 None → ``NotFoundError``；preflight 需要账号 DTO）。
- ``prices: CurrentPricePort``：返回该 ``(channel_account_key, internal_sku)`` 最近
  一次保存的正式售价记录（无记录 None → 该 member ``prices_set`` 失败）。
- ``heroes: HeroSelectionPort``：确认计划每个活动 member 在已选主图版本下具备
  有效主图（只读媒体侧；缺失/不可用属于返回值 ok=False + ``missing_internal_skus``，
  数据源损坏/无法判定才抛 ``CommerceOpsError``）。
- ``inventory: InventoryAvailabilityPort``：复用 S6-01 冻结最小库存 Port
  （``check_available_units`` 只读；SKU 不存在/来源不可用抛稳定错误，fail-closed）。
- ``resolver: ChannelAdapterResolver``：按 ``plan.channel`` 返回匹配的
  ``ChannelAdapter``（``mercado_libre``/``paris`` 各一；无匹配 = 组合漂移 →
  稳定 ``InvalidStateError``）。
- ``clock: Clock | None``：tz-aware UTC 时钟（缺省用系统 UTC 时钟；测试注入固定
  时钟）。校验行的 ``checked_at`` 只来自该时钟的**单次** ``now()`` 读取。

本模块只用 Python 标准库与既有 ``commerce_ops.application.channel`` /
``application.contracts`` 纯合同；无存储/IO/渠道 SDK。模块非公共面：业务符号从
``channel/__init__.py`` 公共面导入，本服务由组合/测试经模块路径直接装配
（与 ``services.py`` 同一协作模式）。
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Final, Protocol, runtime_checkable

from commerce_ops.application.contracts.dto import utc_now
from commerce_ops.application.contracts.errors import InvalidStateError, NotFoundError

from ._common import _invalid, clean_identity_token
from .accounts import Channel, ChannelAccount
from .adapter import ChannelAdapter, PreflightResult
from .attempts import UncertainReason
from .errors import ChannelFailureKind
from .inventory_port import (
    InventoryAvailability,
    InventoryAvailabilityPort,
    ProductSkuEligibilityPort,
    availability_has_enough,
)
from .plans import (
    MODEL_MODE_ATTRIBUTE_ID,
    ListingPlan,
    ListingPlanStatus,
    InventoryPolicy,
    PlanCheck,
    PlanMember,
    PlanValidation,
)
from .packaging_text import packaging_description, packaging_title
from .prices import ChannelPriceRecord

__all__ = [
    "CHECK_CATEGORY_SCHEMA",
    "CHECK_PRICES_SET",
    "CHECK_HERO_SELECTED",
    "CHECK_FINAL_PREFLIGHT",
    "PLAN_CHECK_ORDER",
    "Clock",
    "AccountPort",
    "CurrentPricePort",
    "HeroCheckResult",
    "HeroSelectionPort",
    "ChannelAdapterResolver",
    "ChannelPlanChecksService",
]

# ---------------------------------------------------------------------------
# 固定检查 token 与顺序（与 S6-01 plans.PlanCheck 注释/Web 合同一致）
# ---------------------------------------------------------------------------

#: 官方类目/必填属性实时校验 token（亦为 preflight item.check 的冻结标记 token）。
CHECK_CATEGORY_SCHEMA: Final[str] = "category_schema"
#: 本地正式售价检查 token。
CHECK_PRICES_SET: Final[str] = "prices_set"
#: 主图版本选择检查 token。
CHECK_HERO_SELECTED: Final[str] = "hero_selected"
#: 库存可用量 + Adapter 实时 Preflight 其余项最终检查 token。
CHECK_FINAL_PREFLIGHT: Final[str] = "final_preflight"

#: 每次 run 输出的检查行固定顺序（确定性；新增须 Codex 审核）。
PLAN_CHECK_ORDER: Final[tuple[str, ...]] = (
    CHECK_CATEGORY_SCHEMA,
    CHECK_PRICES_SET,
    CHECK_HERO_SELECTED,
    CHECK_FINAL_PREFLIGHT,
)

#: 安全 message 中单次列举内部标识（internal_sku/属性 id）的上限（超出以“等 N 项”概括）。
_CHECK_ROW_ID_LIMIT: Final[int] = 3

# ---------------------------------------------------------------------------
# 稳定错误/依赖校验 helper（本模块私有；与 services.py 同风格）
# ---------------------------------------------------------------------------

_REASON_DEPENDENCY_INVALID: Final[str] = "dependency_invalid"
_REASON_PLAN_NOT_DRAFT: Final[str] = "plan_not_draft"
_REASON_PLAN_STALE: Final[str] = "plan_stale"
_REASON_ACCOUNT_NOT_FOUND: Final[str] = "account_not_found"
_REASON_ADAPTER_MISSING: Final[str] = "adapter_missing"
_REASON_DEPENDENCY_DRIFT: Final[str] = "dependency_drift"
_REASON_ACCOUNT_CHANNEL_MISMATCH: Final[str] = "account_channel_mismatch"
_REASON_PRICE_IDENTITY_MISMATCH: Final[str] = "price_identity_mismatch"

_MSG_DEPENDENCY_INVALID: Final[str] = (
    "a channel service requires a conforming dependency"
)


def _state(field: str, reason: str, message: str) -> InvalidStateError:
    """稳定 InvalidStateError（依赖返回类型/归属/状态违约；只含固定 field+reason）。"""
    return InvalidStateError(message, details={"field": field, "reason": reason})


def _drift(field: str) -> InvalidStateError:
    """依赖返回类型/归属漂移的统一稳定错误（fail-closed；值不回显）。"""
    return _state(
        field,
        _REASON_DEPENDENCY_DRIFT,
        "the plan checks dependency returned an invalid value",
    )


def _require_dependency(value: object, protocol: type[Protocol], field: str) -> None:
    """构造期注入类型校验（runtime_checkable Protocol；稳定错误，不回显输入值）。"""
    if not isinstance(value, protocol):
        raise _invalid(field, _REASON_DEPENDENCY_INVALID, _MSG_DEPENDENCY_INVALID)


def _fmt_ids(ids: Sequence[str]) -> str:
    """把内部标识（internal_sku/属性 id）组成为安全短列表（上限 + 总数概括）。"""
    items = list(ids)
    if not items:
        return ""
    if len(items) <= _CHECK_ROW_ID_LIMIT:
        return "、".join(items)
    return "、".join(items[:_CHECK_ROW_ID_LIMIT]) + f" 等{len(items)}项"


def _adapter_plan(plan: ListingPlan) -> ListingPlan:
    """Adapter preflight 的**只读输入视图**：剥离内部键并加入冻结包装事实。

    - 剥离 ``MODEL_MODE``（内部预填语义，非渠道属性；防外泄/命名碰撞）；
    - **不**改写渠道属性、**不**为缺失 MODEL 补占位值：官方必填校验必须看到
      计划真实内容（默认 MODEL 只由 Mercado 生产 composer 在确认冻结前逐 Listing
      物化；不能拿占位值绕过校验）；
    - 包装计划在临时只读视图中确定性标记标题/描述，并 canonicalize 包装属性。
      Mercado Adapter 会基于同一次 raw category schema 过滤不支持字段，再执行其余
      官方必填属性校验；原计划内容不会被改写。
    - 其余渠道（Paris 等）官方字段完全不变；计划对象不被修改（无需变更时原对象）。
    """
    attributes = dict(plan.content.attributes)
    changed = MODEL_MODE_ATTRIBUTE_ID in attributes
    attributes.pop(MODEL_MODE_ATTRIBUTE_ID, None)
    if plan.packaging_id is not None and plan.channel.value == "mercado_libre":
        units = plan.members[0].units_per_sale
        attributes["SALE_FORMAT"] = "Pack"
        attributes["UNITS_PER_PACK"] = str(units)
        changed = True
        if plan.members[0].packaging_kind == "fixed_bundle":
            # The combination is not a uniform pack of one representative SKU;
            # preserve reviewed title/description verbatim.
            content = plan.content
        else:
            content = replace(
                plan.content,
                title=packaging_title(plan.content.title, units),
                description=packaging_description(
                    plan.content.description, units, max_length=20_000
                ),
            )
    else:
        content = plan.content
    if not changed and content is plan.content:
        return plan
    if content is plan.content:
        content = replace(plan.content, attributes=attributes)
    else:
        content = replace(content, attributes=attributes)
    return replace(plan, content=content)


# ---------------------------------------------------------------------------
# 安全中文 message（不回显 credential/渠道原文/请求 payload；可指出结构标识）
# ---------------------------------------------------------------------------

_MSG_CATEGORY_UNAVAILABLE: Final[str] = "官方类目校验暂不可用，请稍后重试"
_MSG_CATEGORY_INVALID_GENERIC: Final[str] = "官方类目或必填属性校验未通过，请重新确认类目与属性"
_MSG_CATEGORY_INVALID_SKU: Final[str] = "官方类目或必填属性校验未通过：{ids}"
_MSG_CATEGORY_REQUIRED: Final[str] = "缺少官方必填属性：{ids}"
_MSG_CATEGORY_FIXED: Final[str] = "固定属性不可修改：{ids}"
_MSG_CATEGORY_DOMAIN: Final[str] = "属性值不符合官方允许范围：{ids}"
_MSG_CATEGORY_OTHER: Final[str] = "另有其他官方类目校验失败"
_MSG_PRICE_MISSING: Final[str] = "尚未设置本地渠道售价：{ids}"
_MSG_PRICE_CHANGED: Final[str] = "售价与计划不一致，请更新计划：{ids}"
_MSG_HERO_EMPTY: Final[str] = "尚未选择主图版本"
_MSG_HERO_UNCOVERED: Final[str] = "部分 SKU 缺少可用主图：{ids}"
_MSG_HERO_INVALID: Final[str] = "已选主图版本不可用，请重新选择主图版本"
_MSG_INVENTORY_SHORT: Final[str] = "库存不足：{ids}"
_MSG_PREFLIGHT_ITEM: Final[str] = "渠道预检未通过：{ids}"
_MSG_PREFLIGHT_ITEM_GENERIC: Final[str] = "渠道预检未通过，请检查计划内容后重试"
_MSG_PREFLIGHT_UNAVAILABLE: Final[str] = "渠道预检暂不可用，请稍后重试"
_SAFE_PREFLIGHT_MESSAGES: Final[dict[str, str]] = {
    "channel_eligibility": "所选发布站点不适用于当前 Paris 具体类目，请返回售价步骤重新读取站点资格并调整选择。",
    "size_grid_row_missing": "缺少尺码表行：固定组合请选择整套适用尺码；普通 SKU 请关联对应尺码行",
    "size_grid_row_invalid": "尺码表行不属于当前尺码表或格式无效，请重新选择对应尺码",
    "size_grid_missing": "缺少尺码表，请在刊登属性中选择适用尺码表",
    "size_grid_invalid": "尺码表 ID 格式无效，请选择官方尺码表",
    "hero_version_selected": "未找到发布主图，请检查销售包装主图或单件主图版本",
}


_SAFE_CATEGORY_DETAIL_RE: Final[re.Pattern[str]] = re.compile(
    r"^(required_attribute_missing|fixed_attribute_conflict|attribute_value_not_in_domain):([A-Z0-9_]+)$"
)


# ---------------------------------------------------------------------------
# Adapter 失败分类（与 Worker ``classify_execution_failure`` 同一 duck 判定；
# 只依赖平台类型 ChannelError/UncertainReason，不导入 Bridge/渠道包）
# ---------------------------------------------------------------------------

_FAILURE_KIND_VALUES: Final[frozenset[str]] = frozenset(kind.value for kind in ChannelFailureKind)
_UNCERTAIN_REASON_VALUES: Final[frozenset[str]] = frozenset(
    reason.value for reason in UncertainReason
)


def _as_token(value: object) -> str | None:
    """把可能为枚举/字符串的 token 归一为普通字符串。"""
    if isinstance(value, str):
        return value
    if hasattr(value, "value") and isinstance(value.value, str):
        return value.value
    return None


def _safe_category_detail(message: object) -> tuple[str, str] | None:
    if not isinstance(message, str):
        return None
    match = _SAFE_CATEGORY_DETAIL_RE.fullmatch(message)
    return None if match is None else (match.group(1), match.group(2))


def _looks_classified_failure(exc: BaseException) -> bool:
    """已分类渠道失败：异常携带平台 ``ChannelError`` 数据（``channel_error`` 属性
    或异常自身 kind/message 形态；kind 必须为平台冻结 token、message 非空）。"""
    candidate: object | None = getattr(exc, "channel_error", None)
    if candidate is None:
        candidate = exc
    kind = _as_token(getattr(candidate, "kind", None))
    message = getattr(candidate, "message", None)
    return kind in _FAILURE_KIND_VALUES and isinstance(message, str) and bool(message.strip())


def _looks_transport_failure(exc: BaseException) -> bool:
    """不确定传输失败：携带 ``reason``/``uncertain_reason`` 平台 token，或内建
    传输异常族（timeout/连接断线/响应解析失败）。"""
    raw: object = getattr(exc, "reason", None)
    if raw is None:
        raw = getattr(exc, "uncertain_reason", None)
    if raw is not None:
        if isinstance(raw, UncertainReason):
            return True
        token = _as_token(raw)
        if token is not None and token in _UNCERTAIN_REASON_VALUES:
            return True
    if isinstance(exc, TimeoutError):
        return True
    if isinstance(exc, (ConnectionError, OSError)):
        return True
    if isinstance(exc, (json.JSONDecodeError, UnicodeDecodeError)):
        return True
    return False


def _is_expected_adapter_failure(exc: BaseException) -> bool:
    """判定 Adapter 异常是否属**可预期**失败（已分类 / 不确定传输）。

    可预期失败 → 转 failed PlanCheck（不重试）；其余异常（编程错误/未注册类型）
    属未知 → 由调用方 fail-closed 原样传播。
    """
    if _looks_classified_failure(exc):
        return True
    if _looks_transport_failure(exc):
        return True
    return False


# ---------------------------------------------------------------------------
# 注入 Port（runtime_checkable；全部只读）
# ---------------------------------------------------------------------------


@runtime_checkable
class Clock(Protocol):
    """tz-aware 时钟提供者（返回 UTC；测试注入固定时钟）。"""

    def now(self) -> datetime:
        """返回当前 UTC 时间（tz-aware）。"""


class _SystemClock:
    """未显式注入时钟时的回退实现（只读系统 UTC 时钟；无其它副作用）。"""

    def now(self) -> datetime:
        return utc_now()


@runtime_checkable
class AccountPort(Protocol):
    """账号只读查询（真实对象：组合提供的账号读取窄面，绑定本地账号存储）。

    不存在返回 None（服务抛 ``NotFoundError``）；返回行类型/归属漂移由服务
    fail-closed。只读、不携带凭证值。
    """

    def get_account(self, channel_account_key: str) -> ChannelAccount | None:
        """按 ``channel_account_key`` 返回当前 ``ChannelAccount``（不存在 None）。"""


@runtime_checkable
class CurrentPricePort(Protocol):
    """当前正式售价只读查询（真实对象：组合提供的售价读取窄面，绑定售价历史）。

    ``ChannelPriceRecord`` 粒度为 ``(channel, channel_account_key, internal_sku,
    CLP)``；本方法返回该 ``(channel_account_key, internal_sku)`` **最近一次**保存
    的正式售价记录（无记录返回 None → ``prices_set`` 失败）。实现不做本地写。
    """

    def current_price(
        self, channel_account_key: str, internal_sku: str, packaging_id: str | None = None
    ) -> ChannelPriceRecord | None:
        """返回当前正式售价记录（无记录 None；记录身份与请求键漂移由服务拒绝）。"""


@dataclass(frozen=True, slots=True)
class HeroCheckResult:
    """媒体侧主图覆盖检查结果（不可变；构造即校验）。

    ``ok`` 为 False 时：``missing_internal_skus`` 列出**缺少可用主图**的 member
    （空列表表示已选主图版本整体不可用、无法定位到具体 SKU）。``ok`` 为 True 时
    ``missing_internal_skus`` 必须为空。``internal_sku`` 只作安全标识回传，不含
    媒体内容/凭据。
    """

    ok: bool
    missing_internal_skus: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.ok, bool):
            raise _invalid("ok", "not_a_bool", "ok must be a bool")
        if isinstance(self.missing_internal_skus, str) or not isinstance(
            self.missing_internal_skus, Sequence
        ):
            raise _invalid(
                "missing_internal_skus",
                "invalid_type",
                "missing_internal_skus must be a sequence",
            )
        seen: set[str] = set()
        normalized: list[str] = []
        for item in self.missing_internal_skus:
            token = clean_identity_token(item, field="missing_internal_skus")
            if token in seen:
                raise _invalid(
                    "missing_internal_skus",
                    "duplicate_sku",
                    "missing_internal_skus must not repeat",
                )
            seen.add(token)
            normalized.append(token)
        object.__setattr__(self, "ok", self.ok)
        object.__setattr__(self, "missing_internal_skus", tuple(normalized))


@runtime_checkable
class HeroSelectionPort(Protocol):
    """媒体侧主图版本只读校验 Port（真实对象：组合绑定的媒体/主图读取服务）。

    确认计划每个**活动 member**（即计划内需要主图的 member）在
    ``hero_version_refs`` 下具备**有效主图**（版本存在且可用、覆盖对应变体）。
    缺失/不可用属**返回值**（``ok=False`` + ``missing_internal_skus``），不抛；
    数据源损坏/无法判定才抛稳定 ``CommerceOpsError``。只读、不携带媒体内容。
    """

    def check_members(
        self,
        members: Sequence[PlanMember],
        hero_version_refs: Sequence[str],
    ) -> HeroCheckResult:
        """返回每个 member 的主图覆盖检查结果（只读；不抛业务缺失）。"""


@runtime_checkable
class ChannelAdapterResolver(Protocol):
    """按渠道返回匹配 ``ChannelAdapter`` 的解析 Port（组合注册 mercado/paris）。

    ``plan.channel`` 只可能是 ``mercado_libre``/``paris``；无匹配 Adapter 属
    组合漂移（返回 None → 服务抛 ``InvalidStateError``）。解析结果由服务按
    ``ChannelAdapter`` Protocol 复核（缺方法面 fail-closed）。
    """

    def adapter_for(self, channel: Channel) -> ChannelAdapter | None:
        """返回匹配该渠道的 ``ChannelAdapter``；无注册返回 None。"""


# ---------------------------------------------------------------------------
# 检查服务
# ---------------------------------------------------------------------------


class ChannelPlanChecksService:
    """Listing Plan 确认前只读检查服务（S6-05F）。

    依赖全部为最小注入 Port（构造期 runtime_checkable 校验）；本服务不导入
    Repository / SQLite / Web / Worker / 渠道包，不做任何存储或渠道写。每次
    ``run`` 输出**恰好四行** ``PlanCheck``（固定 token 与顺序，见模块 docstring）；
    每次 run 对匹配 Adapter **恰调用一次 ``preflight``**（不调用其它 Adapter
    方法，避免重复官方 API 查询），``category_schema`` 与渠道 ``final_preflight``
    均由该次 preflight 的 ``PreflightResult.items`` 聚合；``checked_at`` 来自
    **一次**注入时钟读取。
    """

    __slots__ = (
        "_accounts",
        "_prices",
        "_heroes",
        "_inventory",
        "_sku_eligibility",
        "_resolver",
        "_clock",
    )

    def __init__(
        self,
        *,
        accounts: AccountPort,
        prices: CurrentPricePort,
        heroes: HeroSelectionPort,
        inventory: InventoryAvailabilityPort,
        sku_eligibility: ProductSkuEligibilityPort | None = None,
        resolver: ChannelAdapterResolver,
        clock: Clock | None = None,
    ) -> None:
        _require_dependency(accounts, AccountPort, "accounts")
        _require_dependency(prices, CurrentPricePort, "prices")
        _require_dependency(heroes, HeroSelectionPort, "heroes")
        _require_dependency(inventory, InventoryAvailabilityPort, "inventory")
        if sku_eligibility is not None:
            _require_dependency(sku_eligibility, ProductSkuEligibilityPort, "sku_eligibility")
        _require_dependency(resolver, ChannelAdapterResolver, "resolver")
        if clock is not None:
            _require_dependency(clock, Clock, "clock")
        self._accounts = accounts
        self._prices = prices
        self._heroes = heroes
        self._inventory = inventory
        self._sku_eligibility = sku_eligibility
        self._resolver = resolver
        self._clock = clock if clock is not None else _SystemClock()

    # ------------------------------------------------------------ 入口

    def run(self, plan: ListingPlan) -> PlanValidation:
        """对计划执行一次只读校验并返回 ``PlanValidation``（恰四行，固定顺序）。

        只接受 ``DRAFT`` 且**非 stale** 的计划；其余输入/状态在任何 Port 调用
        之前抛稳定 ``CommerceOpsError``。对匹配 Adapter 恰调用一次 ``preflight``
        （已分类/传输失败 → failed 行、不重试；未知异常原样传播）；本方法不写
        任何存储、不修改计划。
        """
        if not isinstance(plan, ListingPlan):
            raise _invalid("plan", "invalid_plan", "plan must be a ListingPlan")
        if plan.status is not ListingPlanStatus.DRAFT:
            raise InvalidStateError(
                "plan checks require a draft plan",
                details={"field": "status", "reason": _REASON_PLAN_NOT_DRAFT},
            )
        if plan.stale:
            raise InvalidStateError(
                "stale drafts must be revalidated before plan checks",
                details={"field": "stale", "reason": _REASON_PLAN_STALE},
            )
        # 单一时钟读取：四行 checked_at 共用同一时间戳（确定性）。
        checked_at = self._clock.now()
        account = self._resolve_account(plan)
        if plan.inventory_policy is InventoryPolicy.CHANNEL_DIRECT:
            self._require_product_skus(plan)
        adapter = self._resolve_adapter(plan)
        # 对匹配 Adapter 恰调用一次 preflight：本地类目/账号/属性等实时校验只此一次。
        preflight = self._run_adapter_preflight(account, adapter, plan)
        return PlanValidation(
            checks=(
                self._build_category_schema_row(plan, preflight, checked_at),
                self._check_prices_set(plan, checked_at),
                self._check_hero_selected(plan, checked_at),
                self._build_final_preflight_row(plan, preflight, checked_at),
            )
        )

    def _require_product_skus(self, plan: ListingPlan) -> None:
        """为 direct 计划校验当前商品 Revision、活动 Variant 与 Registry 归属。"""
        checker = self._sku_eligibility
        if checker is None:
            raise _drift("sku_eligibility")
        sku_set = frozenset(
            internal_sku
            for member in plan.members
            for internal_sku in member.required_inventory()
        )
        if not sku_set:
            raise _drift("sku_eligibility")
        checker.require_product_skus(
            plan.product_key,
            plan.source_revision_id,
            sku_set,
        )

    # ------------------------------------------------------------ 依赖解析

    def _resolve_account(self, plan: ListingPlan) -> ChannelAccount:
        """解析并复核计划引用的账号（恰一次；缺行/类型/渠道漂移 fail-closed）。"""
        account = self._accounts.get_account(plan.channel_account_key)
        if account is None:
            raise NotFoundError(
                "the channel account does not exist",
                details={"field": "channel_account_key", "reason": _REASON_ACCOUNT_NOT_FOUND},
            )
        if not isinstance(account, ChannelAccount):
            raise _drift("accounts")
        if account.channel != plan.channel:
            raise _state(
                "channel",
                _REASON_ACCOUNT_CHANNEL_MISMATCH,
                "the plan references an account of another channel",
            )
        return account

    def _resolve_adapter(self, plan: ListingPlan) -> ChannelAdapter:
        """解析与计划渠道匹配的 Adapter（恰一次；缺失/类型漂移 fail-closed）。"""
        adapter = self._resolver.adapter_for(plan.channel)
        if adapter is None:
            raise _state(
                "resolver",
                _REASON_ADAPTER_MISSING,
                "no channel adapter is available for the plan channel",
            )
        if not isinstance(adapter, ChannelAdapter):
            raise _drift("resolver")
        return adapter

    def _run_adapter_preflight(
        self,
        account: ChannelAccount,
        adapter: ChannelAdapter,
        plan: ListingPlan,
    ) -> PreflightResult | None:
        """恰执行一次 ``adapter.preflight`` 并把失败归一为可审核结论。

        Adapter 只看到**只读输入视图**（``_adapter_plan``）：剥离内部 ``MODEL_MODE``
        元数据键，但**不改写渠道属性、不补占位值**——官方必填属性校验看到计划
        真实内容（默认 MODEL 只由 Mercado 生产 composer 在确认冻结前逐 Listing
        物化，不以占位绕过校验）。持久化计划不被修改。

        返回 ``PreflightResult``；preflight 抛出**已分类/传输**失败 → 返回 None
        （由两个渠道行分别给出 failed 安全 message），**不重试**；抛出**未知**异常
        （编程错误/未注册类型）→ fail-closed 原样传播；返回类型漂移 →
        ``InvalidStateError``。
        """
        try:
            preflight = adapter.preflight(account, _adapter_plan(plan))
        except Exception as exc:
            if not _is_expected_adapter_failure(exc):
                raise  # 未知编程错误：fail-closed 原样传播，不伪装成检查结论
            return None  # 已分类/传输失败：failed PlanCheck、不重试
        if not isinstance(preflight, PreflightResult):
            raise _drift("adapter")
        return preflight

    # ------------------------------------------------------------ category_schema

    def _build_category_schema_row(
        self,
        plan: ListingPlan,
        preflight: PreflightResult | None,
        checked_at: datetime,
    ) -> PlanCheck:
        """官方类目/必填属性行：聚合 preflight 中 ``check == category_schema`` 项。

        preflight 已分类/传输失败 → failed 行（官方类目校验暂不可用，不重试）；
        preflight 结果必须包含至少一项 ``category_schema`` item（契约违约 →
        fail-closed）。该项群全部 ok → 通过；否则按失败项可定位 SKU 与否给出
        安全中文摘要（不回显渠道原文/属性值）。
        """
        if preflight is None:
            return PlanCheck(
                check=CHECK_CATEGORY_SCHEMA,
                ok=False,
                checked_at=checked_at,
                message=_MSG_CATEGORY_UNAVAILABLE,
            )
        category_items = [
            item for item in preflight.items if item.check == CHECK_CATEGORY_SCHEMA
        ]
        if not category_items:
            raise _drift("adapter")  # 契约：preflight 必含官方类目校验项
        failed = [item for item in category_items if not item.ok]
        supported = (
            preflight.supported_packaging_attributes
            if plan.packaging_id is not None and plan.channel.value == "mercado_libre"
            else ()
        )
        if not failed:
            return PlanCheck(
                check=CHECK_CATEGORY_SCHEMA, ok=True, checked_at=checked_at,
                supported_packaging_attributes=supported,
            )
        failed_skus = tuple(
            dict.fromkeys(
                item.internal_sku for item in failed if item.internal_sku is not None
            )
        )
        details: dict[str, list[str]] = {}
        for item in failed:
            detail = _safe_category_detail(item.message)
            if detail is not None:
                details.setdefault(detail[0], []).append(detail[1])
        unknown_failed = any(_safe_category_detail(item.message) is None for item in failed)
        if details:
            labels = {
                "required_attribute_missing": _MSG_CATEGORY_REQUIRED,
                "fixed_attribute_conflict": _MSG_CATEGORY_FIXED,
                "attribute_value_not_in_domain": _MSG_CATEGORY_DOMAIN,
            }
            detail_parts = [
                labels[kind].format(ids=_fmt_ids(tuple(dict.fromkeys(ids))))
                for kind, ids in details.items()
            ]
            message = "；".join(detail_parts)
            if failed_skus:
                message += f"（涉及 SKU：{_fmt_ids(failed_skus)}）"
            if unknown_failed:
                message += f"；{_MSG_CATEGORY_OTHER}"
        else:
            message = (
                _MSG_CATEGORY_INVALID_SKU.format(ids=_fmt_ids(failed_skus))
                if failed_skus
                else _MSG_CATEGORY_INVALID_GENERIC
            )
        return PlanCheck(
            check=CHECK_CATEGORY_SCHEMA,
            ok=False,
            checked_at=checked_at,
            message=message,
            supported_packaging_attributes=supported,
        )

    # ------------------------------------------------------------ prices_set

    def _check_prices_set(self, plan: ListingPlan, checked_at: datetime) -> PlanCheck:
        """本地正式售价检查：每个 member 当前 CLP 售价存在且 == 冻结 ``price_clp``。

        每 member 恰查询一次 ``CurrentPricePort``；无记录 → 失败（售价缺失）；
        记录金额与计划不一致 → 失败（售价变化，V2 13.1 需克隆新草稿重确认）。
        记录身份（channel/账号/SKU）与请求键漂移 → 稳定 ``InvalidStateError``。
        """
        missing: list[str] = []
        changed: list[str] = []
        for member in plan.members:
            # A fixed bundle has no scalar internal SKU and its price is entered
            # directly on the plan.  It must never query price history by one of
            # its component SKUs or pretend that component is the sale identity.
            if member.packaging_kind == "fixed_bundle":
                if type(member.price_clp) is not int or member.price_clp <= 0:
                    missing.append(member.sale_key)
                continue
            if plan.packaging_id is None:
                record = self._prices.current_price(plan.channel_account_key, member.internal_sku)
            else:
                record = self._prices.current_price(
                    plan.channel_account_key, member.internal_sku, plan.packaging_id
                )
            if record is None:
                missing.append(member.internal_sku)
                continue
            if not isinstance(record, ChannelPriceRecord):
                raise _drift("prices")
            if (
                record.channel != plan.channel
                or record.channel_account_key != plan.channel_account_key
                or record.internal_sku != member.internal_sku
                or record.packaging_id != plan.packaging_id
            ):
                raise _state(
                    "prices",
                    _REASON_PRICE_IDENTITY_MISMATCH,
                    "the price source returned a record for another identity",
                )
            if record.amount != member.price_clp:
                changed.append(member.internal_sku)
        if not missing and not changed:
            return PlanCheck(check=CHECK_PRICES_SET, ok=True, checked_at=checked_at)
        parts: list[str] = []
        if missing:
            parts.append(_MSG_PRICE_MISSING.format(ids=_fmt_ids(missing)))
        if changed:
            parts.append(_MSG_PRICE_CHANGED.format(ids=_fmt_ids(changed)))
        return PlanCheck(
            check=CHECK_PRICES_SET,
            ok=False,
            checked_at=checked_at,
            message="；".join(parts),
        )

    # ------------------------------------------------------------ hero_selected

    def _check_hero_selected(self, plan: ListingPlan, checked_at: datetime) -> PlanCheck:
        """主图版本检查：``hero_version_refs`` 非空且每个活动 member 具备有效主图。

        ``hero_version_refs`` 为空 → 本项直接失败（不调用主图 Port）；否则对
        ``HeroSelectionPort.check_members`` **恰调用一次**。返回结果类型/归属漂移
        （未知 SKU、ok=True 仍带缺失等矛盾结果）→ 稳定 ``InvalidStateError``。
        """
        if plan.members[0].packaging_kind == "fixed_bundle":
            if (
                len(plan.members) == 1
                and plan.members[0].hero_sha256 is not None
                and bool(plan.members[0].detail_sha256s)
            ):
                return PlanCheck(check=CHECK_HERO_SELECTED, ok=True, checked_at=checked_at)
            return PlanCheck(
                check=CHECK_HERO_SELECTED,
                ok=False,
                checked_at=checked_at,
                message="固定组合需要冻结一张主图和至少一张详情图。",
            )
        if not plan.hero_version_refs:
            return PlanCheck(
                check=CHECK_HERO_SELECTED,
                ok=False,
                checked_at=checked_at,
                message=_MSG_HERO_EMPTY,
            )
        result = self._heroes.check_members(plan.members, plan.hero_version_refs)
        if not isinstance(result, HeroCheckResult):
            raise _drift("heroes")
        member_skus = {member.internal_sku for member in plan.members}
        if not set(result.missing_internal_skus).issubset(member_skus):
            raise _drift("heroes")  # 返回的 SKU 不属于本计划 member
        if result.ok:
            if result.missing_internal_skus:
                raise _drift("heroes")  # ok=True 与缺失列表矛盾
            return PlanCheck(check=CHECK_HERO_SELECTED, ok=True, checked_at=checked_at)
        if result.missing_internal_skus:
            message = _MSG_HERO_UNCOVERED.format(ids=_fmt_ids(result.missing_internal_skus))
        else:
            message = _MSG_HERO_INVALID
        return PlanCheck(
            check=CHECK_HERO_SELECTED,
            ok=False,
            checked_at=checked_at,
            message=message,
        )

    # ------------------------------------------------------------ final_preflight

    def _build_final_preflight_row(
        self,
        plan: ListingPlan,
        preflight: PreflightResult | None,
        checked_at: datetime,
    ) -> PlanCheck:
        """最终行：每 SKU 本地可用基础件数 >= ``required_base_units`` 且 preflight
        的**其余**（非 ``category_schema``）检查项全部通过。

        库存每 member **恰查询一次**（preflight 已在上游恰执行一次）。preflight
        已分类/传输失败 → 渠道部分失败（安全消息，不重试）。库存不足与渠道失败
        合并进同一 message（可含「库存不足」安全文本与 internal_sku）。
        """
        short: list[str] = []
        if plan.inventory_policy is InventoryPolicy.LEGACY_LOCAL:
            for member in plan.members:
                requirements = (
                    member.required_inventory()
                    if member.packaging_kind == "fixed_bundle"
                    else {member.internal_sku: member.required_base_units}
                )
                for internal_sku, required_units in requirements.items():
                    availability = self._inventory.check_available_units(internal_sku)
                    if not isinstance(availability, InventoryAvailability):
                        raise _drift("inventory")
                    if availability.internal_sku != internal_sku:
                        raise _drift("inventory")  # 返回身份与请求 SKU 漂移
                    if not availability_has_enough(availability, required_units):
                        short.append(internal_sku)
        channel_message: str | None = None
        if preflight is None:
            channel_message = _MSG_PREFLIGHT_UNAVAILABLE
        else:
            failed = [
                item
                for item in preflight.items
                if item.check != CHECK_CATEGORY_SCHEMA and not item.ok
            ]
            if failed:
                failed_skus = tuple(
                    dict.fromkeys(
                        item.internal_sku for item in failed if item.internal_sku is not None
                    )
                )
                known = list(dict.fromkeys(
                    _SAFE_PREFLIGHT_MESSAGES[item.check]
                    for item in failed if item.check in _SAFE_PREFLIGHT_MESSAGES
                ))
                if any(item.check not in _SAFE_PREFLIGHT_MESSAGES for item in failed):
                    known.append(_MSG_PREFLIGHT_ITEM.format(ids=_fmt_ids(failed_skus))
                                 if failed_skus else _MSG_PREFLIGHT_ITEM_GENERIC)
                channel_message = "；".join(known)
        if not short and channel_message is None:
            return PlanCheck(check=CHECK_FINAL_PREFLIGHT, ok=True, checked_at=checked_at)
        parts: list[str] = []
        if short:
            parts.append(_MSG_INVENTORY_SHORT.format(ids=_fmt_ids(short)))
        if channel_message is not None:
            parts.append(channel_message)
        return PlanCheck(
            check=CHECK_FINAL_PREFLIGHT,
            ok=False,
            checked_at=checked_at,
            message="；".join(parts),
        )
