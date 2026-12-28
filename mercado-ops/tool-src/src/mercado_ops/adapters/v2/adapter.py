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
import re
from concurrent.futures import ThreadPoolExecutor
from collections.abc import Mapping, Sequence
from typing import Any

from . import moderations, rules
from .size_grid_management import SizeGridManagement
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
    CategoryAttributeValueLabel,
    CategoryCandidate,
    CategorySearchResult,
    MercadoCategoryTreeResult,
    ChannelAccountView,
    ChannelListingView,
    DESCRIPTION_PLAIN_TEXT_KEY,
    DescriptionStatusResult,
    DescriptionWriteResult,
    FrozenPayloadView,
    ListingPlanView,
    ListingPublishResult,
    ListingStatusResult,
    ListingUpdateResult,
    MAX_DESCRIPTION_LENGTH,
    PreflightItemResult,
    PreflightResult,
    SizeGrid,
    SizeGridResult,
    SizeGridRow,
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
    UrllibJsonTransport,
)

# 与冻结 Port 的 schema 版本 token 约定（commerce-ops 侧以计划/载荷为准）。
_MERCADO_LIBRE = "mercado_libre"
_OPERATION_CREATE = "create"
_OPERATION_UPDATE = "update"
_FORBIDDEN_DELETE_SCHEMA = "mercado.forbidden-delete.v1"
_MELI_ITEM_ID_RE = re.compile(r"^MLC[0-9]+$")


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

    #: 平台 Bridge 能力探测：本渠道支持描述资源独立读写（`/items/{id}/description`）。
    supports_description = True

    def __init__(
        self,
        *,
        transport: HttpTransport | None = None,
        token_provider: TokenProvider | None = None,
        api_base_url: str = DEFAULT_API_BASE_URL,
        site_id: str = DEFAULT_SITE_ID,
        forbidden_delete_targets: tuple[tuple[str, str], ...] = (),
    ) -> None:
        if not isinstance(forbidden_delete_targets, tuple) or len(forbidden_delete_targets) > 10:
            raise ValueError("forbidden_delete_targets must be a tuple of at most 10 targets")
        normalized_targets: set[tuple[str, str]] = set()
        for target in forbidden_delete_targets:
            if (
                not isinstance(target, tuple)
                or len(target) != 2
                or not all(isinstance(value, str) and value and value == value.strip() for value in target)
                or any(ch.isspace() or ch in "*?[]" for ch in target[0])
                or not _MELI_ITEM_ID_RE.fullmatch(target[1])
            ):
                raise ValueError("forbidden_delete_targets contains an invalid exact target")
            normalized_targets.add((target[0], target[1]))
        if len(normalized_targets) != len(forbidden_delete_targets):
            raise ValueError("forbidden_delete_targets must not contain duplicates")
        self._site_id = site_id
        self._forbidden_delete_targets = frozenset(normalized_targets)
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
        seen_ids: set[str] = set()
        category_id_pattern = re.compile(re.escape(self._site_id) + r"[0-9]+\Z")
        for item in raw_candidates:
            if not isinstance(item, Mapping):
                continue
            category_id = item.get("category_id") or item.get("id")
            name = item.get("category_name") or item.get("name")
            if (isinstance(category_id, str) and category_id_pattern.fullmatch(category_id)
                    and category_id not in seen_ids and isinstance(name, str)):
                try:
                    candidate = CategoryCandidate(category_id=category_id, name=name)
                except Exception:
                    continue
                candidates.append(candidate)
                seen_ids.add(category_id)
                if len(candidates) >= 8:
                    break

        # The default urllib transport is stateless and safe for independent GETs. Injected
        # transports stay serial unless they explicitly use that known-safe implementation.
        transport = self._client._transport
        if isinstance(transport, UrllibJsonTransport) and len(candidates) > 1:
            with ThreadPoolExecutor(max_workers=min(3, len(candidates))) as pool:
                enriched = list(pool.map(self._enrich_category_path, candidates))
        else:
            enriched = [self._enrich_category_path(candidate) for candidate in candidates]
        return CategorySearchResult(
            search_term=term,
            candidates=tuple(enriched),
            searched_at=utc_now(),
        )

    def get_mercado_category_tree(self, account: ChannelAccountView, category_id: str | None = None) -> MercadoCategoryTreeResult:
        """Read site roots or one verified category branch; never infer missing children."""
        self._require_mercado_account(account)
        pattern = re.compile(re.escape(self._site_id) + r"[0-9]+\Z")
        if category_id is not None and (not isinstance(category_id, str) or not pattern.fullmatch(category_id) or any(ch.isspace() for ch in category_id)):
            raise AdapterInputError("category id is invalid", details={"field": "category_id", "reason": "invalid"})
        try:
            if category_id is None:
                rows = self._client.get_category_root(self._site_id)
                children = []
                for row in rows:
                    cid, name = row.get("id"), row.get("name")
                    if not isinstance(cid, str) or not pattern.fullmatch(cid) or not isinstance(name, str):
                        raise AdapterInputError("channel returned an invalid category tree", details={"field": "category", "reason": "invalid_response"})
                    children.append((cid, clean_required_free_text(name, field="category.name", max_length=500)))
                return MercadoCategoryTreeResult(site_id=self._site_id, current_category=None, children=tuple(children), retrieved_at=utc_now())
            doc = self._client.get_category(category_id)
            if doc.get("id") != category_id or not isinstance(doc.get("name"), str):
                raise AdapterInputError("channel returned an invalid category tree", details={"field": "category", "reason": "invalid_response"})
            raw_path, raw_children = doc.get("path_from_root"), doc.get("children_categories")
            if not isinstance(raw_path, list) or not raw_path or len(raw_path) > 32 or not isinstance(raw_children, list):
                raise AdapterInputError("channel returned an invalid category tree", details={"field": "category", "reason": "invalid_response"})
            path = []
            for item in raw_path:
                if not isinstance(item, Mapping) or not isinstance(item.get("id"), str) or not pattern.fullmatch(item["id"]) or not isinstance(item.get("name"), str):
                    raise AdapterInputError("channel returned an invalid category tree", details={"field": "category", "reason": "invalid_response"})
                path.append({"id": item["id"], "name": clean_required_free_text(item["name"], field="path.name", max_length=500)})
            name = clean_required_free_text(doc["name"], field="category.name", max_length=500)
            if path[-1] != {"id": category_id, "name": name}:
                raise AdapterInputError("channel returned an invalid category tree", details={"field": "category", "reason": "invalid_response"})
            children = []
            for item in raw_children:
                if not isinstance(item, Mapping) or not isinstance(item.get("id"), str) or not pattern.fullmatch(item["id"]) or not isinstance(item.get("name"), str):
                    raise AdapterInputError("channel returned an invalid category tree", details={"field": "category", "reason": "invalid_response"})
                children.append((item["id"], clean_required_free_text(item["name"], field="child.name", max_length=500)))
            settings = doc.get("settings")
            selectable = isinstance(settings, Mapping) and settings.get("listing_allowed") is True and not raw_children
            current = {"category_id": category_id, "name": name, "path_from_root": path, "is_selectable": selectable}
            return MercadoCategoryTreeResult(site_id=self._site_id, current_category=current, children=tuple(children), retrieved_at=utc_now())
        except (TransportFailure, HttpFailure) as exc:
            raise self._channel_error_from_http(exc) if isinstance(exc, HttpFailure) else self._uncertain_from_transport(exc)

    def _enrich_category_path(self, candidate: CategoryCandidate) -> CategoryCandidate:
        """Attach only a category path verified against that exact official detail."""
        try:
            category = self._client.get_category(candidate.category_id)
            if not isinstance(category, Mapping) or str(category.get("id", "")) != candidate.category_id:
                return candidate
            name = category.get("name")
            raw_path = category.get("path_from_root")
            if not isinstance(name, str) or not isinstance(raw_path, list) or len(raw_path) > 32:
                return candidate
            name = clean_required_free_text(name, field="name", max_length=500)
            pattern = re.compile(re.escape(self._site_id) + r"[0-9]+\Z")
            path: list[tuple[str, str]] = []
            for item in raw_path:
                if not isinstance(item, Mapping):
                    return candidate
                item_id, item_name = item.get("id"), item.get("name")
                if (not isinstance(item_id, str) or not pattern.fullmatch(item_id)
                        or not isinstance(item_name, str)):
                    return candidate
                path.append((item_id, clean_required_free_text(item_name, field="path.name", max_length=500)))
            if not path or path[-1] != (candidate.category_id, name) or len(path) > 32:
                return candidate
            return CategoryCandidate(category_id=candidate.category_id, name=name,
                                     path_from_root=tuple(path), path_status="verified")
        except Exception:
            # A failed or malformed detail lookup does not discard an official search result.
            return candidate

    def get_attribute_schema(
        self, account: ChannelAccountView, category_id: str
    ) -> AttributeSchemaResult:
        self._require_mercado_account(account)
        category_id = clean_required_free_text(category_id, field="category_id", max_length=64)
        if re.fullmatch(re.escape(self._site_id) + r"[0-9]+", category_id) is None:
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
            if category_id in rules.SIZE_CHART_REQUIRED_CATEGORIES and attr_id in {"SIZE_GRID_ID", "SIZE_GRID_ROW_ID"}:
                required = True
            conditional_required = bool(
                isinstance(tags, Mapping)
                and (tags.get("conditional_required") is True or tags.get("new_required") is True)
            )
            domain = rules.attribute_domain_names(attribute)
            raw_values = attribute.get("values")
            value_labels = None
            if isinstance(raw_values, list):
                labels_list: list[CategoryAttributeValueLabel] = []
                for value in raw_values:
                    if not isinstance(value, Mapping):
                        continue
                    value_id, label = value.get("id"), value.get("name")
                    if not isinstance(value_id, str) or not isinstance(label, str):
                        continue
                    try:
                        parsed_label = CategoryAttributeValueLabel(value_id=value_id, label=label)
                    except Exception:
                        continue
                    if all(item.value_id != parsed_label.value_id for item in labels_list):
                        labels_list.append(parsed_label)
                labels = tuple(labels_list)
                value_labels = labels or None
            raw_units = attribute.get("allowed_units")
            allowed_units = None
            if isinstance(raw_units, list) and raw_units:
                # Mercado official shape: [{"id": "cm", "name": "cm"}, ...].
                # The stable unit code is the schema value; labels are not guessed.
                unit_ids = tuple(
                    unit.get("id") for unit in raw_units
                    if isinstance(unit, Mapping) and isinstance(unit.get("id"), str)
                )
                if len(unit_ids) == len(raw_units):
                    try:
                        # Validate optional metadata independently so malformed unit
                        # records cannot discard the otherwise usable attribute.
                        allowed_units = CategoryAttribute(
                            attribute_id=attr_id, allowed_units=unit_ids
                        ).allowed_units
                    except Exception:
                        allowed_units = None
            default_unit = attribute.get("default_unit")
            value_max_length = attribute.get("value_max_length")
            name = attribute.get("name")
            if isinstance(name, str):
                try:
                    # Use the DTO validator without allowing malformed optional name
                    # metadata to remove the core attribute from the schema.
                    name = CategoryAttribute(attribute_id=attr_id, name=name).name
                except Exception:
                    name = None
            else:
                name = None
            if not isinstance(default_unit, str) or not default_unit.strip():
                default_unit = None
            else:
                try:
                    default_unit = CategoryAttribute(
                        attribute_id=attr_id, default_unit=default_unit
                    ).default_unit
                except Exception:
                    default_unit = None
            if isinstance(value_max_length, bool) or not isinstance(value_max_length, int) or value_max_length <= 0:
                value_max_length = None
            value_type = attribute.get("value_type")
            allow_custom_value = rules.attribute_allows_custom_value(attribute)
            try:
                attributes.append(
                    CategoryAttribute(
                        attribute_id=attr_id,
                        required=required,
                        conditional_required=conditional_required,
                        domain=domain,
                        value_type=value_type if isinstance(value_type, str) else None,
                        allow_custom_value=allow_custom_value,
                        allow_variations=attr_id in variation_capable_ids,
                        read_only=attr_id in read_only_ids,
                        hierarchy=(attribute.get("hierarchy") if isinstance(attribute.get("hierarchy"), str) and attribute.get("hierarchy") else None),
                        name=name,
                        value_labels=value_labels,
                        allowed_units=allowed_units,
                        default_unit=default_unit if isinstance(default_unit, str) else None,
                        value_max_length=(value_max_length if isinstance(value_max_length, int) and not isinstance(value_max_length, bool) else None),
                    )
                )
            except Exception:
                continue
        return AttributeSchemaResult(
            category_id=category_id,
            attributes=tuple(attributes),
            retrieved_at=utc_now(),
        )

    def get_size_grid_schema(
        self, account: ChannelAccountView, category_id: str, gender: str | None = None, grid_id: str | None = None
    ) -> SizeGridResult:
        """读取类目可用尺码表及真实行；所有调用均为渠道只读查询。"""
        self._require_mercado_account(account)
        category_id = clean_required_free_text(category_id, field="category_id", max_length=64)
        if re.fullmatch(re.escape(self._site_id) + r"[0-9]+", category_id) is None:
            raise ChannelError(ChannelFailureKind.LISTING, "category id must belong to the configured Mercado site", code="category_off_site")
        if grid_id is not None and rules._GRID_ID_RE.fullmatch(grid_id.strip()) is None:
            raise ChannelError(ChannelFailureKind.LISTING, "size grid id is invalid", code="size_grid_invalid")
        grid_id = grid_id.strip() if grid_id is not None else None
        try:
            category = self._client.get_category(category_id)
            raw_attributes = self._client.get_category_attributes(category_id)
            active_doc = self._client.get_active_size_chart_domains(credential_ref=account.credential_ref)
            user = self._client.get_current_user(credential_ref=account.credential_ref)
            domain_id = rules.category_domain_id(category)
            active_domains = active_doc.get("domains") if isinstance(active_doc, Mapping) else ()
            enabled_domains = {
                item.get("domain_id") for item in active_domains
                if isinstance(item, Mapping) and isinstance(item.get("domain_id"), str)
            }
            enabled = domain_id is not None and domain_id in enabled_domains
            static_required = tuple(rules.required_attribute_ids(raw_attributes))
            size_dimension = "SIZE" in rules.variation_attribute_ids(raw_attributes)
            # 服饰 domain 的 SIZE_GRID_ID 必填事实以官方 domain 规则和类目 SIZE
            # 维度共同判定；active_domains 只表示能力启用，不单独推出必填。
            required = bool(category_id in rules.SIZE_CHART_REQUIRED_CATEGORIES or domain_id in rules.SIZE_CHART_DOMAINS or "SIZE_GRID_ID" in static_required)
            if not domain_id or not enabled:
                return SizeGridResult(category_id=category_id, domain_id=domain_id, enabled=enabled, required=required, static_required_attribute_ids=static_required, grids=())
            filters: list[dict[str, Any]] = []
            if gender:
                filters.append({"id": "GENDER", "values": [{"name": gender}]})
            search_doc = ({"charts": [self._client.get_size_chart(grid_id, credential_ref=account.credential_ref)]}
                          if grid_id else self._client.search_size_charts(domain_id=domain_id.split("-", 1)[-1], seller_id=user.get("id"), attributes=filters, credential_ref=account.credential_ref))
        except CredentialFailure as exc:
            raise ChannelError(ChannelFailureKind.AUTHENTICATION, "credential for the account is unavailable", code="credential_unavailable") from exc
        except (TransportFailure, HttpFailure) as exc:
            if isinstance(exc, TransportFailure):
                raise self._uncertain_from_transport(exc) from exc
            raise self._channel_error_from_http(exc) from exc
        raw_charts = search_doc.get("charts")
        if not isinstance(raw_charts, list):
            raise UncertainTransportError(UncertainReasonKind.MALFORMED_RESPONSE, _stable_uncertain_message(UncertainReasonKind.MALFORMED_RESPONSE), method="POST", endpoint="catalog/charts/search")
        grids: list[SizeGrid] = []
        for raw in raw_charts:
            if not isinstance(raw, Mapping):
                continue
            if not isinstance(raw.get("rows"), list) and raw.get("id") is not None:
                try:
                    raw = self._client.get_size_chart(str(raw["id"]), credential_ref=account.credential_ref)
                except (TransportFailure, HttpFailure) as exc:
                    if isinstance(exc, TransportFailure):
                        raise self._uncertain_from_transport(exc) from exc
                    raise self._channel_error_from_http(exc) from exc
            grid_id = raw.get("id")
            if grid_id is None:
                continue
            grid_id = str(grid_id)
            raw_domain = raw.get("domain_id")
            expected_domain = domain_id.removeprefix(self._site_id + "-")
            actual_domain = raw_domain.removeprefix(self._site_id + "-") if isinstance(raw_domain, str) else None
            if raw.get("site_id") != self._site_id or actual_domain != expected_domain:
                raise ChannelError(ChannelFailureKind.LISTING, "size grid does not match the category domain and site", code="size_grid_context_mismatch")
            name_doc = raw.get("names") or raw.get("name")
            if isinstance(name_doc, Mapping):
                name = name_doc.get(self._site_id) or next(iter(name_doc.values()), None)
            else:
                name = name_doc
            if not isinstance(name, str) or not name.strip():
                name = f"Size grid {grid_id}"
            grid_filters: dict[str, str] = {}
            for attr in raw.get("attributes", ()) if isinstance(raw.get("attributes"), list) else ():
                if not isinstance(attr, Mapping) or not isinstance(attr.get("id"), str):
                    continue
                values = attr.get("values")
                if isinstance(values, list) and values and isinstance(values[0], Mapping):
                    value_name = values[0].get("name")
                    if isinstance(value_name, str) and value_name.strip():
                        grid_filters[attr["id"]] = value_name.strip()
            rows: list[SizeGridRow] = []
            raw_rows = raw.get("rows")
            if isinstance(raw_rows, list):
                for index, raw_row in enumerate(raw_rows, start=1):
                    if not isinstance(raw_row, Mapping):
                        continue
                    row_id = raw_row.get("id") or raw_row.get("row_id")
                    if row_id is None:
                        # row_id 是渠道返回的不可替代身份，不能用本地序号伪造。
                        continue
                    size = None
                    filtrable = None
                    measurements: dict[str, str] = {}
                    for attr in raw_row.get("attributes", ()) if isinstance(raw_row.get("attributes"), list) else ():
                        if not isinstance(attr, Mapping) or not isinstance(attr.get("id"), str):
                            continue
                        attr_id = attr["id"]
                        values = attr.get("values")
                        value = values[0] if isinstance(values, list) and values and isinstance(values[0], Mapping) else None
                        if not isinstance(value, Mapping):
                            continue
                        text = value.get("name")
                        struct = value.get("struct")
                        if isinstance(struct, Mapping) and struct.get("number") is not None:
                            text = f"{struct['number']} {struct.get('unit', '')}".strip()
                        if not isinstance(text, str) or not text.strip():
                            continue
                        text = text.strip()
                        if attr_id == "SIZE":
                            size = text
                        elif attr_id == "FILTRABLE_SIZE":
                            filtrable = text
                        elif attr_id not in {"SIZE", "FILTRABLE_SIZE"}:
                            measurements[attr_id] = text
                    if isinstance(size, str):
                        try:
                            rows.append(SizeGridRow(row_id=str(row_id), size=size, filtrable_size=filtrable, measurements=measurements))
                        except Exception:
                            continue
            try:
                grids.append(SizeGrid(grid_id=grid_id, name=name.strip(), domain_id=domain_id.split("-", 1)[-1], site_id=self._site_id, measure_type=raw.get("measure_type") if isinstance(raw.get("measure_type"), str) else None, filters=grid_filters, rows=tuple(rows)))
            except Exception:
                continue
        return SizeGridResult(category_id=category_id, domain_id=domain_id, enabled=enabled, required=required, static_required_attribute_ids=static_required, grids=tuple(grids), retrieved_at=utc_now())

    # ------------------------------------------------------------------
    # Explicit size-grid management port used by the platform application.
    # Results are plain JSON-safe dictionaries; persistence/idempotency belongs
    # to the application service.
    # ------------------------------------------------------------------

    def size_grid_schema(self, account: ChannelAccountView, category_id: str, *, template_attributes: Mapping[str, str] | None = None) -> dict[str, Any]:
        return SizeGridManagement(self).schema(account, category_id, template_attributes=template_attributes)

    def discover_size_grids(self, account: ChannelAccountView, category_id: str, *, grid_id: str | None = None, template_attributes: Mapping[str, str] | None = None) -> dict[str, Any]:
        return SizeGridManagement(self).discover(account, category_id, grid_id=grid_id, template_attributes=template_attributes)

    def preview_size_grid(self, account: ChannelAccountView, category_id: str, *, name: str, template_attributes: Mapping[str, str], rows: Sequence[Mapping[str, Any]], measure_type: str | None = None) -> dict[str, Any]:
        return SizeGridManagement(self).preview(account, category_id, name=name, template_attributes=template_attributes, rows=rows, measure_type=measure_type)

    def create_size_grid(self, account: ChannelAccountView, preview: Mapping[str, Any]) -> dict[str, Any]:
        return SizeGridManagement(self).create(account, preview)

    def rename_size_grid(self, account: ChannelAccountView, grid_id: str, *, name: str) -> dict[str, Any]:
        return SizeGridManagement(self).rename(account, grid_id, name=name)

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
        supported_packaging_attributes: tuple[str, ...] = ()
        if category_doc is not None and raw_attributes is not None:
            supported_packaging_attributes = rules.supported_packaging_attribute_ids(
                plan, raw_attributes
            )
            checked_plan = rules.plan_with_supported_packaging_attributes(
                plan, supported_packaging_attributes
            )
            for finding in rules.check_required_attributes(checked_plan, raw_attributes):
                items.append(self._item_from_finding(finding, fallback_check="required_attributes"))
            for finding in rules.check_packaging_attributes(checked_plan, raw_attributes):
                items.append(self._item_from_finding(finding, fallback_check="packaging_attributes"))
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
        members = getattr(plan, "members", ())
        fixed_bundle_plan = (
            len(members) == 1
            and getattr(members[0], "packaging_kind", None) == "fixed_bundle"
        )
        # Fixed bundles bind their own hero and detail media to the sale member;
        # the platform Application preflight validates those immutable refs and
        # their upload readiness. Ordinary listings still require SKU hero refs.
        if not hero_refs and not fixed_bundle_plan:
            items.append(
                PreflightItemResult(
                    ok=False, check="hero_version_selected", message="plan has no selected hero version"
                )
            )
        if not items:
            items.append(PreflightItemResult(ok=True, check="preflight", message="no checks produced"))
        return PreflightResult(
            items=tuple(items), performed_at=utc_now(),
            supported_packaging_attributes=supported_packaging_attributes,
        )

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

    def read_inventory_quantity(self, account, listing, internal_sku):
        from .inventory import read_quantity
        return read_quantity(self, account, listing, internal_sku)

    def write_inventory_quantity(self, account, listing, internal_sku, quantity, *, expected_quantity=None):
        from .inventory import write_quantity
        return write_quantity(self, account, listing, internal_sku, quantity, expected_quantity=expected_quantity)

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
        if getattr(payload, "payload_schema_version", None) == _FORBIDDEN_DELETE_SCHEMA:
            raise ChannelError(
                ChannelFailureKind.LISTING,
                "forbidden deletion payload is only accepted by the dedicated operation",
                code="forbidden_delete_requires_dedicated_operation",
            )
        payload_doc = self._decode_payload(payload)
        if self._contains_deleted_key(payload_doc):
            raise ChannelError(
                ChannelFailureKind.LISTING,
                "generic listing updates cannot change deletion state",
                code="deleted_field_forbidden",
            )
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

    def delete_forbidden_listing(
        self,
        account: ChannelAccountView,
        listing: ChannelListingView,
        payload: FrozenPayloadView,
    ) -> ListingUpdateResult:
        """只删除构造时显式授权的、处于 forbidden review 的精确 listing。"""
        self._require_mercado_account(account)
        if not self._account_enabled(account):
            raise ChannelError(ChannelFailureKind.ACCOUNT, "account is disabled locally", code="account_disabled")
        external_id = self._listing_external_id(listing)
        self._require_delete_target(account, listing, external_id)
        payload_doc = self._decode_payload(payload)
        if getattr(payload, "payload_schema_version", None) != _FORBIDDEN_DELETE_SCHEMA or payload_doc != {"deleted": "true"}:
            raise ChannelError(
                ChannelFailureKind.LISTING,
                "forbidden deletion requires its exact frozen schema and payload",
                code="forbidden_delete_payload_invalid",
            )

        try:
            current = self._client.get_item(external_id, credential_ref=account.credential_ref)
        except CredentialFailure as exc:
            raise self._channel_error_from_credential(exc) from exc
        except HttpFailure as exc:
            raise self._channel_error_from_http(exc) from exc
        except TransportFailure as exc:
            raise self._uncertain_from_transport(exc) from exc
        self._require_exact_listing_id(current, external_id, phase="before_delete")
        status = current.get("status")
        sub_status = current.get("sub_status")
        if isinstance(sub_status, list) and "deleted" in sub_status:
            return ListingUpdateResult(external_listing_id=external_id, platform_status="deleted")
        if status != "under_review" or not isinstance(sub_status, list) or "forbidden" not in sub_status:
            raise ChannelError(
                ChannelFailureKind.LISTING,
                "listing is not under forbidden review and cannot be deleted by this operation",
                code="forbidden_delete_state_rejected",
            )

        try:
            self._client.put_item(external_id, {"deleted": "true"}, credential_ref=account.credential_ref)
        except CredentialFailure as exc:
            raise self._channel_error_from_credential(exc) from exc
        except HttpFailure as exc:
            raise self._channel_error_from_http(exc) from exc
        except TransportFailure as exc:
            raise self._uncertain_from_transport(exc) from exc

        try:
            final = self._client.get_item(external_id, credential_ref=account.credential_ref)
        except (CredentialFailure, HttpFailure, TransportFailure) as exc:
            raise self._deletion_outcome_unknown("listing deletion read-back failed") from exc
        final_sub_status = final.get("sub_status")
        if (
            final.get("id") != external_id
            or not isinstance(final_sub_status, list)
            or "deleted" not in final_sub_status
        ):
            raise self._deletion_outcome_unknown("listing deletion could not be verified")
        return ListingUpdateResult(external_listing_id=external_id, platform_status="deleted")

    def read_listing_deletion(
        self, account: ChannelAccountView, listing: ChannelListingView
    ) -> ListingUpdateResult:
        """精确白名单 listing 的只读删除对账；平台 404 不代表已删除。"""
        self._require_mercado_account(account)
        external_id = self._listing_external_id(listing)
        self._require_delete_target(account, listing, external_id)
        try:
            item = self._client.get_item(external_id, credential_ref=account.credential_ref)
        except CredentialFailure as exc:
            raise self._channel_error_from_credential(exc) from exc
        except HttpFailure as exc:
            raise self._channel_error_from_http(exc) from exc
        except TransportFailure as exc:
            raise self._uncertain_from_transport(exc) from exc
        self._require_exact_listing_id(item, external_id, phase="deletion_read")
        status = item.get("status")
        sub_status = item.get("sub_status")
        if status == "deleted" and not (isinstance(sub_status, list) and "deleted" in sub_status):
            raise ChannelError(
                ChannelFailureKind.LISTING,
                "listing deletion status lacks the required deleted sub-status marker",
                code="listing_deletion_unverified",
            )
        normalized_status = "deleted" if isinstance(sub_status, list) and "deleted" in sub_status else status if isinstance(status, str) else None
        return ListingUpdateResult(
            external_listing_id=external_id,
            platform_status=normalized_status,
        )

    def _require_delete_target(
        self, account: ChannelAccountView, listing: ChannelListingView, external_id: str
    ) -> None:
        account_key = getattr(account, "channel_account_key", None)
        listing_account_key = getattr(listing, "channel_account_key", None)
        if listing_account_key != account_key:
            raise ChannelError(
                ChannelFailureKind.LISTING,
                "listing does not belong to the selected channel account",
                code="listing_account_mismatch",
            )
        target = (account_key, external_id)
        if target not in self._forbidden_delete_targets:
            raise ChannelError(
                ChannelFailureKind.LISTING,
                "listing is outside the explicit forbidden deletion allowlist",
                code="forbidden_delete_target_not_allowed",
            )

    @staticmethod
    def _contains_deleted_key(value: Any) -> bool:
        if isinstance(value, Mapping):
            return any(
                (isinstance(key, str) and key.casefold() == "deleted")
                or MercadoChannelAdapter._contains_deleted_key(child)
                for key, child in value.items()
            )
        if isinstance(value, (list, tuple)):
            return any(MercadoChannelAdapter._contains_deleted_key(child) for child in value)
        return False

    @staticmethod
    def _require_exact_listing_id(item: Mapping[str, Any], external_id: str, *, phase: str) -> None:
        if item.get("id") != external_id:
            raise ChannelError(
                ChannelFailureKind.LISTING,
                "channel returned a different listing identity",
                code="listing_identity_mismatch",
                details={"phase": phase},
            )

    @staticmethod
    def _deletion_outcome_unknown(message: str) -> UncertainTransportError:
        return UncertainTransportError(
            UncertainReasonKind.RESPONSE_LOST,
            message,
            method="PUT",
            endpoint="items/{id}",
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

    def public_picture_variants(self, account, listing, picture_id):
        """Read derivatives only while the exact picture remains on this listing."""
        self._require_mercado_account(account)
        if not self._account_enabled(account) or account.channel_account_key != listing.channel_account_key:
            raise ValueError("picture account binding mismatch")
        current = self._read_listing_internal(account, listing)
        if not current.found or picture_id not in str(current.values.get("picture_ids", "")).split(","):
            raise ValueError("picture is no longer attached to the source listing")
        doc = self._client.get_picture(picture_id, credential_ref=account.credential_ref)
        variants = doc.get("variations")
        if not isinstance(variants, list) or not 1 <= len(variants) <= 100:
            raise ValueError("invalid picture variations")
        return {"id": doc["id"], "variations": [
            {"size": row.get("size"), "secure_url": row.get("secure_url")}
            for row in variants if isinstance(row, dict)]}

    # ------------------------------------------------------------------
    # 9/10. 描述资源（独立写步骤；2026-09-14 紧急修复）
    # ------------------------------------------------------------------

    def write_description(
        self,
        account: ChannelAccountView,
        listing: ChannelListingView,
        payload: FrozenPayloadView,
    ) -> DescriptionWriteResult:
        """描述写步骤（**单次**渠道写；`/items/{id}/description`，body `plain_text`）。

        顺序（无自动重试、GET 先行）：

        1. 读冻结描述 payload（非描述 payload / 空文本 / 超长 → 分类失败，零 HTTP 写）；
        2. **先 GET** 描述资源：
           - 404（渠道明确无描述）→ POST 创建 → **再 GET 读回**：逐字符相同 →
             ``changed=True``；不同 → ``description_verification_mismatch``；读回 404/
             形状异常 → 不确定传输（写可能已到达）；
           - 200 且文本逐字符相同 → **零写请求**返回 ``changed=False``（核验完成）；
           - 200 且文本不同 → ``description_conflict``（**绝不静默覆盖**）；
           - 200 但缺文本/非 str → 不确定传输（不得当作无描述）；
           - 其它 4xx/5xx → 已分类 ``ChannelError``；超时/断线 → 不确定传输。

        本方法**不**修改 item/价格/图片，也不产生任何占用语义；失败分类与
        ``publish``/``update`` 同一套（Worker 据此落 FAILED/UNKNOWN）。
        """
        self._require_mercado_account(account)
        if not self._account_enabled(account):
            raise ChannelError(
                ChannelFailureKind.ACCOUNT,
                "account is disabled locally",
                code="account_disabled",
            )
        external_id = self._listing_external_id(listing)
        plain_text = self._decode_description_text(payload)
        body = {DESCRIPTION_PLAIN_TEXT_KEY: plain_text}
        try:
            current = self._client.get_item_description(
                external_id, credential_ref=account.credential_ref
            )
        except CredentialFailure as exc:
            raise self._channel_error_from_credential(exc) from exc
        except TransportFailure as exc:
            raise self._uncertain_from_transport(exc) from exc
        except HttpFailure as exc:
            if exc.status != 404:
                raise self._channel_error_from_http(exc) from exc
            return self._create_description(account, external_id, plain_text, body)
        existing = current.get(DESCRIPTION_PLAIN_TEXT_KEY)
        if not isinstance(existing, str):
            raise UncertainTransportError(
                UncertainReasonKind.MALFORMED_RESPONSE,
                _stable_uncertain_message(UncertainReasonKind.MALFORMED_RESPONSE),
                method="GET",
                endpoint="items/{id}/description",
            )
        if existing == plain_text:
            # 既有相同文本：核验完成，零写请求。
            return DescriptionWriteResult(
                external_listing_id=external_id,
                plain_text=plain_text,
                changed=False,
                observed_at=utc_now(),
            )
        # 既有不同文本：绝不覆盖（明确失败，由用户决定）。
        raise ChannelError(
            ChannelFailureKind.LISTING,
            "the listing already has a different description",
            code="description_conflict",
        )

    def read_description(
        self, account: ChannelAccountView, listing: ChannelListingView
    ) -> DescriptionStatusResult:
        """描述**只读**查询（对账依据；不修改渠道与本地）。

        只有渠道明确 404 才返回 ``found=False``；缺文本/非 str 归为不确定传输；
        其它错误由 ``HttpFailure``/``TransportFailure`` 分类，**不得**当作「无描述」。
        """
        self._require_mercado_account(account)
        if not self._account_enabled(account):
            raise ChannelError(
                ChannelFailureKind.ACCOUNT,
                "account is disabled locally",
                code="account_disabled",
            )
        external_id = self._listing_external_id(listing)
        try:
            doc = self._client.get_item_description(
                external_id, credential_ref=account.credential_ref
            )
        except CredentialFailure as exc:
            raise self._channel_error_from_credential(exc) from exc
        except TransportFailure as exc:
            raise self._uncertain_from_transport(exc) from exc
        except HttpFailure as exc:
            if exc.status == 404:
                return DescriptionStatusResult(
                    found=False,
                    external_listing_id=external_id,
                    plain_text=None,
                    observed_at=utc_now(),
                )
            raise self._channel_error_from_http(exc) from exc
        text = doc.get(DESCRIPTION_PLAIN_TEXT_KEY)
        if not isinstance(text, str):
            raise UncertainTransportError(
                UncertainReasonKind.MALFORMED_RESPONSE,
                _stable_uncertain_message(UncertainReasonKind.MALFORMED_RESPONSE),
                method="GET",
                endpoint="items/{id}/description",
            )
        return DescriptionStatusResult(
            found=True,
            external_listing_id=external_id,
            plain_text=text,
            observed_at=utc_now(),
        )

    def _create_description(
        self,
        account: ChannelAccountView,
        external_id: str,
        plain_text: str,
        body: Mapping[str, Any],
    ) -> DescriptionWriteResult:
        """渠道无描述时的 POST 创建 + 读回校验（单次写，不重试）。"""
        try:
            self._client.post_item_description(
                external_id, dict(body), credential_ref=account.credential_ref
            )
        except CredentialFailure as exc:
            raise self._channel_error_from_credential(exc) from exc
        except TransportFailure as exc:
            raise self._uncertain_from_transport(exc) from exc
        except HttpFailure as exc:
            raise self._channel_error_from_http(exc) from exc
        try:
            readback = self._client.get_item_description(
                external_id, credential_ref=account.credential_ref
            )
        except CredentialFailure as exc:
            raise self._channel_error_from_credential(exc) from exc
        except TransportFailure as exc:
            raise self._uncertain_from_transport(exc) from exc
        except HttpFailure as exc:
            raise UncertainTransportError(
                UncertainReasonKind.RESPONSE_LOST,
                _stable_uncertain_message(UncertainReasonKind.RESPONSE_LOST),
                method="GET",
                endpoint="items/{id}/description",
            ) from exc
        readback_text = readback.get(DESCRIPTION_PLAIN_TEXT_KEY)
        if not isinstance(readback_text, str):
            raise UncertainTransportError(
                UncertainReasonKind.RESPONSE_LOST,
                _stable_uncertain_message(UncertainReasonKind.RESPONSE_LOST),
                method="GET",
                endpoint="items/{id}/description",
            )
        if readback_text != plain_text:
            raise ChannelError(
                ChannelFailureKind.LISTING,
                "the channel stored a different description text",
                code="description_verification_mismatch",
            )
        return DescriptionWriteResult(
            external_listing_id=external_id,
            plain_text=plain_text,
            changed=True,
            observed_at=utc_now(),
        )

    def _decode_description_text(self, payload: FrozenPayloadView) -> str:
        """从冻结描述 payload 读纯文本；形状违约/空/超长 fail-closed（零写）。"""
        document = self._decode_payload(payload)
        if not isinstance(document, Mapping):
            raise ChannelError(
                ChannelFailureKind.LISTING,
                "frozen description payload is not a JSON object",
                code="description_payload_invalid",
            )
        text = document.get(DESCRIPTION_PLAIN_TEXT_KEY)
        if not isinstance(text, str) or not text or len(text) > MAX_DESCRIPTION_LENGTH:
            raise ChannelError(
                ChannelFailureKind.LISTING,
                "frozen description payload carries no usable plain text",
                code="description_payload_invalid",
            )
        return text

    # ------------------------------------------------------------------
    # 内部实现
    # ------------------------------------------------------------------

    def read_stock_batch(self, account, listings):
        """Only verified same-seller rows. Invalid or changed items require a fresh single read."""
        self._require_mercado_account(account)
        ids = [self._listing_external_id(row) for row in listings]
        if not 1 <= len(ids) <= 20 or len(ids) != len(set(ids)):
            raise ValueError("invalid stock batch")
        try:
            user = self._client.get_current_user(credential_ref=account.credential_ref)
            seller = str(user.get("id"))
            if not seller.isdigit() or user.get("site_id") != "MLC":
                return {}
            if len(ids) == 1:
                item = self._client.get_item(
                    ids[0], credential_ref=account.credential_ref
                )
                docs = [{"code": 200, "body": item}]
            else:
                docs = self._client.get_items(
                    ids, credential_ref=account.credential_ref
                )
        except CredentialFailure as exc:
            raise self._channel_error_from_credential(exc) from exc
        except HttpFailure as exc:
            raise self._channel_error_from_http(exc) from exc
        except TransportFailure as exc:
            raise self._uncertain_from_transport(exc) from exc
        if not isinstance(docs, list):
            return {}
        found, seen = {}, set()
        for doc in docs:
            if not isinstance(doc, dict) or not isinstance(doc.get("body"), dict):
                continue
            body = doc["body"]
            key = body.get("id")
            if key not in ids:
                continue
            if key in seen:
                found.pop(key, None)
                continue
            seen.add(key)
            if (
                doc.get("code") != 200
                or str(body.get("seller_id")) != seller
                or body.get("site_id") != "MLC"
                or body.get("status") != "active"
                or body.get("sub_status") != []
                or type(body.get("available_quantity")) is not int
                or body["available_quantity"] <= 0
                or not isinstance(body.get("variations"), list)
            ):
                continue
            variants = body["variations"]
            if any(
                not isinstance(v, dict)
                or not str(v.get("id")).isdigit()
                or type(v.get("available_quantity")) is not int
                or v["available_quantity"] < 0
                for v in variants
            ):
                continue
            if len({str(v["id"]) for v in variants}) != len(variants):
                continue
            values = rules.observed_item_values(body)
            values["moderation.query_status"] = "skipped"
            found[key] = ListingStatusResult(
                found=True,
                external_listing_id=key,
                observed_at=utc_now(),
                values=values,
            )
        return found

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
        try:
            moderation_records = self._client.get_last_moderation(
                external_id, credential_ref=account.credential_ref
            )
        except CredentialFailure:
            values.update(moderations.failed_moderation_values("authentication"))
        except HttpFailure as exc:
            error_code = (
                "not_found"
                if exc.status == 404
                else "authentication"
                if exc.status in {401, 403}
                else "rate_limited"
                if exc.status == 429
                else "unavailable"
                if exc.status >= 500
                else "http_error"
            )
            values.update(moderations.failed_moderation_values(error_code))
        except TransportFailure as exc:
            values.update(moderations.failed_moderation_values(exc.reason.value))
        else:
            try:
                values.update(moderations.observed_moderation_values(moderation_records))
            except ValueError:
                values.update(moderations.failed_moderation_values("malformed_response"))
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
