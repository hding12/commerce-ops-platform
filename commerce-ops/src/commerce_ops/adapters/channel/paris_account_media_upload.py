"""多 Paris Channel Account 媒体上传**生产路由**（S7-01p，V2 12.3/13.x）。

定位：实现平台 ``ChannelMediaUploader`` 冻结 Port，让每次 ``upload`` 只按该次
请求的 ``channel_account_key`` **读取目标 ``ChannelAccount`` 一次**，按该账号
的 ``credential_ref`` 与**非敏感** ``config_profile``（``public_base_url``/可选
``bff_base_url``）经**既有** ``build_paris_session`` 构造**全新 ParisSession**，
先经 ``public.authenticate()`` 换发 token 并把 ``seller_id`` 注入该次 BFF
client，再**恰好一次**调用既有 ``ParisMediaUploader`` 完成本地 Blob/MIME/hash
门禁与 ``POST /api/medias/upload-temp`` 上传。**账号之间绝不复用 session 或
凭证**：不缓存 session/client/token，每次 upload 都重新解析该账号并独立构造。

每次 ``upload`` 的执行链（全部发生在该方法调用内部；构造 uploader **零凭证
IO、零网络**）：

1. **请求形状门禁（任何账号读取/凭证/网络 IO 之前）**：``channel_account_key``/
   ``media_id`` 身份 token 清洗与 64 位小写 ``sha256`` 校验（复用既有
   ``ParisMediaUploader`` 同款清洗函数；任何违反 → 稳定 ``InvalidArgumentError``）。
2. **账号只读一次 + 业务门禁（fail-closed，零凭证/网络）**：经注入
   ``AccountResolver`` 读取该次账号**恰一次**；缺失（``None``/平台
   ``NotFoundError``）→ ``FAILED(CHANNEL_ERROR)``。账号对象形状/状态/渠道/读面
   校验与既有 ``ParisMediaUploader`` 的账号门禁**同一实现**（复用其私有判定
   函数）：本地禁用/非 Paris 账号 → ``FAILED(CHANNEL_ERROR)``；形状不可用 →
   固定安全 ``ConfigurationError``。
3. **共享 config/端点门禁**：经 ``paris_account_router.resolve_paris_account``
   （与 ``ParisAccountRouter`` **共用同一套**渠道/状态/credential_ref/HTTPS
   public/bff URL/敏感键与 query/fragment 拒绝规则，不复制漂移实现）解析
   ``credential_ref``/端点；违反 → 该共享函数的标准稳定 ``ConfigurationError``
   （零凭证/网络 IO）。
4. **逐次 session 构造**：经 ``session_builder``（默认 =
   ``paris_account_router.default_session_builder`` = 既有
   ``build_paris_session``，经 resolver 按该次 ``credential_ref`` 解析该账号
   凭证）构造**全新** ParisSession。凭证缺失/已存 pim key 缺 ``bff_base_url``
   等解析失败按既有 builder 语义以稳定 ``ConfigurationError`` 传播（不重包、
   不吞；与 ``ParisAccountRouter`` 默认装配一致）。
5. **BFF 能力门禁（任何网络之前）**：session 无 ``public.authenticate`` 面 →
   固定 ``ConfigurationError``（装配违约）；``session.bff`` 不存在（config 未
   声明 bff 端点或凭证未存 pim key 的能力缺失）→ ``FAILED(CHANNEL_ERROR)``，
   **零 public 认证、零 BFF 上传**。
6. **恰一次认证 + 形状门禁**：``public.authenticate()`` 每次 upload **恰一次**。
   只接受结果 ``ok`` 且 ``data.accessToken`` 为无首尾空白非空字符串（无控制
   字符）、``data.jwtPayload.seller_id`` 为去除首尾空白后非空字符串（无控制
   字符）或**正整数**（bool/0/负/浮点/None 拒绝）；两个值**都先完整校验**，
   随后调用 ``bff.set_token`` / ``bff.set_seller_id``（每次各恰一次）。认证拒绝
   （非 ok / HTTP 200 带业务错误 / 状态 0）或响应形状任一不合 → 稳定
   ``FAILED(CHANNEL_ERROR)``，**零 BFF 上传**（未发任何渠道请求，不存在
   UNKNOWN 语义）。client 抛出的未知异常原样传播（fail-closed，不吞编程错误）。
7. **复用既有 ParisMediaUploader**：认证注入成功后，本路由构造一个
   ``ParisMediaUploader``（复用本次已读取的账号 + 注入的 ``blob_source`` +
   该次已认证 ``session.bff``），由它完成本地 Blob/MIME/hash 门禁、**单次**
   ``upload-temp`` 与 READY/FAILED/UNKNOWN 归一。**本路由不复制**任何响应 URL
   解析、4xx/5xx 分类或不确定上传判定（内层复用即唯一实现）。

安全边界：

- 顶层导入零 env/文件/网络副作用，**顶层不导入任何渠道包**（``paris_ops`` 的
  client/session 只在默认 builder 内部延迟导入；本模块只按鸭子读面使用
  ``session.public``/``session.bff``，渠道包缺失时仍可导入）。
- 公开异常消息/details 与 ``MediaUploadOutcome`` 只含**固定安全分类/字段名**，
  不回显 credential_ref、token、seller_id、URL/query、账号值、路径或渠道原始
  响应正文；``repr`` 固定安全。
- 本模块不读 Repository/不做状态落账；不缓存账号、凭证、session 或 token；
  ``_PerUploadAccountResolver`` 只存活于单次 upload 调用（保证内层复用**绝不
  产生第二次真实账号读取**，也不跨账号/跨调用残留）。
- 测试只使用 fake resolver/session/client 与合成 bytes/占位 URL，不访问真实
  网络、凭证、正式数据或生产 API。
"""

from __future__ import annotations

from typing import Final

from commerce_ops.application.channel.accounts import Channel, ChannelAccount
from commerce_ops.application.channel.media_preparation import (
    MediaUploadOutcome,
    UploadFailureKind,
    UploadStatus,
)
from commerce_ops.application.contracts.errors import ConfigurationError, NotFoundError

from .paris_account_router import default_session_builder, resolve_paris_account
from .paris_media_upload import (
    AccountResolver,
    ImmutableMediaBlobSource,
    ParisMediaUploader,
    _UNUSABLE_ACCOUNT_MESSAGE,
    _account_channel,
    _account_credential_ref,
    _account_is_enabled,
    _clean_request_sha256,
    _clean_request_token,
)

#: 固定安全文案（本模块自有；不回显 ref / token / URL / 账号名 / 响应内容）。
_UNUSABLE_SESSION_MESSAGE: Final = "the paris session is unusable"
_BFF_NOT_CONFIGURED_MESSAGE: Final = (
    "Paris media upload requires a configured bff_base_url and PIM BFF credential"
)


def _channel_failed() -> MediaUploadOutcome:
    """稳定 ``FAILED(CHANNEL_ERROR)``（渠道账号/服务侧明确失败；无消息文本）。"""
    return MediaUploadOutcome(status=UploadStatus.FAILED, failure_kind=UploadFailureKind.CHANNEL_ERROR)


def _usable_access_token(value: object) -> str | None:
    """accessToken 形状门禁：无首尾空白非空字符串（且无控制字符）。

    合法时原样返回；其余形状（非 str / 空 / 纯空白 / 首尾空白 / 控制字符）→
    None。值用于 BFF ``Authorization`` header，任何空白/控制字符 fail-closed。
    """
    if not isinstance(value, str) or not value or value != value.strip():
        return None
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        return None
    return value


def _usable_seller_id(value: object) -> str | None:
    """``jwtPayload.seller_id`` 形状门禁：非空字符串或正整数 → 注入用字符串。

    - ``str``：去除首尾空白后非空且无控制字符 → 返回去除首尾空白后的值；
    - ``int``（非 bool）且 ``> 0`` → 返回十进制字符串；
    - 其余形状（空/纯空白/控制字符、bool、0/负数、float、None、list…）→ None。
    值用于 BFF ``sellerid`` header；控制字符/空值 fail-closed。
    """
    if isinstance(value, str):
        candidate = value.strip()
        if not candidate:
            return None
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in candidate):
            return None
        return candidate
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return str(value)
    return None


def _auth_ok(result: object) -> bool | None:
    """认证结果整体成功判定（与既有 ``ApiResult.ok`` 语义一致；鸭子读面）。

    - 优先 ``ok`` 布尔读面，缺省回退 ``success``；两者缺失/非 bool → None
      （结果形状不可用）；
    - 显式排除 ``error``/``errors`` 非空（HTTP 200 掩盖业务错误同样视为失败）。
    本判定只处理**认证**结果（未发送任何 BFF 请求），形状不可用也由调用方归一
    为稳定 ``FAILED(CHANNEL_ERROR)``，与上传结果的 ConfigurationError 语义不同
    （上传后不可判定才需 fail-closed 异常；认证失败无任何副作用）。
    """
    ok = getattr(result, "ok", None)
    base_ok = ok if isinstance(ok, bool) else getattr(result, "success", None)
    if not isinstance(base_ok, bool):
        return None
    error = getattr(result, "error", None)
    errors = getattr(result, "errors", None)
    return bool(base_ok) and not error and not errors


def _auth_data(result: object) -> object | None:
    """认证响应 ``data`` 读面；缺面（装配/形状违约）→ None。"""
    if not hasattr(result, "data"):
        return None
    return getattr(result, "data")


def _parse_auth_result(result: object) -> tuple[str, str] | None:
    """把 ``public.authenticate()`` 的鸭子结果解析为 ``(token, seller_id)``。

    None = 认证失败：结果非 ok、data 缺面/非 dict、``accessToken`` 或
    ``jwtPayload.seller_id`` 任一不合形状门禁（见模块 docstring 第 6 步）。两个
    值都先完整校验、**两者都合法才返回**（调用方随后才注入，绝不部分注入）。
    """
    if _auth_ok(result) is not True:
        return None
    data = _auth_data(result)
    if not isinstance(data, dict):
        return None
    token = _usable_access_token(data.get("accessToken"))
    if token is None:
        return None
    jwt = data.get("jwtPayload")
    if not isinstance(jwt, dict):
        return None
    seller_id = _usable_seller_id(jwt.get("seller_id"))
    if seller_id is None:
        return None
    return token, seller_id


class _PerUploadAccountResolver:
    """单次 upload 的账号捕获解析器：让内层 ``ParisMediaUploader`` 复用本次
    已读取的账号，**绝不产生第二次真实账号读取**。

    只对本次清洗后的同一 ``channel_account_key`` 返回该次账号；其它 key（内层
    只可能传同一 key，属防御）→ None（fail-closed，不猜测）。只存活于单次
    ``upload`` 调用，**不跨账号/跨调用缓存任何账号**。
    """

    __slots__ = ("_channel_account_key", "_account")

    def __init__(self, *, channel_account_key: str, account: ChannelAccount) -> None:
        self._channel_account_key = channel_account_key
        self._account = account

    def account_for(self, channel_account_key: str) -> ChannelAccount | None:
        if channel_account_key != self._channel_account_key:
            return None
        return self._account


class ParisAccountMediaUploader:
    """多 Paris Channel Account 媒体上传生产路由（实现 ``ChannelMediaUploader``）。

    - 构造**零凭证 IO、零网络**：只保存窄依赖引用与做 callable 形状检查。
    - ``upload`` 每次只读取目标 ``ChannelAccount`` **一次**，经
      ``session_builder``（默认 = 既有 ``build_paris_session``）按该次
      ``credential_ref`` 构造**全新** session；``public.authenticate`` 恰一次 →
      校验 token/seller_id → ``bff.set_token``/``set_seller_id`` → 复用既有
      ``ParisMediaUploader`` 单次上传并归一（见模块 docstring）。
    - **不缓存**：不缓存账号/凭证/session/token；同一账号连续上传也各建各的。
    - 账号业务门禁/形状门禁与既有 ``ParisMediaUploader`` 同一实现；config/端点
      规则与 ``ParisAccountRouter`` 共享（``resolve_paris_account``）。

    窄依赖（组合根负责装配；真实组合 = 平台 Account/Blob 读取适配 +
    ``FileCredentialResolver`` + 默认 builder）：

    - ``account_resolver``：鸭子 ``account_for(channel_account_key)``（真实实现
      由组合根按 Repository 提供；``None`` 表示本地不存在该账号）。
    - ``blob_source``：鸭子 ``read(media_id=..., sha256=...)``（不可变媒体读取，
      透传给内层 ``ParisMediaUploader``）。
    - ``resolver``：鸭子 ``paris_credentials_for(credential_ref)``（真实实现 =
      ``FileCredentialResolver``；默认 ``session_builder`` 只经它按次解析）。
    - ``session_builder``：``(*, resolver, credential_ref, public_base_url,
      bff_base_url=None) -> session``（session 须有 ``public.authenticate`` 面与
      可选 ``bff`` 面）；默认 ``paris_account_router.default_session_builder``
      （= 既有 ``build_paris_session``，按该次 ref 构造**新** session）。
    """

    __slots__ = ("_account_resolver", "_blob_source", "_resolver", "_session_builder")

    def __init__(
        self,
        *,
        account_resolver: AccountResolver,
        blob_source: ImmutableMediaBlobSource,
        resolver: object,
        session_builder: object | None = None,
    ) -> None:
        if not callable(getattr(account_resolver, "account_for", None)):
            raise TypeError("account_resolver must provide account_for(...)")
        if not callable(getattr(blob_source, "read", None)):
            raise TypeError("blob_source must provide read(...)")
        if not callable(getattr(resolver, "paris_credentials_for", None)):
            raise TypeError("resolver must provide paris_credentials_for(...)")
        if session_builder is not None and not callable(session_builder):
            raise TypeError("session_builder must be callable")
        self._account_resolver = account_resolver
        self._blob_source = blob_source
        self._resolver = resolver
        self._session_builder = default_session_builder if session_builder is None else session_builder

    def __repr__(self) -> str:
        return f"{type(self).__name__}()"

    def preflight(self, *, channel_account_key: str) -> None:
        """确认 Paris BFF 客户端已配置；仅解析本地账号/凭证，不发网络请求。

        Application 在读取媒体记录或 claim 之前可通过这个可选能力阻断配置缺失。
        这里只检查 session/client 形状，不执行 public authenticate，也不读取图片。
        """
        key = _clean_request_token(channel_account_key, field="channel_account_key")
        account = self._resolve_account_once(key)
        if (
            account is None
            or not _account_is_enabled(account)
            or _account_channel(account) is not Channel.PARIS
        ):
            raise ConfigurationError(
                "the paris channel account is unavailable for media upload",
                details={"field": "channel_account_key", "reason": "unavailable"},
            )
        _account_credential_ref(account)
        resolved = resolve_paris_account(account)
        try:
            session = self._session_builder(
                resolver=self._resolver,
                credential_ref=resolved.credential_ref,
                public_base_url=resolved.public_base_url,
                bff_base_url=resolved.bff_base_url,
            )
        except ConfigurationError as exc:
            # build_paris_session reports a stored PIM key without a configured endpoint
            # using this stable detail pair. Reword it for a direct operator action.
            if (
                exc.details.get("field") == "bff_base_url"
                and exc.details.get("reason") == "missing"
            ):
                raise _bff_not_configured() from None
            raise

        # Detect missing or obsolete BFF client methods before Application claims any
        # media. Public auth is checked separately but never called by this preflight.
        bff = getattr(session, "bff", None)
        if bff is None or not all(
            callable(getattr(bff, name, None))
            for name in ("set_token", "set_seller_id", "upload_temp_media")
        ):
            raise _bff_not_configured()
        self._require_session_faces(session)

    # -- ChannelMediaUploader Port -----------------------------------------

    def upload(
        self,
        *,
        channel_account_key: str,
        media_id: str,
        sha256: str,
    ) -> MediaUploadOutcome:
        """把本地不可变媒体（media_id + sha256）上传到该次账号，返回终态结果。

        执行顺序与安全边界见模块 docstring：请求形状 → 账号一次读取 + 业务门禁
        → 共享 config/端点门禁 → 逐次 session 构造 → BFF 能力门禁 → 恰一次
        public 认证与 token/seller_id 形状门禁 → 复用既有 ``ParisMediaUploader``
        完成本地媒体门禁、单次 upload-temp 与 READY/FAILED/UNKNOWN 归一。
        """
        key = _clean_request_token(channel_account_key, field="channel_account_key")
        media = _clean_request_token(media_id, field="media_id")
        digest = _clean_request_sha256(sha256)

        account = self._resolve_account_once(key)
        if account is None:
            # 本地账号不存在：渠道账号侧明确失败（未读取任何凭证、未发网络）。
            return _channel_failed()
        # 业务/形状门禁复用既有 ParisMediaUploader 同一实现（不复制规则）：
        if not _account_is_enabled(account):
            # 本地禁用账号（或状态 token 不可解析 → 固定 ConfigurationError）。
            return _channel_failed()
        if _account_channel(account) is not Channel.PARIS:
            # 只服务 paris（误传 Mercado 等）→ 本地确定性拒绝。
            return _channel_failed()
        _account_credential_ref(account)
        # 共享 config/端点门禁（与 ParisAccountRouter 同一规则实现）。
        resolved = resolve_paris_account(account)

        # 每次调用都按该次账号重新构造独立 session（默认 = 既有 build_paris_session）。
        session = self._session_builder(
            resolver=self._resolver,
            credential_ref=resolved.credential_ref,
            public_base_url=resolved.public_base_url,
            bff_base_url=resolved.bff_base_url,
        )
        bff = self._require_session_faces(session)
        if bff is None:
            # BFF 能力缺失（config 未声明 bff 端点或凭证未存 pim key）：无法完成
            # BFF 上传 → 明确账号/服务侧失败，零 public 认证、零 BFF 上传。
            return _channel_failed()

        # 恰一次认证；失败/形状不合 → 稳定 FAILED(CHANNEL_ERROR)（零 BFF 上传）。
        result = session.public.authenticate()
        parsed = _parse_auth_result(result)
        if parsed is None:
            return _channel_failed()
        token, seller_id = parsed
        bff.set_token(token)
        bff.set_seller_id(seller_id)

        # 复用既有 ParisMediaUploader：本地 Blob/MIME/hash 门禁、单次 upload-temp
        # 与 READY/FAILED/UNKNOWN 归一全部由既有实现完成（本路由不复制响应 URL
        # 解析或不确定上传分类）。账号解析用本次捕获（绝无第二次真实读取）。
        uploader = ParisMediaUploader(
            account_resolver=_PerUploadAccountResolver(channel_account_key=key, account=account),
            blob_source=self._blob_source,
            client=bff,  # type: ignore[arg-type]
        )
        return uploader.upload(channel_account_key=key, media_id=media, sha256=digest)

    # -- 内部：账号一次读取 / session 面检查 ---------------------------------

    def _resolve_account_once(self, channel_account_key: str) -> ChannelAccount | None:
        """经注入 AccountResolver 读取该次账号**恰一次**；缺失 → None。

        平台 ``NotFoundError`` 表达缺失 → 同等返回 None；返回对象不具备
        ``channel``/``status``/``credential_ref`` 读面（装配契约违背）→ 固定安全
        ``ConfigurationError``（不回显账号值）；未知异常原样传播。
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

    def _require_session_faces(self, session: object) -> object | None:
        """session 结构检查：public 认证面必需；bff 可选（None → 能力缺失）。

        - session 无 ``public`` 或 ``public.authenticate`` 不可调用（装配违约）
          → 固定安全 ``ConfigurationError``；
        - ``bff`` 缺失/为 None（账号 BFF 能力缺失）→ 返回 None（调用方归一
          FAILED，零网络）；
        - ``bff`` 存在但缺 ``set_token``/``set_seller_id``/``upload_temp_media``
          方法面（装配/客户端版本违约）→ 固定安全 ``ConfigurationError``。
        """
        public = getattr(session, "public", None)
        if public is None or not callable(getattr(public, "authenticate", None)):
            raise ConfigurationError(
                _UNUSABLE_SESSION_MESSAGE,
                details={"field": "session", "reason": "unusable"},
            )
        bff = getattr(session, "bff", None)
        if bff is None:
            return None
        if not (
            callable(getattr(bff, "set_token", None))
            and callable(getattr(bff, "set_seller_id", None))
            and callable(getattr(bff, "upload_temp_media", None))
        ):
            raise ConfigurationError(
                _UNUSABLE_SESSION_MESSAGE,
                details={"field": "session", "reason": "unusable"},
            )
        return bff


def _bff_not_configured() -> ConfigurationError:
    """Actionable safe error shared by Paris preflight failure branches."""
    return ConfigurationError(
        _BFF_NOT_CONFIGURED_MESSAGE,
        details={"field": "bff", "reason": "not_configured"},
    )


__all__ = ["ParisAccountMediaUploader"]
