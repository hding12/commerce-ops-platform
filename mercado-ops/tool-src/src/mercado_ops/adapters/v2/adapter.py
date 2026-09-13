"""Mercado Libre V2 ChannelAdapter 实现（S6-02；镜像 S6-01 冻结 Port）。

本类实现 ``commerce_ops`` S6-01 冻结的窄 ``ChannelAdapter`` Protocol 的 8 个方法
（账号轻量检查 / 类目与属性实时查询 / preflight / publish / update / sync_status /
read_listing）。包边界与纪律：

- **Adapter 不决定**组合方式、售价、库存或是否发布：publish/update 只发送已冻结
  payload（输入输出均为合同 DTO；不读取 Repository/Product/价格做重编译）。
- **复用既有实现能力**（CLI 同仓库旧实现 `core/`、`meli/`）：端点形状、官方字段
  语义、历史实测规则（warranty 废弃、图片上限、变体图片、尺码表格式、GTIN 空值、
  listing_type、发布后实际值核对）在 ``rules.py`` 中编码为确定性校验；本模块通过
  ``client.py`` 直连官方 REST（不经旧 CLI shell、不读真实 token——凭证经注入的
  ``TokenProvider`` 按 ``credential_ref`` 解析）。
- **失败归一**（V2 13.5）：确定性 4xx → 局部（listing）/全局（鉴权/限流）；5xx →
  全局渠道不可用；超时/断线/响应解析失败/响应丢失 → ``UncertainTransportError``
  （Worker 映射 Submission UNKNOWN；**禁止自动重发**，先只读对账）；凭证解析失败
  （provider 缺失/抛错/非法 token）→ ``CredentialFailure``，check_account 返回
  authorized=false 的安全结果，publish/update/sync/read 转为已分类的
  ``ChannelError(AUTHENTICATION)``——都发生在发送任何 HTTP 之前。
- **快照安全**：错误 message/细节永不携带请求正文、Authorization/token/client
  secret/买家或订单数据；诊断正文按 ``sanitize.py`` 白名单+敏感键占位脱敏。
- 站点固定 MLC（``site_id`` 可注入）；渠道 token 首版只接受 ``mercado_libre``。
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from . import rules
from ._clean import clean_optional_free_text, clean_required_free_text, utc_now
from .client import (
    DEFAULT_API_BASE_URL,
    DEFAULT_SITE_ID,
    CredentialFailure,
    CredentialFailureReason,
    MeliClient,
    TokenProvider,
    extract_error_cause_codes,
    extract_error_identifier,
)
from .contracts import (
    AccountCheckResult,
    AttributeSchemaResult,
    CategoryAttribute,
    CategoryCandidate,
    CategorySearchResult,
    ChannelAccountView,
    ChannelListingView,
    FrozenPayloadView,
    ListingPlanView,
    ListingPublishResult,
    ListingStatusResult,
    ListingUpdateResult,
    PreflightItemResult,
    PreflightResult,
    is_mercado_libre,
    token_value,
)
from .errors import (
    AdapterInputError,
    ChannelError,
    ChannelFailureKind,
    UncertainReasonKind,
    UncertainTransportError,
)
from .rules import Finding, plan_attribute_values
from .transport import (
    HttpFailure,
    HttpTransport,
    TransportFailure,
    TransportFailureReason,
)

# 与冻结 Port 的 schema 版本 token 约定（commerce-ops 侧以计划/载荷为准）。
_MERCADO_LIBRE = "mercado_libre"
_OPERATION_CREATE = "create"
_OPERATION_UPDATE = "update"


def _stable_uncertain_message(reason: UncertainReasonKind) -> str:
    messages = {
        UncertainReasonKind.TIMEOUT: "channel request timed out; outcome unknown",
        UncertainReasonKind.DISCONNECT: "channel connection was lost; outcome unknown",
        UncertainReasonKind.RESPONSE_LOST: "channel response was lost; outcome unknown",
        UncertainReasonKind.MALFORMED_RESPONSE: "channel response could not be parsed; outcome unknown",
    }
    return messages[reason]


class MercadoChannelAdapter:
    """Mercado Libre（MLC）ChannelAdapter（无状态；每调用独立执行渠道查询）。"""

    def __init__(
        self,
        *,
        transport: HttpTransport | None = None,
        token_provider: TokenProvider | None = None,
        api_base_url: str = DEFAULT_API_BASE_URL,
        site_id: str = DEFAULT_SITE_ID,
    ) -> None:
        self._site_id = site_id
        self._token_provider = token_provider
        self._client = MeliClient(
            transport=transport,
            token_provider=token_provider,
            api_base_url=api_base_url,
            site_id=site_id,
        )

    # ------------------------------------------------------------------
    # 输入校验（结构访问只读；不回显敏感值）
    # ------------------------------------------------------------------

    @staticmethod
    def _require_mercado_account(account: ChannelAccountView) -> None:
        if account is None:
            raise AdapterInputError("account is required", details={"field": "account", "reason": "missing"})
        if not is_mercado_libre(account.channel):
            raise AdapterInputError(
                "adapter only serves mercado_libre accounts",
                details={"field": "channel", "reason": "channel_mismatch"},
            )
        credential_ref = getattr(account, "credential_ref", None)
        if not isinstance(credential_ref, str) or not credential_ref.strip():
            raise AdapterInputError(
                "account credential_ref is required",
                details={"field": "credential_ref", "reason": "missing"},
            )

    @staticmethod
    def _account_enabled(account: ChannelAccountView) -> bool:
        return token_value(getattr(account, "status", "")) == "enabled"

    @staticmethod
    def _listing_external_id(listing: ChannelListingView) -> str:
        external = getattr(listing, "external_listing_id", None)
        if not isinstance(external, str) or not external.strip():
            raise ChannelError(
                ChannelFailureKind.LISTING,
                "listing has no external id recorded yet",
                code="external_id_missing",
            )
        return external

    # ------------------------------------------------------------------
    # 1. 轻量账号检查（无写操作）
    # ------------------------------------------------------------------

    def check_account(self, account: ChannelAccountView) -> AccountCheckResult:
        self._require_mercado_account(account)
        if not self._account_enabled(account):
            return AccountCheckResult(
                ok=False,
                authorized=False,
                message="account is disabled locally",
            )
        try:
            user = self._client.get_current_user(credential_ref=account.credential_ref)
        except CredentialFailure as exc:
            # 凭证源缺失/抛错/非法 token：固定安全结果（不发 HTTP；不回显
            # credential_ref/token/底层异常）。token 只由 client 解析一次，
            # 不再在 Adapter 侧预读。
            message = (
                "no credential provider is configured"
                if exc.reason is CredentialFailureReason.PROVIDER_MISSING
                else "credential for the account is unavailable"
            )
            return AccountCheckResult(ok=False, authorized=False, message=message)
        except TransportFailure as exc:
            raise self._uncertain_from_transport(exc) from exc
        except HttpFailure as exc:
            if exc.status in (401, 403):
                return AccountCheckResult(
                    ok=False,
                    authorized=False,
                    message="credential was rejected by the channel",
                )
            raise self._channel_error_from_http(exc) from exc
        if not isinstance(user, Mapping) or user.get("id") is None:
            raise UncertainTransportError(
                UncertainReasonKind.MALFORMED_RESPONSE,
                _stable_uncertain_message(UncertainReasonKind.MALFORMED_RESPONSE),
                method="GET",
                endpoint="users/me",
            )
        tags = user.get("tags")
        publishing_model = None
        if isinstance(tags, list):
            if all(isinstance(tag, str) for tag in tags):
                publishing_model = "user_product" if "user_product_seller" in tags else "legacy"
        return AccountCheckResult(
            ok=True,
            authorized=True,
            message="credential is valid",
            publishing_model=publishing_model,
        )

    def validate_item(self, account: ChannelAccountView, payload: Mapping[str, Any]) -> dict[str, Any]:
        self._require_mercado_account(account)
        return self._client.validate_item(credential_ref=account.credential_ref, payload=payload)

    # ------------------------------------------------------------------
    # 2/3. 类目与属性实时查询（官方响应为唯一来源）
    # ------------------------------------------------------------------

    def search_categories(
        self, account: ChannelAccountView, search_term: str
    ) -> CategorySearchResult:
        self._require_mercado_account(account)
        term = clean_optional_free_text(search_term, field="search_term", max_length=200) or ""
        try:
            raw_candidates = self._client.search_categories(term)
        except TransportFailure as exc:
            raise self._uncertain_from_transport(exc) from exc
        except HttpFailure as exc:
            raise self._channel_error_from_http(exc) from exc
        candidates: list[CategoryCandidate] = []
        for item in raw_candidates:
            if not isinstance(item, Mapping):
                continue
            category_id = item.get("category_id") or item.get("id")
            name = item.get("category_name") or item.get("name")
            if isinstance(category_id, str) and isinstance(name, str):
                try:
                    candidate = CategoryCandidate(category_id=category_id, name=name)
                except Exception:
                    continue
                if candidate.category_id.startswith(self._site_id):
                    candidates.append(candidate)
        return CategorySearchResult(
            search_term=term,
            candidates=tuple(candidates),
            searched_at=utc_now(),
        )

    def get_attribute_schema(
        self, account: ChannelAccountView, category_id: str
    ) -> AttributeSchemaResult:
        self._require_mercado_account(account)
        category_id = clean_required_free_text(category_id, field="category_id", max_length=64)
        if not category_id.startswith(self._site_id):
            raise ChannelError(
                ChannelFailureKind.LISTING,
                "category id must belong to the configured Mercado site",
                code="category_off_site",
            )
        try:
            raw_attributes = self._client.get_category_attributes(category_id)
        except TransportFailure as exc:
            raise self._uncertain_from_transport(exc) from exc
        except HttpFailure as exc:
            raise self._channel_error_from_http(exc) from exc
        attributes: list[CategoryAttribute] = []
        seen: set[str] = set()
        # 官方变体维度事实（tags.allow_variations / tags.variation_attribute 为
        # JSON true 的属性 id；复用 preflight 同源唯一规则，不从属性名/值域猜测）。
        variation_capable_ids = frozenset(rules.variation_attribute_ids(raw_attributes))
        read_only_ids = frozenset(rules.fixed_attribute_ids(raw_attributes))
        for attribute in raw_attributes:
            if not isinstance(attribute, Mapping):
                continue
            attr_id = attribute.get("id")
            if not isinstance(attr_id, str) or attr_id in seen:
                continue
            seen.add(attr_id)
            tags = attribute.get("tags")
            required = bool(isinstance(tags, Mapping) and tags.get("required") is True)
            domain = rules.attribute_domain_names(attribute)
            try:
                attributes.append(
                    CategoryAttribute(
                        attribute_id=attr_id,
                        required=required,
                        domain=domain,
                        allow_variations=attr_id in variation_capable_ids,
                        read_only=attr_id in read_only_ids,
                        hierarchy=(
                            tuple(attribute.get("hierarchy"))
                            if isinstance(attribute.get("hierarchy"), list)
                            and all(isinstance(item, str) for item in attribute.get("hierarchy"))
                            else None
                        ),
                    )
                )
            except Exception:
                continue
        return AttributeSchemaResult(
            category_id=category_id,
            attributes=tuple(attributes),
            retrieved_at=utc_now(),
        )

    # ------------------------------------------------------------------
    # 4. 最终 Preflight（实时类目/必填属性查询 + 确定性计划检查）
    # ------------------------------------------------------------------

    def preflight(self, account: ChannelAccountView, plan: ListingPlanView) -> PreflightResult:
        self._require_mercado_account(account)
        items: list[PreflightItemResult] = []

        # 4.1 账号能力（实时；静态停用直接失败；确定性渠道错误 → 失败单项，
        #     不确定传输 → 抛 UNKNOWN（调用方重试 preflight，不自动重试））
        if not self._account_enabled(account):
            items.append(
                PreflightItemResult(ok=False, check="account", message="account is disabled locally")
            )
        else:
            try:
                account_check = self.check_account(account)
            except ChannelError as exc:
                account_check = None
                items.append(
                    PreflightItemResult(
                        ok=False,
                        check="account",
                        message=exc.message,
                    )
                )
            if account_check is not None:
                items.append(
                    PreflightItemResult(
                        ok=account_check.ok,
                        check="account",
                        message=account_check.message
                        or ("account is ready" if account_check.ok else "account is not ready"),
                    )
                )

        # 4.2 官方类目实时查询（正式 category_id 只来自官方响应；404 → 失败单项）
        category_id = rules.plan_category_id(plan)
        category_doc: Mapping[str, Any] | None = None
        if not category_id:
            items.append(
                PreflightItemResult(ok=False, check="category", message="plan has no target category")
            )
        else:
            try:
                category_doc = self._client.get_category(category_id)
            except HttpFailure as exc:
                if exc.status == 404:
                    items.append(
                        PreflightItemResult(
                            ok=False,
                            check="category",
                            message="target category was not found in the official category response",
                        )
                    )
                else:
                    raise self._channel_error_from_http(exc) from exc
            except TransportFailure as exc:
                raise self._uncertain_from_transport(exc) from exc
            if category_doc is not None:
                category_finding = rules.check_category_official(category_id, category_doc)
                items.append(self._item_from_finding(category_finding, fallback_check="category"))

        # 4.3 必填属性实时查询（查询失败阻止确认、不自动重试）
        raw_attributes: list[Any] = []
        if category_doc is not None:
            try:
                raw_attributes = self._client.get_category_attributes(category_id)  # type: ignore[arg-type]
            except HttpFailure as exc:
                if exc.status == 404:
                    items.append(
                        PreflightItemResult(
                            ok=False,
                            check="attribute_schema",
                            message="category attribute schema is unavailable for the target category",
                        )
                    )
                else:
                    raise self._channel_error_from_http(exc) from exc
            except TransportFailure as exc:
                raise self._uncertain_from_transport(exc) from exc

        # 4.4 确定性计划检查（官方响应 + 历史失败规则）
        if category_doc is not None and raw_attributes is not None:
            for finding in rules.check_required_attributes(plan, raw_attributes):
                items.append(self._item_from_finding(finding, fallback_check="required_attributes"))
            for finding in rules.check_listing_mode_composition(plan, raw_attributes):
                items.append(self._item_from_finding(finding, fallback_check="listing_mode"))
            for finding in rules.check_size_chart_requirement(plan, category_doc, raw_attributes):
                items.append(self._item_from_finding(finding, fallback_check="size_chart"))
            for finding in rules.check_gtin_empty_semantics(plan_attribute_values(plan)):
                items.append(self._item_from_finding(finding, fallback_check="gtin_empty_semantics"))
            for finding in rules.check_text_lengths(plan):
                items.append(self._item_from_finding(finding, fallback_check="text_lengths"))
        for finding in rules.check_account_config_listing_type(plan, account):
            items.append(self._item_from_finding(finding, fallback_check="listing_type"))
        hero_refs = getattr(plan, "hero_version_refs", None) or ()
        if not hero_refs:
            items.append(
                PreflightItemResult(
                    ok=False, check="hero_version_selected", message="plan has no selected hero version"
                )
            )
        if not items:
            items.append(PreflightItemResult(ok=True, check="preflight", message="no checks produced"))
        return PreflightResult(items=tuple(items), performed_at=utc_now())

    # ------------------------------------------------------------------
    # 5/6. publish / update（只发送冻结 payload；payload 守卫 fail-closed）
    # ------------------------------------------------------------------

    def publish(
        self,
        account: ChannelAccountView,
        listing: ChannelListingView,
        payload: FrozenPayloadView,
    ) -> ListingPublishResult:
        self._require_mercado_account(account)
        if not self._account_enabled(account):
            raise ChannelError(
                ChannelFailureKind.ACCOUNT,
                "account is disabled locally",
                code="account_disabled",
            )
        payload_doc = self._decode_payload(payload)
        self._raise_on_guard_failures(payload_doc, operation=_OPERATION_CREATE)
        self._validate_member_variation_counts(listing, payload_doc)
        try:
            response = self._client.post_item(payload_doc, credential_ref=account.credential_ref)
        except CredentialFailure as exc:
            raise self._channel_error_from_credential(exc) from exc
        except TransportFailure as exc:
            raise self._uncertain_from_transport(exc) from exc
        except HttpFailure as exc:
            raise self._channel_error_from_http(exc) from exc
        external_listing_id = response.get("id")
        if not isinstance(external_listing_id, str) or not external_listing_id.strip():
            raise UncertainTransportError(
                UncertainReasonKind.RESPONSE_LOST,
                _stable_uncertain_message(UncertainReasonKind.RESPONSE_LOST),
                method="POST",
                endpoint="items",
            )
        platform_status = response.get("status")
        variant_ids = self._match_external_variants(listing, payload_doc, response)
        return ListingPublishResult(
            external_listing_id=external_listing_id,
            external_variant_ids=variant_ids,
            platform_status=platform_status if isinstance(platform_status, str) else None,
        )

    def update(
        self,
        account: ChannelAccountView,
        listing: ChannelListingView,
        payload: FrozenPayloadView,
    ) -> ListingUpdateResult:
        self._require_mercado_account(account)
        if not self._account_enabled(account):
            raise ChannelError(
                ChannelFailureKind.ACCOUNT,
                "account is disabled locally",
                code="account_disabled",
            )
        external_id = self._listing_external_id(listing)
        payload_doc = self._decode_payload(payload)
        self._raise_on_guard_failures(payload_doc, operation=_OPERATION_UPDATE)
        self._validate_member_variation_counts(listing, payload_doc)
        try:
            response = self._client.put_item(
                external_id, payload_doc, credential_ref=account.credential_ref
            )
        except CredentialFailure as exc:
            raise self._channel_error_from_credential(exc) from exc
        except TransportFailure as exc:
            raise self._uncertain_from_transport(exc) from exc
        except HttpFailure as exc:
            raise self._channel_error_from_http(exc) from exc
        response_id = response.get("id")
        if not isinstance(response_id, str) or not response_id.strip():
            raise UncertainTransportError(
                UncertainReasonKind.RESPONSE_LOST,
                _stable_uncertain_message(UncertainReasonKind.RESPONSE_LOST),
                method="PUT",
                endpoint="items/{id}",
            )
        platform_status = response.get("status")
        return ListingUpdateResult(
            external_listing_id=external_id,
            platform_status=platform_status if isinstance(platform_status, str) else None,
        )

    # ------------------------------------------------------------------
    # 7/8. 状态 / Listing 只读查询（Observed Snapshot 数据来源；不改渠道/本地）
    # ------------------------------------------------------------------

    def sync_status(
        self, account: ChannelAccountView, listing: ChannelListingView
    ) -> ListingStatusResult:
        self._require_mercado_account(account)
        return self._read_listing_internal(account, listing)

    def read_listing(
        self, account: ChannelAccountView, listing: ChannelListingView
    ) -> ListingStatusResult:
        self._require_mercado_account(account)
        return self._read_listing_internal(account, listing)

    # ------------------------------------------------------------------
    # 内部实现
    # ------------------------------------------------------------------

    def _read_listing_internal(
        self, account: ChannelAccountView, listing: ChannelListingView
    ) -> ListingStatusResult:
        external_id = self._listing_external_id(listing)
        try:
            item = self._client.get_item(external_id, credential_ref=account.credential_ref)
        except CredentialFailure as exc:
            raise self._channel_error_from_credential(exc) from exc
        except HttpFailure as exc:
            if exc.status == 404:
                return ListingStatusResult(
                    found=False,
                    external_listing_id=external_id,
                    observed_at=utc_now(),
                    values={},
                )
            raise self._channel_error_from_http(exc) from exc
        except TransportFailure as exc:
            raise self._uncertain_from_transport(exc) from exc
        values = rules.observed_item_values(item)
        return ListingStatusResult(
            found=True,
            external_listing_id=external_id,
            observed_at=utc_now(),
            values=values,
        )

    @staticmethod
    def _decode_payload(payload: FrozenPayloadView) -> Any:
        raw = getattr(payload, "payload_bytes", None)
        if not isinstance(raw, bytes):
            raise ChannelError(
                ChannelFailureKind.LISTING,
                "frozen payload carries no payload bytes",
                code="payload_missing",
            )
        try:
            document = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ChannelError(
                ChannelFailureKind.LISTING,
                "frozen payload is not decodable JSON",
                code="payload_invalid",
            ) from exc
        return document

    def _raise_on_guard_failures(self, payload_doc: Any, *, operation: str) -> None:
        """payload 确定性守卫：任何失败 fail-closed 拒绝发送（不修改 payload）。"""
        failures: list[Finding] = [
            finding
            for finding in rules.check_item_payload(payload_doc, operation=operation)
            if not finding.ok
        ]
        if failures:
            first = failures[0]
            raise ChannelError(
                ChannelFailureKind.LISTING,
                first.message,
                code=first.code,
                details={"guard": first.code},
            )

    @staticmethod
    def _validate_member_variation_counts(
        listing: ChannelListingView, payload_doc: Any
    ) -> None:
        """组合一致性守卫：变体组合模式的 payload 变体数必须与 listing member 数
        一致（member ↔ payload 变体按编译顺序一一对应；不一致属平台编译缺陷，
        发送前拒绝，避免静默错配外部变体 ID）。"""
        mode = token_value(getattr(listing, "listing_mode", ""))
        members = list(getattr(listing, "members", None) or ())
        variations = payload_doc.get("variations") if isinstance(payload_doc, Mapping) else None
        if mode == "one_listing_with_variations":
            variation_count = len(variations) if isinstance(variations, list) else 0
            if len(members) != variation_count:
                raise ChannelError(
                    ChannelFailureKind.LISTING,
                    "frozen payload variation count does not match listing members",
                    code="payload_member_count_mismatch",
                    details={"members": len(members), "variations": variation_count},
                )

    @staticmethod
    def _match_external_variants(
        listing: ChannelListingView, payload_doc: Any, response_doc: Any
    ) -> dict[str, str]:
        """把发布响应中的变体外部 id 确定性回填到 member_key。

        - 变体模式：payload 变体与响应变体按 attribute_combinations 指纹匹配；
          member ↔ payload 变体按编译顺序一一对应（守卫已保证数量一致）。
        - 单 SKU 模式：无变体，返回空映射（外部 id 即 item id，由平台回填）。
        - 匹配不上的 member 不进入映射（外部变体 id 属可回填字段，绝不猜测）。
        """
        mode = token_value(getattr(listing, "listing_mode", ""))
        members = list(getattr(listing, "members", None) or ())
        payload_variations = payload_doc.get("variations") if isinstance(payload_doc, Mapping) else None
        if mode != "one_listing_with_variations":
            return {}
        if not isinstance(payload_variations, list) or not isinstance(response_doc, Mapping):
            return {}
        response_variations = response_doc.get("variations")
        if not isinstance(response_variations, list):
            return {}
        by_fingerprint: dict[tuple[tuple[str, str], ...], str] = {}
        for response_variation in response_variations:
            if not isinstance(response_variation, Mapping):
                continue
            variation_id = response_variation.get("id")
            if isinstance(variation_id, int):
                variation_id = str(variation_id)
            if not isinstance(variation_id, str) or not variation_id.strip():
                continue
            fingerprint = MercadoChannelAdapter._combination_fingerprint(response_variation)
            if fingerprint is not None:
                by_fingerprint[fingerprint] = variation_id
        result: dict[str, str] = {}
        for member, payload_variation in zip(members, payload_variations):
            if not isinstance(payload_variation, Mapping):
                continue
            member_key = getattr(member, "member_key", None)
            if not isinstance(member_key, str) or not member_key.strip():
                continue
            fingerprint = MercadoChannelAdapter._combination_fingerprint(payload_variation)
            variation_id = by_fingerprint.get(fingerprint) if fingerprint is not None else None
            if variation_id is not None:
                result[member_key] = variation_id
        return result

    @staticmethod
    def _combination_fingerprint(variation: Any) -> tuple[tuple[str, str], ...] | None:
        """attribute_combinations 的确定性指纹（id, 值）排序元组。"""
        if not isinstance(variation, Mapping):
            return None
        combinations = variation.get("attribute_combinations")
        if not isinstance(combinations, list):
            return None
        pairs: list[tuple[str, str]] = []
        for combination in combinations:
            if not isinstance(combination, Mapping):
                continue
            combo_id = combination.get("id")
            if not isinstance(combo_id, str):
                continue
            value = combination.get("value_name") or combination.get("value_id")
            if value is None:
                continue
            pairs.append((combo_id, str(value)))
        if not pairs:
            return None
        return tuple(sorted(pairs))

    @staticmethod
    def _item_from_finding(
        finding: Finding, *, fallback_check: str
    ) -> PreflightItemResult:
        return PreflightItemResult(
            ok=finding.ok,
            check=clean_required_free_text(finding.code, field="check", max_length=64)
            if finding.code
            else fallback_check,
            internal_sku=finding.internal_sku,
            message=finding.message,
        )

    @staticmethod
    def _channel_error_from_credential(exc: CredentialFailure) -> ChannelError:
        """凭证解析失败（provider 缺失/抛错/非法 token）→ 已分类鉴权失败。

        稳定映射为 ``AUTHENTICATION``（全局）ChannelError，供既有 Bridge 稳定
        归为 FAILED；发生自 HTTP 发送之前，不自动重试、不发请求。
        """
        return ChannelError(
            ChannelFailureKind.AUTHENTICATION,
            "credential for the account is unavailable",
        )

    @staticmethod
    def _uncertain_from_transport(exc: TransportFailure) -> UncertainTransportError:
        reason_map = {
            TransportFailureReason.TIMEOUT: UncertainReasonKind.TIMEOUT,
            TransportFailureReason.DISCONNECT: UncertainReasonKind.DISCONNECT,
            TransportFailureReason.RESPONSE_LOST: UncertainReasonKind.RESPONSE_LOST,
            TransportFailureReason.MALFORMED_RESPONSE: UncertainReasonKind.MALFORMED_RESPONSE,
        }
        reason = reason_map[exc.reason]
        return UncertainTransportError(
            reason,
            _stable_uncertain_message(reason),
            method=exc.method,
            endpoint=exc.endpoint,
        )

    @staticmethod
    def _channel_error_from_http(exc: HttpFailure) -> ChannelError:
        """HTTP 状态 → 确定性失败分类（无法分类按全局风险；不自动重发）。"""
        status = exc.status
        if status in (401, 403):
            kind = ChannelFailureKind.AUTHENTICATION
            message = "credential was rejected by the channel"
        elif status == 429:
            kind = ChannelFailureKind.RATE_LIMIT
            message = "channel rate limit reached"
        elif status >= 500:
            kind = ChannelFailureKind.CHANNEL_UNAVAILABLE
            message = "channel is temporarily unavailable"
        elif status in (400, 404, 409, 422):
            kind = ChannelFailureKind.LISTING
            message = "channel rejected the listing request"
        else:
            kind = ChannelFailureKind.CHANNEL_UNAVAILABLE
            message = "channel returned an unexpected failure"
        code = extract_error_identifier(exc.body_bytes)
        cause_codes = extract_error_cause_codes(exc.body_bytes)
        details: dict[str, Any] = {"http_status": status}
        if cause_codes:
            details["cause_codes"] = list(cause_codes)
        return ChannelError(
            kind,
            message,
            code=code,
            details=details,
        )
