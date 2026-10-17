"""S7-01p ParisAccountMediaUploader 定向测试（先写后实现；全部 fake，不访问
真实网络/凭证/正式数据或生产 API）。

覆盖（对应任务验收标准）：

- ``ParisAccountMediaUploader`` 实现 ``ChannelMediaUploader``；构造零凭证
  IO/零网络（resolver/account/blob/builder 全部零活动）；``upload`` 每次只读取
  目标 ``ChannelAccount`` **一次**（内层复用经 ``_PerUploadAccountResolver``
  捕获，绝不第二次真实读取），经 ``session_builder`` 按该次 ``credential_ref``
  构造全新 session，不缓存、不跨账号复用。
- 复用 ``paris_account_router`` 的**共享** config/端点规则（``resolve_paris_account``：
  渠道/状态/credential_ref/HTTPS public/bff URL/敏感键/query+fragment 拒绝），
  账号业务门禁复用既有 ``ParisMediaUploader`` 同一实现；本测试不复制任何规则。
- 上传前要求 ``session.bff`` 存在（缺失 → FAILED/CHANNEL_ERROR，零认证、零
  BFF 上传）；``public.authenticate`` 每次恰一次；只接受 ok 且
  ``accessToken`` 为无首尾空白非空字符串、``jwtPayload.seller_id`` 为非空字符串
  或正整数，随后 ``bff.set_token``/``set_seller_id``；认证/形状失败 → 稳定
  FAILED/CHANNEL_ERROR 且零 BFF 上传。
- 认证成功后复用既有 ``ParisMediaUploader``：本地 Blob/MIME/hash 门禁（
  INVALID_MEDIA 零上传）、单次 upload-temp 与 READY/FAILED/UNKNOWN 归一全部
  由既有实现完成（本路由不复制响应 URL 解析或不确定上传分类——测试以行为
  观察验证）。
- 不同账号测试证明 account 读取/credential/session/token/seller/client 全部分离；
  错误与 repr 不泄漏 credential/token/seller/URL/响应正文。
- 真实 Paris client 集成（fake transport）：auth POST → token/seller 注入真实
  PimBffClient → 单次 BFF POST（Authorization/apikey/sellerid header 正确）。
- 顶层导入零副作用（subprocess 隔离，不拉入渠道包）。
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from commerce_ops.adapters.channel.paris_account_media_upload import (
    ParisAccountMediaUploader,
)
from commerce_ops.adapters.channel.paris_account_router import (
    default_session_builder,
    resolve_paris_account,
)
from commerce_ops.adapters.channel.paris_media_upload import ImmutableMediaBlob
from commerce_ops.application.channel.accounts import (
    Channel,
    ChannelAccount,
    ChannelAccountStatus,
)
from commerce_ops.application.channel.media_preparation import (
    ChannelMediaUploader,
    MediaUploadOutcome,
    UploadFailureKind,
    UploadStatus,
)
from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    InvalidArgumentError,
    NotFoundError,
)
from commerce_ops.infrastructure.credentials import ParisCredential

ACCOUNT_A = "paris-account-a"
ACCOUNT_B = "paris-account-b"
CRED_REF_A = "cred-ref-paris-a"
CRED_REF_B = "cred-ref-paris-b"

PUBLIC_URL_A = "https://api.paris.example.test/v2"
PUBLIC_URL_B = "https://api.paris-b.example.test/v2"
BFF_URL_A = "https://bff.paris.example.test/api"
BFF_URL_B = "https://bff.paris-b.example.test/api"

PROFILE_A = {"public_base_url": PUBLIC_URL_A, "bff_base_url": BFF_URL_A}
PROFILE_B = {"public_base_url": PUBLIC_URL_B, "bff_base_url": BFF_URL_B}

# 合成占位键（非真实凭证）。
FAKE_PUBLIC_KEY_A = "pk-test-media-router-a-0001"
FAKE_PUBLIC_KEY_B = "pk-test-media-router-b-0002"
FAKE_PIM_KEY_A = "pk-test-media-router-pim-a-0003"
FAKE_PIM_KEY_B = "pk-test-media-router-pim-b-0004"

TOKEN_A = "fake-access-token-router-a-0a1b2c3d4e5f"
TOKEN_B = "fake-access-token-router-b-f6e7d8c9b0a1"
SELLER_A = "seller-uuid-a-0001"
SELLER_B = "seller-uuid-b-0002"

# 合成占位临时媒体 URL / 图片 bytes（非真实媒体/渠道值）。
TEMP_URL = "https://cdn.example.test/temp/paris-router-media.jpg"
JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"fake-router-jpeg-body-\x00\x01\x02" * 4
JPEG_SHA = hashlib.sha256(JPEG_BYTES).hexdigest()
MEDIA_ID = "media-router-hero-0001"

SECRET_SENTINEL = "router-secret-sentinel-7f3a"
SECRET_URL_SENTINEL = "https://cdn.example.test/temp/leak.jpg?token=" + SECRET_SENTINEL


def sha_of(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def make_account(
    *,
    key: str = ACCOUNT_A,
    channel: object = Channel.PARIS,
    status: object = ChannelAccountStatus.ENABLED,
    ref: str = CRED_REF_A,
    profile: dict[str, str] | None = None,
) -> ChannelAccount:
    return ChannelAccount(
        channel=channel,  # type: ignore[arg-type]
        channel_account_key=key,
        display_name=f"Cuenta {key}",
        status=status,  # type: ignore[arg-type]
        credential_ref=ref,
        config_profile=PROFILE_A if profile is None else profile,
    )


class DuckAccount:
    """鸭子账号（绕过 ChannelAccount 构造校验；shape 防御纵深）。"""

    def __init__(
        self,
        *,
        channel: object = Channel.PARIS,
        status: object = ChannelAccountStatus.ENABLED,
        credential_ref: object = CRED_REF_A,
        channel_account_key: str = ACCOUNT_A,
        config_profile: object = None,
    ) -> None:
        self.channel = channel
        self.status = status
        self.credential_ref = credential_ref
        self.channel_account_key = channel_account_key
        self.config_profile = config_profile


# ---------------------------------------------------------------------------
# ApiResult 鸭子结果构造（认证 / BFF 上传共用）
# ---------------------------------------------------------------------------


def ok_auth(
    token: str = TOKEN_A,
    seller: object = SELLER_A,
) -> SimpleNamespace:
    data = {"accessToken": token, "jwtPayload": {"seller_id": seller}}
    return SimpleNamespace(success=True, status_code=200, data=data, error=None, errors={})


def auth_result_with_data(data: dict) -> SimpleNamespace:
    """认证结果鸭子：success=True 且 data 原样（供形状门禁逐项构造）。"""
    return SimpleNamespace(success=True, status_code=200, data=data, error=None, errors={})


def bad_auth_result(
    *,
    success: object = False,
    data: object = None,
    error: object = None,
    has_success: bool = True,
    has_data: bool = True,
) -> object:
    """构造形状/业务失败的认证结果鸭子（可逐项缺面）。"""

    class _BadAuth:
        pass

    result = _BadAuth()
    if has_success:
        result.success = success  # type: ignore[attr-defined]
    if has_data:
        result.data = data  # type: ignore[attr-defined]
    if error is not None:
        result.error = error  # type: ignore[attr-defined]
    return result


def ok_upload(data: object = None, status: int = 201) -> SimpleNamespace:
    data = [TEMP_URL] if data is None else data
    return SimpleNamespace(success=True, status_code=status, data=data, error=None, errors={})


def fail_upload(status: int, data: object = None, error: object = None) -> SimpleNamespace:
    return SimpleNamespace(
        success=status >= 400,
        status_code=status,
        data=data,
        error=error or (f"HTTP {status}" if status else "Connection error"),
        errors={},
    )


# ---------------------------------------------------------------------------
# Fakes：账号 resolver / blob source / credential resolver / session 组装
# ---------------------------------------------------------------------------


class FakeAccountResolver:
    def __init__(self, accounts: dict[str, ChannelAccount] | None = None, error: BaseException | None = None):
        self._accounts = dict(accounts or {})
        self._error = error
        self.calls: list[str] = []

    def account_for(self, channel_account_key: str) -> ChannelAccount | None:
        self.calls.append(channel_account_key)
        if self._error is not None:
            raise self._error
        return self._accounts.get(channel_account_key)


class FakeBlobSource:
    def __init__(self, blobs: list[ImmutableMediaBlob] | None = None, error: BaseException | None = None):
        self._blobs = {(blob.media_id, blob.sha256): blob for blob in (blobs or [])}
        self._error = error
        self.calls: list[tuple[str, str]] = []

    def read(self, *, media_id: str, sha256: str) -> ImmutableMediaBlob | None:
        self.calls.append((media_id, sha256))
        if self._error is not None:
            raise self._error
        return self._blobs.get((media_id, sha256))


class CountingCredentialResolver:
    """按 ref 返回合成 ParisCredential 并记录调用（真实 builder 解析用）。"""

    def __init__(self, documents: dict[str, ParisCredential] | None = None) -> None:
        self.documents: dict[str, ParisCredential] = dict(documents or {})
        self.calls: list[str] = []

    def paris_credentials_for(self, credential_ref: str) -> ParisCredential:
        self.calls.append(credential_ref)
        credential = self.documents.get(credential_ref)
        if credential is None:
            raise ConfigurationError(
                "the credential is not available",
                details={"field": "credential_ref", "reason": "missing"},
            )
        return credential


class FakeAuthPublic:
    """fake public client：authenticate 按 FIFO 脚本/默认应答；记录调用。"""

    def __init__(self, script: list[object] | None = None, default: object = None) -> None:
        self._script = list(script or [])
        self._default = default
        self.calls: int = 0

    def authenticate(self) -> object:
        self.calls += 1
        if self._script:
            item = self._script.pop(0)
            if isinstance(item, BaseException):
                raise item
            return item
        if self._default is not None:
            if isinstance(self._default, BaseException):
                raise self._default
            return self._default
        raise AssertionError("no configured authenticate response")


class FakeSessionBff:
    """fake BFF client：set_token/set_seller_id 记录；upload 按脚本/默认应答。"""

    def __init__(self, script: list[object] | None = None, default: object = None) -> None:
        self._script = list(script or [])
        self._default = default
        self.tokens: list[str] = []
        self.sellers: list[str] = []
        self.upload_calls: list[dict[str, object]] = []

    def set_token(self, token: str) -> None:
        self.tokens.append(token)

    def set_seller_id(self, seller_id: str) -> None:
        self.sellers.append(seller_id)

    def upload_temp_media(self, image_data: bytes, filename: str = "image.jpg") -> object:
        self.upload_calls.append({"image_data": image_data, "filename": filename})
        if self._script:
            item = self._script.pop(0)
            if isinstance(item, BaseException):
                raise item
            return item
        if self._default is not None:
            if isinstance(self._default, BaseException):
                raise self._default
            return self._default
        raise AssertionError("no configured upload response")


class FakeSession:
    def __init__(self, public: object, bff: object | None = None) -> None:
        self.public = public
        self.bff = bff


class FakeSessionBuilder:
    """每次调用构造**全新** FakeSession（public/bff 每次新建；记录 kwargs）。

    - ``auths``/``uploads``：可选 FIFO 列表，每次 build 消费一项作为该 session
      的 public/bff 应答（用于逐 session 区分 token/seller/上传结果）；
    - ``make_bff=False``：构造 ``bff=None`` 的 session（BFF 能力缺失场景）。
    """

    def __init__(
        self,
        *,
        auth_default: object = None,
        auths: list[object] | None = None,
        upload_default: object = None,
        uploads: list[object] | None = None,
        make_bff: bool = True,
    ) -> None:
        self._auth_default = auth_default if auth_default is not None else ok_auth()
        self._auths = list(auths or [])
        self._upload_default = upload_default if upload_default is not None else ok_upload()
        self._uploads = list(uploads or [])
        self._make_bff = make_bff
        self.kwargs: list[dict[str, object]] = []
        self.sessions: list[FakeSession] = []
        self.publics: list[FakeAuthPublic] = []
        self.bffs: list[FakeSessionBff] = []

    def __call__(
        self,
        *,
        resolver: object,
        credential_ref: str,
        public_base_url: str,
        bff_base_url: str | None = None,
    ) -> FakeSession:
        self.kwargs.append(
            {
                "credential_ref": credential_ref,
                "public_base_url": public_base_url,
                "bff_base_url": bff_base_url,
            }
        )
        auth = self._auths.pop(0) if self._auths else self._auth_default
        public = FakeAuthPublic(default=auth)
        self.publics.append(public)
        if not self._make_bff:
            session = FakeSession(public=public, bff=None)
        else:
            upload = self._uploads.pop(0) if self._uploads else self._upload_default
            bff = FakeSessionBff(default=upload)
            self.bffs.append(bff)
            session = FakeSession(public=public, bff=bff)
        self.sessions.append(session)
        return session


class Harness:
    """fake 依赖 + uploader 一起构造，便于逐项断言。

    ``session_builder=None`` 时 uploader 使用**默认真实 builder**（既有
    ``build_paris_session``，零网络构造真实 session）；fake 场景显式传入
    ``FakeSessionBuilder``。
    """

    def __init__(
        self,
        *,
        accounts: dict[str, ChannelAccount] | None = None,
        account_error: BaseException | None = None,
        blobs: list[ImmutableMediaBlob] | None = None,
        credential_docs: dict[str, ParisCredential] | None = None,
        session_builder: object | None = None,
    ) -> None:
        self.account_resolver = FakeAccountResolver(accounts, error=account_error)
        self.blob_source = FakeBlobSource(blobs)
        self.credential_resolver = CountingCredentialResolver(credential_docs)
        self.builder = session_builder
        self.uploader = ParisAccountMediaUploader(
            account_resolver=self.account_resolver,  # type: ignore[arg-type]
            blob_source=self.blob_source,  # type: ignore[arg-type]
            resolver=self.credential_resolver,
            session_builder=session_builder,
        )


def make_blob(
    *,
    media_id: str = MEDIA_ID,
    sha256: str | None = None,
    mime_type: object = "image/jpeg",
    data: bytes = JPEG_BYTES,
) -> ImmutableMediaBlob:
    digest = sha256 if sha256 is not None else sha_of(data)
    return ImmutableMediaBlob(media_id=media_id, sha256=digest, mime_type=mime_type, data=data)  # type: ignore[arg-type]


def standard_harness(*, session_builder: object | None = None) -> Harness:
    """标准 fake 场景：默认注入 FakeSessionBuilder（无真实凭证/网络）。"""
    if session_builder is None:
        session_builder = FakeSessionBuilder()
    return Harness(
        accounts={ACCOUNT_A: make_account(), ACCOUNT_B: make_account(key=ACCOUNT_B, ref=CRED_REF_B, profile=PROFILE_B)},
        blobs=[make_blob()],
        credential_docs={
            CRED_REF_A: ParisCredential(public_api_key=FAKE_PUBLIC_KEY_A, pim_bff_api_key=FAKE_PIM_KEY_A),
            CRED_REF_B: ParisCredential(public_api_key=FAKE_PUBLIC_KEY_B, pim_bff_api_key=FAKE_PIM_KEY_B),
        },
        session_builder=session_builder,
    )


def upload(
    harness: Harness,
    *,
    channel_account_key: str = ACCOUNT_A,
    media_id: str = MEDIA_ID,
    sha256: str = JPEG_SHA,
) -> MediaUploadOutcome:
    return harness.uploader.upload(
        channel_account_key=channel_account_key,
        media_id=media_id,
        sha256=sha256,
    )


# ---------------------------------------------------------------------------
# 1. Port 实现 + 构造零 IO + repr 安全
# ---------------------------------------------------------------------------


class TestPortAndConstruction:
    def test_implements_channel_media_uploader_port(self) -> None:
        harness = standard_harness()
        assert isinstance(harness.uploader, ChannelMediaUploader)
        assert callable(harness.uploader.upload)

    def test_construction_is_zero_io_and_repr_safe(self) -> None:
        harness = standard_harness()
        # 构造零凭证 IO/零网络：account/blob/credential/builder 全部零活动。
        assert harness.account_resolver.calls == []
        assert harness.blob_source.calls == []
        assert harness.credential_resolver.calls == []
        assert harness.builder.kwargs == []
        # repr/str 固定安全，不回显任何注入对象内容。
        assert repr(harness.uploader) == "ParisAccountMediaUploader()"
        assert str(harness.uploader) == "ParisAccountMediaUploader()"
        assert ACCOUNT_A not in repr(harness.uploader)
        assert CRED_REF_A not in repr(harness.uploader)
        assert PUBLIC_URL_A not in repr(harness.uploader)

    def test_preflight_rejects_missing_bff_client_without_auth_or_media_read(self) -> None:
        harness = Harness(
            accounts={ACCOUNT_A: make_account()},
            blobs=[make_blob()],
            credential_docs={
                CRED_REF_A: ParisCredential(public_api_key=FAKE_PUBLIC_KEY_A)
            },
            session_builder=FakeSessionBuilder(make_bff=False),
        )

        with pytest.raises(ConfigurationError) as exc:
            harness.uploader.preflight(channel_account_key=ACCOUNT_A)

        assert exc.value.message == (
            "Paris media upload requires a configured bff_base_url and PIM BFF credential"
        )
        assert exc.value.details == {"field": "bff", "reason": "not_configured"}
        assert harness.account_resolver.calls == [ACCOUNT_A]
        assert harness.builder.kwargs[0]["credential_ref"] == CRED_REF_A
        # The injected fake builder owns credential resolution in this test.
        assert harness.credential_resolver.calls == []
        assert harness.blob_source.calls == []
        assert harness.builder.publics[0].calls == 0
        assert harness.builder.bffs == []
        assert FAKE_PUBLIC_KEY_A not in str(exc.value)
        assert FAKE_PIM_KEY_A not in str(exc.value)

    def test_default_session_builder_is_the_shared_existing_builder(self) -> None:
        # session_builder 缺省 = paris_account_router 共享 default_session_builder
        # （= 既有 build_paris_session 装配点；路由与媒体上传路由共用，不漂移）。
        harness = Harness()
        assert harness.uploader._session_builder is default_session_builder  # type: ignore[attr-defined]

    @pytest.mark.parametrize(
        "missing",
        ["account_resolver", "blob_source", "resolver"],
    )
    def test_constructor_rejects_missing_faces(self, missing: str) -> None:
        common: dict[str, object] = {
            "account_resolver": FakeAccountResolver(),
            "blob_source": FakeBlobSource(),
            "resolver": CountingCredentialResolver(),
        }
        kwargs = {name: value for name, value in common.items() if name != missing}
        with pytest.raises(TypeError):
            ParisAccountMediaUploader(**kwargs)  # type: ignore[arg-type]

    def test_constructor_rejects_bad_injection_shapes(self) -> None:
        with pytest.raises(TypeError):
            ParisAccountMediaUploader(
                account_resolver=object(),  # type: ignore[arg-type]
                blob_source=FakeBlobSource(),
                resolver=CountingCredentialResolver(),
            )
        with pytest.raises(TypeError):
            ParisAccountMediaUploader(
                account_resolver=FakeAccountResolver(),
                blob_source=object(),  # type: ignore[arg-type]
                resolver=CountingCredentialResolver(),
            )
        with pytest.raises(TypeError):
            ParisAccountMediaUploader(
                account_resolver=FakeAccountResolver(),
                blob_source=FakeBlobSource(),
                resolver=object(),
            )
        with pytest.raises(TypeError):
            ParisAccountMediaUploader(
                account_resolver=FakeAccountResolver(),
                blob_source=FakeBlobSource(),
                resolver=CountingCredentialResolver(),
                session_builder="not-callable",
            )


# ---------------------------------------------------------------------------
# 2. 账号只读一次 + 业务门禁（FAILED/ConfigurationError；零凭证/网络/媒体）
# ---------------------------------------------------------------------------


class TestAccountGateFailClosed:
    def _assert_channel_error_zero_io(self, outcome: MediaUploadOutcome, harness: Harness) -> None:
        assert outcome.status is UploadStatus.FAILED
        assert outcome.failure_kind is UploadFailureKind.CHANNEL_ERROR
        assert outcome.external_picture_id is None
        # 账号业务失败后：无媒体读取、无凭证解析、无 session 构造、无认证。
        assert harness.blob_source.calls == []
        assert harness.credential_resolver.calls == []
        assert harness.builder.kwargs == []
        assert harness.builder.publics == []

    def test_missing_account_returns_failed_channel_error(self) -> None:
        harness = standard_harness()
        harness.account_resolver._accounts = {ACCOUNT_B: make_account(key=ACCOUNT_B, ref=CRED_REF_B, profile=PROFILE_B)}  # type: ignore[attr-defined]
        outcome = upload(harness)
        self._assert_channel_error_zero_io(outcome, harness)
        assert harness.account_resolver.calls == [ACCOUNT_A]  # 恰好一次账号读取

    def test_account_resolver_not_found_error_returns_failed_channel_error(self) -> None:
        harness = standard_harness()
        harness.account_resolver._error = NotFoundError("channel account was not found")  # type: ignore[attr-defined]
        outcome = upload(harness)
        self._assert_channel_error_zero_io(outcome, harness)
        assert harness.account_resolver.calls == [ACCOUNT_A]

    def test_disabled_account_returns_failed_channel_error(self) -> None:
        harness = standard_harness()
        harness.account_resolver._accounts[ACCOUNT_A] = make_account(status=ChannelAccountStatus.DISABLED)  # type: ignore[attr-defined]
        outcome = upload(harness)
        self._assert_channel_error_zero_io(outcome, harness)
        assert harness.account_resolver.calls == [ACCOUNT_A]

    def test_non_paris_account_returns_failed_channel_error(self) -> None:
        harness = standard_harness()
        harness.account_resolver._accounts[ACCOUNT_A] = make_account(channel=Channel.MERCADO_LIBRE)  # type: ignore[attr-defined]
        outcome = upload(harness)
        self._assert_channel_error_zero_io(outcome, harness)

    @pytest.mark.parametrize(
        "bad_account",
        [
            DuckAccount(credential_ref=""),
            DuckAccount(credential_ref=None),
            DuckAccount(status="paused"),
            DuckAccount(channel="unknown_channel"),
            DuckAccount(channel=123),
        ],
    )
    def test_unusable_account_object_raises_fixed_configuration_error(self, bad_account: object) -> None:
        harness = standard_harness()
        harness.account_resolver._accounts[ACCOUNT_A] = bad_account  # type: ignore[attr-defined]
        with pytest.raises(ConfigurationError) as excinfo:
            upload(harness)
        error = excinfo.value
        output = "\n".join((str(error), repr(error)))
        assert "unusable account" in str(error)
        # 不回显 ref / token / 账号值 / url
        assert CRED_REF_A not in output
        assert ACCOUNT_A not in output
        assert PUBLIC_URL_A not in output
        assert harness.builder.kwargs == []
        assert harness.blob_source.calls == []

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"channel_account_key": None},
            {"channel_account_key": ""},
            {"channel_account_key": "  padded  "},
            {"channel_account_key": "has space"},
            {"channel_account_key": "ctrl\x00char"},
            {"media_id": 42},
            {"media_id": ""},
            {"media_id": " padded "},
            {"sha256": None},
            {"sha256": "not-hex"},
            {"sha256": "ABCDEF" + "0" * 58},
        ],
    )
    def test_invalid_request_arguments_raise_invalid_argument_before_any_io(self, kwargs: dict[str, object]) -> None:
        harness = standard_harness()
        params: dict[str, object] = {
            "channel_account_key": ACCOUNT_A,
            "media_id": MEDIA_ID,
            "sha256": JPEG_SHA,
        }
        params.update(kwargs)
        with pytest.raises(InvalidArgumentError) as excinfo:
            harness.uploader.upload(**params)  # type: ignore[arg-type]
        assert excinfo.value.details  # 固定 field/reason
        assert harness.account_resolver.calls == []
        assert harness.blob_source.calls == []
        assert harness.credential_resolver.calls == []
        assert harness.builder.kwargs == []

    def test_unknown_resolver_exception_propagates_unchanged(self) -> None:
        harness = standard_harness()
        harness.account_resolver._error = RuntimeError("resolver-boom-marker")  # type: ignore[attr-defined]
        with pytest.raises(RuntimeError, match="resolver-boom-marker"):
            upload(harness)
        assert harness.builder.kwargs == []


# ---------------------------------------------------------------------------
# 3. 共享 config/端点门禁（与 ParisAccountRouter 同一规则实现）
# ---------------------------------------------------------------------------


class TestSharedConfigGate:
    def _bad_profile_harness(self, profile: object) -> Harness:
        harness = standard_harness()
        harness.account_resolver._accounts[ACCOUNT_A] = make_account(profile=profile)  # type: ignore[attr-defined]
        return harness

    def test_missing_public_base_url_raises_shared_config_error(self) -> None:
        for profile in ({}, {"bff_base_url": BFF_URL_A}):
            harness = self._bad_profile_harness(profile)
            with pytest.raises(ConfigurationError) as excinfo:
                upload(harness)
            assert excinfo.value.details["field"] == "public_base_url"
            assert excinfo.value.details["reason"] == "missing"
            # 任何凭证/网络 IO 之前
            assert harness.credential_resolver.calls == []
            assert harness.builder.kwargs == []

    @pytest.mark.parametrize(
        "bad_url, expected_reason",
        [
            ("http://api.paris.example.test/v2", "not_https"),
            ("api.paris.example.test/v2", "not_https"),
            ("https://", "invalid_value"),
            ("https://user:pass@api.paris.example.test/v2", "invalid_value"),
            ("https://api.paris.example.test/v2#frag", "invalid_value"),
            ("https://api.paris.example.test/v2?campaign=summer", "invalid_value"),
        ],
    )
    def test_invalid_public_url_reuses_shared_https_rules(self, bad_url: str, expected_reason: str) -> None:
        harness = self._bad_profile_harness({"public_base_url": bad_url, "bff_base_url": BFF_URL_A})
        with pytest.raises(ConfigurationError) as excinfo:
            upload(harness)
        assert excinfo.value.details["field"] == "public_base_url"
        assert excinfo.value.details["reason"] == expected_reason
        assert bad_url not in str(excinfo.value)
        assert harness.builder.kwargs == []

    @pytest.mark.parametrize(
        "bad_url",
        [
            "http://bff.paris.example.test/api",
            "https://bff.paris.example.test/api?store=1",
            "https://bff.paris.example.test/api#x",
            "not-a-url",
        ],
    )
    def test_invalid_bff_url_reuses_shared_https_rules(self, bad_url: str) -> None:
        harness = self._bad_profile_harness({"public_base_url": PUBLIC_URL_A, "bff_base_url": bad_url})
        with pytest.raises(ConfigurationError) as excinfo:
            upload(harness)
        assert excinfo.value.details["field"] == "bff_base_url"
        assert bad_url not in str(excinfo.value)
        assert harness.builder.kwargs == []

    def test_sensitive_config_key_reuses_shared_rule(self) -> None:
        # 鸭子账号绕过 ChannelAccount 构造器清洗：路由/上传路由共享的防御纵深
        # （敏感命名键拒绝）仍必须生效。
        harness = standard_harness()
        harness.account_resolver._accounts[ACCOUNT_A] = DuckAccount(  # type: ignore[attr-defined]
            config_profile={"public_base_url": PUBLIC_URL_A, "bff_base_url": BFF_URL_A, "api_secret_token": SECRET_SENTINEL}
        )
        with pytest.raises(ConfigurationError) as excinfo:
            upload(harness)
        assert excinfo.value.details["field"] == "config_profile"
        assert excinfo.value.details["reason"] == "sensitive_key"
        assert SECRET_SENTINEL not in str(excinfo.value)
        assert harness.builder.kwargs == []

    def test_shared_resolve_function_is_the_router_rule(self) -> None:
        # 本路由与 Router 共用同一解析实现（同一函数对象，非复制）。
        from commerce_ops.adapters.channel import paris_account_router as router_module

        assert router_module.resolve_paris_account is resolve_paris_account
        account = make_account()
        resolved = resolve_paris_account(account)
        assert resolved.credential_ref == CRED_REF_A
        assert resolved.public_base_url == PUBLIC_URL_A
        assert resolved.bff_base_url == BFF_URL_A


# ---------------------------------------------------------------------------
# 4. session 构造：每次全新 + 按次 ref/端点 + bff 能力门禁
# ---------------------------------------------------------------------------


class TestSessionConstruction:
    def test_success_builds_one_fresh_session_per_upload_with_resolved_endpoints(self) -> None:
        harness = standard_harness()
        outcome = upload(harness)
        assert outcome.status is UploadStatus.READY
        # session 构造一次，参数来自共享 resolve 的该次账号 config。
        assert len(harness.builder.sessions) == 1
        kwargs = harness.builder.kwargs[0]
        assert kwargs["credential_ref"] == CRED_REF_A
        assert kwargs["public_base_url"] == PUBLIC_URL_A
        assert kwargs["bff_base_url"] == BFF_URL_A
        assert harness.account_resolver.calls == [ACCOUNT_A]  # 账号只读一次

    def test_session_without_bff_returns_failed_channel_error_zero_network(self) -> None:
        # bff=None（BFF 能力缺失）：零 public 认证、零 BFF 上传。
        builder = FakeSessionBuilder(make_bff=False)
        harness = standard_harness(session_builder=builder)
        outcome = upload(harness)
        assert outcome.status is UploadStatus.FAILED
        assert outcome.failure_kind is UploadFailureKind.CHANNEL_ERROR
        assert outcome.external_picture_id is None
        assert len(builder.sessions) == 1
        assert builder.publics[0].calls == 0  # 未调用 public.authenticate
        assert builder.bffs == []
        assert harness.blob_source.calls == []  # 媒体也不读取

    def test_session_without_public_face_raises_fixed_configuration_error(self) -> None:
        class NoPublicSession:
            bff = None

        harness = standard_harness(session_builder=lambda **kwargs: NoPublicSession())
        with pytest.raises(ConfigurationError) as excinfo:
            upload(harness)
        output = "\n".join((str(excinfo.value), repr(excinfo.value)))
        assert "paris session is unusable" in str(excinfo.value)
        assert CRED_REF_A not in output and PUBLIC_URL_A not in output
        assert harness.blob_source.calls == []

    def test_session_with_partial_bff_face_raises_fixed_configuration_error(self) -> None:
        class PartialBff:
            def set_token(self, token: str) -> None:  # pragma: no cover
                pass

        class PartialSession:
            public = SimpleNamespace(authenticate=lambda: ok_auth())
            bff = PartialBff()

        harness = standard_harness(session_builder=lambda **kwargs: PartialSession())
        with pytest.raises(ConfigurationError) as excinfo:
            upload(harness)
        assert "paris session is unusable" in str(excinfo.value)
        assert harness.blob_source.calls == []


# ---------------------------------------------------------------------------
# 5. 认证：恰一次 + token/seller 形状门禁 + 注入；失败零 BFF 上传
# ---------------------------------------------------------------------------


class TestAuthentication:
    def _assert_zero_bff_io(self, builder: FakeSessionBuilder) -> None:
        assert len(builder.publics) == 1
        assert builder.publics[0].calls == 1  # authenticate 恰一次
        assert builder.bffs[0].tokens == []
        assert builder.bffs[0].sellers == []
        assert builder.bffs[0].upload_calls == []  # 零 BFF 上传

    @pytest.mark.parametrize(
        "bad_data",
        [
            {},  # 缺 accessToken / jwtPayload
            {"accessToken": None},
            {"accessToken": ""},
            {"accessToken": "  padded  "},
            {"accessToken": 123},
            {"accessToken": True},
            {"accessToken": "tok\nwith-ctrl"},
            {"accessToken": "tok-with-ctrl\x00"},
            {"accessToken": "ok-token"},  # 缺 jwtPayload
            {"accessToken": "ok-token", "jwtPayload": {}},  # 缺 seller_id
            {"accessToken": "ok-token", "jwtPayload": None},
            {"accessToken": "ok-token", "jwtPayload": {"seller_id": ""}},
            {"accessToken": "ok-token", "jwtPayload": {"seller_id": "   "}},
            {"accessToken": "ok-token", "jwtPayload": {"seller_id": None}},
            {"accessToken": "ok-token", "jwtPayload": {"seller_id": True}},
            {"accessToken": "ok-token", "jwtPayload": {"seller_id": 0}},
            {"accessToken": "ok-token", "jwtPayload": {"seller_id": -3}},
            {"accessToken": "ok-token", "jwtPayload": {"seller_id": 1.5}},
            {"accessToken": "ok-token", "jwtPayload": {"seller_id": ["x"]}},
            {"accessToken": "ok-token", "jwtPayload": {"seller_id": "a\nb"}},
        ],
    )
    def test_auth_shape_failure_returns_failed_channel_error_zero_bff(self, bad_data: dict) -> None:
        builder = FakeSessionBuilder(auths=[auth_result_with_data(bad_data)])
        harness = standard_harness(session_builder=builder)
        outcome = upload(harness)
        assert outcome.status is UploadStatus.FAILED
        assert outcome.failure_kind is UploadFailureKind.CHANNEL_ERROR
        assert outcome.external_picture_id is None
        self._assert_zero_bff_io(builder)
        # 形状失败也不读媒体（内层从未启动）
        assert harness.blob_source.calls == []

    def test_auth_rejected_credentials_returns_failed_channel_error_zero_bff(self) -> None:
        builder = FakeSessionBuilder(auths=[bad_auth_result(success=False, data={"message": "invalid api key"})])
        harness = standard_harness(session_builder=builder)
        outcome = upload(harness)
        assert outcome.status is UploadStatus.FAILED
        assert outcome.failure_kind is UploadFailureKind.CHANNEL_ERROR
        self._assert_zero_bff_io(builder)

    def test_auth_http_200_business_error_returns_failed_channel_error_zero_bff(self) -> None:
        # HTTP 200 掩盖业务错误（success=True 但 error 非空）：不视为 ok。
        builder = FakeSessionBuilder(
            auths=[bad_auth_result(success=True, data={"accessToken": TOKEN_A}, error="business error")]
        )
        harness = standard_harness(session_builder=builder)
        outcome = upload(harness)
        assert outcome.status is UploadStatus.FAILED
        assert outcome.failure_kind is UploadFailureKind.CHANNEL_ERROR
        self._assert_zero_bff_io(builder)

    def test_auth_unusable_result_shape_returns_failed_channel_error_zero_bff(self) -> None:
        # 缺 success 读面 / 缺 data 读面：形状不可用也按认证失败（零副作用）。
        for bad in (
            bad_auth_result(has_success=False),
            bad_auth_result(has_data=False),
            bad_auth_result(success="yes"),
            bad_auth_result(data="not-a-dict"),
        ):
            builder = FakeSessionBuilder(auths=[bad])
            harness = standard_harness(session_builder=builder)
            outcome = upload(harness)
            assert outcome.status is UploadStatus.FAILED
            assert outcome.failure_kind is UploadFailureKind.CHANNEL_ERROR
            self._assert_zero_bff_io(builder)

    def test_auth_unknown_exception_propagates_unchanged(self) -> None:
        builder = FakeSessionBuilder(auths=[RuntimeError("auth-boom-marker")])
        harness = standard_harness(session_builder=builder)
        with pytest.raises(RuntimeError, match="auth-boom-marker"):
            upload(harness)
        assert builder.bffs[0].upload_calls == []

    @pytest.mark.parametrize("seller", [7, 123456789, "seller-uuid-0009"])
    def test_positive_int_and_str_seller_ids_are_accepted(self, seller: object) -> None:
        builder = FakeSessionBuilder(auths=[ok_auth(token=TOKEN_A, seller=seller)])
        harness = standard_harness(session_builder=builder)
        outcome = upload(harness)
        assert outcome.status is UploadStatus.READY
        expected = str(seller) if isinstance(seller, int) else seller
        assert builder.bffs[0].sellers == [expected]
        assert builder.bffs[0].tokens == [TOKEN_A]
        assert len(builder.bffs[0].upload_calls) == 1

    def test_str_seller_id_with_surrounding_whitespace_is_stripped(self) -> None:
        builder = FakeSessionBuilder(auths=[ok_auth(token=TOKEN_A, seller="  seller-uuid-0011  ")])
        harness = standard_harness(session_builder=builder)
        outcome = upload(harness)
        assert outcome.status is UploadStatus.READY
        assert builder.bffs[0].sellers == ["seller-uuid-0011"]

    def test_success_injects_token_and_seller_then_uploads_exactly_once(self) -> None:
        builder = FakeSessionBuilder()
        harness = standard_harness(session_builder=builder)
        outcome = upload(harness)
        assert outcome.status is UploadStatus.READY
        assert outcome.external_picture_id == TEMP_URL
        # authenticate/set_token/set_seller_id/upload 各恰一次
        assert builder.publics[0].calls == 1
        assert builder.bffs[0].tokens == [TOKEN_A]
        assert builder.bffs[0].sellers == [SELLER_A]
        assert len(builder.bffs[0].upload_calls) == 1
        call = builder.bffs[0].upload_calls[0]
        assert call["image_data"] == JPEG_BYTES
        assert call["filename"] == f"{JPEG_SHA}.jpg"
        # 账号只读一次（内层复用捕获，无第二次真实读取）
        assert harness.account_resolver.calls == [ACCOUNT_A]
        # 媒体读取一次（内层 ParisMediaUploader）
        assert harness.blob_source.calls == [(MEDIA_ID, JPEG_SHA)]


# ---------------------------------------------------------------------------
# 6. 认证成功后复用既有 ParisMediaUploader（本地媒体门禁/单次上传/归一）
# ---------------------------------------------------------------------------


class TestInnerUploaderReuse:
    def test_invalid_media_after_auth_returns_failed_invalid_media_zero_upload(self) -> None:
        # 认证已成功（token/seller 已注入），但本地媒体缺失 → 内层 FAILED
        # INVALID_MEDIA，零 BFF 上传（Blob/MIME/hash 门禁由既有实现执行）。
        builder = FakeSessionBuilder()
        harness = standard_harness(session_builder=builder)
        harness.blob_source._blobs = {}  # type: ignore[attr-defined]
        outcome = upload(harness)
        assert outcome.status is UploadStatus.FAILED
        assert outcome.failure_kind is UploadFailureKind.INVALID_MEDIA
        assert builder.publics[0].calls == 1
        assert builder.bffs[0].tokens == [TOKEN_A]
        assert builder.bffs[0].upload_calls == []

    def test_unsupported_mime_returns_failed_invalid_media(self) -> None:
        builder = FakeSessionBuilder()
        harness = standard_harness(session_builder=builder)
        harness.blob_source._blobs[(MEDIA_ID, JPEG_SHA)] = make_blob(mime_type="image/gif")  # type: ignore[attr-defined]
        outcome = upload(harness)
        assert outcome.status is UploadStatus.FAILED
        assert outcome.failure_kind is UploadFailureKind.INVALID_MEDIA
        assert builder.bffs[0].upload_calls == []

    def test_upload_http_5xx_is_classified_by_existing_uploader_single_call(self) -> None:
        # 明确 5xx → 既有实现归 FAILED CHANNEL_ERROR；单次调用、无自动重试。
        builder = FakeSessionBuilder(
            uploads=[fail_upload(503, {"message": "unavailable"}), ok_upload()]
        )
        harness = standard_harness(session_builder=builder)
        outcome = upload(harness)
        assert outcome.status is UploadStatus.FAILED
        assert outcome.failure_kind is UploadFailureKind.CHANNEL_ERROR
        assert len(builder.bffs[0].upload_calls) == 1

    def test_upload_http_422_is_classified_rejected_by_existing_uploader(self) -> None:
        builder = FakeSessionBuilder(uploads=[fail_upload(422, {"message": "invalid media"})])
        harness = standard_harness(session_builder=builder)
        outcome = upload(harness)
        assert outcome.status is UploadStatus.FAILED
        assert outcome.failure_kind is UploadFailureKind.REJECTED
        assert len(builder.bffs[0].upload_calls) == 1

    def test_ambiguous_ok_response_is_unknown_by_existing_classifier(self) -> None:
        # ok 但 0/多候选 URL：既有分类器返回 UNKNOWN（本路由不复制不确定判定）。
        for bad_data in ([TEMP_URL, TEMP_URL], []):
            builder = FakeSessionBuilder(uploads=[ok_upload(bad_data)])
            harness = standard_harness(session_builder=builder)
            outcome = upload(harness)
            assert outcome.status is UploadStatus.UNKNOWN
            assert outcome.external_picture_id is None
            assert len(builder.bffs[0].upload_calls) == 1

    def test_upload_unknown_exception_propagates(self) -> None:
        builder = FakeSessionBuilder(uploads=[RuntimeError("upload-boom-marker")])
        harness = standard_harness(session_builder=builder)
        with pytest.raises(RuntimeError, match="upload-boom-marker"):
            upload(harness)
        assert len(builder.bffs[0].upload_calls) == 1


# ---------------------------------------------------------------------------
# 7. 不同账号全分离：resolver/session/token/seller/client 各自独立
# ---------------------------------------------------------------------------


class TestAccountSeparation:
    def test_two_accounts_never_share_session_or_credentials(self) -> None:
        builder = FakeSessionBuilder(
            auths=[ok_auth(token=TOKEN_A, seller=SELLER_A), ok_auth(token=TOKEN_B, seller=SELLER_B), ok_auth(token=TOKEN_A, seller=SELLER_A)],
        )
        harness = standard_harness(session_builder=builder)

        assert upload(harness, channel_account_key=ACCOUNT_A).status is UploadStatus.READY
        assert upload(harness, channel_account_key=ACCOUNT_B).status is UploadStatus.READY
        assert upload(harness, channel_account_key=ACCOUNT_A).status is UploadStatus.READY

        # 账号解析各自一次；同一账号重复调用不缓存（每次都重新读取一次）。
        assert harness.account_resolver.calls == [ACCOUNT_A, ACCOUNT_B, ACCOUNT_A]
        # 每次 upload = 全新 session（3 个互不相同的对象），按各自账号参数构造。
        assert len(builder.sessions) == 3
        assert len({id(s) for s in builder.sessions}) == 3
        assert [k["credential_ref"] for k in builder.kwargs] == [CRED_REF_A, CRED_REF_B, CRED_REF_A]
        assert [k["public_base_url"] for k in builder.kwargs] == [PUBLIC_URL_A, PUBLIC_URL_B, PUBLIC_URL_A]
        assert [k["bff_base_url"] for k in builder.kwargs] == [BFF_URL_A, BFF_URL_B, BFF_URL_A]
        # public/bff client 每次全新，绝不复用对象。
        assert len({id(p) for p in builder.publics}) == 3
        assert len({id(b) for b in builder.bffs}) == 3
        # 每个 session 各自认证一次并把各自 token/seller 注入各自 bff。
        for public in builder.publics:
            assert public.calls == 1
        assert [b.tokens for b in builder.bffs] == [[TOKEN_A], [TOKEN_B], [TOKEN_A]]
        assert [b.sellers for b in builder.bffs] == [[SELLER_A], [SELLER_B], [SELLER_A]]
        # 每次上传各自恰好一次 BFF upload，字节/文件名确定。
        for bff in builder.bffs:
            assert len(bff.upload_calls) == 1
            assert bff.upload_calls[0]["image_data"] == JPEG_BYTES
        # 同一账号的两次调用是两个独立 session（绝不复用）。
        assert builder.sessions[0] is not builder.sessions[2]

    def test_credential_resolver_is_used_only_through_default_builder(self) -> None:
        # fake session builder 不透传解析：credential resolver 零活动（凭证只经
        # 真实 build_paris_session 按次解析，见真实组合测试）。
        harness = standard_harness()
        upload(harness)
        assert harness.credential_resolver.calls == []


# ---------------------------------------------------------------------------
# 8. 公开输出零泄漏
# ---------------------------------------------------------------------------


class TestNoLeak:
    def _secret_auth(self) -> object:
        return SimpleNamespace(
            success=True,
            status_code=200,
            data={"accessToken": SECRET_SENTINEL + "-token", "jwtPayload": {"seller_id": SECRET_SENTINEL + "-seller"}},
            error=None,
            errors={},
        )

    def test_errors_and_repr_never_echo_secrets_urls_or_bodies(self) -> None:
        builder = FakeSessionBuilder(auths=[self._secret_auth()])
        harness = standard_harness(session_builder=builder)
        harness.blob_source._blobs = {}  # type: ignore[attr-defined]  # 让内层走 INVALID_MEDIA
        outcome = upload(harness)
        assert outcome.status is UploadStatus.FAILED
        text = "\n".join(
            (str(outcome), repr(outcome), str(harness.uploader), repr(harness.uploader))
        )
        assert SECRET_SENTINEL not in text
        assert TEMP_URL not in text
        assert CRED_REF_A not in text
        assert PUBLIC_URL_A not in text

    def test_failure_classification_never_echoes_raw_response(self) -> None:
        builder = FakeSessionBuilder(uploads=[ok_upload([SECRET_URL_SENTINEL, TEMP_URL])])
        harness = standard_harness(session_builder=builder)
        outcome = upload(harness)
        # 多候选 → UNKNOWN（既有分类器）；被拒 URL 的 query 内容不回显。
        assert outcome.status is UploadStatus.UNKNOWN
        text = "\n".join((str(outcome), repr(outcome)))
        assert SECRET_SENTINEL not in text
        assert TEMP_URL not in text


# ---------------------------------------------------------------------------
# 9. 真实组合（importorskip paris-ops）：默认 builder = build_paris_session；
#    真实 client + fake transport 集成验证 token/seller 注入与单次 BFF POST
# ---------------------------------------------------------------------------


def _paris_credential(public_key: str, pim_key: str | None = None) -> ParisCredential:
    return ParisCredential(public_api_key=public_key, pim_bff_api_key=pim_key)


class TestRealComposition:
    def test_default_builder_produces_existing_paris_session_per_account(self) -> None:
        pytest.importorskip("paris_ops.adapters.v2", reason="paris-ops not installed")
        resolver = CountingCredentialResolver(
            {
                CRED_REF_A: _paris_credential(FAKE_PUBLIC_KEY_A, pim_key=FAKE_PIM_KEY_A),
                CRED_REF_B: _paris_credential(FAKE_PUBLIC_KEY_B, pim_key=FAKE_PIM_KEY_B),
            }
        )
        # 直接验证共享 default_session_builder（= build_paris_session）：按次
        # ref 解析并构造全新真实 ParisSession（零网络）。
        session_a = default_session_builder(
            resolver=resolver, credential_ref=CRED_REF_A, public_base_url=PUBLIC_URL_A, bff_base_url=BFF_URL_A
        )
        session_b = default_session_builder(
            resolver=resolver, credential_ref=CRED_REF_B, public_base_url=PUBLIC_URL_B, bff_base_url=BFF_URL_B
        )
        assert resolver.calls == [CRED_REF_A, CRED_REF_B]
        assert session_a is not session_b
        assert session_a.public.api_key == FAKE_PUBLIC_KEY_A
        assert session_b.public.api_key == FAKE_PUBLIC_KEY_B
        assert session_a.public.base_url == PUBLIC_URL_A
        assert session_b.public.base_url == PUBLIC_URL_B
        assert session_a.bff is not None and session_a.bff.pim_apikey == FAKE_PIM_KEY_A
        assert session_a.bff.base_url == BFF_URL_A
        assert FAKE_PUBLIC_KEY_A not in repr(session_a) and FAKE_PIM_KEY_A not in repr(session_a)

    def test_real_builder_without_pim_key_yields_bff_none_and_failed(self) -> None:
        pytest.importorskip("paris_ops.adapters.v2", reason="paris-ops not installed")
        # 凭证未存 pim key：即使 config 声明 bff 端点也按能力缺失处理
        # （session.bff=None → FAILED CHANNEL_ERROR，零网络）。默认 session_builder
        # = 既有 build_paris_session（真实组合，零网络）。
        harness = Harness(
            accounts={ACCOUNT_A: make_account()},
            blobs=[make_blob()],
            credential_docs={CRED_REF_A: _paris_credential(FAKE_PUBLIC_KEY_A)},
        )
        outcome = upload(harness)
        assert outcome.status is UploadStatus.FAILED
        assert outcome.failure_kind is UploadFailureKind.CHANNEL_ERROR
        assert harness.credential_resolver.calls == [CRED_REF_A]  # 凭证按次解析一次
        assert harness.blob_source.calls == []  # 零媒体读取

    def test_stored_pim_key_without_bff_endpoint_fails_closed(self) -> None:
        pytest.importorskip("paris_ops.adapters.v2", reason="paris-ops not installed")
        # config 未声明 bff_base_url 但凭证存有 pim key：既有 build_paris_session
        # fail-closed（ConfigurationError；与 ParisAccountRouter 同一默认装配）。
        account = make_account(profile={"public_base_url": PUBLIC_URL_A})  # 无 bff_base_url
        harness = Harness(
            accounts={ACCOUNT_A: account},
            blobs=[make_blob()],
            credential_docs={
                CRED_REF_A: _paris_credential(FAKE_PUBLIC_KEY_A, pim_key=FAKE_PIM_KEY_A)
            },
        )
        with pytest.raises(ConfigurationError) as excinfo:
            upload(harness)
        assert excinfo.value.details["field"] == "bff_base_url"
        assert excinfo.value.details["reason"] == "missing"
        assert harness.credential_resolver.calls == [CRED_REF_A]

    def test_preflight_normalizes_stored_pim_key_without_endpoint(self) -> None:
        pytest.importorskip("paris_ops.adapters.v2", reason="paris-ops not installed")
        harness = Harness(
            accounts={
                ACCOUNT_A: make_account(profile={"public_base_url": PUBLIC_URL_A})
            },
            blobs=[make_blob()],
            credential_docs={
                CRED_REF_A: _paris_credential(
                    FAKE_PUBLIC_KEY_A, pim_key=FAKE_PIM_KEY_A
                )
            },
        )

        with pytest.raises(ConfigurationError) as exc:
            harness.uploader.preflight(channel_account_key=ACCOUNT_A)

        assert exc.value.details == {"field": "bff", "reason": "not_configured"}
        assert FAKE_PUBLIC_KEY_A not in str(exc.value)
        assert FAKE_PIM_KEY_A not in str(exc.value)
        assert harness.credential_resolver.calls == [CRED_REF_A]
        assert harness.blob_source.calls == []


class _FakeParisHttp:
    """真实 client 的 fake transport：记录 post 并按路径脚本应答。"""

    def __init__(self, responses: dict[str, list[object]] | None = None) -> None:
        self._responses: dict[str, list[object]] = {
            path: list(items) for path, items in (responses or {}).items()
        }
        self.calls: list[dict[str, object]] = []

    def post(self, path: str, headers: dict[str, str] | None = None, body: object = None) -> object:
        self.calls.append({"path": path, "headers": headers, "body": body})
        queue = self._responses.get(path)
        if not queue:
            raise AssertionError(f"no configured response for {path}")
        item = queue.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


class TestRealClientsWithFakeTransport:
    @staticmethod
    def _real_session_builder(transports: dict[str, tuple[object, object]]):
        """按 credential_ref 选择 (public_http, bff_http)，构造真实 client 组合。"""
        pytest.importorskip("paris_ops.adapters.v2", reason="paris-ops not installed")
        from paris_ops.adapters.v2.session import ParisSession
        from paris_ops.clients.pim_bff import PimBffClient
        from paris_ops.clients.public_api import PublicApiClient

        def _builder(*, resolver: object, credential_ref: str, public_base_url: str, bff_base_url: str | None):
            document = resolver.paris_credentials_for(credential_ref)  # type: ignore[attr-defined]
            public = PublicApiClient(base_url=public_base_url, api_key=document.public_api_key)
            bff = PimBffClient(base_url=bff_base_url, api_key=document.pim_bff_api_key)  # type: ignore[arg-type]
            public_http, bff_http = transports[credential_ref]
            public._http = public_http  # type: ignore[attr-defined]
            bff._http = bff_http  # type: ignore[attr-defined]
            return ParisSession(public=public, bff=bff)

        return _builder

    def _harness(self, auth_data: dict, *, transport_bff_responses: list[object] | None = None):
        paris_http = pytest.importorskip("paris_ops.clients.http", reason="paris-ops not installed")
        public_http = _FakeParisHttp(
            {"/v1/auth/apiKey": [paris_http.ApiResult(success=True, status_code=200, data=auth_data, raw_body="{}")]}
        )
        bff_http = _FakeParisHttp({})
        if transport_bff_responses:
            bff_http._responses["/api/medias/upload-temp"] = list(transport_bff_responses)  # type: ignore[attr-defined]
        builder = TestRealClientsWithFakeTransport._real_session_builder(
            {CRED_REF_A: (public_http, bff_http)}
        )
        harness = Harness(
            accounts={ACCOUNT_A: make_account()},
            blobs=[make_blob()],
            credential_docs={
                CRED_REF_A: _paris_credential(FAKE_PUBLIC_KEY_A, pim_key=FAKE_PIM_KEY_A)
            },
            session_builder=builder,
        )
        return harness, public_http, bff_http

    def test_real_clients_success_injects_token_and_seller_then_single_bff_post(self) -> None:
        paris_http = pytest.importorskip("paris_ops.clients.http", reason="paris-ops not installed")
        harness, public_http, bff_http = self._harness(
            {"accessToken": TOKEN_A, "jwtPayload": {"seller_id": SELLER_A}},
            transport_bff_responses=[paris_http.ApiResult(success=True, status_code=201, data=[TEMP_URL], raw_body="[]")],
        )
        outcome = upload(harness)
        assert outcome.status is UploadStatus.READY
        assert outcome.external_picture_id == TEMP_URL
        # public 认证恰一次（Authorization = 该账号 public api key）。
        assert len(public_http.calls) == 1
        auth_call = public_http.calls[0]
        assert auth_call["path"] == "/v1/auth/apiKey"
        assert isinstance(auth_call["headers"], dict)
        assert auth_call["headers"]["Authorization"] == f"Bearer {FAKE_PUBLIC_KEY_A}"
        # BFF 单次 POST：Authorization 携带认证响应 token、apikey/sellerid 为
        # 该账号注入值；multipart 正文确定性文件名 + 原样 bytes。
        assert len(bff_http.calls) == 1
        bff_call = bff_http.calls[0]
        assert bff_call["path"] == "/api/medias/upload-temp"
        headers = bff_call["headers"]
        assert isinstance(headers, dict)
        assert headers["Authorization"] == f"Bearer {TOKEN_A}"
        assert headers["apikey"] == FAKE_PIM_KEY_A
        assert headers["sellerid"] == SELLER_A
        body = bff_call["body"]
        assert isinstance(body, bytes)
        assert f"{JPEG_SHA}.jpg".encode("ascii") in body
        assert JPEG_BYTES in body

    def test_real_clients_auth_rejected_returns_failed_zero_bff(self) -> None:
        paris_http = pytest.importorskip("paris_ops.clients.http", reason="paris-ops not installed")
        harness, public_http, bff_http = self._harness(
            {},
            transport_bff_responses=[],
        )
        # 认证拒绝：public transport 返回 401。
        public_http._responses["/v1/auth/apiKey"] = [  # type: ignore[attr-defined]
            paris_http.ApiResult(success=False, status_code=401, data={"message": "invalid api key"}, raw_body="{}", error="HTTP 401")
        ]
        outcome = upload(harness)
        assert outcome.status is UploadStatus.FAILED
        assert outcome.failure_kind is UploadFailureKind.CHANNEL_ERROR
        assert len(public_http.calls) == 1
        assert bff_http.calls == []  # 零 BFF 上传

    def test_two_real_accounts_never_share_token_or_client(self) -> None:
        paris_http = pytest.importorskip("paris_ops.clients.http", reason="paris-ops not installed")
        http_a = _FakeParisHttp(
            {"/v1/auth/apiKey": [paris_http.ApiResult(success=True, status_code=200, data={"accessToken": TOKEN_A, "jwtPayload": {"seller_id": SELLER_A}}, raw_body="{}")],
             "/api/medias/upload-temp": [paris_http.ApiResult(success=True, status_code=201, data=[TEMP_URL], raw_body="[]")]}
        )
        http_b = _FakeParisHttp(
            {"/v1/auth/apiKey": [paris_http.ApiResult(success=True, status_code=200, data={"accessToken": TOKEN_B, "jwtPayload": {"seller_id": SELLER_B}}, raw_body="{}")],
             "/api/medias/upload-temp": [paris_http.ApiResult(success=True, status_code=201, data=[TEMP_URL], raw_body="[]")]}
        )
        builder = TestRealClientsWithFakeTransport._real_session_builder(
            {CRED_REF_A: (http_a, http_a), CRED_REF_B: (http_b, http_b)}
        )
        harness = Harness(
            accounts={
                ACCOUNT_A: make_account(),
                ACCOUNT_B: make_account(key=ACCOUNT_B, ref=CRED_REF_B, profile=PROFILE_B),
            },
            blobs=[make_blob()],
            credential_docs={
                CRED_REF_A: _paris_credential(FAKE_PUBLIC_KEY_A, pim_key=FAKE_PIM_KEY_A),
                CRED_REF_B: _paris_credential(FAKE_PUBLIC_KEY_B, pim_key=FAKE_PIM_KEY_B),
            },
            session_builder=builder,
        )
        assert upload(harness, channel_account_key=ACCOUNT_A).status is UploadStatus.READY
        assert upload(harness, channel_account_key=ACCOUNT_B).status is UploadStatus.READY
        # 各自单次认证（各自的 public client/transport）。
        assert len(http_a.calls) == 2  # 1 auth + 1 upload
        assert len(http_b.calls) == 2
        auth_a = next(c for c in http_a.calls if c["path"] == "/v1/auth/apiKey")
        auth_b = next(c for c in http_b.calls if c["path"] == "/v1/auth/apiKey")
        assert auth_a["headers"]["Authorization"] == f"Bearer {FAKE_PUBLIC_KEY_A}"  # type: ignore[index]
        assert auth_b["headers"]["Authorization"] == f"Bearer {FAKE_PUBLIC_KEY_B}"  # type: ignore[index]
        upload_a = next(c for c in http_a.calls if c["path"] == "/api/medias/upload-temp")
        upload_b = next(c for c in http_b.calls if c["path"] == "/api/medias/upload-temp")
        # 每个账号的 BFF 请求携带各自账号的 token/seller/pim key，绝不复用。
        assert upload_a["headers"]["Authorization"] == f"Bearer {TOKEN_A}"  # type: ignore[index]
        assert upload_b["headers"]["Authorization"] == f"Bearer {TOKEN_B}"  # type: ignore[index]
        assert upload_a["headers"]["apikey"] == FAKE_PIM_KEY_A  # type: ignore[index]
        assert upload_b["headers"]["apikey"] == FAKE_PIM_KEY_B  # type: ignore[index]
        assert upload_a["headers"]["sellerid"] == SELLER_A  # type: ignore[index]
        assert upload_b["headers"]["sellerid"] == SELLER_B  # type: ignore[index]


# ---------------------------------------------------------------------------
# 10. 顶层导入零副作用（subprocess 隔离；不拉入渠道包）
# ---------------------------------------------------------------------------


class TestModuleImportSideEffects:
    def test_import_has_no_env_file_network_side_effects(self, tmp_path: Path) -> None:
        code = (
            "import sys\n"
            "from pathlib import Path\n"
            "import commerce_ops.adapters.channel.paris_account_media_upload as module\n"
            "assert callable(module.ParisAccountMediaUploader)\n"
            "# 顶层导入不拉入任何渠道包（session/bff 只按鸭子读面使用）\n"
            "assert 'paris_ops' not in sys.modules\n"
            "assert 'mercado_ops' not in sys.modules\n"
            "assert list(Path('.').iterdir()) == []\n"
            "print('PARIS_ACCOUNT_MEDIA_UPLOAD_IMPORT_OK')\n"
        )
        env = {
            "PATH": os.environ.get("PATH", ""),
            "PYTHONPATH": os.pathsep.join(sys.path),
            "PYTHONDONTWRITEBYTECODE": "1",
            "HOME": str(tmp_path),
        }
        result = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            env=env,
            cwd=str(tmp_path),
            timeout=120,
        )
        assert result.returncode == 0, result.stderr
        assert "PARIS_ACCOUNT_MEDIA_UPLOAD_IMPORT_OK" in result.stdout
        assert list(tmp_path.iterdir()) == []
