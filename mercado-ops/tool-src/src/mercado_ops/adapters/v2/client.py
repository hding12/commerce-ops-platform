"""Meli REST 端点薄封装（执行面；不做自动重试、不持有凭证值）。

- URL 构造集中在 ``MeliClient``；站点固定为 ``MLC``（本 Adapter 首版只支持
  Mercado Libre Chile，V2 14 渠道 token 首版仅 ``mercado_libre``）。
- 认证：只有需要写/账号的端点（``/users/me``、``/items*``）注入
  ``Authorization: Bearer <token>``，token 由注入的 ``TokenProvider`` 按
  ``credential_ref`` 解析——Adapter 与 client **从不持有/记录 token 值**。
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
"""

from __future__ import annotations

import json
import unicodedata
import uuid
from enum import Enum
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

# Authorization header 中访问 token 的合理上界（超长一律按非法 token 拒绝，
# 避免畸形/滥用值进入 header）。
MAX_TOKEN_LENGTH = 512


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
            token = self._resolve_token(credential_ref or "")
            headers["authorization"] = f"Bearer {token}"
        if body_doc is not None:
            body_bytes = json.dumps(body_doc, ensure_ascii=False).encode("utf-8")
        exchange = self._transport.request(
            method, url, headers=headers, body_bytes=body_bytes
        )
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
