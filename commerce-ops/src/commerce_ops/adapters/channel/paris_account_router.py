"""多 Paris Channel Account 生产 Adapter 路由（S7-01m；V2 12.1/13.5）。

定位：实现平台 ``ChannelAdapter`` 冻结 Port 的**全部 8 个方法面**，并让每次调用
**只按该次请求携带的 ``ChannelAccount``**（其 ``credential_ref`` 与**非敏感**
``config_profile``）解析 ``public_base_url`` 与可选 ``bff_base_url``，经既有
``build_paris_session`` → ``paris_ops.adapters.v2.ParisV2Adapter`` →
``ParisV2AdapterBridge`` 构造**独立 ParisSession/Bridge** 后执行。本模块消除
「单一固定 session 只能服务一个账号」的缺口：Worker 等组合点可把一个
``ParisAccountRouter`` 实例注册为 ``Channel.PARIS`` 的 Adapter，同一实例即可
服务任意多个 Paris 账号，账号之间零串用。

每次方法调用的执行链（全部发生在方法调用内部；构造 router **零凭证 IO、零网络**）：

1. **账号门禁（fail-closed，任何凭证/网络 IO 之前）**：拒绝非 Paris 渠道账号、
   本地禁用账号、缺 ``credential_ref``、缺/非法 HTTPS ``public_base_url``、
   配置出现敏感命名键、账号形态不可用（config 非 Mapping / 键非字符串等）。
2. **归属漂移门禁**：携带 ``ListingPlan``/``ChannelListing`` 的方法，其
   ``channel``/``channel_account_key`` 必须与该次请求账号一致；漂移拒绝
   （零 session 构造）。
3. **逐次解析与构造**：从该次账号 ``config_profile`` 读取 ``public_base_url``
   （必填，HTTPS）与 ``bff_base_url``（可选；提供时必须为合法 HTTPS），调用
   ``session_builder``（默认 = 既有 ``build_paris_session``，经 resolver 按该次
   ``credential_ref`` 解析凭证）得到**新** ParisSession；再经 ``adapter_builder``
   （默认 = ``paris_ops.adapters.v2.ParisV2Adapter(session=...)``）构造新 Adapter，
   包进 ``ParisV2AdapterBridge`` 执行对应方法。**不缓存 session/adapter/bridge、
   不按账号 memoize**——每次方法调用都重新解析该账号凭证并构造独立 session。
4. **归一委派**：成功结果重建、已分类失败（``ChannelBridgeError``）与不确定传输
   （``ChannelBridgeTransportError``，UNKNOWN 语义）全部由既有 Bridge 归一；
   本模块**不复制**任何渠道 DTO/错误转换规则；未注册的未知异常原样传播
   （fail-closed，不吞编程错误）。

错误纪律：本模块抛出的全部错误为固定安全文案 + 稳定 ``field``/``reason``
details；**不回显** ``credential_ref``、URL、账号名、``channel_account_key`` 值、
config 内容或底层异常正文。reject 路径发生在任何 session/adapter 构造之前。

共享公开面（S7-01p：``paris_account_media_upload`` 媒体上传生产路由与本模块
**共用同一套规则实现，不复制漂移**）：

- ``SENSITIVE_KEY_PATTERNS`` / ``is_sensitive_key``：账号 config 敏感命名键守卫。
- ``require_https_endpoint``：HTTPS public/bff 端点结构校验（含 query/fragment/
  userinfo/端口拒绝规则）。
- ``ResolvedParisAccount`` / ``resolve_paris_account``：一次请求账号的最小安全
  解析（渠道/状态/credential_ref/HTTPS 端点/敏感键规则全在此实现）。
- ``default_session_builder``：默认逐次 session builder（= 既有
  ``build_paris_session``，经 resolver 按该次 credential_ref 解析）；媒体上传
  路由复用同一 builder 保证账号之间绝不串用 session/凭证。

Builder 注入（测试/组合均可替换；构造只做 callable 形状检查）：

- ``resolver``：鸭子 ``paris_credentials_for(credential_ref)``（真实实现 =
  ``FileCredentialResolver``；默认 ``session_builder`` 只经它按次解析）。
- ``session_builder``：``(*, resolver, credential_ref, public_base_url,
  bff_base_url=None) -> ParisSession``；默认 ``build_paris_session``。
- ``adapter_builder``：``(session) -> adapter``（adapter 须实现 Port 八方法面，
  由 Bridge 构造期门禁复核）；默认延迟导入 ``ParisV2Adapter`` 以 ``session=``
  构造。真实组合若需注入 policy/exchange_recorder，经该 seam 传入。

本模块顶层导入零 env/文件/网络副作用；``paris_ops`` 与接线子模块 ``paris.py``
都在方法内部延迟导入，渠道包缺失时本模块仍可导入。测试使用 fake
resolver/session/adapter，不访问真实网络、正式数据或凭证。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from commerce_ops.application.channel.accounts import (
    Channel,
    ChannelAccount,
    ChannelAccountStatus,
    parse_channel,
    parse_channel_account_status,
)
from commerce_ops.application.channel.adapter import (
    AccountCheckResult,
    AttributeSchemaResult,
    CategorySearchResult,
    CategoryTreeResult,
    ParisPricingOptionsResult,
    ListingPublishResult,
    ListingStatusResult,
    ListingUpdateResult,
    PreflightResult,
)
from commerce_ops.application.channel.listings import ChannelListing
from commerce_ops.application.channel.payload import FrozenPayload
from commerce_ops.application.channel.plans import ListingPlan
from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    InvalidArgumentError,
    InvalidStateError,
)

from .credential_injection import build_paris_session

# ---------------------------------------------------------------------------
# 固定安全文案（本模块自有；不回显 ref / URL / 账号名 / config 内容）
# ---------------------------------------------------------------------------

_UNSUPPORTED_CHANNEL_MESSAGE = "this router only routes paris channel accounts"
_DISABLED_ACCOUNT_MESSAGE = "the channel account is disabled"
_MISSING_REF_MESSAGE = "the channel account carries no credential reference"
_UNUSABLE_ACCOUNT_MESSAGE = "the channel account is unusable"
_UNUSABLE_CONFIG_MESSAGE = "the channel account config is unusable"
_MISSING_PUBLIC_URL_MESSAGE = "the channel account config must declare a public https base url"
_INVALID_ENDPOINT_MESSAGE = "the channel account config declares an unusable endpoint"
_HTTP_ENDPOINT_MESSAGE = "the channel account config endpoint must use https"
_UNOWNED_TARGET_MESSAGE = "the operation target does not belong to the channel account"

#: 携带渠道身份（channel + channel_account_key）的参数方法 → (arg 下标, field token)。
_OWNED_ARG: Mapping[str, tuple[int, str]] = {
    "preflight": (0, "plan"),
    "publish": (0, "listing"),
    "update": (0, "listing"),
    "sync_status": (0, "listing"),
    "read_listing": (0, "listing"),
    "review_repair_snapshot": (0, "listing"),
    "review_repair_reconcile": (0, "listing"),
    "public_review_repair_snapshot": (0, "listing"),
    "public_review_repair_reconcile": (0, "listing"),
    "description_update_read": (0, "listing"),
    "public_media_repair_snapshot": (0, "listing"),
    "paris_stock_repair_snapshot": (0, "listing"),
    "paris_content_update_read": (0, "listing"),
    "paris_content_update_read_public": (0, "listing"),
    "paris_content_update_verify": (0, "listing"),
    "paris_content_update_write": (0, "listing"),
    "description_update_write": (0, "listing"),
    "description_update_verify": (0, "listing"),
    "read_inventory_quantity": (0, "listing"),
}

#: 与平台 ``application.channel._common.SENSITIVE_KEY_PATTERNS`` **完全一致**的
#: 敏感命名键守卫（防御纵深：平台 ChannelAccount 构造已拒绝，本处对任何形态的
#: 账号输入再拒一次；归一方式与模式串保持一致，避免误伤合法非敏感键）。
#: 公开只读（S7-01p：ParisAccountRouter 与 ParisAccountMediaUploader 共用）。
SENSITIVE_KEY_PATTERNS: tuple[str, ...] = (
    "token",
    "secret",
    "password",
    "credential",
    "privatekey",
    "apikey",
    "authorization",
    "auth",
    "accesskey",
    "session",
    "cookie",
)


def is_sensitive_key(key: str) -> bool:
    lowered = key.lower().replace("_", "").replace("-", "")
    return any(pattern in lowered for pattern in SENSITIVE_KEY_PATTERNS)


def _config_error(field: str, reason: str, message: str) -> ConfigurationError:
    return ConfigurationError(message, details={"field": field, "reason": reason})


def _argument_error(field: str, reason: str) -> InvalidArgumentError:
    return InvalidArgumentError(_UNOWNED_TARGET_MESSAGE, details={"field": field, "reason": reason})


def require_https_endpoint(value: object, *, field: str) -> str:
    """HTTPS 端点词法/结构校验（fail-closed，错误不回显值）。

    必须为去除首尾空白后非空的 ``str``（首尾空白/空串拒绝，不悄悄 trim）、不含
    控制字符；``urlsplit`` 后 scheme 必须为 ``https``、必须有 host、不得携带
    userinfo、fragment 或 query（base URL 后续拼接 API path；带 query 会形成
    错误/歧义请求）。缺失（``None`` 由调用方先行处理）之外，非字符串/空/空白/
    控制字符/畸形 → ``invalid_value``；scheme 非 https → ``not_https``。错误
    固定文案 + 稳定 reason，不回显值。
    """
    if isinstance(value, bool) or not isinstance(value, str) or not value:
        raise _config_error(field, "invalid_value", _INVALID_ENDPOINT_MESSAGE)
    if value != value.strip():
        raise _config_error(field, "invalid_value", _INVALID_ENDPOINT_MESSAGE)
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in value):
        raise _config_error(field, "invalid_value", _INVALID_ENDPOINT_MESSAGE)
    try:
        parts = urlsplit(value)
    except ValueError as exc:
        raise _config_error(field, "invalid_value", _INVALID_ENDPOINT_MESSAGE) from exc
    if parts.scheme.lower() != "https":
        raise _config_error(field, "not_https", _HTTP_ENDPOINT_MESSAGE)
    if not parts.hostname or parts.username is not None or parts.password is not None:
        raise _config_error(field, "invalid_value", _INVALID_ENDPOINT_MESSAGE)
    if parts.fragment or parts.query:
        raise _config_error(field, "invalid_value", _INVALID_ENDPOINT_MESSAGE)
    return value


@dataclass(frozen=True, slots=True)
class ResolvedParisAccount:
    """账号门禁通过后、可用于构造 session 的最小安全值（不含任何 secret）。

    公开只读承载：``channel_account_key``/``credential_ref``/
    ``public_base_url``/可选 ``bff_base_url``；由 ``resolve_paris_account``
    产出，供 ParisAccountRouter 与 ParisAccountMediaUploader 共用。
    """

    channel_account_key: str
    credential_ref: str
    public_base_url: str
    bff_base_url: str | None


def resolve_paris_account(account: object) -> ResolvedParisAccount:
    """校验一次请求的账号并解析端点配置（fail-closed；零凭证 IO/零网络）。

    共享规则（S7-01p）：ParisAccountRouter 的八方法面与
    ParisAccountMediaUploader 的媒体上传路由都经本函数做渠道/状态/
    credential_ref/HTTPS public/bff URL、敏感键与 query/fragment 拒绝校验，
    不复制漂移实现。业务级条件（非 Paris 渠道/本地禁用）在此以稳定异常拒绝
    （Router 语义）；媒体上传路由先做自身业务级 FAILED 判定再调用本函数，
    不会让禁用/非 Paris 账号到达这里。
    """
    channel = parse_channel(getattr(account, "channel", None))
    if channel is not Channel.PARIS:
        raise ConfigurationError(
            _UNSUPPORTED_CHANNEL_MESSAGE,
            details={"field": "channel", "reason": "not_paris"},
        )
    status = parse_channel_account_status(getattr(account, "status", None))
    if status is ChannelAccountStatus.DISABLED:
        raise InvalidStateError(
            _DISABLED_ACCOUNT_MESSAGE,
            details={"field": "status", "reason": "disabled"},
        )
    credential_ref = getattr(account, "credential_ref", None)
    if (
        not isinstance(credential_ref, str)
        or not credential_ref
        or credential_ref != credential_ref.strip()
    ):
        raise _config_error("credential_ref", "missing", _MISSING_REF_MESSAGE)
    channel_account_key = getattr(account, "channel_account_key", None)
    if not isinstance(channel_account_key, str) or not channel_account_key:
        raise _config_error("channel_account_key", "missing", _UNUSABLE_ACCOUNT_MESSAGE)

    config = getattr(account, "config_profile", None)
    if config is None:
        config = {}
    if not isinstance(config, Mapping):
        raise _config_error("config_profile", "invalid_type", _UNUSABLE_CONFIG_MESSAGE)
    for key in config:
        if not isinstance(key, str):
            raise _config_error("config_profile", "invalid_type", _UNUSABLE_CONFIG_MESSAGE)
        if is_sensitive_key(key):
            raise _config_error("config_profile", "sensitive_key", _UNUSABLE_CONFIG_MESSAGE)

    missing = object()
    public_value = config.get("public_base_url", missing)
    if public_value is missing or public_value is None:
        raise _config_error("public_base_url", "missing", _MISSING_PUBLIC_URL_MESSAGE)
    public_base_url = require_https_endpoint(public_value, field="public_base_url")

    bff_value = config.get("bff_base_url", missing)
    bff_base_url: str | None = None
    if bff_value is not missing and bff_value is not None:
        bff_base_url = require_https_endpoint(bff_value, field="bff_base_url")
    return ResolvedParisAccount(
        channel_account_key=channel_account_key,
        credential_ref=credential_ref,
        public_base_url=public_base_url,
        bff_base_url=bff_base_url,
    )


def _require_owned_target(
    owner: object, *, field: str, channel_account_key: str
) -> None:
    """归属漂移门禁：plan/listing 的渠道身份必须与该次请求账号一致。

    零 session/凭证/网络 IO；漂移或缺失目标 fail-closed。
    """
    if owner is None:
        raise _argument_error(field, "missing")
    owner_channel = parse_channel(getattr(owner, "channel", None))
    if owner_channel is not Channel.PARIS:
        raise _argument_error(field, "channel_mismatch")
    owner_key = getattr(owner, "channel_account_key", None)
    if not isinstance(owner_key, str) or not owner_key or owner_key != channel_account_key:
        raise _argument_error(field, "account_mismatch")


# ---------------------------------------------------------------------------
# 生产默认 builder（既有装配；可经构造参数整体替换）
# ---------------------------------------------------------------------------


def default_session_builder(
    *,
    resolver: object,
    credential_ref: str,
    public_base_url: str,
    bff_base_url: str | None = None,
) -> object:
    """默认 session builder：既有 ``build_paris_session``（resolver 按次解析）。"""
    return build_paris_session(
        resolver=resolver,
        credential_ref=credential_ref,
        public_base_url=public_base_url,
        bff_base_url=bff_base_url,
    )


def default_adapter_builder(session: object) -> object:
    """默认 adapter builder：延迟导入既有 ``ParisV2Adapter`` 并以 session 构造。

    真实组合如需显式 policy/exchange_recorder，经注入的 ``adapter_builder`` seam
    提供（本模块不决定观察/重试策略）。
    """
    from paris_ops.adapters.v2.adapter import ParisV2Adapter

    return ParisV2Adapter(session=session)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# ParisAccountRouter
# ---------------------------------------------------------------------------


class ParisAccountRouter:
    """多 Paris Channel Account 的 ChannelAdapter 路由（S7-01m）。

    实现平台 ``ChannelAdapter`` 冻结 Port 的全部 8 个方法面。每次方法调用按该次
    请求 ``ChannelAccount`` 的 ``credential_ref`` 与**非敏感** ``config_profile``
    解析 ``public_base_url``/可选 ``bff_base_url``，经既有
    ``build_paris_session`` → ``ParisV2Adapter`` → ``ParisV2AdapterBridge``
    构造**独立 session/adapter/bridge** 后执行；成功与已分类失败/不确定传输的
    归一全部由既有 Bridge 完成（本类不复制 DTO/错误转换规则）。

    - 构造**零凭证 IO、零网络**：只做 resolver/builder 形状检查并保存引用；
      凭证解析与请求只在实际方法调用时发生。
    - **不缓存**：每个方法调用都重新构造 session，同一账号连续调用也各建各的
      （ref/URL/凭证绝不跨调用串用）。
    - 账号门禁与归属漂移见模块 docstring；reject 路径零 IO，错误固定文案 +
      稳定 field/reason，不回显 ref/URL/账号名/异常正文。
    """

    __slots__ = ("_resolver", "_session_builder", "_adapter_builder", "_review_media_blob_source")

    def __init__(
        self,
        *,
        resolver: object,
        session_builder: object | None = None,
        adapter_builder: object | None = None,
        review_media_blob_source: object | None = None,
    ) -> None:
        if not callable(getattr(resolver, "paris_credentials_for", None)):
            raise TypeError("resolver must provide paris_credentials_for(...)")
        if session_builder is not None and not callable(session_builder):
            raise TypeError("session_builder must be callable")
        if adapter_builder is not None and not callable(adapter_builder):
            raise TypeError("adapter_builder must be callable")
        self._resolver = resolver
        self._session_builder = (
            default_session_builder if session_builder is None else session_builder
        )
        self._adapter_builder = (
            default_adapter_builder if adapter_builder is None else adapter_builder
        )
        if review_media_blob_source is not None and not callable(getattr(review_media_blob_source, "read", None)):
            raise TypeError("review_media_blob_source must provide read(...)")
        self._review_media_blob_source = review_media_blob_source

    def __repr__(self) -> str:
        return f"{type(self).__name__}()"

    # -- 平台 ChannelAdapter Port 八方法面 ----------------------------------

    def check_account(self, account: ChannelAccount) -> AccountCheckResult:
        return self._execute("check_account", account)

    def search_categories(self, account: ChannelAccount, search_term: str) -> CategorySearchResult:
        return self._execute("search_categories", account, search_term)

    def get_category_tree(self, account: ChannelAccount, family_id: str) -> CategoryTreeResult:
        return self._execute("get_category_tree", account, family_id)

    def get_attribute_schema(
        self, account: ChannelAccount, category_id: str
    ) -> AttributeSchemaResult:
        return self._execute("get_attribute_schema", account, category_id)

    def get_variant_attribute_schema(self, account: ChannelAccount, family_id: str) -> AttributeSchemaResult:
        return self._execute("get_variant_attribute_schema", account, family_id)

    def get_pricing_options(self, account: ChannelAccount, category_id: str | None = None) -> ParisPricingOptionsResult:
        if category_id is None:
            return self._execute("get_pricing_options", account)
        return self._execute("get_pricing_options", account, category_id)

    def preflight(self, account: ChannelAccount, plan: ListingPlan) -> PreflightResult:
        return self._execute("preflight", account, plan)

    def publish(
        self, account: ChannelAccount, listing: ChannelListing, payload: FrozenPayload
    ) -> ListingPublishResult:
        return self._execute("publish", account, listing, payload)

    def public_review_repair_snapshot(self, account, listing, source_payload):
        return self._execute("public_review_repair_snapshot", account, listing, source_payload)

    def public_review_repair_reconcile(self, account, listing, repair_payload):
        return self._execute("public_review_repair_reconcile", account, listing, repair_payload)

    def review_repair_snapshot(self, account, listing, source_payload):
        return self._execute("review_repair_snapshot", account, listing, source_payload)

    def review_repair_reconcile(self, account, listing, repair_payload):
        return self._execute("review_repair_reconcile", account, listing, repair_payload)

    def paris_stock_repair_snapshot(self, account, listing):
        return self._execute("paris_stock_repair_snapshot", account, listing)

    def public_media_repair_snapshot(self, account, listing):
        return self._execute("public_media_repair_snapshot", account, listing)

    def description_update_read(self, account, listing):
        return self._execute("description_update_read", account, listing)

    def paris_content_update_read(self, account, listing):
        return self._execute("paris_content_update_read", account, listing)

    def paris_content_update_read_public(self, account, listing):
        return self._execute("paris_content_update_read_public", account, listing)

    def paris_content_update_verify(self, account, listing, expected_document, expected_snapshot):
        return self._execute("paris_content_update_verify", account, listing, expected_document, expected_snapshot)

    def paris_content_update_write(self, account, listing, document, expected_bff_fingerprint):
        return self._execute("paris_content_update_write", account, listing, document, expected_bff_fingerprint)

    def description_update_write(self, account, listing, document, expected_fingerprint):
        return self._execute("description_update_write", account, listing, document, expected_fingerprint)

    def description_update_verify(self, account, listing, expected_description, expected_document):
        return self._execute("description_update_verify", account, listing, expected_description, expected_document)

    def update(
        self, account: ChannelAccount, listing: ChannelListing, payload: FrozenPayload
    ) -> ListingUpdateResult:
        return self._execute("update", account, listing, payload)

    def sync_status(self, account: ChannelAccount, listing: ChannelListing) -> ListingStatusResult:
        return self._execute("sync_status", account, listing)

    def read_listing(self, account: ChannelAccount, listing: ChannelListing) -> ListingStatusResult:
        return self._execute("read_listing", account, listing)

    def search_products_by_seller_skus(self, account: ChannelAccount, seller_skus: tuple[str, ...]):
        return self._execute("search_products_by_seller_skus", account, seller_skus)

    def search_products_by_seller_sku(self, account: ChannelAccount, seller_sku: str):
        """Narrow read-only diagnostic query routed through the account session."""
        return self._execute("search_products_by_seller_sku", account, seller_sku)

    def read_inventory_quantity(self, account, listing, internal_sku):
        return self._execute("read_inventory_quantity", account, listing, internal_sku)

    # -- 内部执行 -----------------------------------------------------------

    def _execute(self, method_name: str, account: object, *args: object) -> Any:
        resolved = resolve_paris_account(account)
        owned = _OWNED_ARG.get(method_name)
        if owned is not None:
            arg_index, field = owned
            owner = args[arg_index] if len(args) > arg_index else None
            _require_owned_target(owner, field=field, channel_account_key=resolved.channel_account_key)
        # 每次调用都按该次账号重新解析并构造独立 session/adapter/bridge。
        session = self._session_builder(
            resolver=self._resolver,
            credential_ref=resolved.credential_ref,
            public_base_url=resolved.public_base_url,
            bff_base_url=resolved.bff_base_url,
        )
        adapter = self._adapter_builder(session)
        if method_name in {"update", "review_repair_reconcile"} and len(args) > 1:
            payload = args[1]
            if getattr(payload, "payload_schema_version", None) == "paris.review_resubmit.v1":
                try:
                    import json
                    document = json.loads(payload.payload_bytes)
                except (AttributeError, TypeError, ValueError):
                    document = {}
                repair = document.get("repair") if isinstance(document, dict) else None
                if isinstance(repair, dict) and repair.get("refresh_media") is True:
                    setter = getattr(adapter, "set_review_media_blob_source", None)
                    if self._review_media_blob_source is None or not callable(setter):
                        from commerce_ops.application.contracts.errors import ConfigurationError
                        raise ConfigurationError(
                            "Paris original media source is unavailable",
                            details={"field": "review_media_blob_source", "reason": "dependency_unavailable"},
                        )
                    setter(self._review_media_blob_source)
        # 延迟导入接线子模块（顶层依赖 paris_ops；保持本模块渠道包缺失可导入）。
        from .paris import ParisV2AdapterBridge

        bridge = ParisV2AdapterBridge(adapter=adapter)
        return getattr(bridge, method_name)(account, *args)


__all__ = [
    "ParisAccountRouter",
    "ResolvedParisAccount",
    "SENSITIVE_KEY_PATTERNS",
    "default_adapter_builder",
    "default_session_builder",
    "is_sensitive_key",
    "require_https_endpoint",
    "resolve_paris_account",
]
