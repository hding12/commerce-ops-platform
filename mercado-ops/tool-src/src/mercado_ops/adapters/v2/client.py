"""Meli REST 端点薄封装（执行面；不做自动重试、不持有凭证值）。

- URL 构造集中在 ``MeliClient``；站点固定为 ``MLC``（本 Adapter 首版只支持
  Mercado Libre Chile，V2 14 渠道 token 首版仅 ``mercado_libre``）。
- 认证：只有需要写/账号的端点（``/users/me``、``/items*``、
  ``/pictures/items/upload``）注入 ``Authorization: Bearer <token>``，token 由
  注入的 ``TokenProvider`` 按 ``credential_ref`` 解析——Adapter 与 client **从不
  持有/记录 token 值**。
- 凭证失败边界：auth_required 请求解析 token 时，provider 缺失/抛任意异常/返回
  非法 token（非 str、空值、首尾或任意空白/控制字符、超长）一律映射为固定安全
  的 ``CredentialFailure``，且**每次请求恰好调用一次** TokenProvider；失败发生在
  任何 HTTP 发送之前，异常 str/repr 不含 credential_ref、token 值或底层异常。
- 类目/属性只读端点（``/categories*``、``/sites/*/domain_discovery*``）为官方
  公开端点，不解析 token、不注入凭证 header。
- 成功：返回解码后的 JSON 文档（dict/list）。失败：直接透出传输层的
  ``HttpFailure``/``TransportFailure``（由 Adapter 按合同归一）；2xx 但正文
  丢失/不可解码按不确定传输处理（``response_lost``/``malformed_response``）。
- 安全：client 不把正文写入任何错误/日志；需要渠道错误标识符时由调用方经
  ``extract_error_identifier`` 只提取稳定标识符形状的字段。

端点与请求/响应形状（fake fixture 依据，与既有 CLI 实测保持一致）：

- ``GET /users/me`` → ``{"id": "<int>", "nickname": "..."}``
- ``GET /sites/MLC/domain_discovery/search?q=<term>&limit=8`` → 候选数组；每项
  ``category_id``/``category_name`` 或 ``id``/``name``（官方返回键兼容解析）。
- ``GET /categories/{category_id}`` → 类目文档（``id``/``name``/``path_from_root``/
  ``settings.domain_id``/``settings.max_pictures_per_item``…）。
- ``GET /categories/{category_id}/attributes`` → 属性数组（``id``/``name``/
  ``tags``/``values``）。
- ``POST /items``（写）→ item 文档（含 ``id``/``status``/``permalink``）。
- ``PUT /items/{id}``（写）→ 更新后 item 文档。
- ``GET /items/{id}``（读）→ item 文档。
- ``GET /moderations/last_moderation/{id}-ITM``（读；需账号 token）→ 最近审核数组。
- ``POST /pictures/items/upload``（写；multipart/form-data，字段名固定 ``file``）
  → JSON object；只校验并返回其 ``id``（渠道 picture_id，标识符形状）。文件名
  由受控 MIME 决定；空/畸形/不安全响应映射为既有稳定 ``TransportFailure``。
"""

from __future__ import annotations

import json
import re
import random
import time
import unicodedata
import uuid
from enum import Enum
from typing import Any, Protocol

from ._clean import invalid, is_identifier_shaped
from .transport import (
    HttpExchange,
    HttpFailure,
    HttpTransport,
    TransportFailure,
    TransportFailureReason,
    UrllibJsonTransport,
)


class TokenProvider(Protocol):
    """按账号 ``credential_ref`` 解析访问 token 的注入式凭证源。

    实现位于平台基础设施层（本包不读真实 token/凭证文件）；返回值**只用于
    Authorization header**，绝不进入错误/快照/日志。
    """

    def token_for(self, credential_ref: str) -> str: ...


DEFAULT_API_BASE_URL = "https://api.mercadolibre.com"
DEFAULT_SITE_ID = "MLC"
DOMAIN_DISCOVERY_LIMIT = 8
ITEM_STATUS_ACTIVE = "active"
ITEM_STATUS_PAUSED = "paused"

# 官方图片上传端点路径（multipart/form-data，需账号 token）。
PICTURE_UPLOAD_PATH = "/pictures/items/upload"
# multipart 固定字段名：只允许 "file"，绝不使用任何用户提供的字段名。
PICTURE_UPLOAD_FIELD_NAME = "file"
# 受控 MIME 白名单 → （固定文件名, 发送的 part content-type）。文件名只由受控
# MIME 派生（image.jpg/png/webp），不读取、不采用用户输入的文件名或路径。
_PICTURE_UPLOAD_PARTS: dict[str, tuple[str, str]] = {
    "image/jpeg": ("image.jpg", "image/jpeg"),
    "image/png": ("image.png", "image/png"),
    "image/webp": ("image.webp", "image/webp"),
}

# Authorization header 中访问 token 的合理上界（超长一律按非法 token 拒绝，
# 避免畸形/滥用值进入 header）。
MAX_TOKEN_LENGTH = 512
MAX_ERROR_CAUSE_CODES = 8
MAX_ERROR_CAUSE_CODE_LENGTH = 160


def _token_character_unsafe(ch: str) -> bool:
    """token 字符守卫：空白字符或 Unicode 控制/格式类字符一律禁止。

    覆盖首尾及内部空白（Zs/Zl/Zp 及 \\t\\n\\v\\f\\r）与控制类字符
    （Cc 含 NUL/DEL/C1、Cf 含零宽格式符），杜绝 header 注入与不可见字符混入。
    """
    if ch.isspace():
        return True
    return unicodedata.category(ch) in {"Cc", "Cf"}


def _token_shape_invalid(token: str) -> bool:
    """token 形状守卫：空值/首尾空白/任意空白或控制字符/超长一律非法。

    返回 True 时由调用方统一抛 ``CredentialFailure``；函数自身不记录 token。
    """
    if not token:
        return True
    if token != token.strip():
        return True
    if len(token) > MAX_TOKEN_LENGTH:
        return True
    return any(_token_character_unsafe(ch) for ch in token)


class CredentialFailureReason(str, Enum):
    """凭证解析失败的固定 token（client 内部边界；不携带凭证/路径信息）。"""

    PROVIDER_MISSING = "provider_missing"
    PROVIDER_ERROR = "provider_error"
    INVALID_TOKEN = "invalid_token"


class CredentialFailure(Exception):
    """渠道凭证解析失败（client 层内部边界；固定安全）。

    auth_required 请求解析访问 token 失败时由 ``MeliClient`` 抛出：provider
    缺失、provider 抛任意异常、或返回非法 token（非 str、空值、含首尾/任意
    空白或控制字符、超长）。

    安全：异常只携带固定 reason token 与稳定 message；``str``/``repr`` 永不含
    credential_ref、token 值或底层异常（底层异常可能携带路径/secret，故不回显
    也不链入 cause）。Adapter 收到后转为已分类的 ``ChannelError``（check_account
    则返回 authorized=false 的安全结果），不发送任何 HTTP。
    """

    def __init__(self, reason: object, message: str) -> None:
        if isinstance(reason, CredentialFailureReason):
            parsed = reason
        elif isinstance(reason, str):
            try:
                parsed = CredentialFailureReason(reason)
            except ValueError as exc:
                raise ValueError(f"unknown credential failure reason: {reason!r}") from exc
        else:
            raise ValueError("reason must be a string")
        super().__init__(message)
        self.reason = parsed
        self.message = message

    def __repr__(self) -> str:
        return f"CredentialFailure(reason={self.reason.value})"


def _decoded_error_document(body_bytes: bytes) -> Any:
    if not body_bytes:
        return None
    try:
        return json.loads(body_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None


def extract_error_cause_codes(body_bytes: bytes) -> tuple[str, ...]:
    """Extract a bounded allowlist of identifier-shaped cause codes only.

    Error response messages and arbitrary fields are deliberately ignored.  The
    result is suitable for ``ChannelError.details`` and never contains the raw
    response body.
    """
    parsed = _decoded_error_document(body_bytes)
    if not isinstance(parsed, dict):
        return ()
    causes = parsed.get("cause")
    if isinstance(causes, dict):
        causes = [causes]
    if not isinstance(causes, list):
        return ()
    result: list[str] = []
    for cause in causes:
        if not isinstance(cause, dict):
            continue
        code = cause.get("code")
        if not isinstance(code, str):
            continue
        cleaned = code.strip()
        if (
            cleaned
            and len(cleaned) <= MAX_ERROR_CAUSE_CODE_LENGTH
            and is_identifier_shaped(cleaned, max_length=MAX_ERROR_CAUSE_CODE_LENGTH)
            and cleaned not in result
        ):
            result.append(cleaned)
        if len(result) >= MAX_ERROR_CAUSE_CODES:
            break
    return tuple(result)


def extract_error_identifier(body_bytes: bytes) -> str | None:
    """从 Meli 错误正文**只提取稳定标识符形状**的 ``code``/``error``/``cause`` 值。

    失败/非标识符/疑似自由文本一律返回 None（message 永不回显正文）。
    """
    parsed = _decoded_error_document(body_bytes)
    if parsed is None:
        return None
    candidates: list[Any] = []
    if isinstance(parsed, dict):
        for key in ("code", "error"):
            value = parsed.get(key)
            if isinstance(value, str):
                candidates.append(value)
        causes = parsed.get("cause")
        if isinstance(causes, list):
            for cause in causes:
                if isinstance(cause, dict):
                    code = cause.get("code")
                    if isinstance(code, str):
                        candidates.append(code)
    elif isinstance(parsed, list):
        for item in parsed:
            if isinstance(item, dict):
                code = item.get("code")
                if isinstance(code, str):
                    candidates.append(code)
    for candidate in candidates:
        cleaned = candidate.strip()
        if cleaned and is_identifier_shaped(cleaned):
            return cleaned
    return None


class MeliClient:
    """Meli REST client; only the explicit item-validation 429 path retries."""

    def __init__(
        self,
        *,
        transport: HttpTransport | None = None,
        token_provider: TokenProvider | None = None,
        api_base_url: str = DEFAULT_API_BASE_URL,
        site_id: str = DEFAULT_SITE_ID,
    ) -> None:
        self._transport: HttpTransport = transport or UrllibJsonTransport()
        self._token_provider = token_provider
        self._api_base_url = api_base_url.rstrip("/")
        self._site_id = site_id

    # -- 端点 ---------------------------------------------------------------

    def get_current_user(self, *, credential_ref: str) -> dict[str, Any]:
        doc = self._request_json(
            "GET", "/users/me", auth_required=True, credential_ref=credential_ref
        )
        if not isinstance(doc, dict):
            raise TransportFailure(
                TransportFailureReason.MALFORMED_RESPONSE,
                "channel returned a non-object user document",
                method="GET",
                endpoint="users/me",
            )
        return doc

    def validate_item(self, *, credential_ref: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Run Mercado's pre-publish validator; only explicit 429s are retried."""
        retry_attempts = 0
        retry_delays = (1.0, 2.0, 4.0)
        retry_wait_budget = 8.0
        request_payload = dict(payload)
        try:
            while True:
                try:
                    doc = self._request_json(
                        "POST", "/items/validate", auth_required=True,
                        credential_ref=credential_ref, body_doc=request_payload,
                        allow_empty_204=True,
                    )
                    break
                except HttpFailure as exc:
                    if exc.status != 429 or getattr(exc,"local_deferred",False) or retry_attempts >= len(retry_delays):
                        return self._validation_http_failure(exc, retry_attempts)
                    delay = retry_delays[retry_attempts] + random.uniform(0.0, 0.25)
                    if delay > retry_wait_budget:
                        return self._validation_http_failure(exc, retry_attempts)
                    time.sleep(delay)
                    retry_wait_budget -= delay
                    retry_attempts += 1
            if doc is None:  # this endpoint's documented 204 No Content success only
                return {"ok": True, "warnings": [], "http_status": 204,
                        "retry_attempts": retry_attempts}
            if not isinstance(doc, dict):
                raise TransportFailure(TransportFailureReason.MALFORMED_RESPONSE, "validation response was not an object")
            if doc.get("error") or doc.get("cause"):
                causes = doc.get("cause")
                if not isinstance(causes, list) or not causes or any(
                    not isinstance(item, dict) or item.get("type") != "warning" or not isinstance(item.get("code"), str) or not is_identifier_shaped(item["code"]) for item in causes
                ):
                    body_bytes = json.dumps(doc).encode()
                    failure = {"ok": False, "reason": "official_validation_failed",
                               "exception_type": "OfficialValidationResponse",
                               "cause_codes": list(extract_error_cause_codes(body_bytes))}
                    identifier = extract_error_identifier(body_bytes)
                    if identifier is not None:
                        failure["identifier"] = identifier
                    return failure
            return {"ok": True, "warnings": [], "retry_attempts": retry_attempts}
        except HttpFailure as exc:
            return self._validation_http_failure(exc, retry_attempts)
        except TransportFailure as exc:
            return {"ok": False, "reason": exc.reason.value,
                    "exception_type": "TransportFailure", "retry_attempts": retry_attempts}

    @staticmethod
    def _validation_http_failure(exc: HttpFailure, retry_attempts: int) -> dict[str, Any]:
        failure: dict[str, Any] = {
            "ok": False, "http_status": exc.status, "exception_type": "HttpFailure",
            "cause_codes": list(extract_error_cause_codes(exc.body_bytes)),
            "retry_attempts": retry_attempts,
        }
        identifier = extract_error_identifier(exc.body_bytes)
        if identifier is not None:
            failure["identifier"] = identifier
        if exc.status != 400:
            return failure
        parsed = _decoded_error_document(exc.body_bytes)
        causes = parsed.get("cause") if isinstance(parsed, dict) else None
        if not isinstance(causes, list) or not causes:
            return failure
        codes: list[str] = []
        for cause in causes:
            if not isinstance(cause, dict) or cause.get("type") != "warning":
                return failure
            code = cause.get("code")
            if not isinstance(code, str) or not is_identifier_shaped(code.strip()):
                return failure
            codes.append(code.strip())
        return {"ok": True, "warnings": codes[:8], "http_status": 400,
                "exception_type": "HttpFailure", "retry_attempts": retry_attempts}

    def search_categories(self, search_term: str) -> list[dict[str, Any]]:
        from urllib.parse import quote

        query = quote(search_term.strip())
        url = f"/sites/{self._site_id}/domain_discovery/search?q={query}&limit={DOMAIN_DISCOVERY_LIMIT}"
        doc = self._request_json("GET", url)
        if not isinstance(doc, list):
            raise TransportFailure(
                TransportFailureReason.MALFORMED_RESPONSE,
                "channel returned a non-list category search document",
                method="GET",
                endpoint="domain_discovery/search",
            )
        return doc

    def get_category(self, category_id: str) -> dict[str, Any]:
        doc = self._request_json("GET", f"/categories/{category_id}")
        if not isinstance(doc, dict):
            raise TransportFailure(
                TransportFailureReason.MALFORMED_RESPONSE,
                "channel returned a non-object category document",
                method="GET",
                endpoint="categories/{id}",
            )
        return doc

    def get_category_root(self, site_id: str) -> list[dict[str, Any]]:
        """Return official root categories for one site (read-only GET)."""
        if not isinstance(site_id, str) or not re.fullmatch(r"ML[A-Z]", site_id):
            raise ValueError("site_id is invalid")
        doc = self._request_json("GET", f"/sites/{site_id}/categories")
        if not isinstance(doc, list) or any(not isinstance(item, dict) for item in doc):
            raise TransportFailure(
                TransportFailureReason.MALFORMED_RESPONSE,
                "channel returned an invalid category root document",
                method="GET", endpoint="sites/{site_id}/categories",
            )
        return doc

    def get_category_attributes(self, category_id: str) -> list[dict[str, Any]]:
        doc = self._request_json("GET", f"/categories/{category_id}/attributes")
        if not isinstance(doc, list):
            raise TransportFailure(
                TransportFailureReason.MALFORMED_RESPONSE,
                "channel returned a non-list attribute document",
                method="GET",
                endpoint="categories/{id}/attributes",
            )
        return doc

    def get_active_size_chart_domains(self, *, credential_ref: str) -> dict[str, Any]:
        """读取站点当前启用的尺码表 domain（官方公开只读端点）。"""
        doc = self._request_json("GET", f"/catalog/charts/{self._site_id}/configurations/active_domains", auth_required=True, credential_ref=credential_ref)
        if not isinstance(doc, dict):
            raise TransportFailure(
                TransportFailureReason.MALFORMED_RESPONSE,
                "channel returned a non-object active size chart document",
                method="GET",
                endpoint="catalog/charts/{site}/configurations/active_domains",
            )
        return doc

    def search_size_charts(
        self,
        *,
        domain_id: str,
        seller_id: int | str,
        attributes: list[dict[str, Any]] | None = None,
        credential_ref: str,
    ) -> dict[str, Any]:
        """按类目 domain 查询账号可见尺码表及真实 rows（搜索为只读）。"""
        body = {
            "domain_id": domain_id,
            "site_id": self._site_id,
            "seller_id": seller_id,
            "type": "SPECIFIC",
            "attributes": list(attributes or []),
        }
        doc = self._request_json(
            "POST",
            "/catalog/charts/search?offset=0&limit=100",
            auth_required=True,
            credential_ref=credential_ref,
            body_doc=body,
        )
        if not isinstance(doc, dict):
            raise TransportFailure(
                TransportFailureReason.MALFORMED_RESPONSE,
                "channel returned a non-object size chart search document",
                method="POST",
                endpoint="catalog/charts/search",
            )
        return doc

    def search_size_charts_all(
        self, *, domain_id: str, seller_id: int | str,
        attributes: list[dict[str, Any]] | None = None, credential_ref: str,
    ) -> dict[str, Any]:
        """Search every page; incomplete or inconsistent paging fails closed."""
        limit = 100
        charts: list[Any] = []
        offset = 0
        expected_total: int | None = None
        while expected_total is None or offset < expected_total:
            body = {"domain_id": domain_id, "site_id": self._site_id, "seller_id": seller_id,
                    "type": "SPECIFIC", "attributes": list(attributes or [])}
            doc = self._request_json(
                "POST", f"/catalog/charts/search?offset={offset}&limit={limit}",
                auth_required=True, credential_ref=credential_ref, body_doc=body,
            )
            if not isinstance(doc, dict) or not isinstance(doc.get("charts"), list) or not isinstance(doc.get("paging"), dict):
                raise TransportFailure(TransportFailureReason.MALFORMED_RESPONSE, "channel returned incomplete size chart paging", method="POST", endpoint="catalog/charts/search")
            paging = doc["paging"]
            total, page_offset, page_limit = paging.get("total"), paging.get("offset"), paging.get("limit")
            if any(isinstance(value, bool) or not isinstance(value, int) for value in (total, page_offset, page_limit)) or total < 0 or page_offset != offset or page_limit <= 0 or page_limit > limit:
                raise TransportFailure(TransportFailureReason.MALFORMED_RESPONSE, "channel returned invalid size chart paging", method="POST", endpoint="catalog/charts/search")
            if expected_total is None:
                expected_total = total
            expected_count = min(page_limit, max(total - offset, 0))
            if total != expected_total or len(doc["charts"]) != expected_count:
                raise TransportFailure(TransportFailureReason.MALFORMED_RESPONSE, "channel returned inconsistent size chart paging", method="POST", endpoint="catalog/charts/search")
            if any(not isinstance(item, dict) or item.get("id") is None for item in doc["charts"]):
                raise TransportFailure(TransportFailureReason.MALFORMED_RESPONSE, "channel returned an invalid size chart page", method="POST", endpoint="catalog/charts/search")
            charts.extend(doc["charts"])
            ids = [str(item["id"]) for item in charts]
            if len(ids) != len(set(ids)):
                raise TransportFailure(TransportFailureReason.MALFORMED_RESPONSE, "channel returned duplicate size chart ids", method="POST", endpoint="catalog/charts/search")
            if offset + page_limit >= expected_total:
                break
            offset += page_limit
            if len(charts) > 100_000:
                raise TransportFailure(TransportFailureReason.MALFORMED_RESPONSE, "size chart paging exceeded the safe result bound", method="POST", endpoint="catalog/charts/search")
        return {"charts": charts, "paging": {"total": expected_total or 0, "offset": 0, "limit": limit}}

    def get_size_chart(self, grid_id: str, *, credential_ref: str) -> dict[str, Any]:
        doc = self._request_json(
            "GET", f"/catalog/charts/{grid_id}", auth_required=True, credential_ref=credential_ref
        )
        if not isinstance(doc, dict):
            raise TransportFailure(TransportFailureReason.MALFORMED_RESPONSE, "channel returned a non-object size chart document", method="GET", endpoint="catalog/charts/{id}")
        return doc

    def get_domain_technical_specs(self, domain_id: str, *, credential_ref: str) -> dict[str, Any]:
        """Read the official domain input schema used to build size grids."""
        doc = self._request_json(
            "GET", f"/domains/{domain_id}/technical_specs",
            auth_required=True, credential_ref=credential_ref,
        )
        if not isinstance(doc, dict):
            raise TransportFailure(TransportFailureReason.MALFORMED_RESPONSE, "channel returned a non-object domain technical specification", method="GET", endpoint="domains/{id}/technical_specs")
        return doc

    def get_size_grid_technical_specs(
        self, domain_id: str, attributes: list[dict[str, Any]], *, credential_ref: str
    ) -> dict[str, Any]:
        """Resolve the official grid schema for explicit template attributes."""
        doc = self._request_json(
            "POST", f"/domains/{domain_id}/technical_specs?section=grids",
            auth_required=True, credential_ref=credential_ref,
            body_doc={"attributes": attributes},
        )
        if not isinstance(doc, dict):
            raise TransportFailure(TransportFailureReason.MALFORMED_RESPONSE, "channel returned a non-object size grid specification", method="POST", endpoint="domains/{id}/technical_specs")
        return doc

    def create_size_chart(self, payload_doc: dict[str, Any], *, credential_ref: str) -> dict[str, Any]:
        """Create one size chart. The caller must treat transport failure as UNKNOWN."""
        doc = self._request_json("POST", "/catalog/charts", auth_required=True, credential_ref=credential_ref, body_doc=payload_doc)
        if not isinstance(doc, dict):
            raise TransportFailure(TransportFailureReason.MALFORMED_RESPONSE, "channel returned a non-object created size chart", method="POST", endpoint="catalog/charts")
        return doc

    def rename_size_chart(self, grid_id: str, name: str, *, credential_ref: str) -> dict[str, Any]:
        """Rename a chart using the official names-only update contract."""
        doc = self._request_json(
            "PUT", f"/catalog/charts/{grid_id}", auth_required=True,
            credential_ref=credential_ref,
            body_doc={"names": {self._site_id: name}},
        )
        if not isinstance(doc, dict):
            raise TransportFailure(TransportFailureReason.MALFORMED_RESPONSE, "channel returned a non-object renamed size chart", method="PUT", endpoint="catalog/charts/{id}")
        return doc

    def post_item(self, payload_doc: Any, *, credential_ref: str) -> dict[str, Any]:
        doc = self._request_json(
            "POST", "/items", auth_required=True, credential_ref=credential_ref, body_doc=payload_doc
        )
        if not isinstance(doc, dict):
            raise TransportFailure(
                TransportFailureReason.MALFORMED_RESPONSE,
                "channel returned a non-object item document",
                method="POST",
                endpoint="items",
            )
        return doc

    def put_item(self, item_id: str, payload_doc: Any, *, credential_ref: str) -> dict[str, Any]:
        doc = self._request_json(
            "PUT",
            f"/items/{item_id}",
            auth_required=True,
            credential_ref=credential_ref,
            body_doc=payload_doc,
        )
        if not isinstance(doc, dict):
            raise TransportFailure(
                TransportFailureReason.MALFORMED_RESPONSE,
                "channel returned a non-object item document",
                method="PUT",
                endpoint="items/{id}",
            )
        return doc

    def get_items(self, ids, *, credential_ref):
        import re

        if (
            not 1 <= len(ids) <= 20
            or len(ids) != len(set(ids))
            or not all(re.fullmatch(r"MLC[0-9]+", item) for item in ids)
        ):
            raise ValueError("invalid multiget selection")
        return self._request_json(
            "GET",
            "/items/bulk?ids=" + ",".join(ids),
            auth_required=True,
            credential_ref=credential_ref,
        )

    def get_item(self, item_id: str, *, credential_ref: str) -> dict[str, Any]:
        doc = self._request_json(
            "GET", f"/items/{item_id}", auth_required=True, credential_ref=credential_ref
        )
        if not isinstance(doc, dict):
            raise TransportFailure(
                TransportFailureReason.MALFORMED_RESPONSE,
                "channel returned a non-object item document",
                method="GET",
                endpoint="items/{id}",
            )
        return doc

    def get_picture(self, picture_id: str, *, credential_ref: str) -> dict[str, Any]:
        """Read official derivatives for one already-bound picture; never construct URLs."""
        import re
        if not isinstance(picture_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,150}", picture_id):
            raise ValueError("invalid picture identity")
        doc = self._request_json("GET", f"/pictures/{picture_id}",
                                 auth_required=True, credential_ref=credential_ref)
        if not isinstance(doc, dict) or doc.get("id") != picture_id:
            raise TransportFailure(TransportFailureReason.MALFORMED_RESPONSE,
                "picture identity mismatch", method="GET", endpoint="pictures/{id}")
        return doc

    def get_inventory_user_product_items(self, seller_id: int, user_product_id: str, *, credential_ref: str) -> dict[str, Any]:
        """Read only the links sharing this UP; callers require complete singleton evidence."""
        import re
        if type(seller_id) is not int or seller_id <= 0 or not isinstance(user_product_id, str) or not re.fullmatch(r"ML[A-Z]U[0-9]+", user_product_id):
            raise ValueError("invalid inventory identity")
        doc = self._request_json("GET", f"/users/{seller_id}/items/search?user_product_id={user_product_id}",
                                 auth_required=True, credential_ref=credential_ref)
        if not isinstance(doc, dict):
            raise TransportFailure(TransportFailureReason.MALFORMED_RESPONSE, "inventory links response invalid", method="GET", endpoint="inventory")
        return doc

    def get_inventory_user_product_stock(self, user_product_id: str, *, credential_ref: str) -> dict[str, Any]:
        import re
        if not isinstance(user_product_id, str) or not re.fullmatch(r"ML[A-Z]U[0-9]+", user_product_id):
            raise ValueError("invalid inventory identity")
        doc = self._request_json("GET", f"/user-products/{user_product_id}/stock", auth_required=True, credential_ref=credential_ref)
        if not isinstance(doc, dict):
            raise TransportFailure(TransportFailureReason.MALFORMED_RESPONSE, "inventory stock response invalid", method="GET", endpoint="inventory")
        return doc

    def get_last_moderation(self, item_id: str, *, credential_ref: str) -> list[Any]:
        """读取单个 listing 最近审核记录；官方路径要求外部 ID 带 ``-ITM``。"""
        doc = self._request_json(
            "GET",
            f"/moderations/last_moderation/{item_id}-ITM",
            auth_required=True,
            credential_ref=credential_ref,
        )
        if not isinstance(doc, list):
            raise TransportFailure(
                TransportFailureReason.MALFORMED_RESPONSE,
                "channel returned a non-list moderation document",
                method="GET",
                endpoint="moderations/last_moderation/{id}-ITM",
            )
        return doc

    # -- 描述资源（独立 /items/{id}/description；无重试） ---------------------

    def get_item_description(self, item_id: str, *, credential_ref: str) -> dict[str, Any]:
        """只读读取描述资源；404 原样抛 ``HttpFailure``（由 Adapter 判定无描述）。"""
        doc = self._request_json(
            "GET",
            f"/items/{item_id}/description",
            auth_required=True,
            credential_ref=credential_ref,
        )
        if not isinstance(doc, dict):
            raise TransportFailure(
                TransportFailureReason.MALFORMED_RESPONSE,
                "channel returned a non-object description document",
                method="GET",
                endpoint="items/{id}/description",
            )
        return doc

    def post_item_description(
        self, item_id: str, payload_doc: Any, *, credential_ref: str
    ) -> dict[str, Any]:
        """创建描述资源（body 恒为 ``{"plain_text": ...}``）；恰发一次，不重试。"""
        doc = self._request_json(
            "POST",
            f"/items/{item_id}/description",
            auth_required=True,
            credential_ref=credential_ref,
            body_doc=payload_doc,
        )
        if not isinstance(doc, dict):
            raise TransportFailure(
                TransportFailureReason.MALFORMED_RESPONSE,
                "channel returned a non-object description document",
                method="POST",
                endpoint="items/{id}/description",
            )
        return doc

    def put_item_description(
        self, item_id: str, payload_doc: Any, *, credential_ref: str
    ) -> dict[str, Any]:
        """更新描述资源（body 恒为 ``{"plain_text": ...}``）；恰发一次，不重试。"""
        doc = self._request_json(
            "PUT",
            f"/items/{item_id}/description",
            auth_required=True,
            credential_ref=credential_ref,
            body_doc=payload_doc,
        )
        if not isinstance(doc, dict):
            raise TransportFailure(
                TransportFailureReason.MALFORMED_RESPONSE,
                "channel returned a non-object description document",
                method="PUT",
                endpoint="items/{id}/description",
            )
        return doc

    def upload_picture(
        self, *, data: bytes, mime_type: str, credential_ref: str
    ) -> str:
        """上传单张内存图片到 Meli（``POST /pictures/items/upload``）。

        窄安全原语：

        - 输入仅为内存 ``data`` 字节、受控 ``mime_type`` 与 ``credential_ref``；
          不接受、不读取任何文件路径，不记录原图/token/credential_ref/响应正文。
        - multipart 字段名固定为 ``file``；文件名只由受控 MIME 决定
          （image.jpg / image.png / image.webp）。
        - 非 bytes / 空内容 / 未知 MIME 一律在解析 token 与发送 HTTP **之前**
          fail-closed（``InvalidArgumentError``；details 只含 field/reason，不回显
          输入值）。
        - token 恰好解析一次；恰好发送一次 POST；4xx/5xx/timeout/disconnect 原样
          透出（``HttpFailure``/``TransportFailure``），**绝不自动重试**。
        - 成功：仅当 2xx 正文为 JSON object 且 ``id`` 为安全非空标识符时返回该
          ``picture_id`` 字符串；空正文/非 JSON/错误形状/不安全 id 映射为既有稳定
          ``TransportFailure``（RESPONSE_LOST/MALFORMED_RESPONSE），不回显正文。
        """
        filename, part_content_type = _picture_upload_part(mime_type)
        if not isinstance(data, bytes):
            raise invalid("data", "not_bytes", "picture data must be raw bytes")
        if not data:
            raise invalid("data", "empty", "picture data must not be empty")
        token = self._resolve_token(credential_ref)
        boundary = uuid.uuid4().hex
        body = _build_picture_multipart(
            boundary=boundary,
            field_name=PICTURE_UPLOAD_FIELD_NAME,
            filename=filename,
            content_type=part_content_type,
            data=data,
        )
        url = self._api_base_url + PICTURE_UPLOAD_PATH
        headers: dict[str, str] = {
            "accept": "application/json",
            "content-type": f"multipart/form-data; boundary={boundary}",
            "x-request-id": uuid.uuid4().hex,
            "authorization": f"Bearer {token}",
        }
        exchange = self._transport.request(
            "POST", url, headers=headers, body_bytes=body
        )
        doc = self._decode_json(exchange, method="POST")
        if not isinstance(doc, dict):
            raise TransportFailure(
                TransportFailureReason.MALFORMED_RESPONSE,
                "channel returned a non-object picture upload document",
                method="POST",
                endpoint=_path_token(exchange),
            )
        picture_id = doc.get("id")
        if not isinstance(picture_id, str) or not is_identifier_shaped(picture_id):
            raise TransportFailure(
                TransportFailureReason.MALFORMED_RESPONSE,
                "channel returned an invalid picture id",
                method="POST",
                endpoint=_path_token(exchange),
            )
        return picture_id

    # -- 内部 ---------------------------------------------------------------

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        auth_required: bool = False,
        credential_ref: str | None = None,
        body_doc: Any = None,
        allow_empty_204: bool = False,
    ) -> Any:
        url = self._api_base_url + path
        headers: dict[str, str] = {
            "accept": "application/json",
            "content-type": "application/json",
            "x-request-id": uuid.uuid4().hex,
        }
        body_bytes: bytes | None = None
        if auth_required:
            token = self._resolve_token(credential_ref or "")
            headers["authorization"] = f"Bearer {token}"
        if body_doc is not None:
            body_bytes = json.dumps(body_doc, ensure_ascii=False).encode("utf-8")
        exchange = self._transport.request(
            method, url, headers=headers, body_bytes=body_bytes
        )
        if allow_empty_204 and exchange.status == 204 and not exchange.body_bytes:
            return None
        return self._decode_json(exchange, method=method)

    def _resolve_token(self, credential_ref: str) -> str:
        """auth_required 请求的 token 解析：**恰好一次** provider 调用。

        provider 缺失、provider 抛任意异常、或返回非法 token（非 str、空值、
        首尾/任意空白或控制字符、超长）统一映射为 ``CredentialFailure``；任何
        失败都发生在 HTTP 发送之前，异常不含 credential_ref/token 值/底层异常
        （底层异常可能携带路径/secret，不链入 cause）。
        """
        if self._token_provider is None:
            raise CredentialFailure(
                CredentialFailureReason.PROVIDER_MISSING,
                "no credential provider is configured",
            )
        try:
            token = self._token_provider.token_for(credential_ref)
        except Exception:
            raise CredentialFailure(
                CredentialFailureReason.PROVIDER_ERROR,
                "credential provider failed to resolve the account token",
            ) from None
        if not isinstance(token, str) or _token_shape_invalid(token):
            raise CredentialFailure(
                CredentialFailureReason.INVALID_TOKEN,
                "credential provider returned an invalid token",
            )
        return token

    def _decode_json(self, exchange: HttpExchange, *, method: str) -> Any:
        body = exchange.body_bytes
        if not body:
            raise TransportFailure(
                TransportFailureReason.RESPONSE_LOST,
                "channel returned an empty response body",
                method=method,
                endpoint=_path_token(exchange),
            )
        try:
            return json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise TransportFailure(
                TransportFailureReason.MALFORMED_RESPONSE,
                "channel response body could not be decoded",
                method=method,
                endpoint=_path_token(exchange),
            ) from exc


def _path_token(exchange: HttpExchange) -> str | None:
    return None


def _picture_upload_part(mime_type: object) -> tuple[str, str]:
    """受控 MIME 白名单查找（fail-closed）。

    只接受精确的规范小写 MIME（image/jpeg|png|webp）；未知/变体/非 str 一律抛
    ``InvalidArgumentError``（details 只含 field/reason，不回显输入值）。返回
    （固定文件名, 发送的 part content-type），文件名不来自任何用户输入。
    """
    if not isinstance(mime_type, str) or mime_type not in _PICTURE_UPLOAD_PARTS:
        raise invalid(
            "mime_type", "unsupported", "picture mime type is not supported"
        )
    return _PICTURE_UPLOAD_PARTS[mime_type]


def _build_picture_multipart(
    *,
    boundary: str,
    field_name: str,
    filename: str,
    content_type: str,
    data: bytes,
) -> bytes:
    """构造单 part 的 multipart/form-data 正文（标准库无 multipart 编码器）。

    part 结构：``--<boundary>`` 开头，固定 ``name=<field_name>`` 与受控
    ``filename``，随后原样携带 ``data``；正文以 closing boundary 加**最终 CRLF**
    结束（``\r\n--<boundary>--\r\n``，与仓库既有实测上传实现一致）。字段名与
    文件名均为受控常量，不拼接任何用户输入。boundary 由调用方以 uuid hex 生成。
    """
    head = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{field_name}"; '
        f'filename="{filename}"\r\n'
        f"Content-Type: {content_type}\r\n"
        "\r\n"
    ).encode("ascii")
    tail = f"\r\n--{boundary}--\r\n".encode("ascii")
    return head + data + tail
