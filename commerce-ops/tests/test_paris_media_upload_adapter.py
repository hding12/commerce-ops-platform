"""Paris ``ChannelMediaUploader`` 真实适配定向测试（S7-01i）。

只使用合成 bytes、fake account/blob/client（响应用 ``ApiResult`` 形状）与测试
自建占位 URL（``*.example.test``）；**不访问真实凭证、媒体或网络**。真实
``PimBffClient`` + fake HTTP 集成用例在渠道包不可导入时自动跳过
（``pytest.importorskip``，与 ``test_mercado_media_upload_adapter`` 惯例一致）。

覆盖（对应任务验收标准）：

- 成功 READY：响应恰好解析出一个绝对 HTTPS URL（裸 str / list[str] /
  ``{"url"}`` / ``{"tempUrl"}`` / ``{"results"}`` 五种形状）→ READY，
  external_picture_id = 返回 URL（含 query 原样保留，供 payload ``src`` 编译）；
  每次 upload 恰好一次 ``upload_temp_media``，参数 = blob bytes + 安全确定性
  文件名 ``<sha256>.<ext>``（与受控 MIME 一一对应）；凭证不透传 client。
- 本地确定性校验在 HTTP 前返回固定 FAILED：账号缺失/停用/非 paris →
  ``CHANNEL_ERROR``；blob 缺失/元数据或内容哈希漂移/非 bytes/空内容/非受控
  MIME → ``INVALID_MEDIA``；全部零 client 调用。不接受路径输入。
- 非 ok 结果分类：明确 4xx（400/404/409/413/415/422 → ``REJECTED``，
  401/403/429 及其余 → ``CHANNEL_ERROR``）；明确 5xx → ``CHANNEL_ERROR``；
  HTTP 200 带结构化业务错误 → 固定 FAILED（body 嵌套 status>=400 按该值走
  4xx/5xx 映射）；状态 0（timeout/断线）→ ``UNKNOWN``；**绝不自动重试**。
- ok 但 0/多个候选或唯一候选不合结构守卫（http、userinfo、fragment、空白/控制
  字符、非 ASCII、超长、无 path 等）→ ``UNKNOWN``，URL 不回显进任何输出。
- 公开 DTO/错误/repr 不泄漏 URL/query 敏感内容、原始响应、路径、凭证或图片
  bytes；client 结果缺读面/坏账号/坏 blob → 固定安全 ``ConfigurationError``；
  未知异常原样传播。
- 顶层导入零 env/文件/网络副作用且不拉入渠道包（subprocess 隔离验证）。
- 真实 ``PimBffClient`` + fake HTTP 集成：READY/4xx→REJECTED/5xx→FAILED/
  status0→UNKNOWN/200-with-body-status、单次 POST、确定性文件名与 multipart
  正文、Authorization/apikey header 正常、无自动重试。
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

paris_http = pytest.importorskip("paris_ops.clients.http", reason="paris-ops not installed")
ApiResult = paris_http.ApiResult

from commerce_ops.adapters.channel.paris_media_upload import (
    ImmutableMediaBlob,
    ParisMediaUploader,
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

ACCOUNT_KEY = "paris-main-account-01"
CRED_REF = "cred-ref-paris-001"
MEDIA_ID = "media-hero-0001"
DISPLAY_NAME = "Cuenta de prueba Paris"

# 测试自建合成图片字节（非真实媒体内容；带可识别魔数便于区分）。
JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"fake-jpeg-body-\x00\x01\x02" * 4
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"fake-png-body-\xfe\xfd" * 4
WEBP_BYTES = b"RIFF\x00\x00\x00\x00WEBP" + b"fake-webp-body-\xaa\xbb" * 4
OTHER_BYTES = b"\xff\xd8\xff\xe0" + b"different-content-\x09" * 4

JPEG_SHA = hashlib.sha256(JPEG_BYTES).hexdigest()
PNG_SHA = hashlib.sha256(PNG_BYTES).hexdigest()
WEBP_SHA = hashlib.sha256(WEBP_BYTES).hexdigest()
OTHER_SHA = hashlib.sha256(OTHER_BYTES).hexdigest()

# 合成占位临时媒体 URL（非真实渠道值；*.example.test 保留域名）。
TEMP_URL = f"https://cdn.example.test/temp/{JPEG_SHA[:16]}.jpg"
TEMP_URL_QUERY = (
    f"https://cdn.example.test/temp/{JPEG_SHA[:16]}.jpg"
    "?X-Amz-Expires=3600&sig=example-signature-value"
)

FAKE_TOKEN = "fake-paris-uploader-bearer-token-0a1b2c3d4e5f"
FAKE_API_KEY = "fake-paris-bff-apikey-9f8e7d"
SECRET_SENTINEL = "uploader-secret-value-7b1e"
SECRET_PATH_SENTINEL = "/srv/secrets/paris/accounts/cred-ref-paris-001/pim"

# 受控 MIME → （合成正文, 内容 sha, 期望确定性文件名）。
MIME_CASES: list[tuple[str, bytes, str, str]] = [
    ("image/jpeg", JPEG_BYTES, JPEG_SHA, f"{JPEG_SHA}.jpg"),
    ("image/png", PNG_BYTES, PNG_SHA, f"{PNG_SHA}.png"),
    ("image/webp", WEBP_BYTES, WEBP_SHA, f"{WEBP_SHA}.webp"),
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
    channel: object = Channel.PARIS,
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


# -- ApiResult 构造 helpers（对齐真实 client 的清洗结果形状） -----------------


def ok_result(
    data: object,
    *,
    status: int = 200,
    error: str | None = None,
) -> ApiResult:
    """整体成功（或 HTTP 200 带业务错误）的 ApiResult。"""
    return ApiResult(
        success=True,
        status_code=status,
        data=data,
        raw_body=json.dumps(data) if data is not None else "",
        error=error,
    )


def fail_result(status: int, data: object = None, error: str | None = None) -> ApiResult:
    """明确失败的 ApiResult（HTTP 失败或传输层 status=0，success=False）。"""
    return ApiResult(
        success=status >= 400,
        status_code=status,
        data=data,
        raw_body=json.dumps(data) if data is not None else "",
        error=error or (f"HTTP {status}" if status else "Connection error"),
    )


class DuckAccount:
    """测试自建鸭子账号（shape 错误场景：任意字段可缺/可坏）。"""

    def __init__(
        self,
        *,
        channel: object = Channel.PARIS,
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


class FakeTempMediaClient:
    """测试 fake BFF upload-temp 面：按脚本消费 ApiResult 或异常；记录调用。

    - ``script`` 每项为 ``ApiResult``（返回）或 ``BaseException`` 实例（抛出）；
      消费完后再调用即 ``AssertionError``（任何自动重试都会暴露为调用数 > 1）。
    - 记录每次调用的关键字参数（image_data/filename），用于断言确定性文件名
      与 bytes 透传、确认凭证/token 绝不经本层透传。
    """

    def __init__(
        self,
        script: list[object] | None = None,
        default: object = None,
    ) -> None:
        self._script = list(script or [])
        self._default = default if default is not None else ok_result([TEMP_URL], status=201)
        self.calls: list[dict[str, object]] = []

    def upload_temp_media(self, image_data: bytes, filename: str = "image.jpg") -> object:
        self.calls.append({"image_data": image_data, "filename": filename})
        if self._script:
            item = self._script.pop(0)
            if isinstance(item, BaseException):
                raise item
            return item
        if isinstance(self._default, BaseException):
            raise self._default
        return self._default


class BadBlob:
    """缺 mime_type 读面的坏 blob（shape 错误场景）。"""

    def __init__(self) -> None:
        self.media_id = MEDIA_ID
        self.sha256 = JPEG_SHA
        self.data = JPEG_BYTES


class BadResult:
    """缺 success/status_code/data 读面的坏结果（shape 错误场景）。"""

    def __init__(self, *, success: object = True, status: object = 200, has_data: bool = True) -> None:
        self.success = success
        self.status_code = status
        if has_data:
            self.data = [TEMP_URL]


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
        client_default: object = None,
    ) -> None:
        accounts: dict[str, ChannelAccount] = {}
        if account is not None:
            accounts[ACCOUNT_KEY] = account  # type: ignore[assignment]
        self.resolver = FakeAccountResolver(accounts, error=account_error)
        self.source = FakeBlobSource([blob] if blob is not None else [], error=blob_error)
        self.client = FakeTempMediaClient(script=client_script, default=client_default)
        self.uploader = ParisMediaUploader(
            account_resolver=self.resolver,
            blob_source=self.source,
            client=self.client,
        )


def happy_harness(
    *,
    blob: ImmutableMediaBlob | None = None,
    client_script: list[object] | None = None,
    client_default: object = None,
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
# 1. 成功路径：READY + HTTPS URL + 恰好一次 upload_temp_media（确定性文件名）
# ---------------------------------------------------------------------------


class TestUploadSuccess:
    def test_success_returns_ready_with_temp_media_url(self) -> None:
        harness = happy_harness(client_default=ok_result([TEMP_URL], status=201))
        outcome = upload(harness)
        assert outcome.status is UploadStatus.READY
        assert outcome.external_picture_id == TEMP_URL
        assert outcome.failure_kind is None
        # 账号解析/媒体读取/上传各恰好一次
        assert harness.resolver.calls == [ACCOUNT_KEY]
        assert harness.source.calls == [(MEDIA_ID, JPEG_SHA)]
        assert len(harness.client.calls) == 1
        # 上传参数 = blob bytes + 安全确定性文件名（凭证/ref 不透传 client）
        call = harness.client.calls[0]
        assert call["image_data"] == JPEG_BYTES
        assert call["filename"] == f"{JPEG_SHA}.jpg"

    @pytest.mark.parametrize(
        ("shape", "expected_url"),
        [
            # 五种可识别形状：裸 str / list[str] / {"url"} / {"tempUrl"} /
            # {"results"} —— 恰好一个候选。
            (TEMP_URL, TEMP_URL),
            ([TEMP_URL], TEMP_URL),
            ({"url": TEMP_URL}, TEMP_URL),
            ({"tempUrl": TEMP_URL}, TEMP_URL),
            ({"results": [TEMP_URL]}, TEMP_URL),
        ],
    )
    def test_ok_response_shapes_yield_ready(
        self, shape: object, expected_url: str
    ) -> None:
        harness = happy_harness(client_default=ok_result(shape, status=201))
        outcome = upload(harness)
        assert outcome.status is UploadStatus.READY
        assert outcome.external_picture_id == expected_url
        assert len(harness.client.calls) == 1

    @pytest.mark.parametrize(("mime_type", "data", "sha256", "filename"), MIME_CASES)
    def test_three_supported_mimes_upload_once_with_deterministic_filename(
        self, mime_type: str, data: bytes, sha256: str, filename: str
    ) -> None:
        harness = happy_harness(
            blob=make_blob(mime_type=mime_type, data=data),
            client_default=ok_result([TEMP_URL], status=201),
        )
        outcome = upload(harness, sha256=sha256)
        assert outcome.status is UploadStatus.READY
        assert outcome.external_picture_id == TEMP_URL
        assert len(harness.client.calls) == 1
        call = harness.client.calls[0]
        assert call["image_data"] == data
        # 文件名内容寻址确定（同 bytes 恒同文件名）且扩展名与 MIME 一一对应
        assert call["filename"] == filename
        assert call["filename"] == f"{sha256}.{filename.rsplit('.', 1)[1]}"

    def test_same_content_always_produces_same_filename(self) -> None:
        # 确定性：同一图片 bytes 两次上传产生同一文件名（可对账/可复用）。
        first = happy_harness()
        second = happy_harness()
        upload(first)
        upload(second)
        assert (
            first.client.calls[0]["filename"]
            == second.client.calls[0]["filename"]
            == f"{JPEG_SHA}.jpg"
        )

    def test_credential_ref_never_reaches_client_call(self) -> None:
        # 账号 credential_ref 只做本地读面校验，绝不进入 client 调用参数。
        harness = happy_harness(client_default=ok_result([TEMP_URL], status=201))
        outcome = upload(harness)
        assert outcome.status is UploadStatus.READY
        call = harness.client.calls[0]
        assert set(call) == {"image_data", "filename"}
        assert CRED_REF not in repr(call)
        assert FAKE_TOKEN not in repr(call)

    def test_readme_url_with_query_is_kept_intact_for_payload_src(self) -> None:
        # 决策（显式）：Paris CDN 临时 URL 可能携带必需 query（timestamp/签名）；
        # READY external_picture_id 原样保留 query，供 payload composer 编译 src。
        harness = happy_harness(client_default=ok_result([TEMP_URL_QUERY], status=201))
        outcome = upload(harness)
        assert outcome.status is UploadStatus.READY
        assert outcome.external_picture_id == TEMP_URL_QUERY
        assert len(harness.client.calls) == 1

    def test_outcome_and_repr_never_echo_ref_token_or_bytes(self) -> None:
        harness = happy_harness(client_default=ok_result([TEMP_URL], status=201))
        outcome = upload(harness)
        for output in (str(outcome), repr(outcome), str(harness.uploader), repr(harness.uploader)):
            assert CRED_REF not in output
            assert FAKE_TOKEN not in output
            assert SECRET_SENTINEL not in output
        # 图片 bytes 绝不出现在任何公开表示。
        assert b"fake-jpeg-body" not in (str(outcome) + repr(outcome)).encode("utf-8")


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
        harness.source._blobs[(MEDIA_ID, JPEG_SHA)] = make_blob(media_id="media-other-0002")  # type: ignore[attr-defined]
        outcome = upload(harness)
        self._assert_invalid_media_zero_http(outcome, harness)

    def test_metadata_sha_drift_returns_failed_invalid_media(self) -> None:
        harness = happy_harness(blob=None)
        drifted = make_blob(sha256=sha_of(OTHER_BYTES), data=OTHER_BYTES)
        harness.source._blobs[(MEDIA_ID, JPEG_SHA)] = drifted  # type: ignore[attr-defined]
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
        for bad_data in (b"", bytearray(b"\x00\x01"), memoryview(b"x")):
            harness = happy_harness(blob=None)
            harness.source._blobs[(MEDIA_ID, JPEG_SHA)] = make_blob(  # type: ignore[attr-defined]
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

    def test_mercado_account_returns_failed_channel_error(self) -> None:
        # 只支持 paris：非 Paris 账号本地确定性拒绝，不支持 Mercado。
        harness = happy_harness(account=make_account(channel=Channel.MERCADO_LIBRE))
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
        # 不回显 ref / token / 路径 / 账号值
        assert CRED_REF not in output
        assert FAKE_TOKEN not in output
        assert SECRET_PATH_SENTINEL not in output
        assert harness.client.calls == []
        assert harness.source.calls == []

    def test_duck_account_valid_shape_is_accepted(self) -> None:
        harness = happy_harness(account=DuckAccount())
        outcome = upload(harness)
        assert outcome.status is UploadStatus.READY
        assert outcome.external_picture_id == TEMP_URL
        assert len(harness.client.calls) == 1


# ---------------------------------------------------------------------------
# 4. 坏 blob/坏结果读面 / 请求参数形状（固定安全异常，零副作用）
# ---------------------------------------------------------------------------


class TestShapeFailClosed:
    def test_unusable_blob_read_result_raises_fixed_configuration_error(self) -> None:
        harness = FakeUploaderHarness(account=make_account(), blob=None)
        harness.source._blobs[(MEDIA_ID, JPEG_SHA)] = BadBlob()  # type: ignore[attr-defined]
        with pytest.raises(ConfigurationError) as excinfo:
            upload(harness)
        output = "\n".join((str(excinfo.value), repr(excinfo.value)))
        assert "unusable read result" in str(excinfo.value)
        assert MEDIA_ID not in output
        assert harness.client.calls == []

    @pytest.mark.parametrize(
        "bad_result",
        [
            BadResult(has_data=False),  # 缺 data 读面
            BadResult(success=None),  # ok/success 非 bool
            BadResult(status="200"),  # status_code 非 int
            BadResult(status=True),  # bool 不算 int
        ],
    )
    def test_unusable_client_result_raises_fixed_configuration_error(self, bad_result: object) -> None:
        harness = happy_harness(client_default=bad_result)  # type: ignore[arg-type]
        with pytest.raises(ConfigurationError) as excinfo:
            upload(harness)
        error = excinfo.value
        output = "\n".join((str(error), repr(error)))
        assert "unusable result" in str(error)
        # 不回显 URL/query/body/token/ref
        assert TEMP_URL not in output
        assert "sig" not in output
        assert CRED_REF not in output
        assert FAKE_TOKEN not in output
        assert len(harness.client.calls) == 1

    def test_ok_result_with_missing_data_face_raises(self) -> None:
        class NoDataResult:
            success = True
            status_code = 200

        harness = happy_harness(client_default=NoDataResult())
        with pytest.raises(ConfigurationError):
            upload(harness)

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
            "client": FakeTempMediaClient(),
        }
        kwargs = {name: value for name, value in common.items() if name != missing}
        with pytest.raises(TypeError):
            ParisMediaUploader(**kwargs)  # type: ignore[arg-type]

    def test_repr_is_fixed_and_safe(self) -> None:
        harness = happy_harness()
        assert repr(harness.uploader) == "ParisMediaUploader()"
        assert str(harness.uploader) == "ParisMediaUploader()"


# ---------------------------------------------------------------------------
# 5. 非 ok 结果归一：4xx/5xx/业务拒绝 → 固定 FAILED；状态 0 → UNKNOWN
# ---------------------------------------------------------------------------


class TestFailureClassification:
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
        harness = happy_harness(client_default=fail_result(status, {"message": "channel rejected"}))
        outcome = upload(harness)
        assert outcome.status is UploadStatus.FAILED
        assert outcome.failure_kind is expected_kind
        assert outcome.external_picture_id is None
        assert len(harness.client.calls) == 1

    @pytest.mark.parametrize("status", [500, 502, 503, 504])
    def test_http_5xx_returns_failed_channel_error_single_call_no_retry(self, status: int) -> None:
        # Paris 契约：明确 5xx → 固定 FAILED（CHANNEL_ERROR）；绝不自动重试。
        harness = happy_harness(
            client_script=[
                fail_result(status, {"message": "boom"}),
                ok_result([TEMP_URL], status=201),  # 只在自动重试时被消费
            ]
        )
        outcome = upload(harness)
        assert outcome.status is UploadStatus.FAILED
        assert outcome.failure_kind is UploadFailureKind.CHANNEL_ERROR
        assert outcome.external_picture_id is None
        assert outcome.failure_kind is not None
        assert len(harness.client.calls) == 1

    def test_connection_loss_status_zero_returns_unknown_single_call(self) -> None:
        # timeout/断线/连接失败（transport 归一为 status 0）→ UNKNOWN，不重试。
        harness = happy_harness(
            client_script=[
                fail_result(0, error=f"Connection error: {SECRET_SENTINEL}"),
                ok_result([TEMP_URL], status=201),
            ]
        )
        outcome = upload(harness)
        assert outcome.status is UploadStatus.UNKNOWN
        assert outcome.external_picture_id is None
        assert outcome.failure_kind is None
        assert len(harness.client.calls) == 1
        # transport 错误文本（即使含敏感值）绝不出现在 outcome 公开面
        text = "".join((str(outcome), repr(outcome)))
        assert SECRET_SENTINEL not in text

    def test_http_200_business_error_returns_failed_channel_error(self) -> None:
        # HTTP 200 带结构化业务错误（success=True + error）→ 确定失败，
        # 不解析错误文本、不猜测内容拒绝 → 固定 CHANNEL_ERROR。
        harness = happy_harness(
            client_default=ok_result({"message": "upload rejected"}, error="upload rejected")
        )
        outcome = upload(harness)
        assert outcome.status is UploadStatus.FAILED
        assert outcome.failure_kind is UploadFailureKind.CHANNEL_ERROR
        assert outcome.external_picture_id is None
        assert len(harness.client.calls) == 1

    @pytest.mark.parametrize(
        ("embedded", "expected_kind"),
        [
            (422, UploadFailureKind.REJECTED),  # body status → 内容拒绝
            (413, UploadFailureKind.REJECTED),
            (400, UploadFailureKind.REJECTED),
            (401, UploadFailureKind.CHANNEL_ERROR),
            (429, UploadFailureKind.CHANNEL_ERROR),
            (503, UploadFailureKind.CHANNEL_ERROR),
        ],
    )
    def test_http_200_with_body_status_uses_embedded_status_mapping(
        self, embedded: int, expected_kind: UploadFailureKind
    ) -> None:
        # Paris「HTTP 200 掩盖业务错误」：body 嵌套 status>=400 按该值映射。
        harness = happy_harness(
            client_default=ok_result({"status": embedded, "message": "business error"}, error="business error")
        )
        outcome = upload(harness)
        assert outcome.status is UploadStatus.FAILED
        assert outcome.failure_kind is expected_kind
        assert len(harness.client.calls) == 1

    def test_failure_outcome_never_echoes_raw_response_or_error_text(self) -> None:
        # 失败文本即使含 URL/query/secret，outcome 公开面也只有固定分类。
        secret_body = f'{{"status": 400, "url": "{TEMP_URL_QUERY}", "token": "{SECRET_SENTINEL}"}}'
        harness = happy_harness(client_default=ok_result(json.loads(secret_body), error=secret_body))
        outcome = upload(harness)
        assert outcome.status is UploadStatus.FAILED
        assert outcome.failure_kind is UploadFailureKind.REJECTED
        text = "".join((str(outcome), repr(outcome)))
        assert TEMP_URL not in text
        assert SECRET_SENTINEL not in text

    def test_unknown_client_exception_propagates_unchanged_single_call(self) -> None:
        # 无法识别为已分类结果的异常原样传播（不吞、不误报为 FAILED/UNKNOWN）。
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
# 6. ok 但响应形状不确定 → UNKNOWN（0/多个候选、候选不合结构守卫；不回显）
# ---------------------------------------------------------------------------


class TestUnusableSuccessResponse:
    @pytest.mark.parametrize(
        "bad_data",
        [
            None,
            {},
            [],
            [TEMP_URL, TEMP_URL],  # 多候选：无法判定哪个属于本次上传
            {"url": TEMP_URL, "tempUrl": TEMP_URL},  # 多候选字段
            {"results": []},
            {"results": "not-a-list"},  # 形状不匹配
            {"url": 123},  # 非 str 值
            [123, "x"],  # 非 str 元素
            {"something_else": TEMP_URL},  # 未知形状
        ],
    )
    def test_ok_without_exactly_one_url_returns_unknown(self, bad_data: object) -> None:
        harness = happy_harness(client_default=ok_result(bad_data, status=201))
        outcome = upload(harness)
        assert outcome.status is UploadStatus.UNKNOWN
        assert outcome.external_picture_id is None
        assert outcome.failure_kind is None
        assert len(harness.client.calls) == 1

    @pytest.mark.parametrize(
        "bad_url",
        [
            "",
            "cdn.example.test/temp/x.jpg",  # 无 scheme
            "http://cdn.example.test/temp/x.jpg",  # 非 HTTPS
            "https://user:pass@cdn.example.test/temp/x.jpg",  # userinfo
            "https://cdn.example.test/temp/x.jpg#fragment",  # fragment
            "https://cdn.example.test",  # 无 path
            "https://cdn.example.test:99999/temp/x.jpg",  # 端口越界
            "https://cdn.example.test:not-a-port/temp/x.jpg",  # 端口非数字
            "https://cdn.example.test/temp/a b.jpg",  # 内部空白
            "https://cdn.example.test/temp/x.jpg\n",  # 控制字符
            "https://cdn.example.test/temp/\u00e9.jpg",  # 非 ASCII
            "https://" + "x" * 2040 + "/" + "y" * 20,  # 超长
            "  https://cdn.example.test/temp/x.jpg",  # 首尾空白
        ],
    )
    def test_ok_with_structurally_unusable_url_returns_unknown(self, bad_url: str) -> None:
        harness = happy_harness(client_default=ok_result(bad_url, status=201))
        outcome = upload(harness)
        assert outcome.status is UploadStatus.UNKNOWN
        assert outcome.external_picture_id is None
        assert outcome.failure_kind is None
        assert len(harness.client.calls) == 1

    def test_ok_with_invalid_query_url_never_echoes_value(self) -> None:
        # 被拒候选（即便携带敏感 query 内容）绝不出现在任何公开输出。
        leaked = "https://cdn.example.test/temp/x.jpg?secret=" + SECRET_SENTINEL
        harness = happy_harness(client_default=ok_result([TEMP_URL, leaked], status=201))
        outcome = upload(harness)
        assert outcome.status is UploadStatus.UNKNOWN
        text = "".join((str(outcome), repr(outcome), str(harness.uploader)))
        assert TEMP_URL not in text
        assert SECRET_SENTINEL not in text
        assert len(harness.client.calls) == 1

    def test_ok_with_explicit_valid_port_returns_ready(self) -> None:
        # 显式合法端口（1..65535）的绝对 HTTPS URL 可用。
        with_port = "https://cdn.example.test:443/temp/x.jpg"
        harness = happy_harness(client_default=ok_result(with_port, status=201))
        outcome = upload(harness)
        assert outcome.status is UploadStatus.READY
        assert outcome.external_picture_id == with_port
        assert len(harness.client.calls) == 1

    def test_http_ok_uppercase_scheme_is_normalized_and_accepted(self) -> None:
        # urlsplit 按 RFC 把 scheme 归一为小写：大写写法的绝对 HTTPS URL 同样是
        # 绝对 HTTPS URL（结构可用 → READY，值原样保留）。
        uppercase_url = "HTTPS://cdn.example.test/t/x.jpg"
        harness = happy_harness(client_default=ok_result(uppercase_url, status=201))
        outcome = upload(harness)
        assert outcome.status is UploadStatus.READY
        assert outcome.external_picture_id == uppercase_url
        assert len(harness.client.calls) == 1

    def test_echoed_internal_media_id_or_sha_never_becomes_external_url(self) -> None:
        # 渠道回显内部 media_id/sha256（非 URL 形状）不得当 external URL。
        for echo in (MEDIA_ID, JPEG_SHA):
            harness = happy_harness(client_default=ok_result(echo, status=201))
            outcome = upload(harness)
            assert outcome.status is UploadStatus.UNKNOWN
            assert outcome.external_picture_id is None
            assert len(harness.client.calls) == 1


# ---------------------------------------------------------------------------
# 7. 顶层导入零副作用（subprocess 隔离；不拉入渠道包）
# ---------------------------------------------------------------------------


class TestModuleImportSideEffects:
    def test_import_has_no_env_file_network_side_effects(self, tmp_path: Path) -> None:
        code = (
            "import sys\n"
            "from pathlib import Path\n"
            "import commerce_ops.adapters.channel.paris_media_upload as module\n"
            "assert callable(module.ParisMediaUploader)\n"
            "# 顶层导入不拉入任何渠道包（client 结果按鸭子读面读取）\n"
            "assert 'paris_ops' not in sys.modules\n"
            "assert 'mercado_ops' not in sys.modules\n"
            "assert list(Path('.').iterdir()) == []\n"
            "print('PARIS_MEDIA_UPLOAD_IMPORT_OK')\n"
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
        assert "PARIS_MEDIA_UPLOAD_IMPORT_OK" in result.stdout
        assert list(tmp_path.iterdir()) == []


# ---------------------------------------------------------------------------
# 8. 真实 PimBffClient 集成（fake HTTP；单次 POST；确定性文件名；无重试）
# ---------------------------------------------------------------------------


class TestRealPimBffClientIntegration:
    @staticmethod
    def _real_client(fake_http: object) -> object:
        pytest.importorskip("paris_ops.clients.pim_bff", reason="paris-ops not installed")
        from paris_ops.clients.pim_bff import PimBffClient

        client = PimBffClient(base_url="https://bff.example.test", api_key=FAKE_API_KEY)
        client.set_token(FAKE_TOKEN)
        client.set_seller_id("seller-0001")
        client._http = fake_http  # type: ignore[assignment]  # 注入 fake transport
        return client

    @staticmethod
    def _real_harness(fake_http: object, *, blob: ImmutableMediaBlob | None = None) -> FakeUploaderHarness:
        harness = FakeUploaderHarness(
            account=make_account(),
            blob=blob if blob is not None else make_blob(),
        )
        harness.client = TestRealPimBffClientIntegration._real_client(fake_http)  # type: ignore[assignment]
        harness.uploader = ParisMediaUploader(  # type: ignore[assignment]
            account_resolver=harness.resolver,
            blob_source=harness.source,
            client=harness.client,  # type: ignore[arg-type]
        )
        return harness

    class _FakeBffHttp:
        """fake HttpClient 面：记录 ``post(path, headers, body)`` 并按脚本应答。"""

        def __init__(self, responses: list[object]) -> None:
            self._responses = list(responses)
            self.calls: list[dict[str, object]] = []

        def post(self, path: str, headers: dict[str, str] | None = None, body: object = None) -> object:
            self.calls.append({"path": path, "headers": headers, "body": body})
            if not self._responses:
                raise AssertionError("no configured response")
            response = self._responses.pop(0)
            if isinstance(response, BaseException):
                raise response
            return response

    def test_real_client_success_returns_ready_single_post(self) -> None:
        fake_http = self._FakeBffHttp([ok_result([TEMP_URL], status=201)])
        harness = self._real_harness(fake_http)
        outcome = upload(harness)
        assert outcome.status is UploadStatus.READY
        assert outcome.external_picture_id == TEMP_URL
        # 单次 POST 到 upload-temp；multipart 正文带确定性文件名 + 原样 bytes。
        assert len(fake_http.calls) == 1
        call = fake_http.calls[0]
        assert call["path"] == "/api/medias/upload-temp"
        headers = call["headers"]
        assert isinstance(headers, dict)
        assert headers["Authorization"] == f"Bearer {FAKE_TOKEN}"
        assert headers["apikey"] == FAKE_API_KEY
        content_type = headers["Content-Type"]
        assert content_type.startswith("multipart/form-data; boundary=")
        body = call["body"]
        assert isinstance(body, bytes)
        assert f"{JPEG_SHA}.jpg".encode("ascii") in body
        assert b'name="file"' in body
        assert JPEG_BYTES in body

    def test_real_client_http_413_returns_failed_rejected_single_post(self) -> None:
        fake_http = self._FakeBffHttp(
            [
                fail_result(413, {"message": "image too large"}),
                ok_result([TEMP_URL], status=201),  # 只在自动重试时被消费
            ]
        )
        harness = self._real_harness(fake_http)
        outcome = upload(harness)
        assert outcome.status is UploadStatus.FAILED
        assert outcome.failure_kind is UploadFailureKind.REJECTED
        assert len(fake_http.calls) == 1

    def test_real_client_http_503_returns_failed_channel_error_single_post(self) -> None:
        fake_http = self._FakeBffHttp(
            [
                fail_result(503, {"message": "unavailable"}),
                ok_result([TEMP_URL], status=201),
            ]
        )
        harness = self._real_harness(fake_http)
        outcome = upload(harness)
        assert outcome.status is UploadStatus.FAILED
        assert outcome.failure_kind is UploadFailureKind.CHANNEL_ERROR
        assert len(fake_http.calls) == 1

    def test_real_client_business_error_with_body_status_returns_failed_rejected(self) -> None:
        # HTTP 200 掩盖业务错误（真实 client 返回 success=True + error）。
        fake_http = self._FakeBffHttp(
            [ok_result({"status": 422, "message": "invalid media"}, error="invalid media")]
        )
        harness = self._real_harness(fake_http)
        outcome = upload(harness)
        assert outcome.status is UploadStatus.FAILED
        assert outcome.failure_kind is UploadFailureKind.REJECTED
        assert len(fake_http.calls) == 1

    def test_real_client_connection_loss_returns_unknown_single_post(self) -> None:
        # transport 层 URLError 会被真实 HttpClient 归一为 status 0 的 ApiResult
        # （fake transport 直接返回该形状结果）。
        from paris_ops.clients.http import ApiResult as _ApiResult

        fake_http = self._FakeBffHttp(
            [
                _ApiResult(success=False, status_code=0, error="Connection error: timed out"),
                ok_result([TEMP_URL], status=201),
            ]
        )
        harness = self._real_harness(fake_http)
        outcome = upload(harness)
        assert outcome.status is UploadStatus.UNKNOWN
        assert len(fake_http.calls) == 1

    def test_real_client_success_shape_unusable_returns_unknown(self) -> None:
        # 2xx 成功但响应形状不确定（两个 URL）→ UNKNOWN，不当作 READY。
        fake_http = self._FakeBffHttp([ok_result([TEMP_URL, TEMP_URL], status=201)])
        harness = self._real_harness(fake_http)
        outcome = upload(harness)
        assert outcome.status is UploadStatus.UNKNOWN
        assert outcome.external_picture_id is None
        assert len(fake_http.calls) == 1

    def test_real_client_missing_token_propagates_fail_closed_zero_http(self) -> None:
        # 本地配置错误（未 set_token）在 HTTP 前以 RuntimeError 抛出并原样传播
        # （不吞、不误报为 FAILED/UNKNOWN）；fake transport 零调用。
        pytest.importorskip("paris_ops.clients.pim_bff", reason="paris-ops not installed")
        from paris_ops.clients.pim_bff import PimBffClient

        fake_http = self._FakeBffHttp([])
        client = PimBffClient(base_url="https://bff.example.test", api_key=FAKE_API_KEY)
        client._http = fake_http  # type: ignore[assignment]
        harness = FakeUploaderHarness(account=make_account(), blob=make_blob())
        harness.client = client  # type: ignore[assignment]
        harness.uploader = ParisMediaUploader(  # type: ignore[assignment]
            account_resolver=harness.resolver,
            blob_source=harness.source,
            client=harness.client,  # type: ignore[arg-type]
        )
        with pytest.raises(RuntimeError):
            upload(harness)
        assert fake_http.calls == []

    def test_real_client_never_leaks_credentials_or_url_in_outcomes(self) -> None:
        fake_http = self._FakeBffHttp([ok_result([TEMP_URL], status=201)])
        harness = self._real_harness(fake_http)
        outcome = upload(harness)
        text = "".join((str(outcome), repr(outcome), str(harness.uploader), repr(harness.uploader)))
        assert FAKE_TOKEN not in text
        assert FAKE_API_KEY not in text
        assert SECRET_PATH_SENTINEL not in text
