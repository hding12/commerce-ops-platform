"""Mercado Libre ``ChannelMediaUploader`` 真实适配（S7-01g6，V2 12.3/13.x）。

实现 ``commerce_ops.application.channel.media_preparation`` 冻结的窄
``ChannelMediaUploader`` Port：把本地**不可变媒体**（``media_id`` + 内容 SHA-256）
经已实现的 ``MeliClient.upload_picture`` 单次上传到 **active Mercado account**，
并把结果/失败**确定性归一**为 ``MediaUploadOutcome``（终态）。本模块只服务
``mercado_libre`` 渠道，**不支持 Paris 假实现**。

依赖与注入（组合根负责装配；本模块零自建依赖）：

- ``AccountResolver``（本模块声明的窄 Port）：``channel_account_key → ChannelAccount | None``
  （``None`` 表示本地不存在该账号；真实实现由组合根按 Repository 提供）。
- ``ImmutableMediaBlobSource``（本模块声明的窄 Port）：按 ``media_id + sha256``
  读取不可变媒体的 bytes 与受控 MIME（读面返回 ``ImmutableMediaBlob``；真实实现
  由组合根把 Revision 媒体清单元数据 + content-addressed blob 读取适配进来）。
- ``client``：鸭子类型 MeliClient（真实对象 = 已构造的 ``MeliClient``，其
  transport 与 ``TokenProvider`` 由组合根注入）。**本模块不读取 env/路径/凭证
  文件**；API key/token 由 ``MeliClient`` 在其注入的 provider 上**每次上传惰性
  解析恰好一次**，本模块只把账号的 ``credential_ref`` 原样透传给
  ``upload_picture``。

upload 执行边界（本模块 docstring 即契约）：

1. **本地确定性校验全部发生在任何 HTTP 之前**（也不触发 client 的 token 解析）：
   请求入参形状、账号存在且 ``channel=mercado_libre`` 且本地 ``enabled``、blob
   存在、blob 元数据 ``media_id``/``sha256`` 与请求一致、bytes 非空、
   MIME 只接受 ``image/jpeg``/``image/png``/``image/webp``、**读后重新计算内容
   SHA-256** 与请求一致。任一违反 → ``FAILED`` 固定分类
   （账号侧 → ``CHANNEL_ERROR``；媒体侧 → ``INVALID_MEDIA``），**零 HTTP**。
2. **每次 upload 恰好调用一次** ``client.upload_picture``（单次发送、绝不自动
   重试）。成功只接受**安全非空 picture id**（标识符形状、非 public URL、非
   内部 ``media_id``/``sha256``）→ ``READY``；2xx 但 id 不可用 → ``UNKNOWN``
   （渠道是否已接收图片无法判定，禁止自动重试）。
3. **失败归一**（确定性、不重试）：

   - 凭证/本地 provider 配置失败（client 的 ``CredentialFailure``，HTTP 前）→
     ``FAILED`` + ``CHANNEL_ERROR``；
   - 明确 HTTP 4xx（client 的 ``HttpFailure``）→ ``FAILED``：渠道拒绝图片
     内容/请求（400/404/409/413/415/422）→ ``REJECTED``；账号/凭证侧明确失败
     （401/403/429）→ ``CHANNEL_ERROR``；其它 4xx/3xx → ``CHANNEL_ERROR``；
   - 无法判定是否已接收（5xx、timeout/disconnect/response_lost/malformed 等
     client 的 ``TransportFailure``）→ ``UNKNOWN``（**绝不自动重试**）；
   - 无法识别为渠道已知失败的异常**原样传播**（不吞编程错误、不把未知写误报
     为 FAILED）。

安全边界：

- 本模块顶层导入零 env/文件/网络副作用，**顶层不导入任何渠道包**（client 的
  真实异常类型在失败分支内延迟导入；渠道包缺失时本模块仍可导入）。
- 公开异常消息/details 与 ``MediaUploadOutcome`` 只含**固定安全分类/字段名**，
  不回显 credential_ref、token、路径、账号值或渠道原始响应正文；``repr`` 固定。
- 本模块不读 Repository/不做状态落账（claim → 锁外 upload 一次 → settle 由
  Application Service 编排）；不把 public URL、内部 media_id 或非渠道值当作
  external picture id。
"""

from __future__ import annotations
from commerce_ops.application.api_usage import metered

import hashlib
import re
from dataclasses import dataclass
from typing import Final, Protocol, runtime_checkable

from commerce_ops.application.channel.accounts import (
    Channel,
    ChannelAccount,
    ChannelAccountStatus,
    parse_channel,
    parse_channel_account_status,
)
from commerce_ops.application.channel.media_preparation import (
    MediaUploadOutcome,
    UploadFailureKind,
    UploadStatus,
)
from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    InvalidArgumentError,
    NotFoundError,
)

#: 渠道（Mercado Libre）固定 token；本适配只服务该渠道。
_MERCADO_LIBRE: Final = Channel.MERCADO_LIBRE

#: Meli 官方图片上传接受的受控 MIME（与 MeliClient 白名单一致；精确匹配）。
_SUPPORTED_PICTURE_MIME_TYPES: Final[frozenset[str]] = frozenset(
    {"image/jpeg", "image/png", "image/webp"}
)

#: 请求 sha256 形状：小写 64 位 hex（与媒体合同一致）。
_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")

#: 渠道返回的 external picture id 形状守卫（标识符字符集，长度受限；
#: public URL/含空白或控制字符/超长值一律拒绝）。
_PICTURE_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._-]{0,159}$")

_UNUSABLE_ACCOUNT_MESSAGE = "the account resolver returned an unusable account"
_UNUSABLE_SOURCE_MESSAGE = "the media blob source returned an unusable read result"


def _invalid(message: str, *, field: str, reason: str) -> InvalidArgumentError:
    """稳定 InvalidArgumentError（details 只含 field+reason；不回显输入值）。"""
    return InvalidArgumentError(message, details={"field": field, "reason": reason})


def _failed(kind: UploadFailureKind) -> MediaUploadOutcome:
    return MediaUploadOutcome(status=UploadStatus.FAILED, failure_kind=kind)


def _unknown() -> MediaUploadOutcome:
    return MediaUploadOutcome(status=UploadStatus.UNKNOWN)


def _clean_request_token(value: object, *, field: str) -> str:
    """上传请求身份参数清洗（channel_account_key/media_id）。

    必须是去除首尾空白后非空、不含内部空白与控制字符的 ``str``；任何违反以
    稳定 ``InvalidArgumentError`` 拒绝（不回显输入值）。值来自已校验的 claim/
    selection 记录，违反即编程契约错误。
    """
    if not isinstance(value, str):
        raise _invalid(f"{field} must be a string", field=field, reason="not_a_string")
    cleaned = value.strip()
    if not cleaned:
        raise _invalid(f"{field} must not be empty", field=field, reason="empty")
    if value != cleaned:
        raise _invalid(
            f"{field} must not carry surrounding whitespace",
            field=field,
            reason="surrounding_whitespace",
        )
    if any(ch.isspace() for ch in cleaned):
        raise _invalid(f"{field} must not contain whitespace", field=field, reason="whitespace")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned):
        raise _invalid(
            f"{field} must not contain control characters",
            field=field,
            reason="control_characters",
        )
    return cleaned


def _clean_request_sha256(value: object) -> str:
    """请求 sha256 清洗：小写 64 位 hex（精确匹配，不归一大小写变体）。"""
    if not isinstance(value, str):
        raise _invalid("sha256 must be a string", field="sha256", reason="not_a_string")
    if _SHA256_RE.fullmatch(value) is None:
        raise _invalid(
            "sha256 must be 64 lowercase hex characters",
            field="sha256",
            reason="invalid_sha256",
        )
    return value


# ---------------------------------------------------------------------------
# 窄依赖 Port（本模块声明；组合根注入真实实现）
# ---------------------------------------------------------------------------


@runtime_checkable
class AccountResolver(Protocol):
    """按 ``channel_account_key`` 解析本地渠道账号的窄 Port（只读）。

    语义：本地不存在该账号时返回 ``None``（不抛、不猜测）；真实实现可由平台
    Repository/账号快照适配。返回对象必须携带 ``channel``/``status``/
    ``credential_ref`` 读面（真实平台 ``ChannelAccount`` 满足）。
    """

    def account_for(self, channel_account_key: str) -> ChannelAccount | None:
        """按渠道账号 key 返回账号；本地不存在返回 ``None``。"""


@dataclass(frozen=True, slots=True)
class ImmutableMediaBlob:
    """一次不可变媒体读取的结果（不可变；只承载安全元数据 + 原样 bytes）。

    ``media_id``/``sha256`` 是该媒体的**元数据身份**（必须与请求一致）；
    ``mime_type`` 为受控 MIME；``data`` 为原样 bytes。不承载路径/凭证。
    """

    media_id: str
    sha256: str
    mime_type: str
    data: bytes


@runtime_checkable
class ImmutableMediaBlobSource(Protocol):
    """按 ``media_id + sha256`` 读取不可变媒体（bytes + MIME）的窄 Port。

    语义：找不到匹配的不可变媒体时返回 ``None``；实现也可能以平台
    ``NotFoundError`` 表达缺失（本适配同等处理）。返回对象必须携带
    ``media_id``/``sha256``/``mime_type``/``data`` 读面（真实实现返回
    ``ImmutableMediaBlob`` 或结构相等对象）。
    """

    def read(self, *, media_id: str, sha256: str) -> ImmutableMediaBlob | None:
        """按媒体身份读取不可变媒体；不存在返回 ``None``。"""


@runtime_checkable
class PictureUploadClient(Protocol):
    """MeliClient.upload_picture 的窄读面（鸭子类型；真实对象 = MeliClient）。

    真实 ``MeliClient`` 每次调用**恰好解析一次**注入 provider 的 token、恰好
    发送一次 POST ``/pictures/items/upload``，成功只返回经过严格校验的 picture
    id；本地输入/凭证/HTTP/传输失败按其既定异常抛出（见模块 docstring 映射）。
    """

    def upload_picture(
        self, *, data: bytes, mime_type: str, credential_ref: str
    ) -> str:
        """单次上传内存图片并返回安全 picture id（无自动重试）。"""


# ---------------------------------------------------------------------------
# Mercado Libre ChannelMediaUploader 实现
# ---------------------------------------------------------------------------


class MercadoMediaUploader:
    """Mercado Libre 媒体上传适配（实现 ``ChannelMediaUploader`` Port）。

    构造只注入三个窄依赖（``account_resolver``/``blob_source``/``client``），
    ``repr`` 固定安全，构造零 IO/零网络。上传执行与失败归一见模块 docstring。
    """

    __slots__ = ("_account_resolver", "_blob_source", "_client")

    def __init__(
        self,
        *,
        account_resolver: AccountResolver,
        blob_source: ImmutableMediaBlobSource,
        client: PictureUploadClient,
    ) -> None:
        if not callable(getattr(account_resolver, "account_for", None)):
            raise TypeError("account_resolver must provide account_for(...)")
        if not callable(getattr(blob_source, "read", None)):
            raise TypeError("blob_source must provide read(...)")
        if not callable(getattr(client, "upload_picture", None)):
            raise TypeError("client must provide upload_picture(...)")
        self._account_resolver = account_resolver
        self._blob_source = blob_source
        self._client = client

    def __repr__(self) -> str:
        return f"{type(self).__name__}()"

    # -- ChannelMediaUploader Port -----------------------------------------

    @metered("商品刊登", "上传图片")
    def upload(
        self,
        *,
        channel_account_key: str,
        media_id: str,
        sha256: str,
    ) -> MediaUploadOutcome:
        """把本地不可变媒体（media_id + sha256）上传到账号，返回终态结果。

        执行顺序与归一语义见模块 docstring：本地确定性校验（账号/MIME/哈希）
        全部在 HTTP 之前完成并返回固定 ``FAILED`` 分类；随后**恰好一次**
        ``client.upload_picture``；成功只返回安全 picture id（``READY``）；
        不确定/5xx/不可用成功响应 → ``UNKNOWN``（禁止自动重试）；未知异常
        原样传播。
        """
        account_key = _clean_request_token(channel_account_key, field="channel_account_key")
        media = _clean_request_token(media_id, field="media_id")
        digest = _clean_request_sha256(sha256)

        account = self._resolve_account(account_key)
        if account is None:
            # 本地账号不存在：渠道账号侧明确失败（确定、未发送任何 HTTP）。
            return _failed(UploadFailureKind.CHANNEL_ERROR)
        if not _account_is_enabled(account):
            return _failed(UploadFailureKind.CHANNEL_ERROR)
        if _account_channel(account) is not _MERCADO_LIBRE:
            # 只服务 mercado_libre（账号漂移/误传 Paris 等）；本地确定性拒绝。
            return _failed(UploadFailureKind.CHANNEL_ERROR)
        credential_ref = _account_credential_ref(account)

        blob = self._read_media(media_id=media, sha256=digest)
        if blob is None:
            # 本地媒体缺失/不可读：媒体本地确定性问题 → FAILED（零 HTTP）。
            return _failed(UploadFailureKind.INVALID_MEDIA)
        try:
            mime_type, data = self._media_payload(blob, media_id=media, sha256=digest)
        except _MediaPayloadRejected as rejected:
            return _failed(rejected.kind)

        try:
            picture_id = self._client.upload_picture(
                data=data, mime_type=mime_type, credential_ref=credential_ref
            )
        except Exception as exc:  # noqa: BLE001 — 按模块 docstring 归一/原样传播
            outcome = self._classify_client_failure(exc)
            if outcome is None:
                raise
            return outcome

        if not _picture_id_usable(picture_id, media_id=media, sha256=digest):
            # 渠道返回了不可用的成功响应（非标识符/public URL/回显内部 id）：
            # 是否已接收无法判定 → UNKNOWN（禁止自动重试）。
            return _unknown()
        return MediaUploadOutcome(status=UploadStatus.READY, external_picture_id=picture_id)

    # -- 账号解析 -----------------------------------------------------------

    def _resolve_account(self, channel_account_key: str) -> ChannelAccount | None:
        """经 AccountResolver 解析账号；缺失（None/NotFoundError）返回 None。

        返回对象不具备 ``channel``/``status``/``credential_ref`` 读面（装配
        契约违背）→ 固定安全 ``ConfigurationError``（不回显账号值）。
        """
        reader = getattr(self._account_resolver, "account_for")
        try:
            account = reader(channel_account_key)
        except NotFoundError:
            return None
        if account is None:
            return None
        if not (
            hasattr(account, "channel")
            and hasattr(account, "status")
            and hasattr(account, "credential_ref")
        ):
            raise ConfigurationError(
                _UNUSABLE_ACCOUNT_MESSAGE,
                details={"field": "account", "reason": "unusable"},
            )
        return account

    # -- 媒体读取与本地校验 --------------------------------------------------

    def _read_media(self, *, media_id: str, sha256: str) -> ImmutableMediaBlob | None:
        """经 ImmutableMediaBlobSource 读取不可变媒体；缺失 → None。

        source 抛平台 ``NotFoundError`` 表达缺失 → 同等返回 None；返回对象不
        具备 ``media_id``/``sha256``/``mime_type``/``data`` 读面（装配契约
        违背）→ 固定安全 ``ConfigurationError``。
        """
        reader = getattr(self._blob_source, "read")
        try:
            blob = reader(media_id=media_id, sha256=sha256)
        except NotFoundError:
            return None
        if blob is None:
            return None
        if not (
            hasattr(blob, "media_id")
            and hasattr(blob, "sha256")
            and hasattr(blob, "mime_type")
            and hasattr(blob, "data")
        ):
            raise ConfigurationError(
                _UNUSABLE_SOURCE_MESSAGE,
                details={"field": "blob", "reason": "unusable"},
            )
        return blob

    def _media_payload(
        self,
        blob: ImmutableMediaBlob,
        *,
        media_id: str,
        sha256: str,
    ) -> tuple[str, bytes]:
        """blob 本地确定性校验（全部在 HTTP 前；任何违反以固定 FAILED 表达）。

        校验顺序：元数据 ``media_id``/``sha256`` 与请求一致 → ``data`` 为非空
        ``bytes`` → ``mime_type`` 为 Meli 受控白名单精确值 → **读后重新计算内容
        SHA-256** 与请求一致。违反时抛出模块私有的确定性哨兵
        （``_MediaPayloadRejected``，只承载固定 ``UploadFailureKind``），由
        ``upload`` 归一为 ``FAILED`` 终态（实现细节，不跨模块）。
        """
        if blob.media_id != media_id or blob.sha256 != sha256:
            # 媒体身份/哈希漂移：请求媒体与 blob 不一致 → 本地确定性问题。
            raise _MediaPayloadRejected(UploadFailureKind.INVALID_MEDIA)
        if not isinstance(blob.data, bytes) or not blob.data:
            raise _MediaPayloadRejected(UploadFailureKind.INVALID_MEDIA)
        if not isinstance(blob.mime_type, str) or blob.mime_type not in _SUPPORTED_PICTURE_MIME_TYPES:
            raise _MediaPayloadRejected(UploadFailureKind.INVALID_MEDIA)
        if hashlib.sha256(blob.data).hexdigest() != sha256:
            # 读后重新校验内容哈希：内容寻址漂移/损坏 → 本地确定性问题。
            raise _MediaPayloadRejected(UploadFailureKind.INVALID_MEDIA)
        return blob.mime_type, blob.data

    # -- client 失败归一 -----------------------------------------------------

    def _classify_client_failure(self, exc: BaseException) -> MediaUploadOutcome | None:
        """把 client 抛出的已知失败归一为终态结果；未知返回 None（调用方重抛）。

        client 的真实异常类型在失败分支内**延迟导入**（本模块顶层不依赖渠道
        包）；渠道包不可导入时无法分类 → 返回 None，由调用方原样重抛原始异常
        （fail-closed，不误报）。
        """
        try:
            from mercado_ops.adapters.v2.client import CredentialFailure
            from mercado_ops.adapters.v2.transport import HttpFailure, TransportFailure
        except ImportError:
            return None
        if isinstance(exc, CredentialFailure):
            # 凭证/provider 配置失败（HTTP 前，本地确定性）→ 账号侧明确失败。
            return _failed(UploadFailureKind.CHANNEL_ERROR)
        if isinstance(exc, HttpFailure):
            return self._classify_http_failure(exc)
        if isinstance(exc, TransportFailure):
            # timeout/disconnect/response_lost/malformed：无法判定是否已接收。
            return _unknown()
        return None

    @staticmethod
    def _classify_http_failure(exc: object) -> MediaUploadOutcome | None:
        """HTTP 状态 → 固定分类（确定性；见模块 docstring 映射表）。

        - 400/404/409/413/415/422 → ``FAILED`` + ``REJECTED``（渠道拒绝该图片）；
        - 401/403/429 → ``FAILED`` + ``CHANNEL_ERROR``（凭证被拒/限流）；
        - 其它 4xx/3xx → ``FAILED`` + ``CHANNEL_ERROR``（渠道明确失败）；
        - >= 500 → ``UNKNOWN``（无法判定渠道是否已接收，禁止自动重试）；
        - 状态码不可用（非 int）→ None（无法分类，调用方原样重抛）。
        """
        status = getattr(exc, "status", None)
        if not isinstance(status, int):
            return None
        if status >= 500:
            return _unknown()
        if status >= 400:
            if status in (400, 404, 409, 413, 415, 422):
                return _failed(UploadFailureKind.REJECTED)
            return _failed(UploadFailureKind.CHANNEL_ERROR)
        # 3xx 等其余确定性非 2xx → 渠道侧明确失败（本适配不处理重定向语义）。
        return _failed(UploadFailureKind.CHANNEL_ERROR)


class _MediaPayloadRejected(Exception):
    """模块私有控制流：本地媒体校验拒绝 → 固定 FAILED 分类。

    只承载 ``UploadFailureKind`` 固定 token，不回显任何媒体/请求值；由
    ``MercadoMediaUploader.upload`` 捕获并归一，不跨模块传播。
    """

    __slots__ = ("kind",)

    def __init__(self, kind: UploadFailureKind) -> None:
        super().__init__("local media validation failed")
        self.kind = kind

    def __repr__(self) -> str:
        return f"_MediaPayloadRejected(kind={self.kind.value})"


def _account_is_enabled(account: ChannelAccount) -> bool:
    """本地账号启用判定；状态值不可解析（装配契约违背）→ 固定安全错误。"""
    try:
        return parse_channel_account_status(account.status) is ChannelAccountStatus.ENABLED
    except InvalidArgumentError as exc:
        raise ConfigurationError(
            _UNUSABLE_ACCOUNT_MESSAGE,
            details={"field": "account", "reason": "unusable"},
        ) from exc


def _account_channel(account: ChannelAccount) -> Channel:
    """账号渠道解析；值不可解析（装配契约违背）→ 固定安全错误。"""
    try:
        return parse_channel(account.channel)
    except InvalidArgumentError as exc:
        raise ConfigurationError(
            _UNUSABLE_ACCOUNT_MESSAGE,
            details={"field": "account", "reason": "unusable"},
        ) from exc


def _account_credential_ref(account: ChannelAccount) -> str:
    """账号 credential_ref 读面；必须为非空 ``str``（真实账号构造时已保证）。"""
    credential_ref = account.credential_ref
    if not isinstance(credential_ref, str) or not credential_ref:
        raise ConfigurationError(
            _UNUSABLE_ACCOUNT_MESSAGE,
            details={"field": "account", "reason": "unusable"},
        )
    return credential_ref


def _picture_id_usable(picture_id: object, *, media_id: str, sha256: str) -> bool:
    """渠道返回 id 的可用性守卫（READY 前置条件）。

    必须为标识符形状（非 public URL/非空白/长度受限）**且**不等于内部
    ``media_id``/``sha256``（不得把内部媒体标识或测试回显当 external id）。
    """
    return (
        isinstance(picture_id, str)
        and _PICTURE_ID_RE.fullmatch(picture_id) is not None
        and picture_id != media_id
        and picture_id != sha256
    )


__all__ = [
    "AccountResolver",
    "ImmutableMediaBlob",
    "ImmutableMediaBlobSource",
    "MercadoMediaUploader",
    "PictureUploadClient",
]
