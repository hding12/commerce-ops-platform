"""``ChannelMediaUploadRouter`` 分派器单元测试（S7-01r，V2 12.3/13.x）。

覆盖（对照任务合同验收标准）：

- 构造校验：只读 ``account_for`` 解析面与精确 ``Channel → uploader`` 映射；拒绝
  空映射、重复/未知渠道、缺 ``upload`` 方法的 uploader / 不可用 ``account_for``；
  构造零 IO/零网络（构造期间账号解析面与各 uploader 零调用）；安全 ``repr``。
- 输入清洗：坏 ``channel_account_key``/``media_id``/``sha256`` → 稳定
  ``InvalidArgumentError``，且账号解析面与 delegate **零调用**。
- 账号不可路由（不存在 / ``NotFoundError`` / 禁用 / 读面缺失/形状损坏 / 渠道未注册
  uploader）：**零 delegate 调用**，返回稳定 ``FAILED`` + ``CHANNEL_ERROR``，
  账号恰好读取一次，不回显输入值。
- 账号可用：只调用匹配渠道 ``uploader.upload`` 恰好一次并**原样返回**其
  ``MediaUploadOutcome``（含 ``UNKNOWN`` 原样透传）；不调用其他渠道、不重试、
  不缓存、不吞异常（账号解析与 uploader 的未知依赖异常都原样传播）。
- 分派隔离：不同账号连续调用分别路由到各自渠道、各自恰好一次，账号与上传结果
  不跨调用缓存。
"""

from __future__ import annotations

import hashlib
from typing import Any

import pytest

import commerce_ops.application.channel as ch
from commerce_ops.adapters.channel.media_upload_router import ChannelMediaUploadRouter
from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    InvalidArgumentError,
    NotFoundError,
)

#: 稳定 FAILED + CHANNEL_ERROR 参考（零 delegate 的所有失败路径）。
CHANNEL_ERROR_OUTCOME = ch.MediaUploadOutcome(
    status=ch.UploadStatus.FAILED,
    failure_kind=ch.UploadFailureKind.CHANNEL_ERROR,
)
READY = ch.UploadStatus.READY
FAILED = ch.UploadStatus.FAILED
UNKNOWN = ch.UploadStatus.UNKNOWN


def sha_of(seed: str) -> str:
    """派生稳定 64 位小写 hex（合成内容标识）。"""
    return hashlib.sha256(f"media:{seed}".encode("utf-8")).hexdigest()


def account(
    key: str,
    channel: ch.Channel = ch.Channel.MERCADO_LIBRE,
    status: ch.ChannelAccountStatus = ch.ChannelAccountStatus.ENABLED,
) -> ch.ChannelAccount:
    """构造真实只读 ``ChannelAccount``（合成、非敏感）。"""
    return ch.ChannelAccount(
        channel=channel,
        channel_account_key=key,
        display_name=f"Acct {key}",
        credential_ref=f"cred-{key}",
        status=status,
    )


def assert_channel_error(outcome: ch.MediaUploadOutcome) -> None:
    """断言失败结果 = 稳定 FAILED + CHANNEL_ERROR（不回显外部 id）。"""
    assert outcome.status is FAILED
    assert outcome.failure_kind is ch.UploadFailureKind.CHANNEL_ERROR
    assert outcome.external_picture_id is None


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class FakeResolver:
    """只读账号解析面：记录每次调用；可配置按 key 返回账号 / None / 抛错。"""

    def __init__(self) -> None:
        self.accounts: dict[str, Any] = {}
        self.raise_type: type[Exception] | None = None
        self.calls: list[str] = []

    def account_for(self, key: str) -> Any:
        self.calls.append(key)
        if self.raise_type is not None:
            raise self.raise_type(f"boom:{key}")
        return self.accounts.get(key)


class FakeUploader:
    """记录式上传器：返回固定 outcome；可配置抛错（模拟依赖异常）。"""

    def __init__(self, outcome: ch.MediaUploadOutcome) -> None:
        self._outcome = outcome
        self.raise_type: type[Exception] | None = None
        self.calls: list[tuple[str, str, str]] = []

    def upload(self, *, channel_account_key: str, media_id: str, sha256: str) -> Any:
        self.calls.append((channel_account_key, media_id, sha256))
        if self.raise_type is not None:
            raise self.raise_type(f"boom:{channel_account_key}")
        return self._outcome


class PreflightFakeUploader(FakeUploader):
    """可选 preflight 面：本地能力检查不调用 upload。"""

    def __init__(self, outcome: ch.MediaUploadOutcome) -> None:
        super().__init__(outcome)
        self.preflight_calls: list[str] = []

    def preflight(self, *, channel_account_key: str) -> None:
        self.preflight_calls.append(channel_account_key)
        raise ConfigurationError(
            "Paris media upload requires a configured bff_base_url and PIM BFF credential",
            details={"field": "bff", "reason": "not_configured"},
        )


def ready_outcome(picture_id: str) -> ch.MediaUploadOutcome:
    return ch.MediaUploadOutcome(status=READY, external_picture_id=picture_id)


# ---------------------------------------------------------------------------
# 构造校验
# ---------------------------------------------------------------------------


def _pairs(*channels: tuple[ch.Channel, FakeUploader]) -> list[tuple[ch.Channel, FakeUploader]]:
    return list(channels)


def test_constructor_accepts_both_registered_channels_and_is_zero_io() -> None:
    """构造不读账号、不触发任何 uploader；repr 固定安全。"""
    resolver = FakeResolver()
    mercado = FakeUploader(ready_outcome("pic-ml"))
    paris = FakeUploader(ready_outcome("pic-paris"))
    router = ChannelMediaUploadRouter(
        account_for=resolver,
        uploaders=[
            (ch.Channel.MERCADO_LIBRE, mercado),
            (ch.Channel.PARIS, paris),
        ],
    )
    assert resolver.calls == []
    assert mercado.calls == []
    assert paris.calls == []
    assert "ChannelMediaUploadRouter" in repr(router)
    assert "cred-" not in repr(router)


def test_preflight_routes_optional_capability_without_upload_and_preserves_others() -> None:
    resolver = FakeResolver()
    paris = account("paris-1", channel=ch.Channel.PARIS)
    mercado = account("ml-1")
    resolver.accounts[paris.channel_account_key] = paris
    resolver.accounts[mercado.channel_account_key] = mercado
    paris_uploader = PreflightFakeUploader(ready_outcome("pic-paris"))
    mercado_uploader = FakeUploader(ready_outcome("pic-ml"))
    router = ChannelMediaUploadRouter(
        account_for=resolver,
        uploaders=[
            (ch.Channel.PARIS, paris_uploader),
            (ch.Channel.MERCADO_LIBRE, mercado_uploader),
        ],
    )

    with pytest.raises(ConfigurationError) as exc:
        router.preflight(channel_account_key="paris-1")
    assert exc.value.details == {"field": "bff", "reason": "not_configured"}
    assert paris_uploader.preflight_calls == ["paris-1"]
    assert paris_uploader.calls == []

    # Existing uploaders without the optional method remain compatible.
    assert router.preflight(channel_account_key="ml-1") is None
    assert mercado_uploader.calls == []
    assert resolver.calls == ["paris-1", "ml-1"]


def test_constructor_accepts_mapping_form() -> None:
    """``Mapping`` 形式的 uploaders 同样被接受。"""
    resolver = FakeResolver()
    uploader = FakeUploader(ready_outcome("pic"))
    router = ChannelMediaUploadRouter(
        account_for=resolver,
        uploaders={ch.Channel.MERCADO_LIBRE: uploader},
    )
    assert router is not None


def test_constructor_rejects_empty_mapping() -> None:
    resolver = FakeResolver()
    with pytest.raises(InvalidArgumentError) as exc:
        ChannelMediaUploadRouter(account_for=resolver, uploaders=[])
    assert exc.value.details["reason"] == "empty"


def test_constructor_rejects_duplicate_channel() -> None:
    resolver = FakeResolver()
    one = FakeUploader(ready_outcome("a"))
    two = FakeUploader(ready_outcome("b"))
    with pytest.raises(InvalidArgumentError) as exc:
        ChannelMediaUploadRouter(
            account_for=resolver,
            uploaders=[
                (ch.Channel.MERCADO_LIBRE, one),
                (ch.Channel.MERCADO_LIBRE, two),
            ],
        )
    assert exc.value.details["reason"] == "duplicate_channel"


def test_constructor_rejects_unknown_channel() -> None:
    resolver = FakeResolver()
    uploader = FakeUploader(ready_outcome("a"))
    with pytest.raises(InvalidArgumentError) as exc:
        ChannelMediaUploadRouter(
            account_for=resolver,
            uploaders=[("walmart", uploader)],
        )
    assert exc.value.details["reason"] == "unsupported_channel"


def test_constructor_rejects_uploader_without_upload() -> None:
    resolver = FakeResolver()
    with pytest.raises(TypeError):
        ChannelMediaUploadRouter(
            account_for=resolver,
            uploaders=[(ch.Channel.MERCADO_LIBRE, object())],
        )


def test_constructor_rejects_unusable_account_for() -> None:
    with pytest.raises(TypeError):
        ChannelMediaUploadRouter(
            account_for=object(),
            uploaders=[(ch.Channel.MERCADO_LIBRE, FakeUploader(ready_outcome("a")))],
        )


def test_constructor_accepts_bare_callable_account_for() -> None:
    """直接可调用的只读解析面同样可用。"""
    calls: list[str] = []
    mercado = FakeUploader(ready_outcome("pic"))

    def resolve(key: str) -> Any:
        calls.append(key)
        return None

    router = ChannelMediaUploadRouter(
        account_for=resolve,
        uploaders=[(ch.Channel.MERCADO_LIBRE, mercado)],
    )
    outcome = router.upload(channel_account_key="missing", media_id="m", sha256=sha_of("m"))
    assert_channel_error(outcome)
    assert calls == ["missing"]
    assert mercado.calls == []


# ---------------------------------------------------------------------------
# 输入清洗（坏输入 → 零账号读取 / 零 delegate）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs",
    [
        {"channel_account_key": ""},
        {"channel_account_key": "  ml-1  "},
        {"channel_account_key": "ml 1"},
        {"channel_account_key": "ml\u0000x"},
        {"channel_account_key": 7},
        {"media_id": ""},
        {"media_id": "  m  "},
        {"media_id": "m\x01"},
        {"media_id": 9},
        {"sha256": ""},
        {"sha256": "abcd"},
        {"sha256": "A" * 64},
        {"sha256": 8},
    ],
)
def test_upload_rejects_bad_inputs_without_reading_account_or_delegating(kwargs: dict) -> None:
    resolver = FakeResolver()
    mercado = FakeUploader(ready_outcome("pic"))
    router = ChannelMediaUploadRouter(
        account_for=resolver,
        uploaders=[(ch.Channel.MERCADO_LIBRE, mercado)],
    )
    call: dict[str, object] = {
        "channel_account_key": "ml-1",
        "media_id": "m-1",
        "sha256": sha_of("m-1"),
    }
    call.update(kwargs)
    with pytest.raises(InvalidArgumentError):
        router.upload(**call)  # type: ignore[arg-type]
    assert resolver.calls == []
    assert mercado.calls == []


# ---------------------------------------------------------------------------
# 账号不可路由（零 delegate + 稳定 FAILED/CHANNEL_ERROR）
# ---------------------------------------------------------------------------


def test_upload_account_missing_returns_channel_error_no_delegate() -> None:
    resolver = FakeResolver()
    mercado = FakeUploader(ready_outcome("pic"))
    router = ChannelMediaUploadRouter(
        account_for=resolver,
        uploaders=[(ch.Channel.MERCADO_LIBRE, mercado)],
    )
    outcome = router.upload(channel_account_key="missing", media_id="m", sha256=sha_of("m"))
    assert_channel_error(outcome)
    assert outcome == CHANNEL_ERROR_OUTCOME
    assert resolver.calls == ["missing"]  # 恰好一次
    assert mercado.calls == []


def test_upload_account_not_found_error_is_treated_as_missing() -> None:
    resolver = FakeResolver()
    resolver.raise_type = NotFoundError
    mercado = FakeUploader(ready_outcome("pic"))
    router = ChannelMediaUploadRouter(
        account_for=resolver,
        uploaders=[(ch.Channel.MERCADO_LIBRE, mercado)],
    )
    outcome = router.upload(channel_account_key="ml-1", media_id="m", sha256=sha_of("m"))
    assert_channel_error(outcome)
    assert resolver.calls == ["ml-1"]
    assert mercado.calls == []


def test_upload_disabled_account_returns_channel_error_no_delegate() -> None:
    resolver = FakeResolver()
    resolver.accounts["ml-1"] = account(
        "ml-1", status=ch.ChannelAccountStatus.DISABLED
    )
    mercado = FakeUploader(ready_outcome("pic"))
    router = ChannelMediaUploadRouter(
        account_for=resolver,
        uploaders=[(ch.Channel.MERCADO_LIBRE, mercado)],
    )
    outcome = router.upload(channel_account_key="ml-1", media_id="m", sha256=sha_of("m"))
    assert_channel_error(outcome)
    assert resolver.calls == ["ml-1"]
    assert mercado.calls == []


def test_upload_account_without_read_surface_returns_channel_error() -> None:
    resolver = FakeResolver()
    resolver.accounts["ml-1"] = object()  # 形状损坏：无 channel/status 读面
    mercado = FakeUploader(ready_outcome("pic"))
    router = ChannelMediaUploadRouter(
        account_for=resolver,
        uploaders=[(ch.Channel.MERCADO_LIBRE, mercado)],
    )
    outcome = router.upload(channel_account_key="ml-1", media_id="m", sha256=sha_of("m"))
    assert_channel_error(outcome)
    assert resolver.calls == ["ml-1"]
    assert mercado.calls == []


def test_upload_account_with_invalid_status_token_returns_channel_error() -> None:
    resolver = FakeResolver()
    resolver.accounts["ml-1"] = _stub_account("ml-1", channel="mercado_libre", status="bogus")
    mercado = FakeUploader(ready_outcome("pic"))
    router = ChannelMediaUploadRouter(
        account_for=resolver,
        uploaders=[(ch.Channel.MERCADO_LIBRE, mercado)],
    )
    outcome = router.upload(channel_account_key="ml-1", media_id="m", sha256=sha_of("m"))
    assert_channel_error(outcome)
    assert mercado.calls == []


def test_upload_account_unknown_channel_token_returns_channel_error() -> None:
    resolver = FakeResolver()
    resolver.accounts["ml-1"] = _stub_account("ml-1", channel="walmart", status="enabled")
    mercado = FakeUploader(ready_outcome("pic"))
    router = ChannelMediaUploadRouter(
        account_for=resolver,
        uploaders=[(ch.Channel.MERCADO_LIBRE, mercado)],
    )
    outcome = router.upload(channel_account_key="ml-1", media_id="m", sha256=sha_of("m"))
    assert_channel_error(outcome)
    assert mercado.calls == []


def test_upload_channel_without_registered_uploader_returns_channel_error() -> None:
    """账号渠道未注册（只注册 Paris，账号为 Mercado）→ 零 delegate。"""
    resolver = FakeResolver()
    resolver.accounts["ml-1"] = account("ml-1", channel=ch.Channel.MERCADO_LIBRE)
    paris = FakeUploader(ready_outcome("pic-paris"))
    router = ChannelMediaUploadRouter(
        account_for=resolver,
        uploaders=[(ch.Channel.PARIS, paris)],
    )
    outcome = router.upload(channel_account_key="ml-1", media_id="m", sha256=sha_of("m"))
    assert_channel_error(outcome)
    assert resolver.calls == ["ml-1"]
    assert paris.calls == []


def _stub_account(key: str, *, channel: object, status: object) -> Any:
    """合成鸭子账号（仅用于形状损坏/未知 token 场景，非真实 ChannelAccount）。"""
    import types

    return types.SimpleNamespace(channel=channel, status=status, credential_ref=f"cred-{key}")


# ---------------------------------------------------------------------------
# 账号可用：分派到匹配渠道，恰好一次，原样返回结果
# ---------------------------------------------------------------------------


def test_upload_mercado_success_dispatches_only_mercado_once() -> None:
    resolver = FakeResolver()
    resolver.accounts["ml-1"] = account("ml-1", channel=ch.Channel.MERCADO_LIBRE)
    mercado_outcome = ready_outcome("pic-ml")
    mercado = FakeUploader(mercado_outcome)
    paris = FakeUploader(ready_outcome("pic-paris"))
    router = ChannelMediaUploadRouter(
        account_for=resolver,
        uploaders=[
            (ch.Channel.MERCADO_LIBRE, mercado),
            (ch.Channel.PARIS, paris),
        ],
    )
    outcome = router.upload(channel_account_key="ml-1", media_id="m-1", sha256=sha_of("m-1"))
    assert outcome is mercado_outcome  # 原样返回（同一对象）
    assert outcome.status is READY
    assert outcome.external_picture_id == "pic-ml"
    assert resolver.calls == ["ml-1"]  # 恰好一次
    assert mercado.calls == [("ml-1", "m-1", sha_of("m-1"))]  # 恰好一次、传入清洗值
    assert paris.calls == []


def test_upload_paris_success_dispatches_only_paris_once() -> None:
    resolver = FakeResolver()
    resolver.accounts["paris-1"] = account("paris-1", channel=ch.Channel.PARIS)
    paris_outcome = ready_outcome("pic-paris")
    mercado = FakeUploader(ready_outcome("pic-ml"))
    paris = FakeUploader(paris_outcome)
    router = ChannelMediaUploadRouter(
        account_for=resolver,
        uploaders=[
            (ch.Channel.MERCADO_LIBRE, mercado),
            (ch.Channel.PARIS, paris),
        ],
    )
    outcome = router.upload(
        channel_account_key="paris-1", media_id="m-2", sha256=sha_of("m-2")
    )
    assert outcome is paris_outcome
    assert outcome.status is READY
    assert paris.calls == [("paris-1", "m-2", sha_of("m-2"))]
    assert mercado.calls == []


def test_upload_unknown_outcome_is_passed_through_unchanged() -> None:
    """uploader 返回 UNKNOWN → 路由原样返回 UNKNOWN（不改写/不吞/不重试）。"""
    resolver = FakeResolver()
    resolver.accounts["ml-1"] = account("ml-1", channel=ch.Channel.MERCADO_LIBRE)
    unknown_outcome = ch.MediaUploadOutcome(status=UNKNOWN)
    mercado = FakeUploader(unknown_outcome)
    router = ChannelMediaUploadRouter(
        account_for=resolver,
        uploaders=[(ch.Channel.MERCADO_LIBRE, mercado)],
    )
    outcome = router.upload(channel_account_key="ml-1", media_id="m", sha256=sha_of("m"))
    assert outcome is unknown_outcome
    assert outcome.status is UNKNOWN
    assert outcome.external_picture_id is None
    assert outcome.failure_kind is None
    assert mercado.calls == [("ml-1", "m", sha_of("m"))]  # 恰好一次，无重试


# ---------------------------------------------------------------------------
# 依赖异常原样传播（不吞）
# ---------------------------------------------------------------------------


def test_account_resolver_unexpected_error_propagates() -> None:
    resolver = FakeResolver()
    resolver.raise_type = RuntimeError
    mercado = FakeUploader(ready_outcome("pic"))
    router = ChannelMediaUploadRouter(
        account_for=resolver,
        uploaders=[(ch.Channel.MERCADO_LIBRE, mercado)],
    )
    with pytest.raises(RuntimeError):
        router.upload(channel_account_key="ml-1", media_id="m", sha256=sha_of("m"))
    assert mercado.calls == []


def test_uploader_unexpected_error_propagates() -> None:
    resolver = FakeResolver()
    resolver.accounts["ml-1"] = account("ml-1", channel=ch.Channel.MERCADO_LIBRE)
    mercado = FakeUploader(ready_outcome("pic"))
    mercado.raise_type = RuntimeError
    router = ChannelMediaUploadRouter(
        account_for=resolver,
        uploaders=[(ch.Channel.MERCADO_LIBRE, mercado)],
    )
    with pytest.raises(RuntimeError):
        router.upload(channel_account_key="ml-1", media_id="m", sha256=sha_of("m"))
    assert mercado.calls == [("ml-1", "m", sha_of("m"))]  # 已尝试一次，异常原样上抛


# ---------------------------------------------------------------------------
# 分派隔离：不同账号连续调用各自路由、无缓存
# ---------------------------------------------------------------------------


def test_consecutive_accounts_are_isolated_and_not_cached() -> None:
    resolver = FakeResolver()
    resolver.accounts["ml-1"] = account("ml-1", channel=ch.Channel.MERCADO_LIBRE)
    resolver.accounts["ml-2"] = account("ml-2", channel=ch.Channel.MERCADO_LIBRE)
    resolver.accounts["paris-1"] = account("paris-1", channel=ch.Channel.PARIS)

    mercado = FakeUploader(ready_outcome("pic-ml"))
    paris = FakeUploader(ready_outcome("pic-paris"))
    router = ChannelMediaUploadRouter(
        account_for=resolver,
        uploaders=[
            (ch.Channel.MERCADO_LIBRE, mercado),
            (ch.Channel.PARIS, paris),
        ],
    )

    # 连续：mer1 → paris → 同一账号 mer1 再传不同媒体 → mer2。
    first = router.upload(channel_account_key="ml-1", media_id="m-a", sha256=sha_of("m-a"))
    second = router.upload(
        channel_account_key="paris-1", media_id="m-b", sha256=sha_of("m-b")
    )
    third = router.upload(channel_account_key="ml-1", media_id="m-c", sha256=sha_of("m-c"))
    fourth = router.upload(
        channel_account_key="ml-2", media_id="m-d", sha256=sha_of("m-d")
    )

    assert first.status is READY and first.external_picture_id == "pic-ml"
    assert second.status is READY and second.external_picture_id == "pic-paris"
    assert third.status is READY and third.external_picture_id == "pic-ml"
    assert fourth.status is READY and fourth.external_picture_id == "pic-ml"

    # 账号每次 upload 都重新读取（无缓存）；读取次数与调用次数一致。
    assert resolver.calls == ["ml-1", "paris-1", "ml-1", "ml-2"]
    # 各自渠道恰好被调用到其匹配账号/媒体的次数（无串线、无跨调用缓存）。
    assert mercado.calls == [
        ("ml-1", "m-a", sha_of("m-a")),
        ("ml-1", "m-c", sha_of("m-c")),
        ("ml-2", "m-d", sha_of("m-d")),
    ]
    assert paris.calls == [("paris-1", "m-b", sha_of("m-b"))]
