"""OpenAI-compatible Provider（V2 S3-02，plans/2026-09-05-v2-stage3-intake-ai-interface-contract.md §3）。

LM Studio 与 OpenAI-compatible Remote **共用**本 Provider 实现（同一 Provider
Port）：差异只由 ``ProfileSnapshot.provider_kind`` 在构造期冻结（Remote 仅 HTTPS；
LM Studio 仅 loopback HTTP/HTTPS）。

本模块只用 Python 标准库 + ``application.ai`` 合同；**不打开文件、不遍历目录、
不导入渠道 adapter / Repository / shell / 数据库 / Web / Worker / CLI**。
HTTP 传输经注入 ``HttpTransport`` 提供，测试使用 fake transport（不访问网络）。

行为约定：

- 单次调用：``complete`` 每次调用恰好发送一个 ``POST <base_url>/chat/completions``；
  不重试、不切换模型、不降级、不 sleep。
- API key 只在**调用瞬间**按 ``credential_ref`` 经注入 ``CredentialResolver``
  解析并放入 ``Authorization: Bearer <key>``；``credential_ref`` 为 None（LM
  Studio 常见）时**不发送** Authorization 头、也不调用 resolver。解析失败 / 空
  key / 含空白或控制字符的 key → ``ProviderCredentialError``（不回显 ref/key）。
- 显式 ``timeout_seconds`` 原样传给 Transport（fake 记录断言）。
- text 输入为 user 文本（prompt + 可选 Structured context JSON）；vision 媒体按
  输入顺序转 ``image_url`` data URL（``data:<mime>;base64,...``）。
- 响应只取 HTTP 200 + ``choices[0].message.content`` 原始文本；非 200、坏 JSON、
  缺 choices/message/content → ``ProviderTransportError``（message 静态，不回显
  远端 body）。timeout/网络错误分别映射 ``ProviderTimeoutError`` /
  ``ProviderTransportError``。
- 请求体 JSON 序列化确定性（sort_keys + 紧凑分隔符），同输入必同字节。
"""

from __future__ import annotations

import base64
import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from commerce_ops.application.ai import (
    AiRunRequest,
    ProviderConfigurationError,
    ProviderCredentialError,
    ProviderKind,
    ProviderTextResponse,
    ProviderTimeoutError,
    ProviderTransportError,
)
from commerce_ops.application.ai.contracts import CredentialResolver

from commerce_ops.application.ai.validation import json_stable_dumps

# 保留 body 键：parameters 不得覆盖（避免 operator 参数破坏请求语义）。
_RESERVED_BODY_KEYS = frozenset({"model", "messages", "stream"})

_MAX_BODY_BYTES = 64 * 1024 * 1024
_MAX_RESPONSE_BYTES = 16 * 1024 * 1024
_MAX_BEARER_KEY_CHARS = 4096

_CHAT_COMPLETIONS_PATH = "/chat/completions"

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")


@dataclass(frozen=True, slots=True)
class TransportResponse:
    """Transport 返回：HTTP 状态码 + 原始响应体 bytes。"""

    status: int
    body: bytes


@runtime_checkable
class HttpTransport(Protocol):
    """可注入 HTTP Transport Port（infrastructure 侧）。

    ``post_json`` 只发一次 POST；网络层错误直接抛出（``TimeoutError`` /
    ``OSError`` / ``URLError`` 等），由 Provider 映射为稳定 Provider 异常。
    HTTP 错误响应（4xx/5xx）以 ``TransportResponse`` 返回，不抛。
    """

    def post_json(
        self,
        url: str,
        *,
        headers: dict[str, str],
        payload_bytes: bytes,
        timeout_seconds: float,
    ) -> TransportResponse:
        """发送 JSON POST；返回状态码与原始 body。"""


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """拒绝一切重定向：3xx 走受控非 200 路径，Authorization 不得跟随离开 base_url。"""

    def redirect_request(
        self,
        req: Any,
        fp: Any,
        code: int,
        msg: Any,
        headers: Any,
        newurl: str,
    ) -> None:
        return None


class UrllibHttpTransport:
    """stdlib urllib 实现的默认 Transport（真实网络；测试一律注入 fake opener）。

    - 显式 ``timeout_seconds`` 原样传给 ``opener.open``。
    - **禁止自动重定向**：opener 用 ``_NoRedirectHandler`` 替换默认的自动跟随
      handler，3xx 作为受控 ``TransportResponse`` 返回（不泄漏 Authorization）。
    - 响应体超过 ``_MAX_RESPONSE_BYTES`` 视为传输错误（抛 ``OSError``）。
    - HTTPError（含被拒的 3xx）读取受限 body 后以 ``TransportResponse`` 返回；
      URLError / OSError / TimeoutError 上抛（由 Provider 映射为稳定错误）。
    """

    _MAX_RESPONSE_BYTES = _MAX_RESPONSE_BYTES

    def __init__(self) -> None:
        self._opener: urllib.request.OpenerDirector = urllib.request.build_opener(_NoRedirectHandler)

    def post_json(
        self,
        url: str,
        *,
        headers: dict[str, str],
        payload_bytes: bytes,
        timeout_seconds: float,
    ) -> TransportResponse:
        request = urllib.request.Request(
            url,
            data=payload_bytes,
            method="POST",
            headers=dict(headers),
        )
        try:
            with self._opener.open(request, timeout=timeout_seconds) as response:
                body = response.read(self._MAX_RESPONSE_BYTES + 1)
                status = int(response.status)
        except urllib.error.HTTPError as exc:
            body = exc.read(self._MAX_RESPONSE_BYTES + 1)
            status = int(exc.code)
        if len(body) > self._MAX_RESPONSE_BYTES:
            raise OSError("model provider response body exceeded the size limit")
        return TransportResponse(status=status, body=body)


class OpenAICompatibleProvider:
    """LM Studio / OpenAI-compatible Remote 的共用 Provider 实现。

    构造注入 Transport 与 CredentialResolver；``complete`` 对每个 request 恰好
    调用一次 Provider 并返回原始模型文本，或抛 ``AiProviderError`` 子类。
    """

    def __init__(
        self,
        *,
        transport: object,
        credential_resolver: object,
    ) -> None:
        if not callable(getattr(transport, "post_json", None)):
            raise TypeError("transport must provide post_json(...)")
        if not callable(getattr(credential_resolver, "resolve", None)):
            raise TypeError("credential_resolver must provide resolve(...)")
        self._transport: HttpTransport = transport  # type: ignore[assignment]
        self._credential_resolver: CredentialResolver = credential_resolver  # type: ignore[assignment]

    def complete(self, request: AiRunRequest, *, timeout_seconds: float) -> ProviderTextResponse:
        if not isinstance(request, AiRunRequest):
            raise ProviderConfigurationError("provider requires an AiRunRequest")
        profile = request.profile
        if profile.provider_kind not in (ProviderKind.LM_STUDIO, ProviderKind.OPENAI_COMPATIBLE):
            raise ProviderConfigurationError("provider does not support this provider kind")
        payload = self._build_body(request)  # 可能抛 ProviderConfigurationError（参数遮蔽保留键）
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if profile.credential_ref is not None:
            key = self._resolve_key(profile.credential_ref)
            headers["Authorization"] = f"Bearer {key}"
        url = f"{profile.base_url}{_CHAT_COMPLETIONS_PATH}"
        payload_bytes = json_stable_dumps(payload).encode("utf-8")
        if len(payload_bytes) > _MAX_BODY_BYTES:
            raise ProviderTransportError("model provider request body exceeded the size limit")
        try:
            response = self._transport.post_json(
                url,
                headers=headers,
                payload_bytes=payload_bytes,
                timeout_seconds=timeout_seconds,
            )
        except TimeoutError:
            raise ProviderTimeoutError("model provider request timed out") from None
        except Exception:
            raise ProviderTransportError("model provider is unavailable") from None
        if response.status != 200:
            raise ProviderTransportError(
                "model provider returned an error response",
                details={"status": int(response.status)},
            ) from None
        body = response.body
        if not isinstance(body, bytes):
            raise ProviderTransportError("model provider returned an invalid response") from None
        try:
            body_text = body.decode("utf-8")
        except UnicodeDecodeError:
            raise ProviderTransportError("model provider returned an invalid response") from None
        raw_text = _extract_raw_text(body_text)
        return ProviderTextResponse(raw_text=raw_text)

    # -- 内部 ---------------------------------------------------------------

    def _resolve_key(self, credential_ref: str) -> str:
        """调用瞬间解析 API key；失败/非法 → ProviderCredentialError（不回显）。"""
        try:
            key = self._credential_resolver.resolve(credential_ref)
        except Exception:
            raise ProviderCredentialError("model provider credential is unavailable") from None
        if not isinstance(key, str):
            raise ProviderCredentialError("model provider credential is unavailable") from None
        stripped = key.strip()
        if not stripped or len(stripped) > _MAX_BEARER_KEY_CHARS:
            raise ProviderCredentialError("model provider credential is unavailable") from None
        if key != stripped:
            # 首尾空白说明 ref 指向错误条目；fail-closed，不回显 key
            raise ProviderCredentialError("model provider credential is unavailable") from None
        if _CONTROL_CHARS_RE.search(key) is not None or any(ch.isspace() for ch in key):
            # 空白/控制字符会破坏 Authorization 头；fail-closed
            raise ProviderCredentialError("model provider credential is unavailable") from None
        return key

    def _build_body(self, request: AiRunRequest) -> dict[str, Any]:
        profile = request.profile
        parameters = profile.parameters
        collisions = sorted(set(parameters).intersection(_RESERVED_BODY_KEYS))
        if collisions:
            raise ProviderConfigurationError("model provider parameters contain reserved keys")
        body: dict[str, Any] = {
            "model": profile.model,
            "messages": self._build_messages(request),
            "stream": False,
        }
        for key in sorted(parameters):
            body[key] = parameters[key]
        return body

    def _build_messages(self, request: AiRunRequest) -> list[dict[str, Any]]:
        profile = request.profile
        system_text = (
            "Return exactly one JSON object that conforms to the provided schema. "
            "Do not wrap it in markdown fences and do not add any text outside the object. "
            f"Schema:\n{json_stable_dumps(request.schema)}"
        )
        messages: list[dict[str, Any]] = [{"role": "system", "content": system_text}]
        user_text = request.prompt
        if request.context:
            user_text += "\n\nStructured context:\n" + json_stable_dumps(request.context)
        if not request.media:
            messages.append({"role": "user", "content": user_text})
            return messages
        content: list[dict[str, Any]] = [{"type": "text", "text": user_text}]
        for media in request.media:
            encoded = base64.b64encode(media.content).decode("ascii")
            content.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{media.mime_type};base64,{encoded}"},
                }
            )
        messages.append({"role": "user", "content": content})
        return messages


def _extract_raw_text(body_text: str) -> str:
    """从 chat.completions 响应体提取 ``choices[0].message.content`` 原始文本。

    结构不符 → ProviderTransportError（message 静态，不回显远端内容）。
    """
    try:
        data = json.loads(body_text)
    except ValueError:
        raise ProviderTransportError("model provider returned an invalid response") from None
    if not isinstance(data, dict):
        raise ProviderTransportError("model provider returned an invalid response") from None
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        raise ProviderTransportError("model provider returned an invalid response") from None
    first = choices[0]
    if not isinstance(first, dict):
        raise ProviderTransportError("model provider returned an invalid response") from None
    message = first.get("message")
    if not isinstance(message, dict):
        raise ProviderTransportError("model provider returned an invalid response") from None
    content = message.get("content")
    if content is None:
        raise ProviderTransportError("model provider returned no text content") from None
    if not isinstance(content, str):
        raise ProviderTransportError("model provider returned an invalid response") from None
    return content


__all__ = [
    "HttpTransport",
    "OpenAICompatibleProvider",
    "TransportResponse",
    "UrllibHttpTransport",
]
