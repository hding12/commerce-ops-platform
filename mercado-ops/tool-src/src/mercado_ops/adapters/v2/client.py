"""Meli REST 端点薄封装（执行面；不做自动重试、不持有凭证值）。

- URL 构造集中在 ``MeliClient``；站点固定为 ``MLC``（本 Adapter 首版只支持
  Mercado Libre Chile，V2 14 渠道 token 首版仅 ``mercado_libre``）。
- 认证：只有需要写/账号的端点（``/users/me``、``/items*``）注入
  ``Authorization: Bearer <token>``，token 由注入的 ``TokenProvider`` 按
  ``credential_ref`` 解析——Adapter 与 client **从不持有/记录 token 值**。
- 类目/属性只读端点（``/categories*``、``/sites/*/domain_discovery*``）为官方
  公开端点，不注入凭证 header。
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
"""

from __future__ import annotations

import json
import uuid
from typing import Any, Protocol

from ._clean import is_identifier_shaped
from .transport import (
    HttpExchange,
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


def extract_error_identifier(body_bytes: bytes) -> str | None:
    """从 Meli 错误正文**只提取稳定标识符形状**的 ``code``/``error``/``cause`` 值。

    失败/非标识符/疑似自由文本一律返回 None（message 永不回显正文）。
    """
    if not body_bytes:
        return None
    try:
        parsed = json.loads(body_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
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
    """Meli REST 薄客户端（注入传输与 token provider；无自动重试）。"""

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

    # -- 内部 ---------------------------------------------------------------

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        auth_required: bool = False,
        credential_ref: str | None = None,
        body_doc: Any = None,
    ) -> Any:
        url = self._api_base_url + path
        headers: dict[str, str] = {
            "accept": "application/json",
            "content-type": "application/json",
            "x-request-id": uuid.uuid4().hex,
        }
        body_bytes: bytes | None = None
        if auth_required:
            if self._token_provider is None:
                raise ValueError("auth-required call without a token provider")
            token = self._token_provider.token_for(credential_ref or "")
            if not token or not isinstance(token, str):
                raise ValueError("token provider returned an empty token")
            headers["authorization"] = f"Bearer {token}"
        if body_doc is not None:
            body_bytes = json.dumps(body_doc, ensure_ascii=False).encode("utf-8")
        exchange = self._transport.request(
            method, url, headers=headers, body_bytes=body_bytes
        )
        return self._decode_json(exchange, method=method)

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
