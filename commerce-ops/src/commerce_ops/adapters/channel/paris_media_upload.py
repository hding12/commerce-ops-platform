"""Paris ``ChannelMediaUploader`` 真实适配（S7-01i，V2 12.3/13.x）。

实现 ``commerce_ops.application.channel.media_preparation`` 冻结的窄
``ChannelMediaUploader`` Port：把本地**不可变媒体**（``media_id`` + 内容 SHA-256）
经注入 Paris BFF ``upload-temp`` **单图**上传（``POST /api/medias/upload-temp``），
并把结果/失败**确定性归一**为 ``MediaUploadOutcome``（终态）。本模块只服务
``paris`` 渠道，**不支持 Mercado 假实现**。

Paris 媒体模型 = **URL**（不是外部 picture id）：``READY`` 的
``external_picture_id`` 直接使用渠道返回的 **HTTPS 临时媒体 URL**（后续 payload
composer 把它编译为 ``variants[].medias[].src``，见 paris_payload）。

依赖与注入（组合根负责装配；本模块零自建依赖、零环境读取）：

- ``AccountResolver``（本模块声明的窄 Port）：``channel_account_key →
  ChannelAccount | None``（``None`` 表示本地不存在该账号；真实实现由组合根按
  Repository 提供）。
- ``ImmutableMediaBlobSource``（本模块声明的窄 Port）：按 ``media_id + sha256``
  读取不可变媒体的 bytes 与受控 MIME（真实实现由组合根把 Revision 媒体清单元
  数据 + content-addressed blob 读取适配进来）。
- ``client``：鸭子类型 ``TempMediaUploadClient``（真实对象 = 已构造且**已认证**的
  ``paris_ops.clients.pim_bff.PimBffClient``，其 base_url / BFF apikey / bearer
  由组合根显式注入并 ``set_token``）。**本模块不读取 env/路径/凭证文件、不创建
  client**；账号的 ``credential_ref`` 只用于账号读面完整性校验，**不透传给
  client**（client 内部已持有凭据）。响应为 ``ApiResult`` 形状的不透明鸭子对象
  （本模块顶层不导入任何渠道包；只按文档化读面 ``success``/``status_code``/
  ``error``/``errors``/``data``/``ok`` 读取，**绝不读取 ``raw_body`` 或
  ``request_info``**）。

upload 执行边界（本模块 docstring 即契约）：

1. **本地确定性校验全部发生在任何 HTTP 之前**（也不触发 client 的 token/请求）：
   请求入参形状、账号存在且 ``channel=paris`` 且本地 ``enabled``、blob 存在、
   blob 元数据 ``media_id``/``sha256`` 与请求一致、bytes 非空、MIME 只接受
   ``image/jpeg``/``image/png``/``image/webp``（平台受控图片集合）、**读后重新
   计算内容 SHA-256** 与请求一致。任一违反 → ``FAILED`` 固定分类（账号侧 →
   ``CHANNEL_ERROR``；媒体侧 → ``INVALID_MEDIA``），**零 HTTP**。
2. **安全确定性文件名**：``<sha256>.<ext>``（纯小写 hex + 单点 + 白名单扩展名；
   ``jpeg→jpg``/``png→png``/``webp→webp``，与 client 侧 ``_mime_from_ext``
   精确一致，保证 multipart Content-Type 可识别）。本模块**不接受任何路径输入**。
3. **每次 upload 恰好调用一次** ``client.upload_temp_media``（单次发送、绝不自动
   重试）。
4. **成功判定（READY）**：结果 ``ok``（成功且无业务错误）**且**响应 ``data``
   恰好解析出**一个**绝对 HTTPS URL（可识别形状：裸 ``str`` / ``list[str]`` /
   ``{"url": ...}`` / ``{"tempUrl": ...}`` / ``{"results": [...]}``；候选恰一个
   且通过结构守卫）→ ``READY``，``external_picture_id`` = 该 URL。
   URL 结构守卫：去除首尾空白后无变化、仅 ASCII 可打印字符（拒绝空白/控制字符/
   非 ASCII）、长度受限；经 ``urlsplit`` 后 scheme 为 ``https``、host 存在、
   无 userinfo（``user:pass@``）、无 fragment、path 非空。**保留 query**（Paris
   CDN 临时 URL 可能携带 timestamp/签名等必需参数，编译进 ``src`` 必须原样；
   是否在编译层保留由 payload composer 显式决策）。URL 只出现在 ``READY`` 的
   ``external_picture_id`` 字段；错误/细节/repr/FAILED/UNKNOWN 输出**永不回显**
   URL 及其 query、原始响应、路径、凭证或图片 bytes。
5. **失败归一**（确定性、不重试）：

   - 结果非 ``ok``（HTTP 失败或 2xx 带业务错误的响应）→ ``FAILED``：明确
     ``4xx`` → 400/404/409/413/415/422 → ``REJECTED``（渠道拒绝该图片），
     401/403/429 及其余 4xx → ``CHANNEL_ERROR``；明确 ``5xx`` →
     ``CHANNEL_ERROR``（服务端明确失败）；HTTP 2xx/3xx 但带结构化业务错误 →
     ``CHANNEL_ERROR``，其中响应体嵌套 ``status`` 为 int 且 >=400 时按该值走
     上述 4xx/5xx 映射（Paris「HTTP 200 掩盖业务错误」语义；**不解析错误文本**）。
   - 状态码缺失/非 int/为 ``0``（timeout/断线/连接失败等传输不确定）→
     ``UNKNOWN``；``ok`` 但 0 个或 >1 个候选 URL、或唯一候选不合结构守卫 →
     ``UNKNOWN``（无法判定渠道是否已接收/哪个 URL 属于本次上传，**禁止自动
     重试**）。
   - client 抛出的未知异常（本模块无法识别为已分类结果）**原样传播**（不吞编程
     错误、不把未知写误报为 FAILED；真实 client 的本地凭据配置错误如未
     ``set_token`` 属组合根装配问题，同样 fail-closed 传播）。

安全边界：

- 本模块顶层导入零 env/文件/网络副作用，**顶层不导入任何渠道包**（client 结果
  按鸭子读面读取；渠道包缺失时本模块仍可导入）。
- 公开异常消息/details 与 ``MediaUploadOutcome`` 只含**固定安全分类/字段名**，
  不回显 credential_ref、token、路径、账号值、URL/query 或渠道原始响应正文；
  ``repr`` 固定安全。
- 本模块不读 Repository/不做状态落账（claim → 锁外 upload 一次 → settle 由
  Application Service 编排）；不把内部 media_id、内容 sha256 或非 HTTPS 值当作
  external URL。
"""

from __future__ import annotations

import hashlib
import re
import urllib.parse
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

#: 渠道（Paris）固定 token；本适配只服务该渠道。
_PARIS: Final = Channel.PARIS

#: Paris BFF upload-temp 接受的受控 MIME（平台图片白名单；精确匹配；与
#: ``_MIME_TO_FILENAME_SUFFIX`` 一一对应保证 multipart Content-Type 可识别）。
_SUPPORTED_PICTURE_MIME_TYPES: Final[frozenset[str]] = frozenset(
    {"image/jpeg", "image/png", "image/webp"}
)

#: 受控 MIME → 确定性文件扩展名（与 ``PimBffClient._mime_from_ext`` 一致）。
_MIME_TO_FILENAME_SUFFIX: Final[dict[str, str]] = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
}

#: 请求 sha256 形状：小写 64 位 hex（与媒体合同一致）。
_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")

#: 渠道返回的临时媒体 URL 长度上限（防超长回显/滥用；URL 只承载在 READY 字段）。
_MAX_MEDIA_URL_LENGTH: Final = 2048

_UNUSABLE_ACCOUNT_MESSAGE = "the account resolver returned an unusable account"
_UNUSABLE_SOURCE_MESSAGE = "the media blob source returned an unusable read result"
_UNUSABLE_RESULT_MESSAGE = "the temp media client returned an unusable result"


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
class TempMediaUploadClient(Protocol):
    """Paris BFF ``upload_temp_media`` 的窄读面（鸭子类型；真实对象 =
    已认证 ``PimBffClient``）。

    真实 ``PimBffClient`` 每次调用恰好发送一次单文件 multipart
    ``POST /api/medias/upload-temp``（文件名后缀决定受控 Content-Type），并把
    已清洗（凭据 header 移除）的 ``ApiResult`` 返回给调用方；本地配置错误（如
    未 ``set_token``）以异常抛出。本模块**不创建 client、不读取凭证**。
    """

    def upload_temp_media(self, image_data: bytes, filename: str) -> object:
        """单次上传一张图片并返回 ``ApiResult`` 形状结果（无自动重试）。"""


# ---------------------------------------------------------------------------
# Paris ChannelMediaUploader 实现
# ---------------------------------------------------------------------------


class ParisMediaUploader:
    """Paris 媒体上传适配（实现 ``ChannelMediaUploader`` Port）。

    构造只注入三个窄依赖（``account_resolver``/``blob_source``/``client``），
    ``repr`` 固定安全，构造零 IO/零网络。上传执行与失败归一见模块 docstring。
    """

    __slots__ = ("_account_resolver", "_blob_source", "_client")

    def __init__(
        self,
        *,
        account_resolver: AccountResolver,
        blob_source: ImmutableMediaBlobSource,
        client: TempMediaUploadClient,
    ) -> None:
        if not callable(getattr(account_resolver, "account_for", None)):
            raise TypeError("account_resolver must provide account_for(...)")
        if not callable(getattr(blob_source, "read", None)):
            raise TypeError("blob_source must provide read(...)")
        if not callable(getattr(client, "upload_temp_media", None)):
            raise TypeError("client must provide upload_temp_media(...)")
        self._account_resolver = account_resolver
        self._blob_source = blob_source
        self._client = client

    def __repr__(self) -> str:
        return f"{type(self).__name__}()"

    # -- ChannelMediaUploader Port -----------------------------------------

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
        ``client.upload_temp_media``（安全确定性文件名）；成功只接受恰好一个
        结构合法的绝对 HTTPS URL（``READY``）；失败/业务拒绝 → 固定 ``FAILED``
        分类；不确定/超时/断线/响应形状不可判定 → ``UNKNOWN``（禁止自动重试）；
        未知异常原样传播。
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
        if _account_channel(account) is not _PARIS:
            # 只服务 paris（账号漂移/误传 Mercado 等）；本地确定性拒绝。
            return _failed(UploadFailureKind.CHANNEL_ERROR)
        # 账号 credential_ref 读面完整性校验（账号可用性不变量；值不透传 client，
        # client 已由组合根按同一 ref 注入并认证）。
        _account_credential_ref(account)

        blob = self._read_media(media_id=media, sha256=digest)
        if blob is None:
            # 本地媒体缺失/不可读：媒体本地确定性问题 → FAILED（零 HTTP）。
            return _failed(UploadFailureKind.INVALID_MEDIA)
        try:
            mime_type, data = self._media_payload(blob, media_id=media, sha256=digest)
        except _MediaPayloadRejected as rejected:
            return _failed(rejected.kind)

        filename = _safe_filename(sha256=digest, mime_type=mime_type)
        try:
            result = self._client.upload_temp_media(
                image_data=data,
                filename=filename,
            )
        except Exception:  # noqa: BLE001 — 未知异常原样传播（fail-closed）
            raise

        outcome = _parse_response_outcome(result)
        if outcome is None:
            raise ConfigurationError(
                _UNUSABLE_RESULT_MESSAGE,
                details={"field": "result", "reason": "unusable"},
            )
        return outcome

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
        ``bytes`` → ``mime_type`` 为受控白名单精确值 → **读后重新计算内容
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


class _MediaPayloadRejected(Exception):
    """模块私有控制流：本地媒体校验拒绝 → 固定 FAILED 分类。

    只承载 ``UploadFailureKind`` 固定 token，不回显任何媒体/请求值；由
    ``ParisMediaUploader.upload`` 捕获并归一，不跨模块传播。
    """

    __slots__ = ("kind",)

    def __init__(self, kind: UploadFailureKind) -> None:
        super().__init__("local media validation failed")
        self.kind = kind

    def __repr__(self) -> str:
        return f"_MediaPayloadRejected(kind={self.kind.value})"


# ---------------------------------------------------------------------------
# 模块级纯函数：安全文件名 / ApiResult 鸭子读面 / URL 守卫 / 响应归一
# ---------------------------------------------------------------------------


def _safe_filename(*, sha256: str, mime_type: str) -> str:
    """安全确定性文件名：``<sha256>.<suffix>``。

    - 文件名只含小写 hex + 单点 + 白名单扩展名（无引号/CRLF/空白/路径分隔符），
      直接内插进 multipart Content-Disposition 也安全；
    - 内容寻址：同一图片 bytes 恒得到同一文件名（可复用/可对账）；
    - 扩展名与受控 MIME 一一对应，client 按扩展名推导的 multipart
      Content-Type 恒等于 blob 的受控 MIME（可识别、不猜测）。
    """
    return f"{sha256}.{_MIME_TO_FILENAME_SUFFIX[mime_type]}"


def _result_face(result: object, name: str) -> object:
    """读取鸭子结果读面；缺面（装配契约违背）以固定哨兵 None 表示。"""
    if not hasattr(result, name):
        return None
    return getattr(result, name)


def _result_is_ok(result: object) -> bool:
    """结果是否整体成功：``success`` 且无 ``error``/``errors`` 业务错误。

    优先使用 ``ok`` 读面（真实 ``ApiResult.ok`` = success 且无 error）；为覆盖
    「成功但带业务错误」的鸭子结果，再显式排除 ``error``/``errors`` 非空。
    """
    ok = getattr(result, "ok", None)
    base_ok = ok if isinstance(ok, bool) else _result_face(result, "success")
    if not isinstance(base_ok, bool):
        raise ConfigurationError(
            _UNUSABLE_RESULT_MESSAGE,
            details={"field": "result", "reason": "unusable"},
        )
    error = _result_face(result, "error")
    errors = _result_face(result, "errors")
    return bool(base_ok) and not error and not errors


def _result_status(result: object) -> int:
    """读取结果 HTTP 状态码；缺失/非 int（装配契约违背）→ 固定安全错误。"""
    status = _result_face(result, "status_code")
    if not isinstance(status, int) or isinstance(status, bool):
        raise ConfigurationError(
            _UNUSABLE_RESULT_MESSAGE,
            details={"field": "status_code", "reason": "unusable"},
        )
    return status


def _result_data(result: object) -> object:
    """读取结果解析后数据；缺面（装配契约违背）→ 固定安全错误。"""
    if not hasattr(result, "data"):
        raise ConfigurationError(
            _UNUSABLE_RESULT_MESSAGE,
            details={"field": "data", "reason": "unusable"},
        )
    return getattr(result, "data")


def _body_status(data: object) -> int | None:
    """响应体嵌套状态（Paris「HTTP 200 掩盖业务错误」语义）。

    只在 data 为 dict 且 ``status`` 为 int（非 bool）且 >= 400 时返回该值，
    供 sub-400 HTTP 响应做更精确的确定性分类；**不解析任何错误文本**。
    """
    if not isinstance(data, dict):
        return None
    status = data.get("status")
    if not isinstance(status, int) or isinstance(status, bool):
        return None
    return status if status >= 400 else None


def _status_failure(status: int) -> MediaUploadOutcome:
    """4xx/5xx 状态 → 固定 FAILED 分类（状态已确定 >= 400）。

    - 400/404/409/413/415/422 → ``REJECTED``（渠道拒绝该图片内容）；
    - 401/403/429 及其余 4xx/5xx → ``CHANNEL_ERROR``（渠道账号/服务侧明确失败）。
    """
    if 400 <= status < 500 and status in (400, 404, 409, 413, 415, 422):
        return _failed(UploadFailureKind.REJECTED)
    return _failed(UploadFailureKind.CHANNEL_ERROR)


def _classify_response_failure(status: int, data: object) -> MediaUploadOutcome | None:
    """非 ok 结果的确定性分类。

    - ``status == 0``（timeout/断线/连接失败等传输不确定）→ None（调用方 UNKNOWN）；
    - ``status >= 400`` → 固定 FAILED（``_status_failure`` 表）；
    - sub-400（2xx/3xx）带业务错误：响应体嵌套 ``status`` >= 400 时按该值走
      4xx/5xx 映射；否则 → ``FAILED`` + ``CHANNEL_ERROR``（渠道明确失败，
      不解析错误文本、不猜测内容拒绝）。
    """
    if status == 0:
        return None
    if status >= 400:
        return _status_failure(status)
    embedded = _body_status(data)
    if embedded is None:
        # 2xx/3xx 但结构化业务错误（HTTP 200 掩盖业务错误且无 body status）：
        # 渠道明确失败，固定账号/服务侧分类。
        return _failed(UploadFailureKind.CHANNEL_ERROR)
    return _status_failure(embedded)


def _url_candidates(data: object) -> list[str]:
    """从响应 data 提取候选 URL 字符串（已知 Paris 形状，不做猜测）。

    支持（与既有 paris-ops 媒体命令同一形状面）：

    - 裸 ``str``（单 URL 正文）；
    - ``list[str]``；
    - ``dict``：``url`` / ``tempUrl``（str）与 ``results``（list[str]）。

    其它元素/键类型一律忽略；返回按上述形状顺序收集的字符串列表。
    """
    candidates: list[str] = []
    if isinstance(data, str):
        candidates.append(data)
    elif isinstance(data, list):
        candidates.extend(item for item in data if isinstance(item, str))
    elif isinstance(data, dict):
        for key in ("url", "tempUrl"):
            value = data.get(key)
            if isinstance(value, str):
                candidates.append(value)
        results = data.get("results")
        if isinstance(results, list):
            candidates.extend(item for item in results if isinstance(item, str))
    return candidates


def _url_is_usable(value: object) -> bool:
    """单个候选 URL 的结构守卫（READY 前置条件；拒绝即静默，不回显）。

    - 必须是 ``str``、去除首尾空白后无变化、长度受限；
    - 只允许 ASCII 可打印字符（拒绝任何空白/控制字符/非 ASCII）；
    - ``urlsplit`` 可解析且 scheme 恰为 ``https``（urlsplit 已归一 scheme
      小写）、host 非空、**无 userinfo**（``user:pass@``）、**无 fragment**、
      path 非空。
    - **保留 query**：Paris CDN 临时 URL 可能携带必需参数；query 内容只随
      READY 的 ``external_picture_id`` 导出（供 payload src 原样使用），绝不
      进入错误/repr/失败输出。
    """
    if not isinstance(value, str):
        return False
    if not value or len(value) > _MAX_MEDIA_URL_LENGTH:
        return False
    if value != value.strip():
        return False
    for ch in value:
        code = ord(ch)
        if code < 0x21 or code > 0x7E or ch.isspace():
            return False
    try:
        parts = urllib.parse.urlsplit(value)
    except ValueError:
        return False
    if parts.scheme != "https":
        return False
    if not parts.netloc or not parts.hostname:
        return False
    if parts.username is not None or parts.password is not None:
        return False
    if parts.fragment:
        return False
    if not parts.path:
        return False
    try:
        if parts.port is not None and not (1 <= parts.port <= 65535):
            return False
    except ValueError:
        # 端口非法（非数字/越界）：结构上不可用的 https URL → 拒绝。
        return False
    return True


def _parse_response_outcome(result: object) -> MediaUploadOutcome | None:
    """把 client 返回的 ``ApiResult`` 鸭子结果归一为终态结果。

    - 结果缺 ``success``/``status_code``/``data`` 读面（装配契约违背）→ 抛
      ``ConfigurationError``（不回显任何结果内容）；其它情况下返回终态结果。
    - ``ok`` 且恰好一个合法绝对 HTTPS URL → ``READY``；``ok`` 但 0/多个候选或
      候选不合结构守卫 → ``UNKNOWN``（无法判定渠道接收状态，禁止自动重试）。
    - 非 ``ok`` → 按模块 docstring 映射表返回固定 ``FAILED`` 分类；状态 0 /
      非 int 归 ``UNKNOWN``。
    """
    ok = _result_is_ok(result)
    status = _result_status(result)
    data = _result_data(result)

    if ok and 0 < status < 400:
        candidates = _url_candidates(data)
        if len(candidates) == 1 and _url_is_usable(candidates[0]):
            return MediaUploadOutcome(
                status=UploadStatus.READY,
                external_picture_id=candidates[0],
            )
        # 0/多个候选、唯一候选不合守卫，或响应形状不确定：渠道是否已接收本图
        # 无法判定（success 但结果不可信）→ UNKNOWN，禁止自动重试。
        return _unknown()

    failure = _classify_response_failure(status=status, data=data)
    if failure is None:
        # 传输不确定（timeout/断线/连接失败，状态 0）→ UNKNOWN。
        return _unknown()
    return failure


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
    """账号 credential_ref 读面；必须为非空 ``str``（真实账号构造时已保证）。

    只用于账号可用性不变量校验；**值不透传 client**（Paris client 已由组合根
    按同一 ref 注入凭据并认证）。
    """
    credential_ref = account.credential_ref
    if not isinstance(credential_ref, str) or not credential_ref:
        raise ConfigurationError(
            _UNUSABLE_ACCOUNT_MESSAGE,
            details={"field": "account", "reason": "unusable"},
        )
    return credential_ref


__all__ = [
    "AccountResolver",
    "ImmutableMediaBlob",
    "ImmutableMediaBlobSource",
    "ParisMediaUploader",
    "TempMediaUploadClient",
]
