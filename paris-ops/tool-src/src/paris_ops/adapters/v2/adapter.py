"""Paris/Cencosud V2 Adapter：ChannelAdapter Port 的 Paris 实现（S6-03）。

S6-03E 起本包**不反向依赖** ``commerce_ops``：输入按同名字段只读 Protocol/
duck typing 读取，结果 DTO、``ChannelError``、``UncertainReason`` 与脱敏合同用
``.contracts`` 模块的 S6-01 同构镜像（``to_public`` 结构精确兼容，供 Bridge
重建平台 DTO）；组合根注入的平台对象结构上直接可用。

契约边界（全部行为冻结，见包 docstring 与各方法 docstring）：

1. **只执行冻结载荷，不决定组合/售价/库存/发布**：``publish`` 把
   ``FrozenPayload`` 原样发送到 ``POST /v2/products``；``update`` 按 schema 走
   Public ``PATCH /v2/products/{id}`` 或 PIM BFF full-context
   ``PATCH /api/products/{id}``；创建后只做**只读**回查，绝不写库存、绝不重发。
2. **创建后传播/审核态**（pending/DISABLED/LOCKED/媒体与库存短暂不可见）只进入
   观测状态（``ListingStatusResult.values`` / 结果 ``platform_status`` token），
   不是失败：不误报、不自动重试。
3. **失败分类**：明确 4xx/5xx/鉴权/限流 → ``ChannelError``（kind→scope 由合同
   冻结）；超时/断线/响应解析失败/响应丢失 → ``ParisTransportError``（Adapter
   自有异常，Worker 映射 ``UncertainReason`` → UNKNOWN，先只读对账）。
4. **脱敏**：每次交互（若注入 recorder）只记录白名单 header 与结构化脱敏 body。
5. 本 Adapter 不读 Repository、不做本地 IO、不读取凭据（client 由组合根注入）。
"""

from __future__ import annotations

import http.client
import hashlib
import json
import re
import socket
import time as _time
import urllib.error
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from paris_ops.clients.http import ApiResult
from paris_ops.commands.media import (
    _medias_differ as media_differ,
    _variant_sku as media_variant_sku,
    _verify_sku_medias as verify_sku_medias,
)

from .capture import ExchangeRecorder, capture_exchange
from .contracts import (
    AccountCheckResult,
    AttributeSchemaResult,
    CategoryAttribute,
    CategoryAttributeValueLabel,
    CategoryCandidate,
    CategorySearchResult,
    CategoryTreeNode,
    CategoryTreeResult,
    ParisPricingOption,
    ParisPricingOptionsResult,
    ChannelAccount,
    ChannelError,
    ChannelFailureKind,
    ChannelListing,
    FrozenPayload,
    InvalidArgumentError,
    InventoryChannelRead,
    ListingPlan,
    ListingPublishResult,
    ListingStatusResult,
    ListingUpdateResult,
    PreflightItemResult,
    PreflightResult,
    clean_identity_token,
    is_enabled_status,
    is_paris_channel,
    utc_now,
)
from .errors import ParisChannelFailure, ParisTransportError
from .parse import (
    attribute_schema_items,
    category_tree_items,
    extract_product_external_id,
    family_candidates,
    family_ids,
    normalize_platform_status,
    parse_frozen_payload_document,
    parse_jwt_exp,
    parse_product_view,
    worst_approval,
)
from .session import ParisSession

# ---------------------------------------------------------------------------
# Schema / 常量
# ---------------------------------------------------------------------------

# 冻结载荷的 Paris schema token（与 ListingPlan.schema_version 一致；新增须审核）。
SCHEMA_PUBLISH = "paris.publish.v1"      # POST /v2/products（旧建品）
SCHEMA_PUBLISH_V2 = "paris.publish.v2"   # POST /v2/products（含明确Paris分类/定价）
SCHEMA_PUBLIC_UPDATE = "paris.update.v1"  # PATCH /v2/products/{id}（内容/价格更新）
SCHEMA_BFF_PATCH = "paris.bff_patch.v1"   # PATCH /api/products/{id}（补图/修图 full-context）

_FAMILY_PAGE_SIZE = 500
_MAX_FAMILY_PAGES = 20
_MAX_FAMILIES = _FAMILY_PAGE_SIZE * _MAX_FAMILY_PAGES
_SCHEMA_PAGE_SIZE = 100
_MAX_SCHEMA_PAGES = 100
_MAX_SCHEMA_ITEMS = _SCHEMA_PAGE_SIZE * _MAX_SCHEMA_PAGES

_SUPPORTED_SCHEMAS = frozenset({SCHEMA_PUBLISH, SCHEMA_PUBLISH_V2, SCHEMA_PUBLIC_UPDATE, SCHEMA_BFF_PATCH, "paris.review_resubmit.v1", "paris.public_review_resubmit.v1", "paris.public_media_repair.v1", "paris.public_media_recovery.v1", "paris.public_media_validation_recovery.v1", "paris.derived_media_replace.v1", "paris.stock_repair.v1"})

# 渠道状态/审核 token 集（与 parse 模块一致）。
_APPROVAL_TOKENS = frozenset({"approved", "pending", "rejected"})
_PARIS_CONTENT_STATUSES = {"enabled": "Enabled", "disabled": "Disabled"}

# 固定语言中性文案（ChannelError.message 不回显渠道原文）。
_MSG = {
    "authentication": "channel rejected the credentials",
    "rate_limit": "channel rate limit reached",
    "unavailable": "channel is unavailable",
    "sku": "channel rejected a product variant",
    "listing": "channel rejected the listing",
    "account": "channel account is not usable",
    "invalid_payload": "channel payload shape is invalid",
    "unsupported_schema": "channel payload schema is not supported",
    "already_published": "listing is already published",
    "missing_external_id": "listing has no external id yet",
    "external_not_found": "listing no longer exists on the channel",
    "invalid_external_id": "channel returned an unusable external id",
    "partial_context": "channel update payload is not full context",
    "missing_variant_id": "channel update payload misses variant ids",
    "multi_sku_media": "channel media patch touches more than one sku",
    "category_not_found": "official category does not exist",
    "empty_attribute_schema": "official category exposes no attributes",
    "unknown_requiredness": "official category requiredness is incomplete",
    "invalid_category_tree": "official category tree could not be interpreted",
    "family_pagination_incomplete": "official family list could not be read completely",
    "bff_capability_missing": "bff client is required for this payload",
    "account_mismatch": "account does not match the listing",
    "account_disabled": "channel account is disabled",
    "stock_read_rejected": "channel rejected a stock read",
}


# ---------------------------------------------------------------------------
# 已分类失败的本地异常构造（ChannelError 是 DTO，用 ParisChannelFailure 携带抛出）
# ---------------------------------------------------------------------------


def _raise_channel(
    *,
    kind: ChannelFailureKind,
    message: str,
    code: str | None = None,
    details: Mapping[str, Any] | None = None,
) -> ParisChannelFailure:
    """构造已分类失败异常（携带镜像 ``ChannelError`` DTO；Worker 经
    ``to_public()`` 重建平台 DTO 记 Attempt FAILED）。"""
    return ParisChannelFailure(
        ChannelError(
            kind=kind,
            message=message,
            code=code,
            details=details,
        )
    )


# ---------------------------------------------------------------------------
# 原始响应 helpers
# ---------------------------------------------------------------------------


def _raw_variants(data: Any) -> list[dict[str, Any]]:
    """从公共读回原始 dict 提取未归一 variants（顶层或 ``product`` 嵌套）。"""
    if not isinstance(data, dict):
        return []
    root = data
    nested = data.get("product")
    if isinstance(nested, dict) and not isinstance(root.get("variants"), list):
        root = nested
    variants = root.get("variants")
    return variants if isinstance(variants, list) else []


# ---------------------------------------------------------------------------
# Adapter 执行策略（确定性常数，可注入以加速测试）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ParisAdapterPolicy:
    """Paris Adapter 确定性执行策略（默认值即生产值；测试可注入短延迟）。

    - ``observe_attempts``：写后只读回查的最大尝试次数（>0）。
    - ``observe_delays``：第 N 次回查前的等待秒数（不足按 0 处理）。
    - ``stock_observe``：只读查询是否顺带逐 SKU 观测库存可见性。
    - ``strict_full_context``：BFF PATCH 默认要求 full-context（覆盖全部现存变体
      且携带既有 id）；False 仅用于受控实验（显式放宽，默认 fail-closed）。
    - ``allow_multi_sku_media``：BFF PATCH 默认一次只允许一个 SKU 的媒体变更
      （串行逐 SKU 是安全路径）；False 为默认（拒绝会误删/重排变体的整组替换）。
    """

    observe_attempts: int = 3
    observe_delays: tuple[float, ...] = (0.0, 2.0, 5.0)
    stock_observe: bool = True
    strict_full_context: bool = True
    allow_multi_sku_media: bool = False

    def __post_init__(self) -> None:
        if isinstance(self.observe_attempts, bool) or not isinstance(self.observe_attempts, int):
            raise InvalidArgumentError("observe_attempts must be an int")
        if self.observe_attempts < 1:
            raise InvalidArgumentError("observe_attempts must be positive")
        if isinstance(self.observe_delays, str) or not isinstance(self.observe_delays, Sequence):
            raise InvalidArgumentError("observe_delays must be a sequence of floats")
        object.__setattr__(
            self, "observe_delays", tuple(float(v) for v in self.observe_delays)
        )
        for flag, name in (
            (self.stock_observe, "stock_observe"),
            (self.strict_full_context, "strict_full_context"),
            (self.allow_multi_sku_media, "allow_multi_sku_media"),
        ):
            if not isinstance(flag, bool):
                raise InvalidArgumentError(f"{name} must be a bool")


# ---------------------------------------------------------------------------
# Adapter
# ---------------------------------------------------------------------------


class ParisV2Adapter:
    """实现 ``ChannelAdapter`` Port 的 Paris Adapter（结构化/运行时均可检查）。

    输入（``account``/``listing``/``plan``/``payload``）按与 S6-01 平台类型同名字段
    的只读视图读取（duck typing；不 ``isinstance`` 平台具体类型、不修改输入）；
    输出与错误为本包镜像 DTO（``to_public`` 与 S6-01 冻结结构精确兼容）。

    构造注入：
    - ``session``：``ParisSession``（public client 必选；bff 可选）。
    - ``exchange_recorder``：可选；每次渠道交互的脱敏快照收集器。
    - ``sleep``：等待函数（测试注入桩，默认 ``time.sleep``）。
    - ``policy``：确定性执行策略（见 ``ParisAdapterPolicy``）。
    """

    adapter_id = "paris.v2"

    def __init__(
        self,
        session: ParisSession,
        *,
        policy: ParisAdapterPolicy | None = None,
        exchange_recorder: ExchangeRecorder | None = None,
        sleep: Callable[[float], None] = _time.sleep,
    ) -> None:
        if not isinstance(session, ParisSession):
            raise InvalidArgumentError("session must be a ParisSession")
        self.session = session
        self.policy = policy or ParisAdapterPolicy()
        self._recorder = exchange_recorder
        self._sleep = sleep
        self._review_media_blob_source = None

    def set_review_media_blob_source(self, source: object) -> None:
        """Inject the immutable source-only reader for one-shot review refreshes."""
        if not callable(getattr(source, "read", None)):
            raise TypeError("review media source must provide read(...)")
        self._review_media_blob_source = source

    # -- 通用守卫 ---------------------------------------------------------

    def _record(
        self,
        *,
        method: str,
        path: str,
        request_headers: Mapping[str, Any] | None = None,
        request_body: str | bytes | None = None,
        response: ApiResult | None = None,
    ) -> None:
        capture_exchange(
            self._recorder,
            method=method,
            path=path,
            request_headers=request_headers,
            request_body=request_body,
            response=response,
        )

    def _call(
        self,
        client_call: Callable[[], ApiResult],
        *,
        method: str,
        path: str,
        request_headers: Mapping[str, Any] | None = None,
        request_body: str | bytes | None = None,
    ) -> ApiResult:
        """执行一次渠道调用并把**不确定传输**映射为 ``ParisTransportError``。

        捕获后统一记录脱敏快照（白名单 header + 结构化脱敏 body）。HTTP 层明确
        错误不在本层分类（由调用方按语义用 ``_channel_failure`` 归一）。
        """
        try:
            result = client_call()
        except (socket.timeout, TimeoutError) as exc:
            raise ParisTransportError("timeout") from exc
        except (http.client.RemoteDisconnected, http.client.IncompleteRead) as exc:
            raise ParisTransportError("response_lost") from exc
        except urllib.error.URLError as exc:
            raise ParisTransportError("connection_dropped") from exc
        except (socket.error, OSError) as exc:
            raise ParisTransportError("connection_dropped") from exc
        self._record(
            method=method,
            path=path,
            request_headers=request_headers,
            request_body=request_body,
            response=result,
        )
        if result.status_code == 0:
            # 既有 HttpClient 把 URLError 包装成 status=0 的 ApiResult。
            raise ParisTransportError("connection_dropped")
        return result

    def _read_call(self, client_call, *, method: str, path: str) -> ApiResult:
        """Bounded retries for explicit product/schema GETs; never replay writes/auth."""
        if method != "GET":
            raise ValueError("read retries require GET")
        for attempt in range(3):
            try:
                result = self._call(client_call, method=method, path=path)
            except ParisTransportError:
                if attempt == 2:
                    raise
            else:
                if result.status_code not in {502, 503, 504} or attempt == 2:
                    return result
            self._sleep(0.5 * (attempt + 1))
        raise AssertionError("unreachable")

    def _channel_failure(
        self,
        result: ApiResult,
        *,
        member_skus: Sequence[str] = (),
        diagnostic_skus: Sequence[str] = (),
        group_configuration_ids: Sequence[str] = (),
        not_found_allowed: bool = False,
    ) -> None:
        """把 ApiResult 明确失败确定性归一为 ``ChannelError``（可接受则返回 None）。

        - 401/403 → authentication（GLOBAL）；429 → rate_limit；>=500 →
          channel_unavailable；404 仅在 ``not_found_allowed`` 时放行。
        - 其余 4xx / HTTP200-携带业务错误：错误键命中成员 SKU → ``sku``（LOCAL），
          否则 ``listing``（LOCAL）。message 为固定中性文案；details 只带安全
          标量（http_status/受影响 SKU），不回显渠道原文。
        """
        if result.ok:
            return
        status_code = result.status_code
        if status_code == 404 and not_found_allowed:
            return
        sku_keys = self._business_error_skus(result)
        sku_hits = sorted(set(sku_keys) & set(member_skus))

        # The public API documents structured validation errors for product
        # creation. Preserve only bounded, allow-listed identifiers; raw
        # messages may contain request or account data and are never echoed.
        diagnostic = self._safe_validation_diagnostic(
            result,
            member_skus,
            group_configuration_ids=group_configuration_ids,
            product_seller_sku=diagnostic_skus[0] if diagnostic_skus else None,
        )

        if status_code in (401, 403):
            self._raise_kind(ChannelFailureKind.AUTHENTICATION, "authentication", status_code)
        if status_code == 429:
            self._raise_kind(ChannelFailureKind.RATE_LIMIT, "rate_limit", status_code)
        if status_code >= 500:
            self._raise_kind(ChannelFailureKind.CHANNEL_UNAVAILABLE, "unavailable", status_code)
        kind = ChannelFailureKind.SKU if sku_hits else ChannelFailureKind.LISTING
        code = f"http_{status_code}" if status_code else "business_error"
        details: dict[str, Any] = {}
        if status_code:
            details["http_status"] = int(status_code)
        if sku_hits:
            details["affected_skus"] = sku_hits
        details.update(diagnostic)
        raise _raise_channel(
            kind=kind,
            message=_MSG[kind.value],
            code=code,
            details=details,
        )

    @staticmethod
    def _safe_validation_diagnostic(
        result: ApiResult,
        member_skus: Sequence[str],
        *,
        group_configuration_ids: Sequence[str] = (),
        product_seller_sku: str | None = None,
    ) -> dict[str, Any]:
        """Project documented Paris validation errors to safe bounded details."""
        data = result.data
        if not isinstance(data, Mapping):
            return {}
        raw_errors = data.get("error")
        if not isinstance(raw_errors, (list, Mapping)):
            raw_errors = data.get("errors")
        root_message = data.get("message")
        if isinstance(root_message, Mapping):
            message_errors = [
                {"skuSeller": key, "message": value if isinstance(value, str) else "; ".join(x for x in value if isinstance(x, str)) if isinstance(value, list) else ""}
                for key, value in root_message.items() if isinstance(key, str)
            ][:8]
            if isinstance(raw_errors, list):
                raw_errors = (message_errors + raw_errors)[:8]
            elif raw_errors is None:
                raw_errors = message_errors
            root_message = None
        fields: list[str] = []
        group_configuration_failure = False
        if isinstance(raw_errors, Mapping):
            fields = [key for key, value in raw_errors.items()
                      if isinstance(key, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,63}", key)
                      and isinstance(value, (str, list))][:8]
            group_configuration_failure = any(
                ParisV2Adapter._is_group_configuration_field(field) for field in fields
            )
            raw_errors = [{"type": key, "message": value if isinstance(value, str) else "; ".join(x for x in value if isinstance(x, str)) if isinstance(value, list) else ""}
                          for key, value in raw_errors.items() if isinstance(key, str)][:8]
        if not isinstance(raw_errors, list):
            raw_errors = []
        allowed_skus = set(member_skus)
        projected: list[dict[str, str]] = []
        for item in raw_errors[:8]:
            if not isinstance(item, Mapping):
                continue
            sku = item.get("skuSeller")
            error_type = item.get("type")
            is_product_error = (
                isinstance(sku, str)
                and (sku == "product" or (
                    product_seller_sku is not None and sku == product_seller_sku
                ))
            )
            if isinstance(sku, str) and sku not in allowed_skus and not is_product_error:
                continue
            field = item.get("field")
            if (not isinstance(sku, str) or is_product_error) and isinstance(field, str) \
                    and ParisV2Adapter._is_group_configuration_field(field):
                group_configuration_failure = True
            entry: dict[str, str] = {}
            if isinstance(sku, str) and sku in allowed_skus:
                entry["sku_seller"] = sku[:128]
            elif is_product_error:
                # The parent seller SKU is an internal identity. Keep only its
                # semantic role in the diagnostic projection.
                entry["sku_seller"] = "product"
            if isinstance(error_type, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", error_type):
                entry["type"] = error_type
            raw_message = item.get("message")
            if (is_product_error and (error_type == "product" or sku == "product")
                    and ParisV2Adapter._message_identifies_requested_group_config(
                        raw_message, group_configuration_ids
                    )):
                group_configuration_failure = True
            safe_message = ParisV2Adapter._sanitize_validation_message(
                raw_message, allow_identifiers=group_configuration_ids
            )
            if safe_message:
                entry["message"] = safe_message
            if entry:
                projected.append(entry)
        detail: dict[str, Any] = {}
        if fields:
            detail["validation_fields"] = fields
        if projected:
            detail["validation_errors"] = projected[:8]
        if isinstance(root_message, list):
            root_message = "; ".join(item for item in root_message if isinstance(item, str))
        safe_root_message = ParisV2Adapter._sanitize_validation_message(
            root_message, allow_identifiers=group_configuration_ids
        )
        if safe_root_message:
            detail["validation_message"] = safe_root_message
        if group_configuration_failure:
            detail["configuration_scope"] = "paris_listing_group"
        return detail

    @staticmethod
    def _sanitize_validation_message(
        value: object, *, allow_identifiers: Sequence[str] = ()
    ) -> str | None:
        """Bound documented human-readable errors while removing common secrets."""
        if not isinstance(value, str):
            return None
        message = " ".join("".join(char if char >= " " and char != "\x7f" else " " for char in value).split())
        message = re.sub(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+", "Bearer [redacted]", message)
        message = re.sub(r"(?i)([\"']?(?:token|secret|password|credential|api[_-]?key|authorization)[\"']?\s*:\s*[\"']?)[^\"'\s,;}]+([\"']?)", r"\1[redacted]\2", message)
        message = re.sub(r"(?i)\b(token|secret|password|credential|api[_-]?key|authorization)\s*[:=]\s*[^\s,;]+", r"\1=[redacted]", message)
        message = re.sub(r"https?://\S+", "[url]", message, flags=re.IGNORECASE)
        allowed = {identifier for identifier in allow_identifiers if isinstance(identifier, str) and identifier}
        message = re.sub(
            r"\b[A-Za-z0-9_-]{32,}\b",
            lambda match: match.group(0) if match.group(0) in allowed else "[redacted]",
            message,
        )
        return message[:240] or None

    @staticmethod
    def _is_group_configuration_field(value: str) -> bool:
        """Recognize only explicit shared family/category/site request fields."""
        field = re.sub(r"\[\d+\]", "", value).replace("_", "").replace("-", "").casefold()
        return field in {
            "familyid", "productfamilyid", "category", "categoryid",
            "productcategory", "productcategoryid", "product.category",
            "product.categoryid", "product.familyid", "storeprice",
            "prices.storeprice", "pricetype", "prices.type",
        }

    @staticmethod
    def _message_identifies_requested_group_config(
        value: object, identifiers: Sequence[str]
    ) -> bool:
        """Accept only product-level text naming a requested family/category ID."""
        if not isinstance(value, str) or not identifiers:
            return False
        text = value.casefold()
        # Paris's validation endpoint currently emits Spanish wording such as
        # ``La categoría "<id>" no está disponible para la familia "<id>"``.
        # Accept that exact structure, along with the structured field names
        # used by other API versions. Do not infer a group error from an HTTP
        # status or from a generic mention of either concept.
        spanish_pair = bool(re.search(
            r"categor[ií]a\s+[\"']?[^\s\"']+[\"']?\s+no\s+est[aá]\s+disponible\s+"
            r"para\s+la\s+familia\s+[\"']?[^\s\"']+[\"']?",
            text,
        ))
        mentions_family = bool(re.search(r"\bfamily(?:id|[\s_-]+id)\b", text))
        mentions_category = bool(re.search(r"\bcategory(?:id|[\s_-]+id)?\b", text))
        if not spanish_pair and not (mentions_family and mentions_category):
            return False
        return sum(1 for identifier in identifiers if identifier and identifier.casefold() in text) >= 2

    @staticmethod
    def _raise_kind(kind: ChannelFailureKind, key: str, status_code: int) -> None:
        raise _raise_channel(
            kind=kind,
            message=_MSG[key],
            code=f"http_{status_code}",
            details={"http_status": int(status_code)},
        )

    @staticmethod
    def _business_error_skus(result: ApiResult) -> set[str]:
        """从 HTTP200/4xx 业务错误中提取疑似 SKU 键（message/errors 字典的键）。

        只取**普通身份 token**（非空、无空白/控制字符）作为候选，避免把自由文本
        当 SKU；不含 SKU 形状的键按 listing 级处理。
        """
        candidates: list[Any] = []
        data = result.data
        if isinstance(data, dict):
            message = data.get("message")
            if isinstance(message, dict):
                candidates.extend(message.keys())
            body_errors = data.get("errors")
            if isinstance(body_errors, dict):
                candidates.extend(body_errors.keys())
        if isinstance(result.errors, dict):
            candidates.extend(result.errors.keys())
        found: set[str] = set()
        for key in candidates:
            if not isinstance(key, str) or not key:
                continue
            if any((ord(ch) < 0x20 or ord(ch) == 0x7F or ch.isspace()) for ch in key):
                continue
            found.add(key)
        return found

    def _guard_identity(
        self, account: ChannelAccount, listing: ChannelListing | None = None
    ) -> None:
        """Paris Adapter 只服务 ``paris`` 渠道与同一 channel_account_key。

        渠道/状态 token 一律按值 duck 判等（不 import 平台枚举；平台 DTO 的
        StrEnum 成员取 ``value``）。
        """
        if not is_paris_channel(account.channel):
            raise _raise_channel(
                kind=ChannelFailureKind.ACCOUNT,
                message=_MSG["account_mismatch"],
                code="unsupported_channel",
            )
        if listing is not None and (
            not is_paris_channel(listing.channel)
            or listing.channel_account_key != account.channel_account_key
        ):
            raise _raise_channel(
                kind=ChannelFailureKind.ACCOUNT,
                message=_MSG["account_mismatch"],
                code="account_mismatch",
            )

    @staticmethod
    def _account_enabled(account: ChannelAccount) -> bool:
        """账号启用态（duck）：status 为 ``enabled`` 且（若提供）``enabled`` 为真。

        平台 DTO 两者恒一致；任意一个缺失时按另一个判断，保持原有
        ``status is ENABLED and account.enabled`` 语义。
        """
        status = getattr(account, "status", None)
        enabled = getattr(account, "enabled", None)
        if enabled is None:
            return is_enabled_status(status)
        if status is None:
            return bool(enabled)
        return bool(enabled) and is_enabled_status(status)

    def _require_account_enabled(self, account: ChannelAccount) -> None:
        if not self._account_enabled(account):
            raise _raise_channel(
                kind=ChannelFailureKind.ACCOUNT,
                message=_MSG["account_disabled"],
                code="account_disabled",
            )

    def _parse_doc(self, payload: FrozenPayload) -> dict[str, Any]:
        """解析冻结 payload 为 dict；失败 → 局部 ``listing`` 错误（不回显内容）。"""
        try:
            doc = parse_frozen_payload_document(payload.payload_bytes)
        except ValueError:
            raise _raise_channel(
                kind=ChannelFailureKind.LISTING,
                message=_MSG["invalid_payload"],
                code="invalid_payload",
            ) from None
        return doc

    def _require_schema(self, payload: FrozenPayload, expected: str) -> None:
        if payload.payload_schema_version not in _SUPPORTED_SCHEMAS:
            raise _raise_channel(
                kind=ChannelFailureKind.LISTING,
                message=_MSG["unsupported_schema"],
                code="unsupported_schema",
            )
        if expected is not None and payload.payload_schema_version != expected:
            raise _raise_channel(
                kind=ChannelFailureKind.LISTING,
                message=_MSG["unsupported_schema"],
                code="schema_mismatch",
            )

    @staticmethod
    def _safe_result_dto(builder: Callable[[], Any]) -> Any:
        """构造合同 DTO；外部 id 不合 token 形状时归为局部错误而非崩溃。"""
        try:
            return builder()
        except InvalidArgumentError as exc:
            raise _raise_channel(
                kind=ChannelFailureKind.LISTING,
                message=_MSG["invalid_external_id"],
                code="invalid_external_id",
            ) from exc

    def _member_skus(self, listing: ChannelListing) -> list[str]:
        return [self._effective_seller_sku(member) for member in listing.members]

    @staticmethod
    def _effective_seller_sku(member: Any) -> str:
        """成员实际 seller SKU（与 S6-01 ``effective_seller_sku`` 同一规则）。"""
        return (getattr(member, "seller_sku", None) or getattr(member, "internal_sku", "")) or ""

    def _public(self) -> Any:
        return self.session.public

    # -- check_account -----------------------------------------------------

    def check_account(self, account: ChannelAccount) -> AccountCheckResult:
        """轻量账号检查（无写操作）：公共鉴权 → seller_id 与 token 到期信息。

        - 鉴权被拒（401/403/业务级拒绝）→ ``ok=False, authorized=False``（这是
          「凭证不可用」的**结论**，不是传输异常）。
        - 5xx/429/传输不确定 → 抛 ``ChannelError``/``ParisTransportError``。
        - ``credential_expires_at`` 来自 accessToken JWT 的 ``exp``（尽力解析，
          解析失败为 None，不做猜测）。
        """
        self._guard_identity(account)
        result = self._call(
            lambda: self._public().authenticate(),
            method="POST",
            path="/v1/auth/apiKey",
            request_headers={"content-type": "application/json"},
        )
        if result.ok:
            data = result.data if isinstance(result.data, dict) else {}
            access_token = data.get("accessToken")
            jwt = data.get("jwtPayload")
            seller_id = ""
            if isinstance(jwt, dict):
                raw = jwt.get("seller_id")
                if isinstance(raw, str):
                    seller_id = raw.strip()
            if isinstance(access_token, str) and access_token:
                expires_at = parse_jwt_exp(access_token)
            else:
                expires_at = None
            if seller_id:
                return AccountCheckResult(
                    ok=True,
                    authorized=True,
                    credential_expires_at=expires_at,
                    message=None,
                )
            return AccountCheckResult(
                ok=False,
                authorized=False,
                credential_expires_at=None,
                message="seller identity missing in auth response",
            )
        status_code = result.status_code
        if status_code in (401, 403):
            return AccountCheckResult(
                ok=False,
                authorized=False,
                credential_expires_at=None,
                message="channel rejected the credentials",
            )
        if status_code == 429:
            self._raise_kind(ChannelFailureKind.RATE_LIMIT, "rate_limit", status_code)
        if status_code >= 500:
            self._raise_kind(ChannelFailureKind.CHANNEL_UNAVAILABLE, "unavailable", status_code)
        # 其余 4xx / HTTP200 业务错误：账号级不可用结论。
        return AccountCheckResult(
            ok=False,
            authorized=False,
            credential_expires_at=None,
            message="channel account check failed",
        )

    # -- 类目/属性实时查询 --------------------------------------------------

    def _get_all_families(self) -> list[dict[str, Any]]:
        """读取有界 family 分页；不把重复/不完整页静默当成完整列表。"""
        collected: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        offset = 0
        total: int | None = None
        for _page_number in range(_MAX_FAMILY_PAGES):
            result = self._call(
                lambda offset=offset: self._public().get_families(
                    limit=_FAMILY_PAGE_SIZE, offset=offset
                ),
                method="GET",
                path=f"/v2/families?limit={_FAMILY_PAGE_SIZE}&offset={offset}",
            )
            self._channel_failure(result, not_found_allowed=False)
            data = result.data
            if isinstance(data, list):
                page = data
                page_total = None
            elif isinstance(data, dict):
                page = data.get("results", data.get("data"))
                page_total = data.get("total", data.get("totalCount", data.get("total_count")))
                if isinstance(page, dict):
                    nested = page
                    page = nested.get("results", nested.get("data"))
                    page_total = nested.get("total", nested.get("totalCount", nested.get("total_count", page_total)))
            else:
                page, page_total = None, None
            if not isinstance(page, list):
                self._raise_family_pagination()
            if page_total is not None:
                if isinstance(page_total, bool) or not isinstance(page_total, int) or page_total < 0:
                    self._raise_family_pagination()
                if total is not None and total != page_total:
                    self._raise_family_pagination()
                total = page_total
            if not page:
                if total is not None and offset < total:
                    self._raise_family_pagination()
                # The OpenAPI family response has no total/paging metadata; an empty
                # follow-up page is the only documented-compatible terminal signal.
                return collected
            if len(page) > _FAMILY_PAGE_SIZE:
                self._raise_family_pagination()
            page_ids: set[str] = set()
            for entry in page:
                if not isinstance(entry, dict):
                    self._raise_family_pagination()
                family_id = entry.get("id") or entry.get("familyId")
                if not isinstance(family_id, str) or not family_id.strip() or family_id != family_id.strip():
                    self._raise_family_pagination()
                if family_id in seen_ids or family_id in page_ids:
                    self._raise_family_pagination()
                page_ids.add(family_id)
            collected.extend(page)
            seen_ids.update(page_ids)
            offset += len(page)
            if len(collected) > _MAX_FAMILIES:
                self._raise_family_pagination()
            if total is not None:
                if offset >= total:
                    return collected
                if len(page) < _FAMILY_PAGE_SIZE:
                    self._raise_family_pagination()
            elif len(page) < _FAMILY_PAGE_SIZE:
                return collected
        self._raise_family_pagination()

    @staticmethod
    def _raise_family_pagination() -> None:
        raise _raise_channel(
            kind=ChannelFailureKind.LISTING,
            message=_MSG["family_pagination_incomplete"],
            code="family_pagination_incomplete",
        )

    def search_categories(
        self, account: ChannelAccount, search_term: str
    ) -> CategorySearchResult:
        """类目实时查询（官方 API，每次调用都查询；调用方不得标为缓存实时）。

        Paris 的官方类目搜索面 = families（``GET /v2/families``，官方 id/名称）：
        叶子 category 属编译映射事实，不在 AI 搜索面。结果带 ``searched_at``。
        """
        self._guard_identity(account)
        term_text = search_term if isinstance(search_term, str) else ""
        data = self._get_all_families()
        candidates = tuple(
            CategoryCandidate(category_id=category_id, name=name)
            for category_id, name in family_candidates(data, term_text)
        )
        return CategorySearchResult(
            search_term=term_text,
            candidates=candidates,
            searched_at=utc_now(),
        )

    def get_category_tree(self, account: ChannelAccount, family_id: str) -> CategoryTreeResult:
        """读取 family 下完整 categories 列表/分页，保留官方 path/isSelectable。"""
        self._guard_identity(account)
        family_id = clean_identity_token(family_id, field="family_id")
        collected: list[dict[str, Any]] = []
        seen: set[str] = set()

        # The public family categories endpoint may return one complete results
        # array without paging metadata (including arrays larger than one page).
        # Treat it as complete, but keep the global bound and duplicate checks.
        initial = self._call(
            lambda: self._public().get_categories(
                family_id, limit=_SCHEMA_PAGE_SIZE, offset=0),
            method="GET", path=f"/v2/categories/family/{family_id}?limit={_SCHEMA_PAGE_SIZE}&offset=0",
        )
        self._channel_failure(initial, not_found_allowed=False)
        initial_data = initial.data
        has_paging_field = isinstance(initial_data, dict) and "paging" in initial_data
        if not has_paging_field:
            try:
                complete = category_tree_items(initial_data)
                if len(complete) > _MAX_SCHEMA_ITEMS:
                    raise ValueError("category tree exceeds limit")
                for item in complete:
                    if item["category_id"] in seen:
                        raise ValueError("duplicate category id")
                    seen.add(item["category_id"])
                    collected.append(item)
            except (KeyError, TypeError, ValueError) as exc:
                raise _raise_channel(kind=ChannelFailureKind.LISTING, message=_MSG["invalid_category_tree"], code="invalid_category_tree") from exc
            if not collected:
                raise _raise_channel(kind=ChannelFailureKind.LISTING, message=_MSG["invalid_category_tree"], code="empty_category_tree")
            return CategoryTreeResult(
                family_id=family_id, categories=tuple(CategoryTreeNode(**item) for item in collected),
                retrieved_at=utc_now(),
            )

        total: int | None = None
        offset = 0
        for page_index in range(_MAX_SCHEMA_PAGES):
            result = self._call(
                lambda offset=offset, first=initial, page_index=page_index: (
                    first if page_index == 0 else self._public().get_categories(
                        family_id, limit=_SCHEMA_PAGE_SIZE, offset=offset)),
                method="GET", path=f"/v2/categories/family/{family_id}?limit={_SCHEMA_PAGE_SIZE}&offset={offset}",
            )
            self._channel_failure(result, not_found_allowed=False)
            try:
                page = category_tree_items(result.data)
                paging = result.data.get("paging") if isinstance(result.data, dict) else None
                page_total = paging.get("total") if isinstance(paging, dict) else None
                if page_total is not None and (isinstance(page_total, bool) or not isinstance(page_total, int) or page_total < 0):
                    raise ValueError("invalid category total")
                if page_total is not None and total is not None and page_total != total:
                    raise ValueError("category total changed")
                total = page_total if page_total is not None else total
                if not page:
                    if total is None or offset >= total:
                        break
                    raise ValueError("category page ended before total")
                if len(page) > _SCHEMA_PAGE_SIZE:
                    raise ValueError("category page exceeds limit")
                for item in page:
                    if item["category_id"] in seen:
                        raise ValueError("duplicate category id")
                    seen.add(item["category_id"])
                    collected.append(item)
                offset += len(page)
                if total is not None:
                    if offset >= total:
                        if offset != total:
                            raise ValueError("category count exceeds total")
                        break
                    if len(page) < _SCHEMA_PAGE_SIZE:
                        raise ValueError("category page ended before total")
                elif len(page) < _SCHEMA_PAGE_SIZE:
                    break
            except (KeyError, TypeError, ValueError) as exc:
                raise _raise_channel(kind=ChannelFailureKind.LISTING, message=_MSG["invalid_category_tree"], code="invalid_category_tree") from exc
        else:
            raise _raise_channel(kind=ChannelFailureKind.LISTING, message=_MSG["invalid_category_tree"], code="category_pagination_limit")
        if not collected:
            raise _raise_channel(kind=ChannelFailureKind.LISTING, message=_MSG["invalid_category_tree"], code="empty_category_tree")
        nodes = tuple(CategoryTreeNode(**item) for item in collected)
        return CategoryTreeResult(family_id=family_id, categories=nodes, retrieved_at=utc_now())

    def get_attribute_schema(self, account: ChannelAccount, category_id: str) -> AttributeSchemaResult:
        """查询 family 的 product attributes schema，完整读取官方分页。"""
        self._guard_identity(account)
        category_id = clean_identity_token(category_id, field="family_id")
        items = self._get_attribute_items(category_id, variant=False)
        if not items:
            raise _raise_channel(kind=ChannelFailureKind.LISTING, message=_MSG["empty_attribute_schema"], code="empty_attribute_schema")
        return AttributeSchemaResult(category_id=category_id, attributes=tuple(self._category_attribute(item, allow_variations=False) for item in items), retrieved_at=utc_now())

    def get_variant_attribute_schema(self, account: ChannelAccount, family_id: str) -> AttributeSchemaResult:
        """查询 family 的独立 variant attributes schema；变体事实来自该端点。"""
        self._guard_identity(account)
        family_id = clean_identity_token(family_id, field="family_id")
        # A complete paging.total=0 response is a valid family with no variant axes;
        # malformed or incomplete paging is still rejected by _get_attribute_items.
        items = self._get_attribute_items(family_id, variant=True)
        return AttributeSchemaResult(category_id=family_id, attributes=tuple(self._category_attribute(item, allow_variations=True) for item in items), retrieved_at=utc_now())

    def _get_attribute_items(self, family_id: str, *, variant: bool) -> list[dict[str, Any]]:
        endpoint = "variant" if variant else "product"
        method_name = "get_variant_family_attributes" if variant else "get_family_attributes"
        items: list[dict[str, Any]] = []
        seen: set[str] = set()
        total: int | None = None
        offset = 0
        for _ in range(_MAX_SCHEMA_PAGES):
            result = self._read_call(
                lambda offset=offset: getattr(self._public(), method_name)(family_id, limit=_SCHEMA_PAGE_SIZE, offset=offset),
                method="GET", path=f"/v2/attributes/{endpoint}/family/{family_id}?limit={_SCHEMA_PAGE_SIZE}&offset={offset}",
            )
            self._channel_failure(result, not_found_allowed=False)
            data = result.data
            paging = data.get("paging") if isinstance(data, dict) else None
            if not isinstance(paging, dict):
                self._raise_attribute_pagination()
            page_total, page_limit, page_offset = paging.get("total"), paging.get("limit"), paging.get("offset")
            if (isinstance(page_total, bool) or not isinstance(page_total, int) or page_total < 0
                    or isinstance(page_limit, bool) or page_limit != _SCHEMA_PAGE_SIZE
                    or isinstance(page_offset, bool) or page_offset != offset):
                self._raise_attribute_pagination()
            if total is not None and total != page_total:
                self._raise_attribute_pagination()
            total = page_total
            try:
                page = attribute_schema_items(data, family_id=family_id)
            except (TypeError, ValueError):
                self._raise_attribute_pagination()
            raw_results = data.get("results")
            if not isinstance(raw_results, list) or len(page) != len(raw_results) or len(page) > _SCHEMA_PAGE_SIZE:
                self._raise_attribute_pagination()
            for item in page:
                if item["attribute_id"] in seen:
                    self._raise_attribute_pagination()
                seen.add(item["attribute_id"])
                items.append(item)
            offset += len(page)
            if len(items) > _MAX_SCHEMA_ITEMS:
                self._raise_attribute_pagination()
            if offset >= total:
                if offset != total:
                    self._raise_attribute_pagination()
                return items
            if not page or len(page) < _SCHEMA_PAGE_SIZE:
                self._raise_attribute_pagination()
        self._raise_attribute_pagination()

    @staticmethod
    def _raise_attribute_pagination() -> None:
        raise _raise_channel(kind=ChannelFailureKind.LISTING, message=_MSG["invalid_category_tree"], code="attribute_pagination_incomplete")

    @staticmethod
    def _attribute_value_is_valid(attribute: CategoryAttribute, value: str) -> bool:
        if attribute.read_only:
            return False
        if attribute.value_max_length is not None and len(value) > attribute.value_max_length:
            return False
        value_type = (attribute.value_type or "").strip().lower()
        finite_type = value_type in {"option", "list", "multi_select"}
        scalar_types = {"text", "string", "textarea", "richtext", "rich_text", "number", "decimal", "float", "integer", "int", "boolean", "bool"}
        if finite_type and attribute.domain is None:
            return False
        if attribute.domain is not None:
            return value in attribute.domain
        if value_type not in scalar_types:
            return False
        if value_type in {"number", "decimal", "float"}:
            try:
                from decimal import Decimal, InvalidOperation
                return Decimal(value).is_finite()
            except (InvalidOperation, ValueError):
                return False
        if value_type in {"integer", "int"}:
            return value.isascii() and value.lstrip("+-").isdigit() and value not in {"+", "-"}
        if value_type in {"boolean", "bool"}:
            return value.lower() in {"true", "false"}
        return True

    @staticmethod
    def _category_attribute(item: Mapping[str, Any], *, allow_variations: bool) -> CategoryAttribute:
        labels = item.get("value_labels")
        value_type = item.get("value_type")
        domain = tuple(item["domain"]) if item.get("domain") is not None else None
        free_text_types = {"string", "text", "textarea", "richtext", "rich_text"}
        return CategoryAttribute(
            attribute_id=item["attribute_id"], required=item.get("required"), name=item.get("name"),
            value_type=value_type, domain=domain,
            value_labels=tuple(CategoryAttributeValueLabel(value_id=label["value_id"], label=label["label"]) for label in labels) if labels is not None else None,
            read_only=bool(item.get("read_only", False)),
            allow_custom_value=(isinstance(value_type, str)
                                and value_type.casefold() in free_text_types
                                and domain is None),
            allow_variations=allow_variations,
            value_max_length=item.get("value_max_length"),
        )

    def _category_eligible_channel_ids(self, category_id: str) -> tuple[tuple[str, ...], str, list[Any] | None]:
        """Read and verify the Seller Center category channel config and directory."""
        category_id = clean_identity_token(category_id, field="category_id")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", category_id):
            raise InvalidArgumentError("invalid category id")
        bff = self.session.bff
        if bff is None:
            raise _raise_channel(kind=ChannelFailureKind.LISTING, message="Paris category channel eligibility could not be verified", code="category_channel_eligibility_unavailable")
        category_get = getattr(bff, "get_category_sale_channels", None)
        channels_get = getattr(bff, "get_channels", None)
        if not callable(category_get) or not callable(channels_get):
            raise _raise_channel(kind=ChannelFailureKind.LISTING, message="Paris category channel eligibility could not be verified", code="category_channel_eligibility_unavailable")

        # BFF uses the same seller credential as the Public API, but each newly
        # composed BFF client starts without a bearer token or seller identity.
        # Authenticate through the existing public client and inject only the
        # validated response fields into this session's BFF client.
        auth = self._call(
            lambda: self._public().authenticate(), method="POST",
            path="/v1/auth/apiKey",
            request_headers={"content-type": "application/json"},
        )
        self._channel_failure(auth, not_found_allowed=False)
        auth_data = auth.data if isinstance(auth.data, dict) else {}
        access_token = auth_data.get("accessToken")
        jwt_payload = auth_data.get("jwtPayload")
        raw_seller_id = jwt_payload.get("seller_id") if isinstance(jwt_payload, dict) else None
        if (
            not isinstance(access_token, str)
            or not access_token
            or access_token != access_token.strip()
            or any(ord(char) < 0x20 or ord(char) == 0x7F for char in access_token)
            or not isinstance(raw_seller_id, str)
            or not raw_seller_id
            or raw_seller_id != raw_seller_id.strip()
            or any(ord(char) < 0x20 or ord(char) == 0x7F for char in raw_seller_id)
        ):
            raise _raise_channel(
                kind=ChannelFailureKind.AUTHENTICATION,
                message="Paris authentication did not provide a valid BFF identity",
                code="invalid_auth_response",
            )
        try:
            seller_id = clean_identity_token(raw_seller_id, field="seller_id")
            bff.set_token(access_token)
            bff.set_seller_id(seller_id)
        except (InvalidArgumentError, TypeError, ValueError) as exc:
            raise _raise_channel(
                kind=ChannelFailureKind.AUTHENTICATION,
                message="Paris authentication did not provide a valid BFF identity",
                code="invalid_auth_response",
            ) from exc

        config = self._call(
            lambda: category_get(category_id), method="GET",
            path=f"/api/categories/category-sale-channel/{category_id}",
        )
        fallback = False
        if not config.ok:
            data = config.data
            expected_message = f'No hay configuración para la categoría "{category_id}".'
            fallback = (
                config.status_code == 404
                and isinstance(data, dict)
                and data.get("message") == expected_message
                and data.get("error") == "Not Found"
                and type(data.get("statusCode")) is int
                and data.get("statusCode") == 404
            )
            if not fallback:
                if config.status_code == 404:
                    raise _raise_channel(
                        kind=ChannelFailureKind.LISTING,
                        message="Paris category channel eligibility could not be verified (unexpected HTTP 404)",
                        code="category_channel_eligibility_unavailable",
                        details={"http_status": 404},
                    )
                self._channel_failure(config, not_found_allowed=False)
                raise _raise_channel(kind=ChannelFailureKind.LISTING, message="Paris category channel eligibility could not be verified", code="category_channel_eligibility_unavailable")

        if fallback:
            # Eligibility is established ONLY by the exact category-bound 404
            # above. The documented account price API supplies the identity of
            # the default Marketplace, not permission to publish a category.
            # Do not require the unrelated private channel directory for this
            # default-only branch, or infer eligibility from an auth failure.
            stores = self._call(self._public().get_store_prices, method="GET", path="/v2/store-prices")
            self._channel_failure(stores, not_found_allowed=False)
            try:
                if not isinstance(stores.data, list) or not stores.data:
                    raise ValueError("missing stores")
                identities: dict[str, str] = {}
                store_ids: set[str] = set()
                for store in stores.data:
                    if not isinstance(store, dict) or not isinstance(store.get("channel"), dict):
                        raise ValueError("missing channel")
                    store_id = clean_identity_token(store.get("id"), field="store_id")
                    channel = store["channel"]
                    channel_id = clean_identity_token(channel.get("id"), field="channel_id")
                    channel_name = clean_identity_token(channel.get("name"), field="channel_name")
                    if (store_id != store["id"] or channel_id != channel["id"]
                            or channel_name != channel["name"]):
                        raise ValueError("noncanonical channel identity")
                    if store_id in store_ids or (channel_id in identities and identities[channel_id] != channel_name):
                        raise ValueError("conflicting channel identity")
                    store_ids.add(store_id)
                    identities[channel_id] = channel_name
                defaults = [identity for identity, name in identities.items() if name == "Marketplace"]
                if len(defaults) != 1:
                    raise ValueError("ambiguous default")
            except (InvalidArgumentError, TypeError, ValueError) as exc:
                raise _raise_channel(kind=ChannelFailureKind.LISTING, message="Paris default Marketplace channel could not be identified", code="invalid_default_channel") from exc
            return (defaults[0],), "official_default_paris", stores.data

        directory = self._call(
            channels_get, method="GET", path="/api/channels/",
        )
        store_data = None
        if directory.status_code == 401:
            # OpenAPI 1.0.11 /v2/store-prices identifies enabled stores and their
            # channel identities. It supplies the directory only: eligibility
            # still comes from the successful, exact category-bound config.
            stores = self._call(self._public().get_store_prices, method="GET", path="/v2/store-prices")
            self._channel_failure(stores, not_found_allowed=False)
            store_data = stores.data
            if not isinstance(store_data, list) or not store_data:
                raise _raise_channel(kind=ChannelFailureKind.LISTING, message="Paris official channel directory is invalid", code="invalid_channel_directory")
            results = []
            seen_stores: set[str] = set()
            for store in store_data:
                if (not isinstance(store, dict) or not isinstance(store.get("id"), str)
                        or not store["id"] or store["id"] in seen_stores
                        or not isinstance(store.get("channel"), dict)):
                    raise _raise_channel(kind=ChannelFailureKind.LISTING, message="Paris official channel directory is invalid", code="invalid_channel_directory")
                seen_stores.add(store["id"])
                channel = store["channel"]
                if channel not in results:
                    results.append(channel)
        else:
            self._channel_failure(directory, not_found_allowed=False)
            data = directory.data
            results = data.get("results") if isinstance(data, dict) else None
        if not isinstance(results, list) or not results:
            raise _raise_channel(kind=ChannelFailureKind.LISTING, message="Paris official channel directory is invalid", code="invalid_channel_directory")
        channel_ids: set[str] = set()
        for item in results:
            if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not isinstance(item.get("name"), str):
                raise _raise_channel(kind=ChannelFailureKind.LISTING, message="Paris official channel directory is invalid", code="invalid_channel_directory")
            try:
                channel_id = clean_identity_token(item["id"], field="channel_id")
                channel_name = clean_identity_token(item["name"], field="channel_name")
            except (TypeError, ValueError) as exc:
                raise _raise_channel(kind=ChannelFailureKind.LISTING, message="Paris official channel directory is invalid", code="invalid_channel_directory") from exc
            if channel_id in channel_ids:
                raise _raise_channel(kind=ChannelFailureKind.LISTING, message="Paris official channel directory is invalid", code="invalid_channel_directory")
            channel_ids.add(channel_id)

        body = config.data
        if not isinstance(body, dict) or body.get("categoryId") != category_id:
            raise _raise_channel(kind=ChannelFailureKind.LISTING, message="Paris category channel eligibility response did not match the requested category", code="invalid_category_channel_eligibility")
        raw_ids = body.get("channelIds")
        if not isinstance(raw_ids, list):
            raise _raise_channel(kind=ChannelFailureKind.LISTING, message="Paris category channel eligibility response is invalid", code="invalid_category_channel_eligibility")
        parsed_ids: list[str] = []
        for value in raw_ids:
            if not isinstance(value, str):
                raise _raise_channel(kind=ChannelFailureKind.LISTING, message="Paris category channel eligibility response is invalid", code="invalid_category_channel_eligibility")
            try:
                parsed_id = clean_identity_token(value, field="eligible_channel_id")
            except (TypeError, ValueError) as exc:
                raise _raise_channel(kind=ChannelFailureKind.LISTING, message="Paris category channel eligibility response is invalid", code="invalid_category_channel_eligibility") from exc
            if parsed_id in parsed_ids or parsed_id not in channel_ids:
                raise _raise_channel(kind=ChannelFailureKind.LISTING, message="Paris category channel eligibility response contains an unknown or duplicate channel", code="invalid_category_channel_eligibility")
            parsed_ids.append(parsed_id)
        return tuple(parsed_ids), "category_config", store_data

    def get_pricing_options(self, account: ChannelAccount, category_id: str | None = None) -> ParisPricingOptionsResult:
        """Read the official store-price and price-type choices used by new Paris plans."""
        self._guard_identity(account)
        eligibility: tuple[str, ...] | None = None
        eligibility_source: str | None = None
        store_data = None
        if category_id is not None:
            eligibility, eligibility_source, store_data = self._category_eligible_channel_ids(category_id)
        if store_data is None:
            stores_result = self._call(lambda: self._public().get_store_prices(), method="GET", path="/v2/store-prices")
            self._channel_failure(stores_result, not_found_allowed=False)
            store_data = stores_result.data
        prices_result = self._call(lambda: self._public().get_price_types(), method="GET", path="/v2/price-types")
        self._channel_failure(prices_result, not_found_allowed=False)
        price_data = prices_result.data
        if not isinstance(store_data, list) or not isinstance(price_data, dict) or not isinstance(price_data.get("results"), list):
            raise _raise_channel(kind=ChannelFailureKind.LISTING, message=_MSG["invalid_category_tree"], code="invalid_pricing_options")
        def parse_options(data: list[Any]) -> tuple[ParisPricingOption, ...]:
            result = []
            for item in data:
                if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not isinstance(item.get("name"), str):
                    raise _raise_channel(kind=ChannelFailureKind.LISTING, message=_MSG["invalid_category_tree"], code="invalid_pricing_options")
                channel = item.get("channel")
                if channel is not None and not isinstance(channel, dict):
                    raise _raise_channel(kind=ChannelFailureKind.LISTING, message=_MSG["invalid_category_tree"], code="invalid_pricing_options")
                channel = channel or {}
                channel_fields = {
                    "channel_id": channel.get("id"),
                    "channel_name": channel.get("name"),
                    "channel_url": channel.get("url"),
                }
                if any(value is not None and not isinstance(value, str) for value in channel_fields.values()):
                    raise _raise_channel(kind=ChannelFailureKind.LISTING, message=_MSG["invalid_category_tree"], code="invalid_pricing_options")
                result.append(ParisPricingOption(id=item["id"], name=item["name"], **channel_fields))
            return tuple(result)
        try:
            return ParisPricingOptionsResult(stores=parse_options(store_data), price_types=parse_options(price_data["results"]), retrieved_at=utc_now(), category_id=category_id, eligible_channel_ids=eligibility, eligibility_source=eligibility_source)
        except (TypeError, ValueError) as exc:
            raise _raise_channel(kind=ChannelFailureKind.LISTING, message=_MSG["invalid_category_tree"], code="invalid_pricing_options") from exc

    # -- Preflight ---------------------------------------------------------

    def preflight(self, account: ChannelAccount, plan: ListingPlan) -> PreflightResult:
        """实时校验 Paris family/category、属性元数据和新计划定价身份。"""
        self._guard_identity(account, listing=None)
        if not is_paris_channel(plan.channel) or plan.channel_account_key != account.channel_account_key:
            raise _raise_channel(kind=ChannelFailureKind.ACCOUNT, message=_MSG["account_mismatch"], code="account_mismatch")
        items: list[PreflightItemResult] = []
        enabled = self._account_enabled(account)
        items.append(PreflightItemResult(ok=enabled, check="account", message=None if enabled else "channel account is disabled"))
        content = plan.content
        family_id = content.category_id
        classification = getattr(content, "paris_classification", None)
        pricing = getattr(content, "paris_pricing", None)
        schema_v2 = getattr(plan, "schema_version", None) == "paris.publish.v2" or classification is not None or pricing is not None
        if classification is not None:
            family_id = getattr(classification, "family_id", None) or family_id
            leaf_category_id = getattr(classification, "category_id", None)
        else:
            leaf_category_id = None

        known_ids = family_ids(self._get_all_families())
        if family_id not in known_ids:
            items.append(PreflightItemResult(ok=False, check="category_exists", message="official family does not exist"))
            items.append(PreflightItemResult(ok=False, check="category_schema", message="official family schema is unavailable"))
            items.append(PreflightItemResult(ok=False, check="required_attributes", message="required attributes cannot be verified"))
            return PreflightResult(items=tuple(items))
        if leaf_category_id is not None:
            try:
                tree = self.get_category_tree(account, family_id)
                selected = next((node for node in tree.categories if node.category_id == leaf_category_id), None)
                category_ok = selected is not None and selected.is_selectable is True
            except ParisChannelFailure:
                raise
            if not category_ok:
                items.append(PreflightItemResult(ok=False, check="category_exists", message="selected category is not selectable in this family"))
                items.append(PreflightItemResult(ok=False, check="category_schema", message="official family schema is unavailable"))
                items.append(PreflightItemResult(ok=False, check="required_attributes", message="required attributes cannot be verified"))
                return PreflightResult(items=tuple(items))
        items.append(PreflightItemResult(ok=True, check="category_exists"))

        product_schema = self.get_attribute_schema(account, family_id)
        product_by_id = {attr.attribute_id: attr for attr in product_schema.attributes}
        attrs = dict(content.attributes or {})
        description = getattr(content, "description", "") or ""
        description_id = getattr(content, "paris_description_attribute_id", None)
        description_error = False
        if description.strip() and description_id:
            attr = product_by_id.get(description_id)
            text_types = {"text", "string", "textarea", "richtext", "rich_text"}
            if attr is None or attr.domain is not None or attr.read_only or (attr.value_type or "").lower() not in text_types:
                description_error = True
            elif description_id in attrs and attrs[description_id] != description:
                description_error = True
            else:
                attrs[description_id] = description
        invalid_product = description_error
        for attr_id, value in attrs.items():
            attr = product_by_id.get(attr_id)
            if attr is None or not self._attribute_value_is_valid(attr, value):
                invalid_product = True
        required_known = all(attr.required is not None for attr in product_schema.attributes)
        schema_ok = not invalid_product
        schema_message = "official API does not declare complete requiredness; verify required fields before confirmation" if not required_known else None
        items.append(PreflightItemResult(ok=schema_ok, check="category_schema", message=None if not schema_ok else schema_message))
        provided = set(attrs)
        missing_product = [attr.attribute_id for attr in product_schema.attributes if attr.required is True and attr.attribute_id not in provided]
        items.append(PreflightItemResult(ok=not missing_product, check="required_attributes", message=None if not missing_product else "required official attributes are missing from the plan"))

        variation_values = getattr(content, "variation_attributes", None) or {}
        if schema_v2 or variation_values:
            variant_schema = self.get_variant_attribute_schema(account, family_id)
            variant_by_id = {attr.attribute_id: attr for attr in variant_schema.attributes}
            members = getattr(plan, "members", ()) or ()
            member_keys = {getattr(member, "sale_key", None) or getattr(member, "internal_sku", None) for member in members}
            invalid_variants = set(variation_values) - member_keys
            missing_required_variants = False
            for member in members:
                key = getattr(member, "sale_key", None) or getattr(member, "internal_sku", None)
                values = variation_values.get(key, {})
                if not isinstance(values, Mapping):
                    invalid_variants.add(key)
                    continue
                for attr_id, value in values.items():
                    attr = variant_by_id.get(attr_id)
                    if attr is None or attr.allow_variations is not True or not self._attribute_value_is_valid(attr, value):
                        invalid_variants.add(key)
                if any(attr.required is True and attr.attribute_id not in values for attr in variant_schema.attributes):
                    missing_required_variants = True
            if any(attr.required is None for attr in variant_schema.attributes):
                items.append(PreflightItemResult(ok=True, check="category_schema", message="official API does not declare complete variant requiredness; verify required axes before confirmation"))
            items.append(PreflightItemResult(ok=not invalid_variants and not missing_required_variants, check="required_attributes", message=None if not invalid_variants and not missing_required_variants else "variant attributes are invalid or required values are missing"))

        if schema_v2:
            if classification is None or pricing is None:
                items.append(PreflightItemResult(ok=False, check="category_schema", message="Paris classification and pricing are required for a v2 plan"))
            if pricing is not None:
                options = (
                    self.get_pricing_options(account, leaf_category_id)
                    if leaf_category_id is not None
                    else self.get_pricing_options(account)
                )
                store_id = getattr(pricing, "store_price_id", None)
                price_type_id = getattr(pricing, "price_type_id", None)
                additional = tuple(getattr(pricing, "additional_store_price_ids", ()) or ())
                if leaf_category_id is not None and (
                    options.category_id != leaf_category_id or options.eligible_channel_ids is None
                ):
                    raise _raise_channel(
                        kind=ChannelFailureKind.LISTING,
                        message="Paris category channel eligibility could not be verified",
                        code="invalid_category_channel_eligibility",
                    )
                official_store_ids = {item.id for item in options.stores}
                selected_store_ids = (store_id, *additional)
                valid_pricing = (
                    len(set(selected_store_ids)) == len(selected_store_ids)
                    and all(item in official_store_ids for item in selected_store_ids)
                    and price_type_id in {item.id for item in options.price_types}
                )
                stores_by_id = {item.id: item for item in options.stores}
                eligibility_ok = True
                eligibility_message = None
                if leaf_category_id is not None:
                    eligible_channels = set(options.eligible_channel_ids or ())
                    unmapped_stores = [
                        stores_by_id[item] for item in selected_store_ids
                        if item in stores_by_id and stores_by_id[item].channel_id is None
                    ]
                    ineligible_stores = [
                        stores_by_id[item] for item in selected_store_ids
                        if item in stores_by_id
                        and stores_by_id[item].channel_id is not None
                        and stores_by_id[item].channel_id not in eligible_channels
                    ]
                    if unmapped_stores:
                        eligibility_ok = False
                        eligibility_message = "Paris channel eligibility could not be matched to selected store(s): " + ", ".join(
                            f"{item.channel_name or item.name} (store price {item.id}; channel identity missing)"
                            for item in unmapped_stores
                        )
                    elif ineligible_stores:
                        eligibility_ok = False
                        eligibility_message = f"Selected Paris store(s) are not eligible for category {leaf_category_id}: " + ", ".join(
                            f"{item.channel_name or item.name} (channel {item.channel_id}; store price {item.id})"
                            for item in ineligible_stores
                        )
                overrides = getattr(pricing, "price_overrides", {}) or {}
                if valid_pricing and getattr(plan, "listing_mode", None) == "one_listing_with_variations":
                    members = tuple(getattr(plan, "members", ()) or ())
                    base_prices = {getattr(member, "price_clp", None) for member in members}
                    valid_pricing = len(base_prices) == 1
                    for extra_store_id in additional:
                        site_prices = {
                            overrides.get(extra_store_id, {}).get(
                                getattr(member, "sale_key", None), getattr(member, "price_clp", None)
                            )
                            for member in members
                        }
                        valid_pricing = valid_pricing and len(site_prices) == 1
                items.append(PreflightItemResult(
                    ok=valid_pricing,
                    check="pricing_options",
                    message=None if valid_pricing else "Paris store pricing ids or per-listing prices are invalid",
                ))
                if leaf_category_id is not None:
                    items.append(PreflightItemResult(
                        ok=eligibility_ok,
                        check="channel_eligibility",
                        message=eligibility_message,
                    ))
        return PreflightResult(items=tuple(items))

    # -- publish -----------------------------------------------------------

    def publish(
        self,
        account: ChannelAccount,
        listing: ChannelListing,
        payload: FrozenPayload,
    ) -> ListingPublishResult:
        """发布：把冻结建品载荷原样 ``POST /v2/products``（不重编译、不写库存）。

        成功后做**有界只读回查**（``GET /v2/products/{id}``）收集外部变体 id 与
        审核态；回查不可用/传播中 → 返回 ``platform_status="pending"``（明确
        observed 状态，供 Worker 只读对账），**绝不误报失败、绝不自动重发**。

        分类：明确 4xx/5xx/鉴权 → ``ChannelError``；超时/断线/解析失败/响应丢失
        → ``ParisTransportError``。创建响应无法解析出商品 id → 不确定传输
        ``response_parse_failed``（禁止猜 id）。
        """
        self._guard_identity(account, listing)
        self._require_account_enabled(account)
        if listing.external_listing_id is not None:
            raise _raise_channel(
                kind=ChannelFailureKind.LISTING,
                message=_MSG["already_published"],
                code="already_published",
            )
        self._require_schema(payload, expected=None)
        if payload.payload_schema_version not in {SCHEMA_PUBLISH, SCHEMA_PUBLISH_V2}:
            raise _raise_channel(kind=ChannelFailureKind.LISTING, message=_MSG["unsupported_schema"], code="schema_mismatch")
        doc = self._parse_doc(payload)
        if not isinstance(doc.get("product"), dict) or not isinstance(doc.get("variants"), list) \
                or not doc.get("variants"):
            raise _raise_channel(
                kind=ChannelFailureKind.LISTING,
                message=_MSG["invalid_payload"],
                code="invalid_payload_shape",
            )
        member_skus = self._member_skus(listing)
        product_doc = doc.get("product", {})
        product_seller_sku = product_doc.get("sellerSku")
        diagnostic_skus = (product_seller_sku,) if isinstance(product_seller_sku, str) else ()
        group_configuration_ids = [
            product_doc.get("familyId"), product_doc.get("category"),
        ]
        group_configuration_ids = [
            value for value in group_configuration_ids
            if isinstance(value, str) and value
        ]
        result = self._call(
            lambda: self._public().create_product(doc),
            method="POST",
            path="/v2/products",
            request_headers={"content-type": "application/json"},
            request_body=payload.payload_bytes,
        )
        self._channel_failure(
            result,
            member_skus=member_skus,
            diagnostic_skus=diagnostic_skus,
            group_configuration_ids=group_configuration_ids,
            not_found_allowed=False,
        )
        data = result.data if isinstance(result.data, dict) else {}
        external_listing_id = extract_product_external_id(data)
        if not external_listing_id:
            raise ParisTransportError(
                "response_parse_failed",
                message="create response carries no product id",
                code="missing_product_id",
            )

        # 有界只读回查（从不重写）。写已被渠道接受后，回查的任何失败/不确定都
        # 只降级为 pending（accepted-but-unconfirmed），**绝不误报发布失败**。
        try:
            view, found = self._observe_created(external_listing_id, member_skus=member_skus)
        except (ParisChannelFailure, ParisTransportError):
            view, found = None, False
        if not found:
            return self._safe_result_dto(
                lambda: ListingPublishResult(
                    external_listing_id=external_listing_id,
                    external_variant_ids={},
                    platform_status="pending",
                )
            )
        by_sku = {variant["sku"]: variant for variant in view["variants"] if variant["sku"]}
        external_variant_ids: dict[str, str] = {}
        for member in listing.members:
            variant = by_sku.get(self._effective_seller_sku(member))
            if variant and variant["external_id"]:
                external_variant_ids[member.member_key] = variant["external_id"]
        token = normalize_platform_status(
            approval=view["approval"], channel_status=view["status"]
        )
        # A visible product is not media-ready. Do not let a short-lived or stale
        # upload-temp URL turn create success into an apparently complete listing.
        visible_by_sku = {variant["sku"]: variant for variant in view["variants"] if variant["sku"]}
        missing_media = any(
            (visible_by_sku.get(self._effective_seller_sku(member)) is None
             or visible_by_sku[self._effective_seller_sku(member)]["media_count"] < 2)
            for member in listing.members
        )
        if missing_media and token != "rejected":
            token = "media_pending"
        if not external_variant_ids:
            # 商品可见但成员变体尚未全部传播 → 明确 pending（供只读对账）。
            token = "pending"
        return self._safe_result_dto(
            lambda: ListingPublishResult(
                external_listing_id=external_listing_id,
                external_variant_ids=external_variant_ids,
                platform_status=token,
            )
        )

    def _observe_created(
        self, external_listing_id: str, *, member_skus: Sequence[str]
    ) -> tuple[dict[str, Any], bool]:
        """创建后**有界只读**回查：直到商品可见或尝试耗尽。

        回查期间传输不确定/明确渠道错误不吞掉（传播中的 404 除外，按未就绪继续）；
        尝试耗尽未可见 → ``(None, False)``（调用方返回 pending，不抛失败）。
        """
        attempts = self.policy.observe_attempts
        delays = self.policy.observe_delays
        for index in range(attempts):
            if index > 0:
                delay = delays[index - 1] if index - 1 < len(delays) else 0.0
                if delay > 0:
                    self._sleep(float(delay))
            read_result = self._call(
                lambda: self._public().get_product(external_listing_id),
                method="GET",
                path=f"/v2/products/{external_listing_id}",
            )
            self._channel_failure(
                read_result, member_skus=member_skus, not_found_allowed=True
            )
            if read_result.status_code == 404:
                continue
            if not read_result.ok:
                continue
            view = parse_product_view(read_result.data)
            if view["external_id"] or view["variants"]:
                return view, True
        return {"external_id": external_listing_id, "status": None, "approval": None, "variants": []}, False

    # -- update ------------------------------------------------------------

    def public_review_repair_snapshot(self, account, listing, source_payload):
        from .public_review_repair import snapshot
        return snapshot(self, account, listing, source_payload)

    def public_review_repair_reconcile(self, account, listing, repair_payload):
        from .public_review_repair import reconcile
        return reconcile(self, account, listing, parse_frozen_payload_document(repair_payload))

    def review_repair_snapshot(self, account, listing, source_payload):
        from .review_repair import snapshot
        return snapshot(self, account, listing, source_payload)

    def review_repair_reconcile(self, account, listing, repair_payload):
        """Read-only refresh reconciliation; performs no upload or PATCH."""
        from .review_repair import reconcile
        envelope = parse_frozen_payload_document(repair_payload)
        return reconcile(self, account, listing, envelope)

    def paris_stock_repair_snapshot(self, account, listing):
        from .stock_repair import snapshot
        return snapshot(self, account, listing)

    def public_media_repair_snapshot(self, account, listing):
        from .public_media_repair import snapshot
        return snapshot(self, account, listing)

    def description_update_read(self, account, listing):
        """Read the exact Paris product currently bound to a local listing."""
        self._guard_identity(account, listing)
        self._require_account_enabled(account)
        external_id = listing.external_listing_id
        if not isinstance(external_id, str) or not external_id:
            raise _raise_channel(kind=ChannelFailureKind.LISTING, message=_MSG["missing_external_id"], code="missing_external_id")
        auth = self._call(lambda: self._public().authenticate(), method="POST", path="/v1/auth/apiKey")
        self._channel_failure(auth, member_skus=self._member_skus(listing))
        auth_data = auth.data if isinstance(auth.data, dict) else {}
        seller_id = (auth_data.get("jwtPayload") or {}).get("seller_id") if isinstance(auth_data.get("jwtPayload"), dict) else None
        if not isinstance(seller_id, str) or not seller_id:
            raise _raise_channel(kind=ChannelFailureKind.LISTING, message="Paris seller identity could not be verified", code="description_seller_identity_missing")
        result = self._read_call(lambda: self._public().get_product(external_id), method="GET", path=f"/v2/products/{external_id}")
        self._channel_failure(result, member_skus=self._member_skus(listing), not_found_allowed=True)
        data = result.data
        if (not isinstance(data, dict) or data.get("id") != external_id or data.get("sellerId") != seller_id):
            raise _raise_channel(kind=ChannelFailureKind.LISTING, message="Paris product identity could not be verified", code="description_identity_unresolved")
        actual_variants = data.get("variants")
        by_sku: dict[str, list[dict[str, Any]]] = {}
        if isinstance(actual_variants, list):
            for item in actual_variants:
                if isinstance(item, dict) and isinstance(item.get("skuSeller"), str):
                    by_sku.setdefault(item["skuSeller"], []).append(item)
        identity_matches = bool(listing.members)
        for member in listing.members:
            seller_sku = self._effective_seller_sku(member)
            matches = by_sku.get(seller_sku, [])
            if len(matches) != 1 or not isinstance(member.external_variant_id, str) or matches[0].get("id") != member.external_variant_id:
                identity_matches = False
                break
        if not identity_matches:
            raise _raise_channel(kind=ChannelFailureKind.LISTING, message="Paris product variants do not match the local listing", code="description_variant_mismatch")
        return data

    def paris_content_update_read_public(self, account, listing):
        """Legacy Public-only read retained for existing Public transport plans."""
        product = self.description_update_read(account, listing)
        family = product.get("family")
        family_id = family.get("id") if isinstance(family, dict) else None
        if not isinstance(family_id, str) or not family_id:
            raise _raise_channel(kind=ChannelFailureKind.LISTING, message="Paris family identity could not be verified", code="content_family_missing")
        schemas = {}
        for scope, variant in (("product", False), ("variant", True)):
            attrs = self._get_attribute_items(family_id, variant=variant)
            schemas[scope] = []
            for attr in attrs:
                attribute_id = attr["attribute_id"]
                family_option_ids = list(attr.get("domain") or [])
                options = []
                if attr.get("domain") is not None:
                    if len(family_option_ids) != len(set(family_option_ids)):
                        self._raise_attribute_pagination()
                    all_options = self._get_content_attribute_options(attribute_id)
                    options = self._narrow_content_attribute_options(family_option_ids, all_options)
                value_type = attr.get("value_type")
                free_text = isinstance(value_type, str) and value_type.casefold() in {"string", "text", "textarea", "richtext", "rich_text"}
                editable = bool(not attr.get("read_only") and (free_text or options))
                schemas[scope].append({
                    "id": attribute_id,
                    "name": attr.get("name"),
                    "type": value_type,
                    "editable": editable,
                    "read_only": bool(attr.get("read_only", True)),
                    "options": options,
                    "reason": None if editable else "unsupported_or_incomplete_schema",
                    "max_length": attr.get("value_max_length"),
                })
        return {"product": product, "schema": schemas, "family_id": family_id, "transport": "public"}

    def paris_content_update_read(self, account, listing):
        """Read a bound Public product/schema plus exact complete BFF write context."""
        result = self.paris_content_update_read_public(account, listing)
        from .paris_content_bff import read_context
        bff = read_context(self, account, listing, result["product"])
        return {**result,
                "bff_document": bff["document"], "bff_fingerprint": bff["fingerprint"],
                "transport": "bff"}

    @staticmethod
    def _narrow_content_attribute_options(family_option_ids, all_options):
        option_by_id = {option["id"]: option for option in all_options}
        if len(option_by_id) != len(all_options) or any(option_id not in option_by_id for option_id in family_option_ids):
            ParisV2Adapter._raise_attribute_pagination()
        # Global endpoint provides labels only; family schema remains authoritative.
        return [option_by_id[option_id] for option_id in family_option_ids]

    def _get_content_attribute_options(self, attribute_id: str) -> list[dict[str, str]]:
        """Read every documented option page; truncation or ambiguity blocks editing."""
        options: list[dict[str, str]] = []
        seen: set[str] = set()
        total: int | None = None
        offset = 0
        page_size = 1000
        for _ in range(_MAX_SCHEMA_PAGES):
            result = self._read_call(
                lambda offset=offset: self._public().get_attribute_options(attribute_id, limit=page_size, offset=offset),
                method="GET", path=f"/v2/attributes-options/attribute/{attribute_id}?limit={page_size}&offset={offset}",
            )
            self._channel_failure(result, not_found_allowed=False)
            data = result.data
            paging = data.get("paging") if isinstance(data, dict) else None
            rows = data.get("results") if isinstance(data, dict) else None
            if not isinstance(paging, dict) or not isinstance(rows, list) or len(rows) > page_size:
                self._raise_attribute_pagination()
            page_total, page_limit, page_offset = paging.get("total"), paging.get("limit"), paging.get("offset")
            if (isinstance(page_total, bool) or not isinstance(page_total, int) or page_total < 0
                    or isinstance(page_limit, bool) or page_limit != page_size
                    or isinstance(page_offset, bool) or page_offset != offset
                    or (total is not None and total != page_total)):
                self._raise_attribute_pagination()
            total = page_total
            for option in rows:
                option_id = option.get("id") if isinstance(option, dict) else None
                name = option.get("name") if isinstance(option, dict) else None
                if not isinstance(option_id, str) or not option_id or not isinstance(name, str) or not name.strip() or option_id in seen:
                    self._raise_attribute_pagination()
                seen.add(option_id)
                options.append({"id": option_id, "label": name.strip()})
            offset += 1
            if len(options) > page_size * _MAX_SCHEMA_PAGES:
                self._raise_attribute_pagination()
            if len(options) == total:
                return options
            if len(options) > total or not rows:
                self._raise_attribute_pagination()
        self._raise_attribute_pagination()

    def paris_content_update_verify(self, account, listing, expected_document, expected_snapshot):
        """Read-only Public and BFF full-context comparison after content update."""
        current = self.description_update_read(account, listing)
        observed = self._paris_content_patch_projection(current)
        if isinstance(expected_snapshot, dict) and expected_snapshot.get("public_contract") == "v2":
            for variant in observed["variants"]:
                if "status" in variant:
                    variant["status"] = variant["status"].upper()
        differences = self._paris_content_diff(expected_document, observed)
        review = []
        for variant in current.get("variants", []):
            if not isinstance(variant, dict):
                continue
            present = "rejectionReasons" in variant
            reasons = variant.get("rejectionReasons")
            if present:
                try:
                    reasons = json.loads(json.dumps(reasons, ensure_ascii=False, allow_nan=False))
                except (TypeError, ValueError):
                    reasons = "unavailable"
            review.append({"variant_id": variant.get("id"), "sku_seller": variant.get("skuSeller"),
                           "present": present, "value": reasons if present else None})
        bff_differences = []
        transport = expected_snapshot.get("transport") if isinstance(expected_snapshot, dict) else None
        if transport == "bff":
            from .paris_content_bff import read_context
            bff = read_context(self, account, listing, current)
            expected_bff = expected_snapshot.get("bff_document")
            bff_differences = self._paris_content_diff(expected_bff, bff["document"])
        return {"matches": not differences and not bff_differences,
                "observed": {"difference_paths": differences[:100],
                             "bff_difference_paths": bff_differences[:100],
                             "transport": transport or "public",
                             "fingerprint": hashlib.sha256(json.dumps(observed, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest(),
                             "approval_status": current.get("statusApproval"), "variant_review": review},
                "observed_at": utc_now().isoformat()}

    def paris_content_update_write(self, account, listing, document, expected_bff_fingerprint):
        """Issue exactly one full-context BFF PATCH after fresh BFF fingerprint validation."""
        from .paris_content_bff import patch_once
        return patch_once(self, account, listing, document, expected_bff_fingerprint)

    @staticmethod
    def _paris_content_diff(expected, observed):
        description_id = "5682e0f6-0c29-11ec-a00e-0242ac140002"
        output: list[str] = []

        def visit(left, right, path="$", attribute_id=None):
            if len(output) >= 101:
                return
            if attribute_id == description_id and isinstance(left, str) and isinstance(right, str):
                norm = lambda value: re.sub(r"<br ?/?>", "\n", value.replace("\r\n", "\n").replace("\r", "\n"), flags=re.IGNORECASE)
                if norm(left) != norm(right): output.append(path)
                return
            if isinstance(left, dict) and isinstance(right, dict):
                for key in sorted(set(left) | set(right)):
                    next_path = f"{path}.{key}"
                    if key not in left or key not in right:
                        output.append(next_path)
                    else:
                        next_attribute = attribute_id
                        if key == "value" and isinstance(left.get("id"), str):
                            next_attribute = left["id"]
                        visit(left[key], right[key], next_path, next_attribute)
            elif isinstance(left, list) and isinstance(right, list):
                for index in range(max(len(left), len(right))):
                    next_path = f"{path}[{index}]"
                    if index >= len(left) or index >= len(right): output.append(next_path)
                    else: visit(left[index], right[index], next_path, attribute_id)
            elif left != right:
                output.append(path)

        visit(expected, observed)
        return output

    @staticmethod
    def _paris_content_patch_projection(current):
        if not isinstance(current, dict):
            raise _raise_channel(kind=ChannelFailureKind.LISTING, message="Paris product snapshot is invalid", code="content_snapshot_invalid")
        family, category = current.get("family"), current.get("category")
        family_id = family.get("id") if isinstance(family, dict) else None
        category_id = category.get("id") if isinstance(category, dict) else None
        attrs, variants = current.get("attributes"), current.get("variants")
        if (not all(isinstance(v, str) and v for v in (current.get("name"), current.get("sellerSku"), family_id, category_id))
                or not isinstance(attrs, list) or not isinstance(variants, list)):
            raise _raise_channel(kind=ChannelFailureKind.LISTING, message="Paris product snapshot is incomplete", code="content_snapshot_incomplete")
        product_attrs = []
        for attr in attrs:
            if not isinstance(attr, dict) or not isinstance(attr.get("id"), str) or not isinstance(attr.get("value"), str):
                raise _raise_channel(kind=ChannelFailureKind.LISTING, message="Paris product attributes are invalid", code="content_attribute_invalid")
            value = attr.get("optionId") if isinstance(attr.get("optionId"), str) and attr["optionId"] else attr["value"]
            product_attrs.append({"id": attr["id"], "value": value})
        patch_variants = []
        for variant in variants:
            if not isinstance(variant, dict) or not isinstance(variant.get("skuSeller"), str):
                raise _raise_channel(kind=ChannelFailureKind.LISTING, message="Paris variants are invalid", code="content_variant_invalid")
            variant_attrs, medias = variant.get("attributes"), variant.get("medias")
            if not isinstance(variant_attrs, list) or not isinstance(medias, list):
                raise _raise_channel(kind=ChannelFailureKind.LISTING, message="Paris variant content is incomplete", code="content_variant_incomplete")
            copied_attrs = []
            for attr in variant_attrs:
                if not isinstance(attr, dict) or not isinstance(attr.get("id"), str) or not isinstance(attr.get("value"), str):
                    raise _raise_channel(kind=ChannelFailureKind.LISTING, message="Paris variant attributes are invalid", code="content_variant_attribute_invalid")
                value = attr.get("optionId") if isinstance(attr.get("optionId"), str) and attr["optionId"] else attr["value"]
                copied_attrs.append({"id": attr["id"], "value": value})
            copied_medias = []
            for media in medias:
                if not isinstance(media, dict) or isinstance(media.get("position"), bool) or not isinstance(media.get("position"), int) or not isinstance(media.get("src"), str):
                    raise _raise_channel(kind=ChannelFailureKind.LISTING, message="Paris variant media is invalid", code="content_media_invalid")
                item = {"position": media["position"], "src": media["src"]}
                if "name" in media:
                    if not isinstance(media["name"], str):
                        raise _raise_channel(kind=ChannelFailureKind.LISTING, message="Paris media name is invalid", code="content_media_invalid")
                    item["name"] = media["name"]
                copied_medias.append(item)
            item = {"skuSeller": variant["skuSeller"], "attributes": copied_attrs, "medias": copied_medias}
            status = variant.get("status")
            if status is not None:
                normalized_status = _PARIS_CONTENT_STATUSES.get(status.casefold()) if isinstance(status, str) else None
                if normalized_status is None:
                    raise _raise_channel(kind=ChannelFailureKind.LISTING, message="Paris variant status is invalid", code="content_variant_status_invalid")
                item["status"] = normalized_status
            patch_variants.append(item)
        return {"product": {"name": current["name"], "sellerSku": current["sellerSku"], "familyId": family_id,
                             "attributes": product_attrs, "category": category_id}, "variants": patch_variants}

    def description_update_write(self, account, listing, document, expected_fingerprint):
        """Issue exactly one Public API full-context PATCH for a claimed description row."""
        live = self.description_update_read(account, listing)
        fingerprint = hashlib.sha256(json.dumps(live, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()
        if fingerprint != expected_fingerprint:
            raise _raise_channel(kind=ChannelFailureKind.LISTING, message="Paris product changed after preview", code="description_snapshot_stale")
        if not isinstance(document, dict) or not isinstance(document.get("product"), dict) or not isinstance(document.get("variants"), list):
            raise _raise_channel(kind=ChannelFailureKind.LISTING, message=_MSG["invalid_payload"], code="invalid_payload_shape")
        external_id = listing.external_listing_id
        result = self._call(lambda: self._public().update_product(external_id, document), method="PATCH",
                            path=f"/v2/products/{external_id}", request_headers={"content-type": "application/json"},
                            request_body=json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode())
        self._channel_failure(result, member_skus=self._member_skus(listing), not_found_allowed=False)
        return {"accepted": True, "before_fingerprint": fingerprint}

    def description_update_verify(self, account, listing, expected_description, expected_snapshot):
        """Read-only exact verification of description and every other returned fact."""
        current = self.description_update_read(account, listing)

        def comparable(value):
            if not isinstance(value, dict):
                return None
            result = json.loads(json.dumps(value, ensure_ascii=False))
            attrs = result.get("attributes")
            if not isinstance(attrs, list):
                return None
            matches = [item for item in attrs if isinstance(item, dict) and item.get("id") == "5682e0f6-0c29-11ec-a00e-0242ac140002"]
            if len(matches) != 1:
                return None
            description = matches[0].get("value")
            matches[0]["value"] = "<description>"
            for variant in result.get("variants", []):
                if isinstance(variant, dict):
                    # This server-returned review metadata is absent from the documented
                    # GET/PATCH product contract and is never part of the writable DTO.
                    variant.pop("rejectionReasons", None)
            return result, description

        def rejection_projection(value):
            if not isinstance(value, dict) or not isinstance(value.get("variants"), list):
                return None
            projection = []
            for variant in value["variants"]:
                if not isinstance(variant, dict):
                    continue
                present = "rejectionReasons" in variant
                reasons = variant.get("rejectionReasons")
                # The API response is JSON; copying through JSON makes this diagnostic
                # safe to persist in the existing plan/audit store.
                if present:
                    reasons = json.loads(json.dumps(reasons, ensure_ascii=False, allow_nan=False))
                projection.append({
                    "variant_id": variant.get("id"),
                    "sku_seller": variant.get("skuSeller"),
                    "present": present,
                    "value": reasons if present else None,
                })
            return projection

        def changed_paths(left, right, path="$", limit=100):
            """Return changed JSON paths only; never include remote field values."""
            output: list[str] = []

            def visit(old, new, current_path):
                if len(output) >= limit:
                    return
                if isinstance(old, dict) and isinstance(new, dict):
                    for key in sorted(set(old) | set(new)):
                        child = f"{current_path}.{key}"
                        if key not in old or key not in new:
                            output.append(child)
                        else:
                            visit(old[key], new[key], child)
                        if len(output) >= limit:
                            return
                elif isinstance(old, list) and isinstance(new, list):
                    if len(old) != len(new):
                        output.append(f"{current_path}.length")
                    for index in range(min(len(old), len(new))):
                        visit(old[index], new[index], f"{current_path}[{index}]")
                        if len(output) >= limit:
                            return
                elif old != new:
                    output.append(current_path)

            visit(left, right, path)
            truncated = len(output) >= limit
            return output, truncated

        expected = comparable(expected_snapshot)
        actual = comparable(current)
        same_other_facts = expected is not None and actual is not None and expected[0] == actual[0]
        normalize_breaks = lambda value: re.sub(
            r"<br ?/?>", "\n", value.replace("\r\n", "\n").replace("\r", "\n"), flags=re.IGNORECASE
        ) if isinstance(value, str) else None
        description_matches = (actual is not None and isinstance(actual[1], str)
                               and isinstance(expected_description, str)
                               and normalize_breaks(actual[1]) == normalize_breaks(expected_description))
        rejection_reasons_actual = rejection_projection(current)
        rejection_reasons_changed = rejection_projection(expected_snapshot) != rejection_reasons_actual
        if expected is None or actual is None:
            paths, paths_truncated = ["$"], False
        else:
            paths, paths_truncated = changed_paths(expected[0], actual[0])
        return {"matches": bool(same_other_facts and description_matches), "observed": {
            "product_id": current.get("id"), "description_matches": bool(description_matches),
            "other_facts_match": bool(same_other_facts),
            "description_actual": actual[1] if actual is not None and isinstance(actual[1], str) else None,
            "non_description_changed_paths": paths,
            "non_description_changed_paths_truncated": paths_truncated,
            "rejection_reasons_actual": rejection_reasons_actual,
            "rejection_reasons_changed": rejection_reasons_changed,
            "fingerprint": hashlib.sha256(json.dumps(current, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()}}

    def update(
        self,
        account: ChannelAccount,
        listing: ChannelListing,
        payload: FrozenPayload,
    ) -> ListingUpdateResult:
        """更新：按 schema 发送冻结载荷（Public PATCH 或 BFF full-context PATCH）。

        - ``paris.update.v1`` → ``PATCH /v2/products/{id}``（内容/价格）。
        - ``paris.bff_patch.v1`` → ``PATCH /api/products/{id}``（补图/修图链）：
          默认要求 full-context（覆盖全部现存变体并携带既有 id，防整组替换删除
          变体），且一次只允许一个 SKU 的媒体变更（串行安全路径）；违背默认拒绝
          （fail-closed，受控实验可显式放宽策略）。
        - 写后被接受但只读回查未确认（如补图被静默丢弃/传播延迟）→ 返回
          ``platform_status="pending"``（明确 pending/observed，不伪报成功、
          不自动重发）；明确 4xx/5xx/鉴权 → ``ChannelError``；传输不确定 →
          ``ParisTransportError``。
        """
        self._guard_identity(account, listing)
        self._require_account_enabled(account)
        external_id = listing.external_listing_id
        if not external_id:
            raise _raise_channel(
                kind=ChannelFailureKind.LISTING,
                message=_MSG["missing_external_id"],
                code="missing_external_id",
            )
        self._require_schema(payload, expected=None)
        schema = payload.payload_schema_version
        doc = self._parse_doc(payload)
        member_skus = self._member_skus(listing)

        if schema in ("paris.public_media_repair.v1", "paris.public_media_recovery.v1", "paris.public_media_validation_recovery.v1"):
            from .public_media_repair import update
            return update(self, account, listing, doc)
        if schema == "paris.derived_media_replace.v1":
            from .derived_media import update
            return update(self, account, listing, doc)
        if schema == "paris.stock_repair.v1":
            from .stock_repair import update
            return update(self, account, listing, doc)
        if schema == "paris.public_review_resubmit.v1":
            from .public_review_repair import update
            return update(self, account, listing, doc)
        if schema == "paris.review_resubmit.v1":
            from .review_repair import update
            return update(self, account, listing, doc)
        if schema == SCHEMA_BFF_PATCH:
            return self._update_bff(account, listing, external_id, doc, payload, member_skus)
        # SCHEMA_PUBLIC_UPDATE（SCHEMA_PUBLISH 不允许走 update）
        if schema in {SCHEMA_PUBLISH, SCHEMA_PUBLISH_V2}:
            raise _raise_channel(
                kind=ChannelFailureKind.LISTING,
                message=_MSG["unsupported_schema"],
                code="schema_mismatch",
            )
        if not isinstance(doc.get("product"), dict) and not doc.get("variants") and not doc.get("prices"):
            raise _raise_channel(
                kind=ChannelFailureKind.LISTING,
                message=_MSG["invalid_payload"],
                code="invalid_payload_shape",
            )
        result = self._call(
            lambda: self._public().update_product(external_id, doc),
            method="PATCH",
            path=f"/v2/products/{external_id}",
            request_headers={"content-type": "application/json"},
            request_body=payload.payload_bytes,
        )
        self._channel_failure(result, member_skus=member_skus, not_found_allowed=False)
        token = self._status_after_update(external_id, member_skus=member_skus)
        return self._safe_result_dto(
            lambda: ListingUpdateResult(
                external_listing_id=external_id,
                platform_status=token,
            )
        )

    def _update_bff(
        self,
        account: ChannelAccount,
        listing: ChannelListing,
        external_id: str,
        doc: dict[str, Any],
        payload: FrozenPayload,
        member_skus: Sequence[str],
    ) -> ListingUpdateResult:
        bff = self.session.bff
        if bff is None:
            raise _raise_channel(
                kind=ChannelFailureKind.LISTING,
                message=_MSG["bff_capability_missing"],
                code="bff_capability_missing",
            )
        # 读回现存商品（full-context 前置事实；404 → 外部 listing 已不存在）
        live_result = self._call(
            lambda: self._public().get_product(external_id),
            method="GET",
            path=f"/v2/products/{external_id}",
        )
        self._channel_failure(live_result, member_skus=member_skus, not_found_allowed=True)
        if live_result.status_code == 404:
            raise _raise_channel(
                kind=ChannelFailureKind.LISTING,
                message=_MSG["external_not_found"],
                code="external_not_found",
            )
        live_data = live_result.data if isinstance(live_result.data, dict) else {}
        live_raw_variants = _raw_variants(live_data)
        doc_variants = doc.get("variants")
        if not isinstance(doc_variants, list) or not doc_variants:
            raise _raise_channel(
                kind=ChannelFailureKind.LISTING,
                message=_MSG["partial_context"],
                code="missing_variants",
            )
        if self.policy.strict_full_context:
            self._validate_full_context(doc_variants, live_raw_variants)
        changed_skus = self._media_changed_skus(doc_variants, live_raw_variants)
        if len(changed_skus) > 1 and not self.policy.allow_multi_sku_media:
            raise _raise_channel(
                kind=ChannelFailureKind.LISTING,
                message=_MSG["multi_sku_media"],
                code="multi_sku_media_patch",
            )
        patch_result = self._call(
            lambda: bff.patch_product(external_id, doc),
            method="PATCH",
            path=f"/api/products/{external_id}",
            request_headers={"content-type": "application/json"},
            request_body=payload.payload_bytes,
        )
        self._channel_failure(patch_result, member_skus=member_skus, not_found_allowed=False)

        # 写后只读收敛校验（补图静默丢弃/传播延迟 → pending）
        expected_by_sku: dict[str, list[dict[str, Any]]] = {}
        for index, variant in enumerate(doc_variants):
            medias = variant.get("medias")
            if isinstance(medias, list) and medias:
                expected_by_sku.setdefault(
                    media_variant_sku(variant) or str(index), medias
                )
        converged, view = self._verify_after_update(external_id, expected_by_sku, changed_skus)
        if converged:
            token = normalize_platform_status(
                approval=view.get("approval"), channel_status=view.get("status")
            )
        else:
            token = "pending"
        return self._safe_result_dto(
            lambda: ListingUpdateResult(
                external_listing_id=external_id,
                platform_status=token,
            )
        )

    @staticmethod
    def _validate_full_context(
        doc_variants: Sequence[dict[str, Any]], live_variants: Sequence[dict[str, Any]]
    ) -> None:
        """full-context 校验（fail-closed）：doc 必须覆盖全部现存变体并携带同 id。

        现存变体（按 sku）未出现在 doc、或 doc 携带了不同 id → 拒绝（防整组替换
        误删/重排）。doc 新增变体允许（其余现存全部在 doc 中）。
        """
        live_by_sku = {media_variant_sku(v): v for v in live_variants if media_variant_sku(v)}
        doc_by_sku = {media_variant_sku(v): v for v in doc_variants if media_variant_sku(v)}
        for sku, live in live_by_sku.items():
            doc_variant = doc_by_sku.get(sku)
            if doc_variant is None:
                raise _raise_channel(
                    kind=ChannelFailureKind.LISTING,
                    message=_MSG["partial_context"],
                    code="partial_context_missing_sku",
                )
            live_id = live.get("id")
            doc_id = doc_variant.get("id")
            if live_id and doc_id and str(live_id) != str(doc_id):
                raise _raise_channel(
                    kind=ChannelFailureKind.LISTING,
                    message=_MSG["partial_context"],
                    code="partial_context_id_mismatch",
                )
            if live_id and not doc_id:
                raise _raise_channel(
                    kind=ChannelFailureKind.LISTING,
                    message=_MSG["missing_variant_id"],
                    code="missing_variant_id",
                )

    @staticmethod
    def _media_changed_skus(
        doc_variants: Sequence[dict[str, Any]], live_variants: Sequence[dict[str, Any]]
    ) -> list[str]:
        """doc 与现存变体媒体不同的 SKU 列表（稳定排序；仅双方都存在的 SKU）。"""
        live_by_sku = {media_variant_sku(v): v for v in live_variants if media_variant_sku(v)}
        changed: list[str] = []
        for doc_variant in doc_variants:
            sku = media_variant_sku(doc_variant)
            live = live_by_sku.get(sku)
            if not sku or live is None:
                continue
            if media_differ(doc_variant.get("medias") or [], live.get("medias") or []):
                changed.append(sku)
        return sorted(changed)

    def _status_after_update(
        self, external_id: str, *, member_skus: Sequence[str]
    ) -> str:
        """写后只读回查商品状态 token；回查不可用 → ``pending``（不抛失败）。"""
        try:
            read_result = self._call(
                lambda: self._public().get_product(external_id),
                method="GET",
                path=f"/v2/products/{external_id}",
            )
            self._channel_failure(
                read_result, member_skus=member_skus, not_found_allowed=True
            )
            if read_result.status_code != 404 and read_result.ok:
                view = parse_product_view(read_result.data)
                return normalize_platform_status(
                    approval=view["approval"], channel_status=view["status"]
                )
        except (ParisChannelFailure, ParisTransportError):
            pass  # 写已被接受；回查失败只降级为 pending（accepted-but-unconfirmed）
        return "pending"

    def _verify_after_update(
        self,
        external_id: str,
        expected_by_sku: Mapping[str, list[dict[str, Any]]],
        changed_skus: Sequence[str],
    ) -> tuple[bool, dict[str, Any]]:
        """有界只读收敛校验（媒体按 position 集合收敛，src 相等**不是**判据）。

        校验对象是公共读回的**原始**商品数据（含 medias）；任何读回失败/不确定
        只导致「未确认」（返回 False），不抛错——写已被渠道接受。
        """
        target_skus = [sku for sku in changed_skus if sku in expected_by_sku]
        if not target_skus:
            return True, {"status": None, "approval": None, "variants": []}
        attempts = self.policy.observe_attempts
        delays = self.policy.observe_delays
        empty_view: dict[str, Any] = {"status": None, "approval": None, "variants": []}
        for index in range(attempts):
            if index > 0:
                delay = delays[index - 1] if index - 1 < len(delays) else 0.0
                if delay > 0:
                    self._sleep(float(delay))
            try:
                read_result = self._call(
                    lambda: self._public().get_product(external_id),
                    method="GET",
                    path=f"/v2/products/{external_id}",
                )
                self._channel_failure(read_result, not_found_allowed=True)
            except (ParisChannelFailure, ParisTransportError):
                return False, empty_view
            if read_result.status_code == 404 or not read_result.ok:
                return False, empty_view
            raw_data = read_result.data if isinstance(read_result.data, dict) else {}
            view = parse_product_view(raw_data)
            all_converged = True
            for sku in target_skus:
                check = verify_sku_medias(sku, expected_by_sku[sku], raw_data)
                if not check.get("converged"):
                    all_converged = False
                    break
            if all_converged:
                return True, view
        return False, empty_view

    # -- sync_status / read_listing ----------------------------------------

    def sync_status(
        self, account: ChannelAccount, listing: ChannelListing
    ) -> ListingStatusResult:
        """状态只读查询（Worker 对账；不修改渠道与本地）。

        - 商品外部不存在（404）→ ``found=False``（触发重发布决策入口，不抛错）。
        - 明确 4xx/5xx/鉴权/限流 → ``ChannelError``；传输不确定 →
          ``ParisTransportError``。
        - 库存/审核传播态只进观测值（``stock_visible`` 等），**不误报失败**。
        """
        return self._observe_listing(account, listing, detail=False)

    def read_inventory_quantity(self, account, listing, internal_sku):
        """只读精确变体库存；尚未开放平台库存写入。

        官方 OpenAPI 1.0.11 的 ``GET /v2/stock`` 支持按 Marketplace 变体 SKU
        精确过滤，并要求分页参数。先复用身份核验读取，再完整读取该 SKU 的
        分页结果；多仓重复行或响应不完整时不猜测、不汇总。OpenAPI 中另列的
        ``GET /v2/stock/sku/{skuParent}`` 已标为 ``Deprecado``，此处不使用。
        """
        import re
        now = utc_now()
        external = getattr(listing, "external_listing_id", None)
        members = [m for m in listing.members if m.internal_sku == internal_sku]
        def unavailable(reason, status="error", quantity=None):
            return InventoryChannelRead(status, quantity, external, None, now, reason)
        if listing.channel_account_key != account.channel_account_key or len(members) != 1:
            return unavailable("inventory_mapping_unavailable", "blocked")
        self._require_account_enabled(account)
        if not isinstance(external, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}", external):
            return unavailable("inventory_mapping_unavailable", "blocked")
        # The identity read authenticates the seller and confirms the product
        # ID plus every local member's external variant ID/seller SKU.
        product = self.description_update_read(account, listing)
        external_variant_id = getattr(members[0], "external_variant_id", None)
        variants = product.get("variants") if isinstance(product, dict) else None
        variant_rows = [row for row in variants if isinstance(row, dict)
                        and row.get("id") == external_variant_id] if isinstance(variants, list) else []
        if len(variant_rows) != 1:
            return unavailable("inventory_mapping_unavailable", "blocked")
        marketplace_sku = variant_rows[0].get("sku")
        if not isinstance(marketplace_sku, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}", marketplace_sku):
            return unavailable("inventory_mapping_unavailable", "blocked")
        try:
            quantity = self._read_exact_stock_quantity(marketplace_sku, self._effective_seller_sku(members[0]))
        except ParisChannelFailure as exc:
            if exc.code != "inventory_quantity_unavailable":
                raise
            return unavailable("inventory_quantity_unavailable")
        if quantity is None:
            return unavailable("inventory_quantity_unavailable")
        return unavailable("inventory_sync_unsupported", "unsupported", quantity)

    def _read_exact_stock_quantity(self, marketplace_sku: str, member_sku: str) -> int | None:
        """Current documented stock GET; exact SKU and complete, stable pagination only."""
        import math
        limit = 25
        offset = 0
        total: int | None = None
        entries: list[dict[str, Any]] = []
        complete = False

        def exact_integer(value: Any) -> int | None:
            if type(value) is int:
                return value
            if type(value) is float and math.isfinite(value) and value.is_integer():
                return int(value)
            return None

        for _ in range(20):
            params = {"sku": marketplace_sku, "limit": str(limit), "offset": str(offset)}
            result = self._call(
                lambda: self._public().get_stock(params), method="GET", path="/v2/stock",
            )
            self._channel_failure(
                result, member_skus=(member_sku,),
                not_found_allowed=True,
            )
            if result.status_code == 404:
                return None
            if not result.ok:
                raise _raise_channel(kind=ChannelFailureKind.LISTING, message="Exact stock response is incomplete or ambiguous", code="inventory_quantity_unavailable")
            data = result.data
            page = data.get("skus") if isinstance(data, dict) else None
            paging = data.get("pagging") if isinstance(data, dict) else None
            page_total = exact_integer(paging.get("quantity")) if isinstance(paging, dict) else None
            page_limit = exact_integer(paging.get("limit")) if isinstance(paging, dict) else None
            page_offset = exact_integer(paging.get("offset")) if isinstance(paging, dict) else None
            if (not isinstance(page, list) or page_total is None or page_limit is None
                    or page_offset is None or page_limit != limit or page_offset != offset
                    or page_total < 0 or len(page) > limit):
                raise _raise_channel(kind=ChannelFailureKind.LISTING, message="Exact stock response is incomplete or ambiguous", code="inventory_quantity_unavailable")
            if total is None:
                total = page_total
            elif total != page_total:
                raise _raise_channel(kind=ChannelFailureKind.LISTING, message="Exact stock response is incomplete or ambiguous", code="inventory_quantity_unavailable")
            if offset + len(page) > total:
                raise _raise_channel(kind=ChannelFailureKind.LISTING, message="Exact stock response is incomplete or ambiguous", code="inventory_quantity_unavailable")
            if any(not isinstance(row, dict) or not isinstance(row.get("sku"), str)
                   or row.get("sku") != marketplace_sku for row in page):
                raise _raise_channel(kind=ChannelFailureKind.LISTING, message="Exact stock response is incomplete or ambiguous", code="inventory_quantity_unavailable")
            entries.extend(page)
            offset += len(page)
            if offset == total:
                complete = True
                break
            if not page:
                raise _raise_channel(kind=ChannelFailureKind.LISTING, message="Exact stock response is incomplete or ambiguous", code="inventory_quantity_unavailable")
        if not complete or total is None or len(entries) != total:
            raise _raise_channel(kind=ChannelFailureKind.LISTING, message="Exact stock response is incomplete or ambiguous", code="inventory_quantity_unavailable")
        if not entries:
            return None
        matches = [entry for entry in entries if entry.get("sku") == marketplace_sku]
        quantity = exact_integer(matches[0].get("quantity")) if len(matches) == 1 else None
        if quantity is None or quantity < 0:
            raise _raise_channel(kind=ChannelFailureKind.LISTING, message="Exact stock response is incomplete or ambiguous", code="inventory_quantity_unavailable")
        return quantity

    def read_listing(
        self, account: ChannelAccount, listing: ChannelListing
    ) -> ListingStatusResult:
        """Listing 只读查询（渠道状态页每次进入执行一次；失败不伪装实时）。

        比 ``sync_status`` 多返回变体/媒体观测明细。商品读取失败仍按统一失败分类；
        附加库存探针的明确渠道错误单独报告为 unavailable，不覆盖商品审核状态。
        """
        return self._observe_listing(account, listing, detail=True)

    def search_products_by_seller_sku(self, seller_sku: str) -> Mapping[str, Any]:
        return self.search_products_by_seller_skus((seller_sku,))[seller_sku]

    def search_products_by_seller_skus(self, seller_skus: Sequence[str]) -> Mapping[str, Any]:
        """Scan once per account. REF_ID misses variant-only SKUs. Offset is a page index."""
        if not isinstance(seller_skus, (list, tuple)) or any(
            not isinstance(s, str) or not s.strip() or len(s) > 128 for s in seller_skus
        ):
            raise InvalidArgumentError("seller SKU is invalid")
        matches: dict[str, list[dict[str, Any]]] = {s: [] for s in seller_skus}
        if not matches:
            return {}
        seen: set[str] = set()
        total = None
        complete = False
        limit = 100
        for page in range(20):
            params = {"limit": str(limit), "offset": str(page)}
            result = self._call(lambda: self._public().search_products(params), method="GET", path="/v2/products/search")
            if not result.success:
                self._channel_failure(result)
            body = result.data
            if not isinstance(body, Mapping):
                break
            rows = body.get("results")
            count, offset, size = body.get("total"), body.get("offset"), body.get("limit")
            if (not isinstance(rows, list) or any(type(n) is not int for n in (count, offset, size))
                    or count < 0 or offset != page or size <= 0 or size > limit
                    or (total is not None and (total != count or size != limit))
                    or len(rows) != min(size, count - len(seen))):
                break
            total, limit = count, size
            for row in rows:
                if not isinstance(row, Mapping):
                    break
                identity, variants = row.get("id"), row.get("variants")
                if (not isinstance(identity, str) or not identity or identity in seen
                        or not isinstance(variants, list) or any(not isinstance(v, Mapping) for v in variants)):
                    break
                seen.add(identity)
                parent = row.get("sellerSku")
                groups: dict[str, list[dict[str, Any]]] = {}
                if isinstance(parent, str) and parent in matches:
                    groups[parent] = []
                for variant in variants:
                    sku = variant.get("skuSeller")
                    if isinstance(sku, str) and sku in matches:
                        groups.setdefault(sku, []).append({
                            key: variant[key] for key in ("id", "sku", "skuSeller", "status", "statusApproval", "rejectionReasons")
                            if key in variant and isinstance(variant[key], (str, int, type(None)))
                        })
                for sku, selected in groups.items():
                    matches[sku].append({
                        key: row[key] for key in ("id", "sellerSku", "name", "status", "statusApproval")
                        if key in row and isinstance(row[key], (str, int, type(None)))
                    } | {"matched_parent_sku": parent == sku, "matched_variants": selected})
            else:
                if len(seen) == total:
                    complete = True
                    break
                continue
            break  # malformed row or repeated page
        return {sku: {"seller_sku": sku, "products": items[:20],
                      "matches_truncated": len(items) > 20, "query_complete": complete}
                for sku, items in matches.items()}

    def _observe_listing(
        self, account: ChannelAccount, listing: ChannelListing, *, detail: bool
    ) -> ListingStatusResult:
        self._guard_identity(account, listing)
        external_id = listing.external_listing_id
        if not external_id:
            raise _raise_channel(
                kind=ChannelFailureKind.LISTING,
                message=_MSG["missing_external_id"],
                code="missing_external_id",
            )
        member_skus = self._member_skus(listing)
        read_result = self._call(
            lambda: self._public().get_product(external_id),
            method="GET",
            path=f"/v2/products/{external_id}",
        )
        self._channel_failure(read_result, member_skus=member_skus, not_found_allowed=True)
        if read_result.status_code == 404:
            return ListingStatusResult(
                found=False,
                external_listing_id=external_id,
                observed_at=utc_now(),
                values={},
            )
        view = parse_product_view(read_result.data)
        values: dict[str, Any] = {}
        status = normalize_platform_status(
            approval=view["approval"], channel_status=view["status"]
        )
        values["channel_status"] = status
        observed_channels = view.get("channels")
        if isinstance(observed_channels, list) and observed_channels:
            channel_ids = [item["id"] for item in observed_channels if isinstance(item, Mapping) and item.get("id")]
            channel_names = [item["name"] for item in observed_channels if isinstance(item, Mapping) and item.get("name")]
            if channel_ids:
                values["paris_channel_ids"] = ", ".join(channel_ids)
            if channel_names:
                values["paris_channel_names"] = ", ".join(channel_names)
        variants = view["variants"]
        values["variants"] = len(variants)
        approvals = [variant["approval"] for variant in variants]
        values["variant_approval"] = worst_approval(approvals) if approvals else "unknown"
        visible = sum(
            1 for variant in variants
            if (variant["status"] or "").lower() == "enabled"
            or (variant["approval"] or "").lower() == "approved"
        )
        locked = sum(
            1 for variant in variants if (variant["status"] or "").lower() == "locked"
        )
        values["visible_variants"] = visible
        values["locked_variants"] = locked
        if detail:
            values["media_slots"] = sum(variant["media_count"] for variant in variants)
            self._project_paris_detail_values(values, view)
        # 逐 SKU 库存可见性（只读观测；传播中/不存在 → 不可见，不是失败）
        stock_visible, stock_visible_skus, stock_units, stock_error_code = self._observe_stock(
            listing, view, tolerate_failures=detail
        )
        values["stock_skus"] = len(listing.members)
        values["stock_visible_skus"] = stock_visible_skus
        values["stock_visible"] = "true" if stock_visible else "false"
        if stock_error_code is None:
            values["stock_query_status"] = "succeeded" if stock_visible else "unavailable"
            values["stock_units"] = stock_units
        else:
            values["stock_query_status"] = "unavailable"
            values["stock_query_error_code"] = stock_error_code
        if detail and stock_visible:
            for index, variant in enumerate(variants[:100]):
                quantity = variant.get("observed_stock")
                if type(quantity) is int:
                    values[f"paris.variant.{index}.stock"] = quantity
        return ListingStatusResult(
            found=True,
            external_listing_id=external_id,
            observed_at=utc_now(),
            values=values,
        )

    @staticmethod
    def _project_paris_detail_values(values: dict[str, Any], view: Mapping[str, Any]) -> None:
        """把 Paris 商品读回投影为可持久化的 flat scalar snapshot keys。"""
        product = (
            ("external_id", view.get("external_id")),
            ("name", view.get("name")),
            ("seller_sku", view.get("seller_sku")),
            ("status", view.get("status")),
            ("approval", view.get("approval")),
            ("family_name", (view.get("family") or {}).get("name")),
            ("category_id", (view.get("category") or {}).get("id")),
            ("category_name", (view.get("category") or {}).get("name")),
        )
        for key, value in product:
            if isinstance(value, str) and value.strip():
                values[f"paris.product.{key}"] = value.strip()

        product_images = view.get("images") if isinstance(view.get("images"), list) else []
        values["paris.product.image_count"] = len(product_images)
        image_source = view.get("image_source")
        if isinstance(image_source, str):
            values["paris.product.image_source"] = image_source
        for index, url in enumerate(product_images[:20]):
            if isinstance(url, str) and url.strip():
                values[f"paris.product.image.{index}.url"] = url.strip()
        if len(product_images) > 20:
            values["paris.product.images_truncated"] = 1

        channels = view.get("channels") if isinstance(view.get("channels"), list) else []
        values["paris.channel.count"] = len(channels)
        if len(channels) > 20:
            values["paris.channel.truncated"] = 1
        for index, channel in enumerate(channels[:20]):
            if not isinstance(channel, Mapping):
                continue
            for field in ("id", "name", "url"):
                value = channel.get(field)
                if isinstance(value, str) and value.strip():
                    values[f"paris.channel.{index}.{field}"] = value.strip()

        product_reasons = view.get("rejection_reasons") if isinstance(view.get("rejection_reasons"), list) else []
        values["paris.product.rejection_count"] = len(product_reasons)
        if len(product_reasons) > 20:
            values["paris.product.rejections_truncated"] = 1
        for index, reason in enumerate(product_reasons[:20]):
            if not isinstance(reason, Mapping):
                continue
            for field in ("code", "message"):
                value = reason.get(field)
                if isinstance(value, str) and value.strip():
                    values[f"paris.product.rejection.{index}.{field}"] = value.strip()

        variants = view.get("variants") if isinstance(view.get("variants"), list) else []
        values["paris.variant.count"] = len(variants)
        if len(variants) > 100:
            values["paris.variant.truncated"] = 1
        for index, variant in enumerate(variants[:100]):
            if not isinstance(variant, Mapping):
                continue
            prefix = f"paris.variant.{index}"
            for field in (
                "external_id", "name", "official_sku", "seller_sku", "status",
                "approval", "color", "size",
            ):
                value = variant.get(field)
                if isinstance(value, str) and value.strip():
                    values[f"{prefix}.{field}"] = value.strip()
            prices = variant.get("prices") if isinstance(variant.get("prices"), list) else []
            values[f"{prefix}.price_count"] = len(prices)
            for price_index, price in enumerate(prices[:20]):
                for key, value in price.items():
                    if type(value) is int or (isinstance(value, str) and value):
                        values[f"{prefix}.price.{price_index}.{key}"] = value
            images = variant.get("images") if isinstance(variant.get("images"), list) else []
            values[f"{prefix}.image_count"] = len(images)
            for image_index, url in enumerate(images[:20]):
                if isinstance(url, str) and url.strip():
                    values[f"{prefix}.image.{image_index}.url"] = url.strip()
            if len(images) > 20:
                values[f"{prefix}.images_truncated"] = 1
            reasons = variant.get("rejection_reasons") if isinstance(variant.get("rejection_reasons"), list) else []
            values[f"{prefix}.rejection_count"] = len(reasons)
            if len(reasons) > 20:
                values[f"{prefix}.rejections_truncated"] = 1
            for reason_index, reason in enumerate(reasons[:20]):
                if not isinstance(reason, Mapping):
                    continue
                for field in ("code", "message", "variant_sku"):
                    value = reason.get(field)
                    if isinstance(value, str) and value.strip():
                        values[f"{prefix}.rejection.{reason_index}.{field}"] = value.strip()

    def _observe_stock(
        self, listing: ChannelListing, view: Mapping[str, Any], *, tolerate_failures: bool = False
    ) -> tuple[bool, int, int, str | None]:
        """Observe exact Marketplace SKUs through current GET /v2/stock, never the deprecated path."""
        if not self.policy.stock_observe:
            return False, 0, 0, None
        visible_skus = 0
        total_units = 0
        variants = view.get("variants", ())
        used = set()
        for member in listing.members:
            seller_sku = self._effective_seller_sku(member)
            matches = [row for row in variants if row.get("seller_sku") == seller_sku
                       and (member.external_variant_id is None or row.get("external_id") == member.external_variant_id)]
            if len(matches) != 1:
                return False, visible_skus, 0, "inventory_mapping_unavailable"
            variant = matches[0]
            marketplace_sku = variant.get("official_sku")
            if (not isinstance(marketplace_sku, str) or not marketplace_sku
                    or marketplace_sku in used):
                return False, visible_skus, 0, "inventory_mapping_unavailable"
            used.add(marketplace_sku)
            try:
                quantity = self._read_exact_stock_quantity(marketplace_sku, seller_sku)
            except ParisChannelFailure as exc:
                if not tolerate_failures:
                    raise
                return False, visible_skus, 0, exc.code or "stock_query_failed"
            if quantity is not None:
                visible_skus += 1
                total_units += quantity
                variant["observed_stock"] = quantity
        return visible_skus == len(listing.members), visible_skus, total_units, None
