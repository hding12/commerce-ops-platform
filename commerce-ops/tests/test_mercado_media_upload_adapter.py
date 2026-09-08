"""Mercado Libre ``ChannelMediaUploader`` 真实适配定向测试（S7-01g6）。

只使用合成 bytes、fake account/blob/client 与测试自建占位 id；**不访问真实
凭证、媒体或网络**。Mercado/真实 ``MeliClient`` 集成用例在渠道包不可导入时自动
跳过（``pytest.importorskip``，与 ``test_channel_credential_injection`` 惯例一致）。

覆盖（对应任务验收标准）：

- 成功：READY + 安全 external picture id；每次 upload 恰好一次
  ``upload_picture``（参数 = blob bytes/受控 MIME/账号 credential_ref）。
- 本地确定性校验在 HTTP 前返回固定 FAILED：账号缺失/停用/非 mercado（渠道账号
  侧 → ``CHANNEL_ERROR``）；blob 缺失/元数据或内容哈希漂移/非 bytes/空内容/
  非受控 MIME（媒体侧 → ``INVALID_MEDIA``）；全部零 client 调用。
- 凭证/provider 失败（``CredentialFailure``）→ ``FAILED`` + ``CHANNEL_ERROR``；
  明确 HTTP 4xx → ``FAILED``（400/404/409/413/415/422 → ``REJECTED``，
  401/403/429 及其余 → ``CHANNEL_ERROR``）；5xx/timeout/disconnect/
  response_lost/malformed → ``UNKNOWN``；**绝不自动重试**（单次调用断言）。
- 成功响应 id 守卫：public URL/非字符串/超长/回显内部 media_id 或 sha256 一律
  → ``UNKNOWN``，绝不当 external picture id。
- 装配契约违背（缺方法面/坏账号对象/坏 blob 读面/不可解析状态）→ 固定安全
  ``TypeError``/``ConfigurationError``（不回显 ref/token/路径/账号值）；未知
  异常原样传播（不吞、不误报）。
- 顶层导入零 env/文件/网络副作用且不拉入渠道包（subprocess 隔离验证）。
- 真实 ``MeliClient`` + fake HTTP 集成：READY/5xx→UNKNOWN/400→REJECTED、
  token 惰性单次解析、单次 POST、无自动重试。
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from pathlib import Path

import pytest

from commerce_ops.adapters.channel.mercado_media_upload import (
    ImmutableMediaBlob,
    MercadoMediaUploader,
)
from commerce_ops.application.channel.accounts import (
    Channel,
    ChannelAccount,
    ChannelAccountStatus,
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

ACCOUNT_KEY = "ml-main-account-01"
CRED_REF = "cred-ref-ml-001"
MEDIA_ID = "media-hero-0001"
DISPLAY_NAME = "Cuenta de prueba Mercado"

# 测试自建合成图片字节（非真实媒体内容；JPEG 魔数开头便于区分）。
JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"fake-jpeg-body-\x00\x01\x02" * 4
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"fake-png-body-\xfe\xfd" * 4
WEBP_BYTES = b"RIFF\x00\x00\x00\x00WEBP" + b"fake-webp-body-\xaa\xbb" * 4
OTHER_BYTES = b"\xff\xd8\xff\xe0" + b"different-content-\x09" * 4

JPEG_SHA = hashlib.sha256(JPEG_BYTES).hexdigest()
PNG_SHA = hashlib.sha256(PNG_BYTES).hexdigest()
WEBP_SHA = hashlib.sha256(WEBP_BYTES).hexdigest()
OTHER_SHA = hashlib.sha256(OTHER_BYTES).hexdigest()

# 合成占位 picture id（非真实渠道值；形状对齐官方响应，如 849943-MLC..._052026）。
VALID_PICTURE_ID = "884728-MLC999999999999_1"

FAKE_TOKEN = "APP_USR-fake-uploader-access-token-0a1b2c3d4e5f"
SECRET_SENTINEL = "uploader-secret-value-7b1e"
SECRET_PATH_SENTINEL = "/srv/secrets/mercado/accounts/cred-ref-ml-001/token"

# 受控 MIME → （合成正文, 内容 sha）。未知/变体一律 fail-closed。
MIME_CASES: list[tuple[str, bytes, str]] = [
    ("image/jpeg", JPEG_BYTES, JPEG_SHA),
    ("image/png", PNG_BYTES, PNG_SHA),
    ("image/webp", WEBP_BYTES, WEBP_SHA),
]

# 非受控 MIME 代表性变体（含近似别名、大小写、参数化、非 str）。
UNSUPPORTED_MIMES: list[object] = [
    "",
    None,
    42,
    "image/gif",
    "image/jpg",
    "IMAGE/JPEG",
    "image/jpeg ",
    "image/jpeg; charset=utf-8",
    "application/octet-stream",
]


def sha_of(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def make_account(
    *,
    key: str = ACCOUNT_KEY,
    channel: object = Channel.MERCADO_LIBRE,
    status: object = ChannelAccountStatus.ENABLED,
    credential_ref: str = CRED_REF,
) -> ChannelAccount:
    return ChannelAccount(
        channel=channel,
        channel_account_key=key,
        display_name=DISPLAY_NAME,
        status=status,
        credential_ref=credential_ref,
    )


def make_blob(
    *,
    media_id: str = MEDIA_ID,
    sha256: str | None = None,
    mime_type: object = "image/jpeg",
    data: bytes = JPEG_BYTES,
) -> ImmutableMediaBlob:
    digest = sha256 if sha256 is not None else sha_of(data)
    return ImmutableMediaBlob(
        media_id=media_id, sha256=digest, mime_type=mime_type, data=data  # type: ignore[arg-type]
    )


class DuckAccount:
    """测试自建鸭子账号（shape 错误场景：任意字段可缺/可坏）。"""

    def __init__(
        self,
        *,
        channel: object = Channel.MERCADO_LIBRE,
        status: object = ChannelAccountStatus.ENABLED,
        credential_ref: object = CRED_REF,
    ) -> None:
        self.channel = channel
        self.status = status
        self.credential_ref = credential_ref


class FakeAccountResolver:
    """测试 fake AccountResolver：按 dict 返回账号；可配抛错；记录调用。"""

    def __init__(
        self,
        accounts: dict[str, ChannelAccount] | None = None,
        error: BaseException | None = None,
    ) -> None:
        self._accounts = dict(accounts or {})
        self._error = error
        self.calls: list[str] = []

    def account_for(self, channel_account_key: str) -> ChannelAccount | None:
        self.calls.append(channel_account_key)
        if self._error is not None:
            raise self._error
        return self._accounts.get(channel_account_key)


class FakeBlobSource:
    """测试 fake ImmutableMediaBlobSource：按 (media_id, sha256) 返回 blob。"""

    def __init__(
        self,
        blobs: list[ImmutableMediaBlob] | None = None,
        error: BaseException | None = None,
    ) -> None:
        self._blobs = {(blob.media_id, blob.sha256): blob for blob in (blobs or [])}
        self._error = error
        self.calls: list[tuple[str, str]] = []

    def read(self, *, media_id: str, sha256: str) -> ImmutableMediaBlob | None:
        self.calls.append((media_id, sha256))
        if self._error is not None:
            raise self._error
        return self._blobs.get((media_id, sha256))


class FakePictureClient:
    """测试 fake MeliClient 面：按脚本消费成功 id 或异常；记录每次调用。

    - ``script`` 每项为 ``str``（返回 id）或 ``BaseException`` 实例（抛出）；
      消费完后再调用即 ``AssertionError``（任何自动重试都会暴露为调用数 > 1）。
    """

    def __init__(
        self,
        script: list[object] | None = None,
        default: object = VALID_PICTURE_ID,
    ) -> None:
        self._script = list(script or [])
        self._default = default
        self.calls: list[dict[str, object]] = []

    def upload_picture(
        self, *, data: bytes, mime_type: str, credential_ref: str
    ) -> str:
        self.calls.append(
            {"data": data, "mime_type": mime_type, "credential_ref": credential_ref}
        )
        if self._script:
            item = self._script.pop(0)
            if isinstance(item, BaseException):
                raise item
            return item  # type: ignore[return-value]
        if isinstance(self._default, BaseException):
            raise self._default
        return self._default  # type: ignore[return-value]


class FakeUploaderHarness:
    """把 fake 三依赖与 uploader 一起构造，便于逐项断言。"""

    def __init__(
        self,
        *,
        account: object = None,
        account_error: BaseException | None = None,
        blob: ImmutableMediaBlob | None = None,
        blob_error: BaseException | None = None,
        client_script: list[object] | None = None,
        client_default: object = VALID_PICTURE_ID,
    ) -> None:
        accounts: dict[str, ChannelAccount] = {}
        if account is not None:
            accounts[ACCOUNT_KEY] = account  # type: ignore[assignment]
        self.resolver = FakeAccountResolver(accounts, error=account_error)
        self.source = FakeBlobSource([blob] if blob is not None else [], error=blob_error)
        self.client = FakePictureClient(script=client_script, default=client_default)
        self.uploader = MercadoMediaUploader(
            account_resolver=self.resolver,
            blob_source=self.source,
            client=self.client,
        )


def happy_harness(
    *,
    blob: ImmutableMediaBlob | None = None,
    client_script: list[object] | None = None,
    client_default: object = VALID_PICTURE_ID,
    account: object = None,
) -> FakeUploaderHarness:
    return FakeUploaderHarness(
        account=make_account() if account is None else account,
        blob=blob if blob is not None else make_blob(),
        client_script=client_script,
        client_default=client_default,
    )


def upload(
    harness: FakeUploaderHarness,
    *,
    channel_account_key: str = ACCOUNT_KEY,
    media_id: str = MEDIA_ID,
    sha256: str = JPEG_SHA,
) -> MediaUploadOutcome:
    return harness.uploader.upload(
        channel_account_key=channel_account_key,
        media_id=media_id,
        sha256=sha256,
    )


# ---------------------------------------------------------------------------
# 1. 成功路径：READY + 安全 external picture id + 恰好一次 upload_picture
# ---------------------------------------------------------------------------


class TestUploadSuccess:
    def test_success_returns_ready_with_channel_picture_id(self) -> None:
        harness = happy_harness()
        outcome = upload(harness)
        assert outcome.status is UploadStatus.READY
        assert outcome.external_picture_id == VALID_PICTURE_ID
        assert outcome.failure_kind is None
        # 账号解析/媒体读取/上传各恰好一次
        assert harness.resolver.calls == [ACCOUNT_KEY]
        assert harness.source.calls == [(MEDIA_ID, JPEG_SHA)]
        assert len(harness.client.calls) == 1
        # 上传参数 = blob bytes + 受控 MIME + 账号 credential_ref（token 不经过本层）
        call = harness.client.calls[0]
        assert call["data"] == JPEG_BYTES
        assert call["mime_type"] == "image/jpeg"
        assert call["credential_ref"] == CRED_REF

    @pytest.mark.parametrize(("mime_type", "data", "sha256"), MIME_CASES)
    def test_three_supported_mimes_upload_once(
        self, mime_type: str, data: bytes, sha256: str
    ) -> None:
        harness = happy_harness(blob=make_blob(mime_type=mime_type, data=data))
        outcome = upload(harness, sha256=sha256)
        assert outcome.status is UploadStatus.READY
        assert outcome.external_picture_id == VALID_PICTURE_ID
        assert len(harness.client.calls) == 1
        assert harness.client.calls[0]["mime_type"] == mime_type
        assert harness.client.calls[0]["data"] == data

    def test_success_ignores_unrelated_picture_id_value(self) -> None:
        # external id 只来自渠道返回；与内部 media_id/sha256 完全不同。
        harness = happy_harness()
        outcome = upload(harness)
        assert outcome.external_picture_id == VALID_PICTURE_ID
        assert outcome.external_picture_id != MEDIA_ID
        assert outcome.external_picture_id != JPEG_SHA
        assert "http" not in str(outcome.external_picture_id)

    def test_outcome_repr_and_payload_never_echo_ref_or_secret(self) -> None:
        harness = happy_harness()
        outcome = upload(harness)
        for output in (str(outcome), repr(outcome), str(harness.uploader), repr(harness.uploader)):
            assert CRED_REF not in output
            assert FAKE_TOKEN not in output


# ---------------------------------------------------------------------------
# 2. 本地媒体校验：HTTP 前固定 FAILED（INVALID_MEDIA），零 client 调用
# ---------------------------------------------------------------------------


class TestLocalMediaValidationFailClosed:
    def _assert_invalid_media_zero_http(self, outcome: MediaUploadOutcome, harness: FakeUploaderHarness) -> None:
        assert outcome.status is UploadStatus.FAILED
        assert outcome.failure_kind is UploadFailureKind.INVALID_MEDIA
        assert outcome.external_picture_id is None
        assert harness.client.calls == []  # 任何本地确定性问题都在 HTTP 前返回
        assert harness.resolver.calls == [ACCOUNT_KEY]
        assert len(harness.source.calls) == 1

    def test_blob_missing_returns_failed_invalid_media(self) -> None:
        harness = FakeUploaderHarness(account=make_account())
        outcome = upload(harness)
        self._assert_invalid_media_zero_http(outcome, harness)

    def test_blob_source_not_found_error_returns_failed_invalid_media(self) -> None:
        harness = FakeUploaderHarness(
            account=make_account(),
            blob=make_blob(),
            blob_error=NotFoundError("media blob was not found"),
        )
        outcome = upload(harness)
        self._assert_invalid_media_zero_http(outcome, harness)

    def test_media_id_drift_returns_failed_invalid_media(self) -> None:
        # blob 元数据 media_id 与请求漂移 → 不上传（读面仍按请求 key 命中）。
        harness = happy_harness(blob=None)
        harness.source._blobs[(MEDIA_ID, JPEG_SHA)] = make_blob(media_id="media-other-0002")
        outcome = upload(harness)
        self._assert_invalid_media_zero_http(outcome, harness)

    def test_metadata_sha_drift_returns_failed_invalid_media(self) -> None:
        # blob 元数据 sha256 与请求漂移 → 不上传（读面仍按请求 key 命中）。
        harness = happy_harness(blob=None)
        drifted = make_blob(sha256=sha_of(OTHER_BYTES), data=OTHER_BYTES)
        harness.source._blobs[(MEDIA_ID, JPEG_SHA)] = drifted
        outcome = upload(harness)
        self._assert_invalid_media_zero_http(outcome, harness)

    def test_content_hash_mismatch_after_read_returns_failed_invalid_media(self) -> None:
        # 元数据一致但读后重算内容哈希不一致（内容寻址漂移/损坏）→ 不上传。
        harness = happy_harness(blob=make_blob(sha256=JPEG_SHA, data=OTHER_BYTES))
        outcome = upload(harness)
        self._assert_invalid_media_zero_http(outcome, harness)

    @pytest.mark.parametrize("bad_mime", UNSUPPORTED_MIMES)
    def test_unsupported_mime_returns_failed_invalid_media(self, bad_mime: object) -> None:
        harness = happy_harness(blob=make_blob(mime_type=bad_mime))
        outcome = upload(harness)
        self._assert_invalid_media_zero_http(outcome, harness)

    def test_empty_or_non_bytes_data_returns_failed_invalid_media(self) -> None:
        # 元数据与请求一致（JPEG_SHA），但 data 为空/非 bytes → 本地确定性问题。
        for bad_data in (b"", bytearray(b"\x00\x01"), memoryview(b"x")):
            harness = happy_harness(blob=None)
            harness.source._blobs[(MEDIA_ID, JPEG_SHA)] = make_blob(
                sha256=JPEG_SHA, data=bad_data  # type: ignore[arg-type]
            )
            outcome = upload(harness)
            self._assert_invalid_media_zero_http(outcome, harness)


# ---------------------------------------------------------------------------
# 3. 账号漂移/配置：HTTP 前固定 FAILED（CHANNEL_ERROR）或固定安全异常
# ---------------------------------------------------------------------------


class TestAccountDriftFailClosed:
    def _assert_channel_error_zero_http(self, outcome: MediaUploadOutcome, harness: FakeUploaderHarness) -> None:
        assert outcome.status is UploadStatus.FAILED
        assert outcome.failure_kind is UploadFailureKind.CHANNEL_ERROR
        assert outcome.external_picture_id is None
        assert harness.client.calls == []
        assert harness.source.calls == []  # 账号不合格时不读媒体、不发 HTTP

    def test_account_missing_returns_failed_channel_error(self) -> None:
        harness = FakeUploaderHarness(blob=make_blob())
        outcome = upload(harness)
        self._assert_channel_error_zero_http(outcome, harness)

    def test_account_resolver_not_found_error_returns_failed_channel_error(self) -> None:
        harness = FakeUploaderHarness(
            account=make_account(),
            blob=make_blob(),
            account_error=NotFoundError("channel account was not found"),
        )
        outcome = upload(harness)
        self._assert_channel_error_zero_http(outcome, harness)

    def test_disabled_account_returns_failed_channel_error(self) -> None:
        harness = happy_harness(account=make_account(status=ChannelAccountStatus.DISABLED))
        outcome = upload(harness)
        self._assert_channel_error_zero_http(outcome, harness)

    def test_paris_account_returns_failed_channel_error(self) -> None:
        # 只支持 mercado_libre：非 Mercado 账号本地确定性拒绝，不支持 Paris 假实现。
        harness = happy_harness(account=make_account(channel=Channel.PARIS))
        outcome = upload(harness)
        self._assert_channel_error_zero_http(outcome, harness)

    @pytest.mark.parametrize(
        "bad_account",
        [
            DuckAccount(credential_ref=""),
            DuckAccount(credential_ref=None),
            DuckAccount(status="paused"),
            DuckAccount(channel="unknown_channel"),
        ],
    )
    def test_unusable_account_object_raises_fixed_configuration_error(self, bad_account: object) -> None:
        harness = happy_harness(account=bad_account)
        with pytest.raises(ConfigurationError) as excinfo:
            upload(harness)
        error = excinfo.value
        output = "\n".join((str(error), repr(error)))
        assert "unusable account" in str(error)
        # 不回显 ref / token / 路径 / 账号值 / 内部字段名以外的内容
        assert CRED_REF not in output
        assert FAKE_TOKEN not in output
        assert SECRET_PATH_SENTINEL not in output
        assert harness.client.calls == []
        assert harness.source.calls == []

    def test_duck_account_valid_shape_is_accepted(self) -> None:
        # 鸭子账号只要 shape 正确即可用（真实对象为平台 ChannelAccount）。
        harness = happy_harness(account=DuckAccount())
        outcome = upload(harness)
        assert outcome.status is UploadStatus.READY
        assert outcome.external_picture_id == VALID_PICTURE_ID
        assert len(harness.client.calls) == 1
        assert harness.client.calls[0]["credential_ref"] == CRED_REF


# ---------------------------------------------------------------------------
# 4. 坏 blob 读面 / 请求参数形状（固定安全异常，零副作用）
# ---------------------------------------------------------------------------


class BadBlob:
    def __init__(self) -> None:
        self.media_id = MEDIA_ID
        self.sha256 = JPEG_SHA
        self.data = JPEG_BYTES  # 缺 mime_type 读面


class TestShapeFailClosed:
    def test_unusable_blob_read_result_raises_fixed_configuration_error(self) -> None:
        harness = FakeUploaderHarness(
            account=make_account(),
            blob=None,
        )
        harness.source._blobs[(MEDIA_ID, JPEG_SHA)] = BadBlob()  # type: ignore[attr-defined]
        with pytest.raises(ConfigurationError) as excinfo:
            upload(harness)
        output = "\n".join((str(excinfo.value), repr(excinfo.value)))
        assert "unusable read result" in str(excinfo.value)
        assert MEDIA_ID not in output
        assert harness.client.calls == []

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
            {"sha256": None},
            {"sha256": "not-hex"},
            {"sha256": "ABCDEF" + "0" * 58},
            {"sha256": "a" * 63},
            {"sha256": "a" * 65},
        ],
    )
    def test_invalid_request_arguments_raise_invalid_argument(self, kwargs: dict[str, object]) -> None:
        harness = happy_harness()
        params: dict[str, object] = {
            "channel_account_key": "x",
            "media_id": "y",
            "sha256": JPEG_SHA,
        }
        params.update(kwargs)
        with pytest.raises(InvalidArgumentError) as excinfo:
            harness.uploader.upload(**params)  # type: ignore[arg-type]
        assert excinfo.value.details  # 固定 field/reason
        # 参数形状错误发生在任何账号解析/媒体读取/HTTP 之前
        assert harness.resolver.calls == []
        assert harness.source.calls == []
        assert harness.client.calls == []

    @pytest.mark.parametrize("missing", ["account_resolver", "blob_source", "client"])
    def test_constructor_rejects_missing_faces(self, missing: str) -> None:
        common: dict[str, object] = {
            "account_resolver": FakeAccountResolver(),
            "blob_source": FakeBlobSource(),
            "client": FakePictureClient(),
        }
        kwargs = {name: value for name, value in common.items() if name != missing}
        with pytest.raises(TypeError):
            MercadoMediaUploader(**kwargs)  # type: ignore[arg-type]

    def test_repr_is_fixed_and_safe(self) -> None:
        harness = happy_harness()
        assert repr(harness.uploader) == "MercadoMediaUploader()"
        assert str(harness.uploader) == "MercadoMediaUploader()"


# ---------------------------------------------------------------------------
# 5. 凭证失败 / HTTP 失败归一（真实 marketplace 异常类型；importorskip）
# ---------------------------------------------------------------------------


class TestCredentialAndHttpClassification:
    @pytest.mark.parametrize(
        "failure",
        [
            "provider_missing",
            "provider_error",
            "invalid_token",
        ],
    )
    def test_credential_failure_returns_failed_channel_error_single_call(self, failure: str) -> None:
        pytest.importorskip("mercado_ops.adapters.v2", reason="mercado-ops not installed")
        from mercado_ops.adapters.v2 import CredentialFailure, CredentialFailureReason

        error = CredentialFailure(CredentialFailureReason(failure), "credential unavailable")
        harness = happy_harness(client_script=[error])
        outcome = upload(harness)
        assert outcome.status is UploadStatus.FAILED
        assert outcome.failure_kind is UploadFailureKind.CHANNEL_ERROR
        assert outcome.external_picture_id is None
        assert len(harness.client.calls) == 1  # 单次调用，不自动重试

    def test_credential_failure_never_leaks_ref_token_or_path(self) -> None:
        pytest.importorskip("mercado_ops.adapters.v2", reason="mercado-ops not installed")
        from mercado_ops.adapters.v2 import CredentialFailure, CredentialFailureReason

        error = CredentialFailure(
            CredentialFailureReason.PROVIDER_ERROR,
            f"permission denied reading {SECRET_PATH_SENTINEL} (secret={SECRET_SENTINEL})",
        )
        harness = happy_harness(client_script=[error])
        outcome = upload(harness)
        # outcome 只含固定分类；异常被归一为终态，不外泄底层消息
        assert outcome.failure_kind is UploadFailureKind.CHANNEL_ERROR
        text = "".join((str(outcome), repr(outcome)))
        assert SECRET_SENTINEL not in text
        assert SECRET_PATH_SENTINEL not in text
        assert CRED_REF not in text

    @pytest.mark.parametrize(
        ("status", "expected_kind"),
        [
            (400, UploadFailureKind.REJECTED),
            (404, UploadFailureKind.REJECTED),
            (409, UploadFailureKind.REJECTED),
            (413, UploadFailureKind.REJECTED),
            (415, UploadFailureKind.REJECTED),
            (422, UploadFailureKind.REJECTED),
            (401, UploadFailureKind.CHANNEL_ERROR),
            (403, UploadFailureKind.CHANNEL_ERROR),
            (429, UploadFailureKind.CHANNEL_ERROR),
            (418, UploadFailureKind.CHANNEL_ERROR),
        ],
    )
    def test_http_4xx_returns_failed_single_call(self, status: int, expected_kind: UploadFailureKind) -> None:
        pytest.importorskip("mercado_ops.adapters.v2", reason="mercado-ops not installed")
        from mercado_ops.adapters.v2.transport import HttpFailure

        harness = happy_harness(
            client_script=[HttpFailure(status, b'{"message": "channel rejected"}')],
        )
        outcome = upload(harness)
        assert outcome.status is UploadStatus.FAILED
        assert outcome.failure_kind is expected_kind
        assert outcome.external_picture_id is None
        assert len(harness.client.calls) == 1

    @pytest.mark.parametrize("status", [500, 502, 503])
    def test_http_5xx_returns_unknown_single_call_no_retry(self, status: int) -> None:
        pytest.importorskip("mercado_ops.adapters.v2", reason="mercado-ops not installed")
        from mercado_ops.adapters.v2.transport import HttpFailure

        # 第二个应答只在自动重试时才会被消费：调用数 == 1 证明不重试
        harness = happy_harness(
            client_script=[HttpFailure(status, b'{"message": "boom"}'), VALID_PICTURE_ID],
        )
        outcome = upload(harness)
        assert outcome.status is UploadStatus.UNKNOWN
        assert outcome.external_picture_id is None
        assert outcome.failure_kind is None
        assert len(harness.client.calls) == 1

    @pytest.mark.parametrize(
        "reason",
        ["timeout", "disconnect", "response_lost", "malformed_response"],
    )
    def test_uncertain_transport_returns_unknown_single_call(self, reason: str) -> None:
        pytest.importorskip("mercado_ops.adapters.v2", reason="mercado-ops not installed")
        from mercado_ops.adapters.v2.transport import TransportFailure, TransportFailureReason

        harness = happy_harness(
            client_script=[TransportFailure(TransportFailureReason(reason), "transport lost")],
        )
        outcome = upload(harness)
        assert outcome.status is UploadStatus.UNKNOWN
        assert outcome.external_picture_id is None
        assert outcome.failure_kind is None
        assert len(harness.client.calls) == 1

    def test_unknown_client_exception_propagates_unchanged_single_call(self) -> None:
        # 无法识别为渠道已知失败的异常原样传播（不吞、不误报为 FAILED）。
        harness = happy_harness(client_script=[RuntimeError("uploader-boom-marker")])
        with pytest.raises(RuntimeError, match="uploader-boom-marker"):
            upload(harness)
        assert len(harness.client.calls) == 1

    def test_unknown_source_exception_propagates_unchanged(self) -> None:
        harness = FakeUploaderHarness(
            account=make_account(),
            blob=make_blob(),
            blob_error=ValueError("source-boom-marker"),
        )
        with pytest.raises(ValueError, match="source-boom-marker"):
            upload(harness)
        assert harness.client.calls == []

    def test_unknown_resolver_exception_propagates_unchanged(self) -> None:
        harness = FakeUploaderHarness(
            account=make_account(),
            blob=make_blob(),
            account_error=RuntimeError("resolver-boom-marker"),
        )
        with pytest.raises(RuntimeError, match="resolver-boom-marker"):
            upload(harness)
        assert harness.client.calls == []
        assert harness.source.calls == []


# ---------------------------------------------------------------------------
# 6. 成功响应 id 守卫：不可用/回显内部 id → UNKNOWN，绝不当 external id
# ---------------------------------------------------------------------------


class TestUnusableSuccessResponse:
    @pytest.mark.parametrize(
        "bad_id",
        [
            None,
            123,
            True,
            "",
            "has space",
            "line\nbreak",
            "https://img.example.com/x.jpg",  # public URL 不得当 external picture id
            "http://mlc.test/rojo-1.jpg",
            "x" * 200,  # 超长
            'quote"inject',
            "ctrl\x00char",
        ],
    )
    def test_unusable_channel_id_returns_unknown(self, bad_id: object) -> None:
        harness = happy_harness(client_script=[bad_id])
        outcome = upload(harness)
        assert outcome.status is UploadStatus.UNKNOWN
        assert outcome.external_picture_id is None
        assert outcome.failure_kind is None
        assert len(harness.client.calls) == 1

    def test_echoed_internal_media_id_never_becomes_external_picture_id(self) -> None:
        # client 回显内部 media_id：不得当 external picture id → UNKNOWN。
        harness = happy_harness(client_script=[MEDIA_ID])
        outcome = upload(harness)
        assert outcome.status is UploadStatus.UNKNOWN
        assert outcome.external_picture_id is None
        assert len(harness.client.calls) == 1

    def test_echoed_sha256_never_becomes_external_picture_id(self) -> None:
        harness = happy_harness(client_script=[JPEG_SHA])
        outcome = upload(harness)
        assert outcome.status is UploadStatus.UNKNOWN
        assert outcome.external_picture_id is None
        assert len(harness.client.calls) == 1

    def test_outcome_never_carries_client_body_or_url(self) -> None:
        # 即便 client 返回畸形成功响应，outcome 公开面仍只有固定 token/None。
        harness = happy_harness(client_script=["https://cdn.example/leak.png"])
        outcome = upload(harness)
        assert outcome.status is UploadStatus.UNKNOWN
        text = "".join((str(outcome), repr(outcome)))
        assert "cdn.example" not in text
        assert "leak" not in text


# ---------------------------------------------------------------------------
# 7. 顶层导入零副作用（subprocess 隔离；不拉入渠道包）
# ---------------------------------------------------------------------------


class TestModuleImportSideEffects:
    def test_import_has_no_env_file_network_side_effects(self, tmp_path: Path) -> None:
        code = (
            "import sys\n"
            "from pathlib import Path\n"
            "import commerce_ops.adapters.channel.mercado_media_upload as module\n"
            "assert callable(module.MercadoMediaUploader)\n"
            "# 顶层导入不拉入任何渠道包（真实异常类型在失败分支内延迟导入）\n"
            "assert 'mercado_ops' not in sys.modules\n"
            "assert 'paris_ops' not in sys.modules\n"
            "assert list(Path('.').iterdir()) == []\n"
            "print('MEDIA_UPLOAD_IMPORT_OK')\n"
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
        assert "MEDIA_UPLOAD_IMPORT_OK" in result.stdout
        assert list(tmp_path.iterdir()) == []


# ---------------------------------------------------------------------------
# 8. 真实 MeliClient 集成（fake HTTP；token 惰性单次解析；单次 POST；无重试）
# ---------------------------------------------------------------------------


class TestRealMeliClientIntegration:
    def _real_client(self, transport: object, provider: object) -> object:
        from mercado_ops.adapters.v2.client import MeliClient

        return MeliClient(transport=transport, token_provider=provider)  # type: ignore[arg-type]

    def _real_harness(
        self,
        transport: object,
        provider: object,
        *,
        blob: ImmutableMediaBlob | None = None,
    ) -> FakeUploaderHarness:
        pytest.importorskip("mercado_ops.adapters.v2", reason="mercado-ops not installed")
        from mercado_ops.adapters.v2.transport import FakeHttpTransport  # noqa: F401

        harness = FakeUploaderHarness(
            account=make_account(),
            blob=blob if blob is not None else make_blob(),
        )
        harness.client = self._real_client(transport, provider)  # type: ignore[assignment]
        harness.uploader = MercadoMediaUploader(  # type: ignore[assignment]
            account_resolver=harness.resolver,
            blob_source=harness.source,
            client=harness.client,  # type: ignore[arg-type]
        )
        return harness

    class _TokenProvider:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def token_for(self, credential_ref: str) -> str:
            self.calls.append(credential_ref)
            return FAKE_TOKEN

    def test_real_client_success_returns_ready_and_single_post(self) -> None:
        pytest.importorskip("mercado_ops.adapters.v2", reason="mercado-ops not installed")
        from mercado_ops.adapters.v2.transport import FakeHttpTransport

        transport = FakeHttpTransport(responses=[(200, {}, {"id": VALID_PICTURE_ID})])
        provider = self._TokenProvider()
        harness = self._real_harness(transport, provider)
        outcome = upload(harness)
        assert outcome.status is UploadStatus.READY
        assert outcome.external_picture_id == VALID_PICTURE_ID
        # 单次 POST + token 惰性单次解析（进入 Authorization header，不外泄）
        assert len(transport.calls) == 1
        assert provider.calls == [CRED_REF]
        assert transport.calls[0]["method"] == "POST"
        assert transport.calls[0]["url"].endswith("/pictures/items/upload")
        assert transport.calls[0]["headers"]["authorization"] == f"Bearer {FAKE_TOKEN}"

    def test_real_client_http_4xx_returns_failed_rejected(self) -> None:
        pytest.importorskip("mercado_ops.adapters.v2", reason="mercado-ops not installed")
        from mercado_ops.adapters.v2.transport import FakeHttpTransport

        transport = FakeHttpTransport(
            responses=[
                (400, {}, {"message": "channel rejected"}),
                (200, {}, {"id": VALID_PICTURE_ID}),
            ]
        )
        provider = self._TokenProvider()
        harness = self._real_harness(transport, provider)
        outcome = upload(harness)
        assert outcome.status is UploadStatus.FAILED
        assert outcome.failure_kind is UploadFailureKind.REJECTED
        assert len(transport.calls) == 1  # 第二个应答只在自动重试时被消费
        assert provider.calls == [CRED_REF]

    def test_real_client_http_5xx_returns_unknown_no_retry(self) -> None:
        pytest.importorskip("mercado_ops.adapters.v2", reason="mercado-ops not installed")
        from mercado_ops.adapters.v2.transport import FakeHttpTransport

        transport = FakeHttpTransport(
            responses=[
                (503, {}, {"message": "unavailable"}),
                (200, {}, {"id": VALID_PICTURE_ID}),
            ]
        )
        provider = self._TokenProvider()
        harness = self._real_harness(transport, provider)
        outcome = upload(harness)
        assert outcome.status is UploadStatus.UNKNOWN
        assert len(transport.calls) == 1
        assert provider.calls == [CRED_REF]

    def test_real_client_timeout_returns_unknown_no_retry(self) -> None:
        pytest.importorskip("mercado_ops.adapters.v2", reason="mercado-ops not installed")
        from mercado_ops.adapters.v2.transport import FakeHttpTransport, TransportFailure, TransportFailureReason

        transport = FakeHttpTransport(
            failures=[TransportFailure(TransportFailureReason.TIMEOUT, "timed out")],
            responses=[(200, {}, {"id": VALID_PICTURE_ID})],
        )
        provider = self._TokenProvider()
        harness = self._real_harness(transport, provider)
        outcome = upload(harness)
        assert outcome.status is UploadStatus.UNKNOWN
        assert len(transport.calls) == 1
        assert provider.calls == [CRED_REF]

    def test_real_client_empty_success_body_returns_unknown(self) -> None:
        pytest.importorskip("mercado_ops.adapters.v2", reason="mercado-ops not installed")
        from mercado_ops.adapters.v2.transport import FakeHttpTransport

        transport = FakeHttpTransport(responses=[(200, {}, None)])  # 空正文
        provider = self._TokenProvider()
        harness = self._real_harness(transport, provider)
        outcome = upload(harness)
        assert outcome.status is UploadStatus.UNKNOWN
        assert len(transport.calls) == 1
