"""Paris 平台响应/载荷的确定性解析（纯函数，S6-03）。

只做**结构解析**与稳定 token 归一，不做 IO、不做任何写。所有字段名来自既有
paris-ops 客户端/命令与设计记录中对 Paris 响应形状的约定；解析失败由调用方按
合同分类（响应不可解析 → 不确定传输 ``response_parse_failed``；结构校验失败 →
局部 ``ChannelError``）。示例/字段一律为渠道官方字段，不涉及真实凭据。
"""

from __future__ import annotations

import base64
import binascii
import json
import re
import unicodedata
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

# 创建响应中商品外部 id 的候选键（**确定性顺序**；允许嵌套在 product 对象内）。
_PRODUCT_ID_KEYS: tuple[str, ...] = ("id", "productId", "product_id")

# 审核态（statusApproval）与渠道态（status）的稳定 token 集合。
_APPROVAL_TOKENS = frozenset({"approved", "pending", "rejected"})
_STATUS_TOKENS = frozenset(
    {"enabled", "disabled", "locked", "deleted", "inactive", "suspended"}
)


def parse_frozen_payload_document(payload_bytes: bytes) -> dict[str, Any]:
    """把冻结 payload 字节解析为 JSON object（非 dict/非法 JSON 抛 ValueError）。

    只接受顶层 object（Paris 写载荷均为 object）；错误信息不带正文内容。
    """
    try:
        text = payload_bytes.decode("utf-8")
        parsed = json.loads(text)
    except (UnicodeDecodeError, ValueError, json.JSONDecodeError) as exc:
        raise ValueError("frozen payload is not utf-8 json") from exc
    if not isinstance(parsed, dict):
        raise ValueError("frozen payload must be a json object")
    return parsed


def extract_product_external_id(document: Mapping[str, Any]) -> str | None:
    """从创建/读回响应确定性提取商品外部 id（候选键顺序固定，不猜测）。

    顺序：顶层 ``id``/``productId``/``product_id`` → 嵌套 ``product`` 对象同键。
    找到的第一个非空字符串即返回；都没有返回 None（调用方按不确定传输解析失败
    处理，禁止猜测/拼装）。
    """
    for candidate in (document, document.get("product") if isinstance(document.get("product"), dict) else None):
        if not isinstance(candidate, Mapping):
            continue
        for key in _PRODUCT_ID_KEYS:
            value = candidate.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


def _unwrap_list_container(data: Any) -> list[Any]:
    """解析集合响应容器：``{results|data: [...]}`` 或直接 list。"""
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("results", "data"):
            value = data.get(key)
            if isinstance(value, list):
                return value
    return []


def _identity(value: Any) -> str:
    """取条目稳定身份字段（id/familyId 等），非空字符串才返回。"""
    if isinstance(value, str) and value.strip():
        return value.strip()
    return ""


_FAMILY_SEARCH_STOPWORDS = frozenset({
    "de", "del", "la", "las", "el", "los", "y", "para", "con", "sin", "en",
    "un", "una", "unos", "unas", "set", "pack", "unidad", "unidades",
})


def _family_search_text(value: str) -> str:
    return "".join(char for char in unicodedata.normalize("NFKD", value.casefold())
                   if not unicodedata.combining(char))


def _family_search_words(value: str) -> set[str]:
    # Conservative Spanish plural folding for candidate discovery only, never IDs.
    return {word[:-1] if len(word) > 4 and word.endswith("s") else word
            for word in re.findall(r"[^\W\d_]+", value)
            if len(word) > 2 and word not in _FAMILY_SEARCH_STOPWORDS}


def family_candidates(data: Any, search_term: str) -> list[tuple[str, str]]:
    """官方家族按完整词/关键词检索；精确匹配优先，再按标题词位置与覆盖率排序。

    支持商品标题、重音和简单复数，不生成类目、不自动确认；无命中返回空。
    空查询保留官方顺序。相同相关度也保持官方顺序。
    """
    term = _family_search_text((search_term or "").strip())
    words = _family_search_words(term)
    ordered_words = [next(iter(_family_search_words(word)), "")
                     for word in re.findall(r"[^\W\d_]+", term)]
    candidates: list[tuple[tuple[float, ...], str, str]] = []
    for entry in _unwrap_list_container(data):
        if not isinstance(entry, dict):
            continue
        category_id = _identity(entry.get("id") or entry.get("familyId"))
        name = _identity(entry.get("name") or entry.get("label") or entry.get("description"))
        if not category_id or not name:
            continue
        normalized_name = _family_search_text(name)
        name_words = _family_search_words(normalized_name)
        exact = term == category_id.casefold() or term == normalized_name
        substring = bool(term) and (term in category_id.casefold() or term in normalized_name)
        overlap = len(words & name_words)
        if term and not (exact or substring or overlap):
            continue
        first_match = next((index for index, word in enumerate(ordered_words)
                            if word in name_words), len(ordered_words))
        score = (float(exact), float(substring), -float(first_match),
                 overlap / max(len(name_words), 1), float(overlap))
        candidates.append((score, category_id, name))
    candidates.sort(key=lambda item: item[0], reverse=True)
    return [(category_id, name) for _, category_id, name in candidates]


def family_ids(data: Any) -> set[str]:
    """官方 families 结果的所有 family id（用于类目存在性实时检查）。"""
    result: set[str] = set()
    for entry in _unwrap_list_container(data):
        if not isinstance(entry, dict):
            continue
        category_id = _identity(entry.get("id") or entry.get("familyId"))
        if category_id:
            result.add(category_id)
    return result


def attribute_schema_items(data: Any, *, family_id: str | None = None) -> list[dict[str, Any]]:
    """解析官方 attributes 单页，保留名称、类型、枚举 ID 与标签。

    endpoint 已按 family 过滤。familyAttributes[].id 与
    attributeValidation.id 都是映射身份；多条映射仅在 required/type/length/status
    语义相同时合并。完整分页由 Adapter 根据 paging.total 校验。
    """
    entries = data if isinstance(data, list) else data.get("results") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return []
    items: list[dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        attribute_id = _identity(entry.get("id"))
        if not attribute_id:
            continue
        required = entry.get("required", entry.get("isRequired"))
        if required is not None and not isinstance(required, bool):
            required = None
        read_only = entry.get("readOnly", entry.get("isReadOnly", False))
        if not isinstance(read_only, bool):
            raise ValueError("attribute readOnly must be a bool")
        value_type_raw = entry.get("type")
        value_max_length = None
        attribute_enabled = True
        family_scope_ambiguous = False
        family_attributes = entry.get("familyAttributes")
        if family_attributes is not None:
            if not isinstance(family_attributes, list) or any(not isinstance(row, dict) for row in family_attributes):
                raise ValueError("familyAttributes must be a list of objects")
            keyed_rows = [row for row in family_attributes if _identity(row.get("id"))]
            if len(keyed_rows) != len(family_attributes):
                raise ValueError("family attribute identity is required")
            # The endpoint is already queried by family. familyAttributes[].id is
            # a mapping identity, not the family ID; attributeValidation.id is a
            # validation identity. Multiple mappings are safe only when their
            # effective contract agrees.
            validation_rows = [row.get("attributeValidation") for row in family_attributes]
            if not validation_rows:
                family_scope_ambiguous = True
            elif any(not isinstance(validation, dict) for validation in validation_rows):
                family_scope_ambiguous = True
            else:
                def semantics(validation: dict[str, Any]) -> str:
                    attribute_type = validation.get("attributeType")
                    if not isinstance(attribute_type, dict):
                        return "invalid"
                    return json.dumps({
                        "isRequired": validation.get("isRequired"),
                        "length": validation.get("length"),
                        "attributeType": {
                            "name": attribute_type.get("name"),
                            "code": attribute_type.get("code"),
                            "status": attribute_type.get("status"),
                        },
                    }, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
                canonical = {semantics(validation) for validation in validation_rows}
                if len(canonical) != 1:
                    family_scope_ambiguous = True
                else:
                    validation = validation_rows[0]
                    required = validation.get("isRequired")
                    if not isinstance(required, bool):
                        required = None
                    raw_length = validation.get("length")
                    if (isinstance(raw_length, bool) or not isinstance(raw_length, int)
                            or raw_length < 0):
                        family_scope_ambiguous = True
                    attribute_type = validation.get("attributeType")
                    if not isinstance(attribute_type, dict):
                        family_scope_ambiguous = True
                    else:
                        value_type_raw = attribute_type.get("code")
                        if isinstance(value_type_raw, str):
                            value_type_raw = value_type_raw.strip().lower()
                        status = attribute_type.get("status")
                        if status is not None:
                            attribute_enabled = isinstance(status, str) and status.strip().upper() == "ENABLED"
                        if (isinstance(raw_length, int) and not isinstance(raw_length, bool)
                                and raw_length > 0):
                            value_max_length = raw_length
        raw_options = entry.get("attributeOptions")
        domain = None
        value_labels = None
        if raw_options is not None:
            if not isinstance(raw_options, list):
                raise ValueError("attributeOptions must be a list")
            domain, value_labels = [], []
            for option in raw_options:
                if not isinstance(option, dict):
                    raise ValueError("attribute option must be an object")
                option_id = _identity(option.get("id"))
                option_name = option.get("name")
                if not option_id or not isinstance(option_name, str) or not option_name.strip():
                    raise ValueError("attribute option identity and name are required")
                domain.append(option_id)
                value_labels.append({"value_id": option_id, "label": option_name.strip()})
        name, attr_type = entry.get("name"), value_type_raw
        if name is not None and (not isinstance(name, str) or not name.strip()):
            name = None
        if attr_type is not None and (not isinstance(attr_type, str) or not attr_type.strip()):
            attr_type = None
        normalized_type = attr_type.strip().lower() if isinstance(attr_type, str) else None
        scalar_types = {"text", "string", "textarea", "richtext", "rich_text", "number", "decimal", "float", "integer", "int", "boolean", "bool"}
        # OpenAPI documents type as a plain string (no enum). These type tokens are
        # legacy-observed/explicitly handled; unknown tokens with no domain evidence
        # remain unavailable instead of becoming free text.
        unavailable = (read_only or not attribute_enabled or family_scope_ambiguous
                       or (not domain and normalized_type not in scalar_types))
        if raw_options == [] and normalized_type in scalar_types:
            domain = value_labels = None
        if unavailable:
            domain = value_labels = None
        items.append({
            "attribute_id": attribute_id, "required": required,
            "name": name.strip() if isinstance(name, str) else None,
            "value_type": attr_type.strip() if isinstance(attr_type, str) else None,
            "domain": domain, "value_labels": value_labels, "read_only": unavailable,
            "value_max_length": value_max_length,
        })
    return items


def category_tree_items(data: Any) -> list[dict[str, Any]]:
    """解析官方 categories 单页 results[{id,name,path,isSelectable}]。"""
    entries = data if isinstance(data, list) else data.get("results") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        raise ValueError("category results must be a list")
    result = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("category result must be an object")
        category_id, name = _identity(entry.get("id")), entry.get("name")
        path, selectable = entry.get("path"), entry.get("isSelectable")
        if not category_id or not isinstance(name, str) or not name.strip():
            raise ValueError("category identity and name are required")
        if path is not None and not isinstance(path, str):
            raise ValueError("category path must be a string")
        if selectable is not None and not isinstance(selectable, bool):
            raise ValueError("category isSelectable must be a bool")
        result.append({"category_id": category_id, "name": name.strip(), "path": path, "is_selectable": selectable})
    return result

def parse_product_view(data: Any) -> dict[str, Any]:
    """公共 ``GET /v2/products/{id}`` 读回的统一归一视图（纯解析）。

    容忍 ``{...}`` 或 ``{product: {...}}`` 嵌套；变体列表取
    ``variants``（可能位于 product 对象内）。返回：
    ``{external_id, name, seller_sku, status, approval, family, category,
    images, rejection_reasons, channels, variants}``，每个 variant 归一为
    ``{external_id, sku, official_sku, seller_sku, status, approval,
    media_count, images, attributes, color, size, rejection_reasons, quantity}``
    （缺失字段为 None/0，不做默认猜测；兼容字段 ``sku`` 仍优先取 seller SKU，
    ``official_sku`` 单独保留官方 ``sku``）。
    ``channels`` 只保留官方 id/name/url；依 id 稳定去重，缺字段不推断关联。
    """
    root: dict[str, Any] = {}
    if isinstance(data, dict):
        root = data
        nested = root.get("product")
        if isinstance(nested, dict):
            merged: dict[str, Any] = dict(nested)
            for key, value in root.items():
                if key not in merged and key != "product":
                    merged[key] = value
            root = merged
    if not isinstance(root, dict):
        root = {}

    variants: list[dict[str, Any]] = []
    for entry in root.get("variants", []) or []:
        if not isinstance(entry, dict):
            continue
        variants.append(_normalize_variant(entry))

    channels: list[dict[str, str | None]] = []
    seen_channel_ids: set[str] = set()
    raw_channels = root.get("channels")
    if isinstance(raw_channels, list):
        for entry in raw_channels:
            if not isinstance(entry, dict):
                continue
            channel_id = _identity(entry.get("id"))
            name = _identity(entry.get("name")) or None
            url = _identity(entry.get("url")) or None
            if not channel_id or channel_id in seen_channel_ids:
                continue
            seen_channel_ids.add(channel_id)
            channels.append({"id": channel_id, "name": name, "url": url})

    family = root.get("family") if isinstance(root.get("family"), dict) else {}
    category = root.get("category") if isinstance(root.get("category"), dict) else {}
    product_images = _parse_product_images(root.get("medias"))
    product_image_source = "product" if product_images else None
    if not product_images and variants:
        # Paris detail payload often stores the official product images on variants.
        product_images = list(variants[0]["images"])
        if product_images:
            product_image_source = "first_variant"

    return {
        "external_id": _identity(root.get("id") or root.get("productId")),
        "name": _token_or_none(root.get("name")),
        "seller_sku": _token_or_none(root.get("sellerSku")),
        "status": _token_or_none(root.get("status")),
        "approval": _token_or_none(root.get("statusApproval")),
        "family": {"name": _token_or_none(family.get("name"))},
        "category": {
            "id": _identity(category.get("id")) or None,
            "name": _token_or_none(category.get("name")),
        },
        "images": product_images,
        "image_source": product_image_source,
        "rejection_reasons": _parse_rejection_reasons(root.get("rejectionReasons")),
        "channels": channels,
        "variants": variants,
    }


def _normalize_variant(entry: dict[str, Any]) -> dict[str, Any]:
    sku = _identity(
        entry.get("skuSeller")
        or entry.get("sellerSku")
        or entry.get("sku")
        or entry.get("skuId")
        or entry.get("id")
    )
    media_count = 0
    medias = entry.get("medias")
    if isinstance(medias, list):
        media_count = len(medias)
    quantity: int | None = None
    raw_quantity = entry.get("quantity", entry.get("stock"))
    if isinstance(raw_quantity, int) and not isinstance(raw_quantity, bool):
        quantity = raw_quantity
    attributes: list[dict[str, str]] = []
    color = None
    size = None
    raw_attributes = entry.get("attributes")
    if isinstance(raw_attributes, list):
        for attribute in raw_attributes:
            if not isinstance(attribute, dict):
                continue
            name = _token_or_none(attribute.get("name"))
            option = _token_or_none(attribute.get("optionName"))
            if name is None or option is None:
                continue
            attributes.append({"name": name, "option": option})
            normalized_name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii").lower()
            if normalized_name in {"color", "colour"}:
                color = option
            elif normalized_name in {"talla", "size"}:
                size = option

    return {
        "external_id": _identity(entry.get("id")),
        "name": _token_or_none(entry.get("name")),
        "sku": sku,
        "official_sku": _token_or_none(entry.get("sku")),
        "seller_sku": _token_or_none(entry.get("skuSeller") or entry.get("sellerSku")),
        "status": _token_or_none(entry.get("status")),
        "approval": _token_or_none(entry.get("statusApproval")),
        "media_count": media_count,
        "images": _parse_product_images(medias),
        "attributes": attributes,
        "color": color,
        "size": size,
        "rejection_reasons": _parse_rejection_reasons(entry.get("rejectionReasons")),
        "quantity": quantity,
        "prices": _parse_variant_prices(entry.get("prices")),
    }


def _parse_variant_prices(value: Any) -> list[dict[str, Any]]:
    """Project only observed price values and their official identities."""
    if not isinstance(value, list):
        return []
    prices = []
    for item in value:
        if not isinstance(item, dict):
            continue
        amount = item.get("value")
        if type(amount) is not int or not 0 <= amount <= 2**31 - 1:
            continue
        row: dict[str, Any] = {"value": amount}
        for key, raw in (("id", item.get("id")), ("type_id", (item.get("type") or {}).get("id")
                         if isinstance(item.get("type"), dict) else None),
                         ("store_price_id", (item.get("storePrice") or {}).get("id")
                          if isinstance(item.get("storePrice"), dict) else None)):
            if isinstance(raw, str) and raw.strip():
                row[key] = raw.strip()
        prices.append(row)
    return prices


def _parse_product_images(value: Any) -> list[str]:
    """保留官方图片 src，按 position 排序；URL 安全校验由展示层执行。"""
    if not isinstance(value, list):
        return []
    entries = [(index, item) for index, item in enumerate(value) if isinstance(item, dict)]
    entries.sort(key=lambda pair: (
        pair[1].get("position") if isinstance(pair[1].get("position"), int) else 2**31,
        pair[0],
    ))
    return [src for _, item in entries if (src := _identity(item.get("src")))]


def _parse_rejection_reasons(value: Any) -> list[dict[str, str]]:
    if not isinstance(value, list):
        return []
    result = []
    for item in value:
        if not isinstance(item, dict):
            continue
        reason: dict[str, str] = {}
        for source, target in (("code", "code"), ("message", "message"), ("variantSku", "variant_sku")):
            normalized = _token_or_none(item.get(source))
            if normalized:
                reason[target] = normalized
        if reason:
            result.append(reason)
    return result


def _token_or_none(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def normalize_platform_status(
    *,
    approval: str | None = None,
    channel_status: str | None = None,
) -> str:
    """把 Paris 审核态/渠道态归一到稳定展示 token（确定性；未知 → ``pending``）。

    - ``statusApproval`` 的 ``approved``/``pending``/``rejected`` 原样采用；
    - 否则 ``status``（ENABLED/DISABLED/LOCKED/…）小写采用；
    - 两者都不可识别 → ``pending``（观测为「传播/审核中」，不是失败、不自动重发）。
    """
    if approval is not None:
        lowered = approval.lower()
        if lowered in _APPROVAL_TOKENS:
            return lowered
    if channel_status is not None:
        lowered = channel_status.lower()
        if lowered in _STATUS_TOKENS:
            return lowered
    return "pending"


def worst_approval(tokens: Sequence[str | None]) -> str:
    """多变体审核态聚合为最差 token（拒绝 > 待审 > 通过 > unknown，确定性）。

    ``None``/不可识别按 ``unknown`` 参与聚合（不伪装成实时通过）。
    """
    levels = {"rejected": 3, "pending": 2, "approved": 1}
    worst = 0
    result = "unknown"
    for token in tokens:
        if not isinstance(token, str):
            continue
        level = levels.get(token.lower())
        if level is not None and level > worst:
            worst = level
            result = token.lower()
    return result


def parse_stock_by_sku(data: Any) -> tuple[bool, int | None]:
    """``GET /v2/stock/sku/{sku}`` 响应解析 → ``(visible, quantity|None)``。

    visible 仅在能定位到非空 quantity 时成立；找不到条目（新 SKU 传播中/不存在）
    返回 ``(False, None)``——这是**观测事实**，调用方不得当作失败或触发重发。
    """
    candidates = _unwrap_list_container(data)
    for entry in candidates:
        if not isinstance(entry, dict):
            continue
        quantity = entry.get("quantity")
        if isinstance(quantity, int) and not isinstance(quantity, bool):
            return True, quantity
    if isinstance(data, dict):
        quantity = data.get("quantity")
        if isinstance(quantity, int) and not isinstance(quantity, bool):
            return True, quantity
    return False, None


def parse_jwt_exp(token: str | None) -> datetime | None:
    """尽力解析 accessToken JWT payload 的 ``exp``（秒时间戳）→ tz-aware datetime。

    解析失败/无 exp/非标准 JWT 一律返回 None（到期时间属可选信息，不猜测）。
    """
    if not isinstance(token, str) or not token:
        return None
    segments = token.split(".")
    if len(segments) < 2:
        return None
    try:
        padded = segments[1] + "=" * (-len(segments[1]) % 4)
        payload_text = base64.urlsafe_b64decode(padded).decode("utf-8")
        payload = json.loads(payload_text)
    except (binascii.Error, UnicodeDecodeError, ValueError, json.JSONDecodeError):
        return None
    exp = payload.get("exp")
    if not isinstance(exp, int) or isinstance(exp, bool):
        return None
    try:
        return datetime.fromtimestamp(exp, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
