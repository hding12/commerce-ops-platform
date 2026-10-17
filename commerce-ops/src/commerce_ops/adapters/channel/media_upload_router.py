"""``ChannelMediaUploadRouter`` 多渠道媒体上传分派器（S7-01r，V2 12.3/13.x）。

实现 ``commerce_ops.application.channel.media_preparation`` 冻结的窄
``ChannelMediaUploader`` Port，同时实现并**覆盖多条渠道**：按 Channel Account 的
渠道把同一次本地**不可变媒体**上传（``channel_account_key`` + ``media_id`` +
``sha256``）安全分派给**精确一个**已注册渠道上传器（真实对象：Mercado / Paris
渠道 SDK 上传适配，见 ``mercado_media_upload`` / ``paris_media_upload``）。
本分派器**不缓存账号、不缓存上传结果**，也不自己执行任何渠道/网络写 —— 真正的
上传由被分派的渠道上传器各完成恰好一次。

依赖与注入（组合根负责装配；本模块零自建依赖、零 IO、零网络）：

- ``account_for``：**只读解析面**（本模块声明的窄 ``AccountResolver`` Port，或
  直接的可调用）：``channel_account_key → ChannelAccount | None``（``None`` /
  ``NotFoundError`` 表示本地不存在该账号）。真实实现由组合根按 Repository 的
  只读账号快照提供。**每次 upload 恰好读取一次**，不做记忆/缓存。
- ``uploaders``：精确 ``Channel → ChannelMediaUploader`` 映射（允许 ``Mapping``
  或 ``(channel, uploader)`` 对的可迭代）。构造期拒绝空映射、重复/未知渠道、
  缺 ``upload`` 方法的 uploader，且构造零 IO/零网络。

upload 执行边界（本模块 docstring 即契约）：

1. **本地确定性清洗全部发生在任何账号读取之前**（也不触发任何渠道上传器）：
   ``channel_account_key`` / ``media_id`` 必须是去除首尾空白后非空、不含内部空白
   与控制字符的 ``str``；``sha256`` 必须是小写 64 位 hex。任一违反 → 稳定
   ``InvalidArgumentError``（不回显输入值），``account_for`` 与 uploader **零调用**。
2. 清洗通过后**恰好读取一次**账号（``account_for(channel_account_key)``）。账号
   不存在（``None`` / ``NotFoundError``）、被禁用、读面缺失/形状损坏、或账号渠道
   未注册 uploader → **零 delegate 调用**，返回稳定 ``FAILED`` + 固定
   ``CHANNEL_ERROR`` 分类，不回显输入值。
3. 账号存在、启用且渠道已注册时才**只调用匹配渠道** ``uploader.upload`` **恰好
   一次**（传入清洗后的三个身份参数），并**原样返回**其 ``MediaUploadOutcome``。
   不得调用其他渠道、不得重试、不得缓存、不得吞异常、不得改变 READY/FAILED/
   UNKNOWN 的语义（包括把 UNKNOWN 改写）。
4. 不同账号的连续调用彼此隔离：每次 upload 都重新读取账号并重新路由，账号与
   上传结果都不跨调用缓存。

安全边界：

- 本模块顶层导入零 env/文件/网络副作用；顶层不导入任何渠道 SDK 或上传适配
  （真实 uploader 由组合根注入）。真实 Mercado/Paris 上传适配本身也不被本模块
  直接导入 —— 本模块只按注入的 ``upload`` 鸭子面分派。
- 公开异常消息/details 与返回的 ``MediaUploadOutcome`` 只含**固定安全分类/字段
  名**，不回显 ``channel_account_key``、media id、sha256、credential_ref、路径、
  账号值或渠道原始响应；``repr`` 固定安全。
- 本模块不读 Repository / 不做状态落账（claim → 锁外 upload 一次 → settle 由
  Application Service 编排）；上传请求内任何依赖异常要么被确定性归一，要么按
  docstring **原样传播**，绝不吞掉编程错误或把未知写误报为确定结果。
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from types import MappingProxyType
from typing import Any, Final, Protocol, runtime_checkable

from commerce_ops.application.channel.accounts import (
    Channel,
    ChannelAccount,
    ChannelAccountStatus,
    parse_channel,
    parse_channel_account_status,
)
from commerce_ops.application.channel.media_preparation import (
    ChannelMediaUploader,
    MediaUploadOutcome,
    UploadFailureKind,
    UploadStatus,
)
from commerce_ops.application.contracts.errors import (
    InvalidArgumentError,
    NotFoundError,
)

#: 请求 sha256 形状：小写 64 位 hex（与媒体合同一致）。
_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")

#: 只读解析面返回的“无可用账号”哨兵（缺读面 / 形状损坏的统一内部分支标记）。
_NONE: Final = object()


def _invalid(message: str, *, field: str, reason: str) -> InvalidArgumentError:
    """稳定 InvalidArgumentError（details 只含 field+reason；不回显输入值）。"""
    return InvalidArgumentError(message, details={"field": field, "reason": reason})


def _failed(kind: UploadFailureKind) -> MediaUploadOutcome:
    """固定 ``FAILED`` 终态结果（只携带固定失败分类）。"""
    return MediaUploadOutcome(status=UploadStatus.FAILED, failure_kind=kind)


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
    Repository 的只读账号快照适配。返回对象必须携带 ``channel``/``status`` 读面
    （真实平台 ``ChannelAccount`` 满足；读面缺失视为形状损坏）。
    """

    def account_for(self, channel_account_key: str) -> ChannelAccount | None:
        """按渠道账号 key 返回账号；本地不存在返回 ``None``。"""


def _coerce_account_reader(account_for: object) -> Any:
    """把构造注入的解析面归一为可调用的读取函数。

    接受暴露 ``account_for`` 方法的 ``AccountResolver`` 对象，或直接的可调用；
    任一缺失 → ``TypeError``（装配契约错误，构造即失败）。
    """
    reader = getattr(account_for, "account_for", account_for)
    if not callable(reader):
        raise TypeError("account_for must expose a callable account_for(...)")
    return reader


# ---------------------------------------------------------------------------
# 多渠道分派实现
# ---------------------------------------------------------------------------


class ChannelMediaUploadRouter:
    """多渠道 ``ChannelMediaUploader`` 分派器（实现窄 ``ChannelMediaUploader``）。

    构造注入只读 ``account_for`` 解析面与精确 ``Channel → uploader`` 映射（可为
    ``Mapping`` 或 ``(channel, uploader)`` 对的可迭代）。构造校验：拒绝空映射、
    重复/未知渠道、缺 ``upload`` 方法的 uploader；构造零 IO/零网络；``repr``
    固定安全。上传执行与分派边界见模块 docstring。
    """

    __slots__ = ("_account_reader", "_uploaders")

    def __init__(
        self,
        *,
        account_for: AccountResolver,
        uploaders: Iterable[tuple[Channel, ChannelMediaUploader]] | Mapping[
            Channel, ChannelMediaUploader
        ],
    ) -> None:
        self._account_reader = _coerce_account_reader(account_for)
        items = uploaders.items() if isinstance(uploaders, Mapping) else uploaders
        if not isinstance(items, Iterable):
            raise _invalid(
                "uploaders must be an iterable of (channel, uploader) pairs or a mapping",
                field="uploaders",
                reason="invalid_type",
            )
        table: dict[Channel, ChannelMediaUploader] = {}
        seen: set[Channel] = set()
        for item in items:
            try:
                channel_token, uploader = tuple(item)
            except (TypeError, ValueError):
                raise _invalid(
                    "each uploader entry must be a (channel, uploader) pair",
                    field="uploaders",
                    reason="invalid_item",
                ) from None
            try:
                channel = parse_channel(channel_token)
            except InvalidArgumentError:
                raise _invalid(
                    "uploaders must only reference supported channels",
                    field="uploaders",
                    reason="unsupported_channel",
                ) from None
            if channel in seen:
                raise _invalid(
                    "each channel must be registered at most once",
                    field="uploaders",
                    reason="duplicate_channel",
                )
            if not callable(getattr(uploader, "upload", None)):
                raise TypeError("each uploader must provide upload(...)")
            seen.add(channel)
            table[channel] = uploader
        if not table:
            raise _invalid(
                "uploaders must register at least one channel",
                field="uploaders",
                reason="empty",
            )
        self._uploaders: MappingProxyType[Channel, ChannelMediaUploader] = MappingProxyType(
            table
        )

    def __repr__(self) -> str:
        return f"{type(self).__name__}()"

    def preflight(self, *, channel_account_key: str) -> None:
        """分派上传器声明的可选本地预检能力；不触发媒体上传。

        没有账号、没有匹配上传器或目标 uploader 未实现 ``preflight`` 时保持
        no-op，兼容现有渠道。Paris 等实现可据此在 Application claim 前检查配置。
        """
        account_key = _clean_request_token(
            channel_account_key, field="channel_account_key"
        )
        channel = self._usable_channel(account_key)
        if channel is None:
            return
        uploader = self._uploaders.get(channel)
        preflight = getattr(uploader, "preflight", None)
        if callable(preflight):
            preflight(channel_account_key=account_key)

    # -- ChannelMediaUploader Port -----------------------------------------

    def upload(
        self,
        *,
        channel_account_key: str,
        media_id: str,
        sha256: str,
    ) -> MediaUploadOutcome:
        """按账号渠道把不可变媒体分派给匹配上传器，单次上传并返回终态结果。

        执行顺序与归一语义见模块 docstring：先严格清洗三个身份参数（违反抛稳定
        ``InvalidArgumentError``，零账号读取/零 delegate）；再恰好读取一次账号；
        账号缺失/禁用/形状损坏或渠道无注册 uploader → 返回稳定
        ``FAILED`` + ``CHANNEL_ERROR``（零 delegate）；账号可用时只调用匹配渠道
        ``uploader.upload`` 恰好一次并原样返回其 ``MediaUploadOutcome``。
        """
        account_key = _clean_request_token(channel_account_key, field="channel_account_key")
        media = _clean_request_token(media_id, field="media_id")
        digest = _clean_request_sha256(sha256)

        channel = self._usable_channel(account_key)
        if channel is None:
            # 账号缺失/禁用/形状损坏/渠道不可路由：渠道账号侧明确失败（确定、
            # 未触发任何 delegate）。不回显输入值。
            return _failed(UploadFailureKind.CHANNEL_ERROR)

        uploader = self._uploaders.get(channel)
        if uploader is None:
            # 账号渠道未注册 uploader：本地确定性失败（零 delegate）。
            return _failed(UploadFailureKind.CHANNEL_ERROR)

        # 只调用匹配渠道的 uploader 恰好一次；结果原样返回（含 UNKNOWN），
        # 不缓存、不重试、不吞异常、不改写语义。
        return uploader.upload(
            channel_account_key=account_key,
            media_id=media,
            sha256=digest,
        )

    # -- 内部账号解析与路由 ------------------------------------------------

    def _usable_channel(self, channel_account_key: str) -> Channel | None:
        """恰好读取一次账号并判定可用渠道；不可路由 → ``None``。

        - 账号缺失（``None`` / ``NotFoundError``）→ ``None``；
        - 读面缺失/形状损坏（无 ``channel``/``status``、token 无法解析）→
          ``None``（fail-closed，不猜测）；
        - 账号禁用（status ≠ ``enabled``）→ ``None``；
        - 否则返回账号渠道（供上层查 uploader 注册表）。
        读取中抛出**非** ``NotFoundError`` 的依赖异常原样传播（不吞）。
        """
        reader = self._account_reader
        try:
            account = reader(channel_account_key)
        except NotFoundError:
            return None
        if account is None:
            return None
        channel_token = getattr(account, "channel", _NONE)
        status_token = getattr(account, "status", _NONE)
        if channel_token is _NONE or status_token is _NONE:
            return None
        try:
            channel = parse_channel(channel_token)
        except InvalidArgumentError:
            return None
        try:
            status = parse_channel_account_status(status_token)
        except InvalidArgumentError:
            return None
        if status is not ChannelAccountStatus.ENABLED:
            return None
        return channel
