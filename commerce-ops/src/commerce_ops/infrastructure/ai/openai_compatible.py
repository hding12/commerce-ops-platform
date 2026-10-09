"""OpenAI-compatible Provider（V2 S3-02，plans/2026-09-05-v2-stage3-intake-ai-interface-contract.md §3）。

LM Studio 与 OpenAI-compatible Remote **共用**本 Provider 实现（同一 Provider
Port）：差异只由 ``ProfileSnapshot.provider_kind`` 在构造期冻结（Remote 仅 HTTPS；
LM Studio 仅 loopback HTTP/HTTPS）。

本模块只用 Python 标准库 + Pillow（仅对内存 bytes 解码/重编码，不碰文件系统；
截断图片显式 fail-closed）+ ``application.ai`` 合同；**不打开文件、不遍历目录、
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
  输入顺序转 ``image_url`` data URL（``data:<mime>;base64,...``），并在每条图片
  前插入紧邻的 opaque ``media_id`` 文本标签；其它 vision 调用仍保持输入顺序与
  图片 MIME/data URL 语义不变。
- **传输层内存压缩**：每张 vision 媒体发出的**压缩后二进制副本**严格小于
  ``MAX_VISION_IMAGE_BYTES``（150000 bytes，不含 Base64/data URL 前缀开销）。
  原始 ``AiRunMedia.content`` / ``mime_type`` / ``sha256`` / ``media_id``
  一律不被读取后修改，也不写入任何落盘位置（manifest、临时存储、Apply 输入都不
  受影响）；原二进制已在字节上限内时按原字节发出，超限时才在**内存中**生成压缩
  副本（必要时缩放 + 有损重编码）。整批请求体（含 Base64）另由 ``_MAX_BODY_BYTES``
  （64MB）单独校验。无法在预算内编码（损坏/不可解码/解压炸弹等）→ 稳定
  ``ProviderTransportError``，且不发送任何请求。
- 响应只取 HTTP 200 + ``choices[0].message.content`` 原始文本；非 200、坏 JSON、
  缺 choices/message/content → ``ProviderTransportError``（message 静态，不回显
  远端 body）。timeout/网络错误分别映射 ``ProviderTimeoutError`` /
  ``ProviderTransportError``。
- 请求体 JSON 序列化确定性（sort_keys + 紧凑分隔符），同输入必同字节。
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import urllib.error
import urllib.request
import warnings
from collections.abc import Iterator
from dataclasses import dataclass
from io import BytesIO
from typing import Any, Protocol, runtime_checkable

from PIL import Image, ImageFile

# 截断图片必须按失败处理（与 ``infrastructure.media.image_probe`` 同一保守方向）：
# 显式固定为不宽容截断，不因其它模块先导入 Pillow 而扩大接受面。
ImageFile.LOAD_TRUNCATED_IMAGES = False

from commerce_ops.application.ai import (
    AiRunMedia,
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

#: 单张 vision **传输压缩副本的二进制图片字节**上限（严格小于；**不含** data URL
#: 前缀与 Base64 的约 4/3 编码开销）。超限时 Provider 只在内存中生成压缩副本；
#: 原始媒体始终原样保留。整批请求体（含全部 Base64 data URL）另行由
#: ``_MAX_BODY_BYTES`` 单独校验。
MAX_VISION_IMAGE_BYTES = 150_000

#: 受支持 MIME → Pillow 目标格式（AiRunMedia 已在合同层限定白名单）。
_MIME_TO_IMAGE_FORMAT = {
    "image/jpeg": "JPEG",
    "image/png": "PNG",
    "image/webp": "WEBP",
}

#: 压缩候选：先原尺寸、再逐级等比缩小（确定性顺序，同输入必同结果）。
_COMPRESSION_SCALES: tuple[float, ...] = (1.0, 0.7, 0.5, 0.35, 0.25, 0.15, 0.1)
#: 有损编码质量阶梯（JPEG / WebP）。
_LOSSY_QUALITIES: tuple[int, ...] = (82, 70, 58, 46)
#: PNG 调色板量化颜色数阶梯（照片/噪声图也能稳定压到预算内）。
_PNG_PALETTE_COLORS: tuple[int, ...] = (256, 128, 64)

_COMPRESSION_ERROR_MESSAGE = "model provider could not compress vision media"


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
            # Keep the opaque key immediately adjacent to its image. The model
            # must copy this exact key into the proposal instead of inferring an
            # identity from image order or visual content.
            content.append(
                {
                    "type": "text",
                    "text": (
                        f"Opaque media_id={media.media_id}. The immediately following "
                        "image has this media_id."
                    ),
                }
            )
            content.append(
                {
                    "type": "image_url",
                    "image_url": {"url": _vision_data_url(media)},
                }
            )
        messages.append({"role": "user", "content": content})
        return messages


def _raw_data_url(mime_type: str, content: bytes) -> str:
    """把原始 bytes 编码为 data URL（不改写输入）。"""
    encoded = base64.b64encode(content).decode("ascii")
    return f"data:{mime_type};base64,{encoded}"


def _vision_data_url(media: AiRunMedia) -> str:
    """返回一条 data URL，其**二进制图片副本**严格小于 ``MAX_VISION_IMAGE_BYTES``。

    - 原始二进制已在上限内：按原字节发出（不重新压缩，保持画质与原始 mime）；
      data URL 因 Base64 约 4/3 而更大，但整批请求体由 ``_MAX_BODY_BYTES`` 兜底。
    - 超限：只在内存中生成压缩副本（缩放 + 有损/调色板重编码），副本的**二进制
      字节数**必须严格小于上限才返回。
    - 无法在预算内编码：稳定 ``ProviderTransportError``（不发送请求）。

    本函数只做内存计算，绝不修改 ``media``（``content`` / ``mime_type`` /
    ``sha256`` / ``media_id`` 全部原样）；不读取或写入任何路径/文件。
    """
    prepared = prepare_vision_media(media)
    return _raw_data_url(prepared.mime_type, prepared.content)


def prepare_vision_media(media: AiRunMedia) -> AiRunMedia:
    """返回可传输的媒体副本；小图原样返回，超限图在内存中压缩。"""
    if not isinstance(media, AiRunMedia):
        raise TypeError("prepare_vision_media requires AiRunMedia")
    if len(media.content) < MAX_VISION_IMAGE_BYTES:
        return media
    primary_format = _MIME_TO_IMAGE_FORMAT.get(media.mime_type, "JPEG")
    try:
        with warnings.catch_warnings():
            # 解压炸弹警告升级为异常：极端像素内容按“无法在预算内编码”fail-closed。
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(BytesIO(media.content)) as image:
                image.load()
                for scale in _COMPRESSION_SCALES:
                    frame = _scaled_frame(image, scale)
                    encoding = _first_fitting_encoding(frame, primary_format=primary_format)
                    if encoding is not None:
                        content, mime_type = encoding
                        return AiRunMedia(
                            media_id=media.media_id,
                            mime_type=mime_type,
                            sha256=hashlib.sha256(content).hexdigest(),
                            content=content,
                        )
    except Exception:
        raise ProviderTransportError(_COMPRESSION_ERROR_MESSAGE) from None
    raise ProviderTransportError(_COMPRESSION_ERROR_MESSAGE) from None


def _first_fitting_encoding(
    frame: Image.Image, *, primary_format: str
) -> tuple[bytes, str] | None:
    """按候选编码顺序返回第一个**二进制字节**严格小于上限的编码；全部超限 → None。"""
    for encoded, mime_type in _encoding_candidates(frame, primary_format):
        if len(encoded) < MAX_VISION_IMAGE_BYTES:
            return encoded, mime_type
    return None


def _encoding_candidates(frame: Image.Image, primary_format: str) -> Iterator[tuple[bytes, str]]:
    """产出确定性候选 ``(bytes, mime_type)``；优先保持原始格式，最后兜底 JPEG。"""
    if primary_format == "WEBP":
        bands = frame.getbands()
        webp_frame = frame if "A" in bands else _flatten_to_rgb(frame)
        for quality in _LOSSY_QUALITIES:
            encoded = _try_encode(webp_frame, "WEBP", quality=quality, method=4)
            if encoded is not None:
                yield encoded, "image/webp"
        yield from _jpeg_candidates(frame)
        return
    if primary_format == "PNG":
        for colors in _PNG_PALETTE_COLORS:
            encoded = _try_encode_png_palette(frame, colors)
            if encoded is not None:
                yield encoded, "image/png"
        yield from _jpeg_candidates(frame)
        return
    yield from _jpeg_candidates(frame)


def _jpeg_candidates(frame: Image.Image) -> Iterator[tuple[bytes, str]]:
    rgb = _flatten_to_rgb(frame)
    for quality in _LOSSY_QUALITIES:
        encoded = _try_encode(rgb, "JPEG", quality=quality, optimize=True, progressive=True)
        if encoded is not None:
            yield encoded, "image/jpeg"


def _try_encode_png_palette(frame: Image.Image, colors: int) -> bytes | None:
    try:
        source = frame.convert("RGBA") if "A" in frame.getbands() else frame.convert("RGB")
        paletted = source.convert("P", palette=Image.ADAPTIVE, colors=colors)
    except Exception:
        return None
    return _try_encode(paletted, "PNG", optimize=True)


def _try_encode(frame: Image.Image, image_format: str, **params: Any) -> bytes | None:
    buffer = BytesIO()
    try:
        frame.save(buffer, format=image_format, **params)
    except Exception:
        return None
    return buffer.getvalue()


def _scaled_frame(image: Image.Image, scale: float) -> Image.Image:
    if scale >= 1.0:
        return image
    width = max(1, int(round(image.width * scale)))
    height = max(1, int(round(image.height * scale)))
    if width == image.width and height == image.height:
        return image
    return image.resize((width, height), Image.LANCZOS)


def _flatten_to_rgb(frame: Image.Image) -> Image.Image:
    """把任意模式转成不含 alpha 的 RGB（透明像素压到白底，避免 JPEG 报错）。"""
    if frame.mode == "RGB":
        return frame
    if "A" in frame.getbands() or frame.mode in ("P", "PA"):
        rgba = frame.convert("RGBA")
        background = Image.new("RGB", rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.getchannel("A"))
        return background
    return frame.convert("RGB")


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
    "MAX_VISION_IMAGE_BYTES",
    "OpenAICompatibleProvider",
    "TransportResponse",
    "UrllibHttpTransport",
    "prepare_vision_media",
]
