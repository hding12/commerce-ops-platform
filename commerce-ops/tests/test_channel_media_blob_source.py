"""S7-01q ``adapters.channel.media_blob_source`` 内容寻址 Blob Source 定向测试。

覆盖（全部为**内存合成** bytes 与 tmp_path 临时数据根；不读取/写入任何正式
data root / workspace / state / secrets / 日志 / 媒体文件 / 环境变量 / 网络）：

- 结构契约：``ContentAddressedMediaBlobSource`` 满足 Mercado/Paris 两个上传模块
  各自声明的 runtime_checkable ``ImmutableMediaBlobSource``（isinstance 为真）；
  返回 ``ContentAddressedMediaBlob`` 字段形状与两模块 ``ImmutableMediaBlob``
  一致（media_id/sha256/mime_type/data，鸭子读面）；真实 ``MercadoMediaUploader``
  与 ``ParisMediaUploader`` 以本 Source 为 ``blob_source`` 端到端上传 → READY、
  单次 client 调用、参数（bytes/受控 MIME/确定性文件名）正确。
- 构造/导入安全：构造只要求窄读面（repository.get / probe.probe，缺面
  TypeError）；``repr`` 固定安全；模块顶层导入面受限（AST 审计：只允许标准库 +
  application.contracts.errors，无 PIL/os/env/网络/渠道包/存储实现）。
- 成功三格式：JPEG/PNG/WEBP 合成 bytes 经真实 Blob 仓库 ``put`` → ``read`` 返回
  相同 media_id == sha256、受控 MIME（jpeg→image/jpeg 等）、原样 bytes；每次 read
  恰好一次 repository.get + probe.probe；重复 read 结果一致（无缓存副作用）。
- 缺失：仓库无该内容返回 None（get 恰好一次、probe 不调用、无异常）。
- 非法参数（任何 Blob IO 前稳定拒绝）：sha256 非 str/大写/长短/空白/非 hex、
  media_id 非 str、``media_id != sha256``（非 hex 媒体身份/大小写变体/其它地址）
  → 固定 field/reason 的 ``InvalidArgumentError``，repository.get 与 probe 均
  零调用。
- 依赖结果/行为异常（fail-closed）：仓库返回非 bytes → 稳定内部错误；实际内容
  哈希与请求地址漂移 → 稳定内部错误（``content_hash_mismatch``，probe 不调用）；
  仓库返回空 bytes 且地址 == 空内容哈希 → 探测器内容级拒绝原样透传；探测器
  返回未知格式（``image_format`` 不可映射）→ ``ValidationFailedError``；
  探测器结果缺 ``image_format``/非 str → 稳定内部错误。
- 依赖错误语义：仓库/探测器抛既有 ``CommerceOpsError`` → **同一实例原样透传**；
  抛未知异常 → fail-closed 稳定 ``CommerceOpsError``（``dependency_failure``，
  ``__cause__`` 保留供内部日志，公开 str/details 不回显异常正文/输入值）。
"""

from __future__ import annotations

import ast
import hashlib
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from commerce_ops.adapters.channel.media_blob_source import (
    ContentAddressedMediaBlob,
    ContentAddressedMediaBlobSource,
)
from commerce_ops.adapters.channel.mercado_media_upload import (
    ImmutableMediaBlobSource as MercadoBlobSourceProtocol,
)
from commerce_ops.adapters.channel.mercado_media_upload import MercadoMediaUploader
from commerce_ops.adapters.channel.paris_media_upload import (
    ImmutableMediaBlobSource as ParisBlobSourceProtocol,
)
from commerce_ops.adapters.channel.paris_media_upload import ParisMediaUploader
from commerce_ops.application.channel.accounts import (
    Channel,
    ChannelAccount,
    ChannelAccountStatus,
)
from commerce_ops.application.channel.media_preparation import UploadStatus
from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ErrorCode,
    InvalidArgumentError,
    NotFoundError,
    ValidationFailedError,
)
from commerce_ops.config import RuntimeConfig
from commerce_ops.infrastructure.files import MediaBlobFileRepository
from commerce_ops.infrastructure.media import PillowGalleryImageProbe
from commerce_ops.infrastructure.paths import DataPaths

_SRC = Path(__file__).resolve().parents[1] / "src"
_SOURCE_PATH = _SRC / "commerce_ops" / "adapters" / "channel" / "media_blob_source.py"

ACCOUNT_KEY_ML = "ml-account-upload-01"
ACCOUNT_KEY_PARIS = "paris-account-upload-01"
CRED_REF = "cred-ref-test-0001"

# 稳定 reason / field（与实现冻结值一致；测试断言公开合同值）。
_REASON_NOT_A_STRING = "not_a_string"
_REASON_INVALID_SHA256 = "invalid_sha256"
_REASON_IDENTITY_MISMATCH = "identity_mismatch"
_REASON_DEPENDENCY_FAILURE = "dependency_failure"
_REASON_INVALID_READ_RESULT = "invalid_read_result"
_REASON_CONTENT_HASH_MISMATCH = "content_hash_mismatch"
_REASON_INVALID_PROBE_RESULT = "invalid_probe_result"
_REASON_UNSUPPORTED_FORMAT = "unsupported_format"


# ---------------------------------------------------------------------------
# 合成媒体 / 假依赖 helpers（全部内存，零真实媒体）
# ---------------------------------------------------------------------------


def sha_of(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _encode(fmt: str, size: tuple[int, int] = (24, 16)) -> bytes:
    """内存合成白名单格式图片 bytes（确定性纯色；与探测器测试同一手法）。"""
    buf = BytesIO()
    Image.new("RGB", size, (30, 60, 200)).save(buf, fmt)
    return buf.getvalue()


_UNSET = object()


class CountingRepository:
    """测试 fake ``MediaBlobRepository.get`` 窄面：可配内容/返回值/抛错；记录调用。"""

    def __init__(
        self,
        *,
        blobs: dict[str, bytes] | None = None,
        result: object = _UNSET,
        error: BaseException | None = None,
    ) -> None:
        self._blobs = dict(blobs or {})
        self._result = result
        self._error = error
        self.calls: list[str] = []

    def get(self, sha256: str) -> bytes | None:
        self.calls.append(sha256)
        if self._error is not None:
            raise self._error
        if self._result is not _UNSET:
            return self._result
        return self._blobs.get(sha256)


class CountingProbe:
    """测试 fake ``GalleryImageProbe.probe`` 窄面：可配事实/抛错；记录调用。"""

    def __init__(
        self,
        *,
        image_format: object = "jpeg",
        facts: object = _UNSET,
        error: BaseException | None = None,
    ) -> None:
        self._image_format = image_format
        self._facts = facts
        self._error = error
        self.calls: list[bytes] = []

    def probe(self, content: bytes) -> object:
        self.calls.append(content)
        if self._error is not None:
            raise self._error
        if self._facts is not _UNSET:
            return self._facts
        return SimpleNamespace(image_format=self._image_format, width=24, height=16)


class RecordingInner:
    """把真实依赖包一层只读计数器（不改变行为）。"""

    def __init__(self, inner: object) -> None:
        self._inner = inner
        self.calls = 0

    def get(self, sha256: str) -> bytes | None:
        self.calls += 1
        return self._inner.get(sha256)

    def probe(self, content: bytes) -> object:
        self.calls += 1
        return self._inner.probe(content)


@pytest.fixture()
def real_repo(tmp_path):
    """tmp_path 上的真实 MediaBlobFileRepository（测试例外范围：仅临时数据根）。"""
    config = RuntimeConfig(
        data_root=str(tmp_path / "data"),
        secrets_root=str(tmp_path / "secrets"),
    )
    paths = DataPaths(config)
    paths.initialize()
    return MediaBlobFileRepository(paths)


def make_account(
    *,
    key: str,
    channel: object,
) -> ChannelAccount:
    return ChannelAccount(
        channel=channel,
        channel_account_key=key,
        display_name="Cuenta de prueba synth",
        status=ChannelAccountStatus.ENABLED,
        credential_ref=CRED_REF,
    )


class DictAccountResolver:
    """按 key 返回账号的 fake AccountResolver（与上传模块测试同一手法）。"""

    def __init__(self, accounts: dict[str, ChannelAccount]) -> None:
        self._accounts = accounts

    def account_for(self, channel_account_key: str) -> ChannelAccount | None:
        return self._accounts.get(channel_account_key)


class RecordingPictureClient:
    """fake Meli ``upload_picture`` 面：记录参数并返回安全占位 picture id。"""

    def __init__(self, picture_id: str) -> None:
        self._picture_id = picture_id
        self.calls: list[tuple[bytes, str, str]] = []

    def upload_picture(self, *, data: bytes, mime_type: str, credential_ref: str) -> str:
        self.calls.append((data, mime_type, credential_ref))
        return self._picture_id


class DuckOkResult:
    """Paris ``ApiResult`` 鸭子成功结果（只承载受控读面，无 raw_body 正文）。"""

    def __init__(self, url: str) -> None:
        self.success = True
        self.status_code = 201
        self.data = url
        self.error = None
        self.errors = None


class RecordingTempMediaClient:
    """fake Paris ``upload_temp_media`` 面：记录参数并返回成功 URL 结果。"""

    def __init__(self, url: str) -> None:
        self._url = url
        self.calls: list[tuple[bytes, str]] = []

    def upload_temp_media(self, image_data: bytes, filename: str = "image.jpg") -> object:
        self.calls.append((image_data, filename))
        return DuckOkResult(self._url)


# ---------------------------------------------------------------------------
# 1. 模块导入面 / 结构契约
# ---------------------------------------------------------------------------


def test_module_import_surface_is_audited() -> None:
    """顶层只允许 stdlib + application.contracts.errors（AST 审计）。

    不导入 Pillow/os/sys/env/网络/渠道包/存储实现/Gallery 应用模块：模块自身
    零 IO、零路径、零环境访问，全部依赖由构造注入。
    """
    tree = ast.parse(_SOURCE_PATH.read_text(encoding="utf-8"))
    # 顶层只允许：stdlib（import 名）与两个纯 stdlib 的 from-import 面（__future__/
    # dataclasses/typing）+ 平台错误合同；无 PIL/os/sys/网络/渠道包/存储实现。
    allowed = {
        "hashlib",
        "re",
        "dataclasses",
        "typing",
        "__future__",
        "commerce_ops.application.contracts.errors",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name in allowed, alias.name
        elif isinstance(node, ast.ImportFrom):
            assert node.module in allowed, node.module


def test_source_conforms_to_both_channel_blob_source_protocols(
    real_repo,
) -> None:
    """ContentAddressedMediaBlobSource 满足两上传模块的 runtime_checkable Port。

    真实依赖装配实例（MediaBlobFileRepository + PillowGalleryImageProbe）即
    isinstance 两协议为真；构造不要求任何 Repository/Revision/Gallery 数据。
    """
    source = ContentAddressedMediaBlobSource(
        repository=real_repo,
        probe=PillowGalleryImageProbe(),
    )
    assert isinstance(source, MercadoBlobSourceProtocol)
    assert isinstance(source, ParisBlobSourceProtocol)
    # 返回对象具备两模块共同消费的四读面（结构匹配；无路径/凭证字段）。
    content = _encode("jpeg")
    digest = sha_of(content)
    real_repo.put(content)
    blob = source.read(media_id=digest, sha256=digest)
    assert isinstance(blob, ContentAddressedMediaBlob)
    assert isinstance(blob.data, bytes)
    for attr in ("media_id", "sha256", "mime_type", "data"):
        assert hasattr(blob, attr)


def test_constructor_requires_narrow_read_faces_and_repr_is_safe() -> None:
    """构造只要求窄读面（repository.get / probe.probe）；repr 固定、零路径泄漏。"""
    with pytest.raises(TypeError):
        ContentAddressedMediaBlobSource(repository=object(), probe=object())
    with pytest.raises(TypeError):
        ContentAddressedMediaBlobSource(repository=CountingRepository(), probe=object())
    with pytest.raises(TypeError):
        ContentAddressedMediaBlobSource(repository=object(), probe=CountingProbe())
    source = ContentAddressedMediaBlobSource(
        repository=CountingRepository(),
        probe=CountingProbe(),
    )
    # 固定 repr：不含内存地址、注入对象 repr 或任何动态值。
    assert repr(source) == "ContentAddressedMediaBlobSource()"
    assert str(source) == "ContentAddressedMediaBlobSource()"


# ---------------------------------------------------------------------------
# 2. 成功路径（三格式，真实 Blob 仓库 + 真实 Pillow 探测器）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("fmt", "expected_mime"),
    [
        ("jpeg", "image/jpeg"),
        ("png", "image/png"),
        ("webp", "image/webp"),
    ],
)
def test_read_success_three_formats(
    real_repo, fmt: str, expected_mime: str
) -> None:
    """JPEG/PNG/WEBP：返回相同 media_id == sha256、受控 MIME 与原样 bytes。"""
    content = _encode(fmt)
    digest = sha_of(content)
    real_repo.put(content)
    repository = RecordingInner(real_repo)
    probe = RecordingInner(PillowGalleryImageProbe())
    source = ContentAddressedMediaBlobSource(repository=repository, probe=probe)

    blob = source.read(media_id=digest, sha256=digest)

    assert blob is not None
    assert blob.media_id == digest
    assert blob.sha256 == digest
    assert blob.mime_type == expected_mime
    assert blob.data == content
    assert sha_of(blob.data) == digest  # 返回 bytes 与内容地址自洽
    assert repository.calls == 1  # 恰好一次 repository.get
    assert probe.calls == 1  # 恰好一次完整解码

    # 重复 read 结果一致（无缓存副作用：每次 read 各一次 get/probe）。
    again = source.read(media_id=digest, sha256=digest)
    assert again == blob
    assert repository.calls == 2
    assert probe.calls == 2


def test_read_does_not_modify_input_bytes(real_repo) -> None:
    """仓库返回的 bytes 原样返回（不复制/不修改/不转换）。"""
    content = _encode("png")
    digest = sha_of(content)
    real_repo.put(content)
    blob = ContentAddressedMediaBlobSource(
        repository=real_repo, probe=PillowGalleryImageProbe()
    ).read(media_id=digest, sha256=digest)
    assert blob is not None
    assert blob.data == content
    # 内容字节确定性可再解码（bytes 未被探测器修改）。
    assert sha_of(blob.data) == digest


# ---------------------------------------------------------------------------
# 3. 缺失 → None
# ---------------------------------------------------------------------------


def test_read_missing_returns_none_with_single_get_no_probe() -> None:
    repository = CountingRepository()
    probe = CountingProbe()
    digest = sha_of(_encode("jpeg"))
    source = ContentAddressedMediaBlobSource(repository=repository, probe=probe)

    assert source.read(media_id=digest, sha256=digest) is None
    assert repository.calls == [digest]
    assert probe.calls == []


def test_read_missing_on_real_repo_returns_none(real_repo) -> None:
    digest = sha_of(b"content-that-was-never-stored")
    source = ContentAddressedMediaBlobSource(
        repository=real_repo, probe=PillowGalleryImageProbe()
    )
    assert source.read(media_id=digest, sha256=digest) is None


# ---------------------------------------------------------------------------
# 4. 非法参数（任何 Blob IO 前稳定拒绝；零 get / 零 probe）
# ---------------------------------------------------------------------------

# 非法 sha256 形状（覆盖大写/长短/空白/非 hex；``0``*64 属合法形状，不在本组）。
_BAD_SHA256_SHAPES: list[tuple[object, str]] = [
    ("A" + "0" * 63, _REASON_INVALID_SHA256),  # 大写
    ("0" * 63, _REASON_INVALID_SHA256),  # 过短
    ("0" * 65, _REASON_INVALID_SHA256),  # 过长
    (" " + "0" * 63, _REASON_INVALID_SHA256),  # 前导空白
    ("0" * 63 + " ", _REASON_INVALID_SHA256),  # 尾随空白
    ("g" + "0" * 63, _REASON_INVALID_SHA256),  # 非 hex 字符
    ("0" * 32 + "-" * 32, _REASON_INVALID_SHA256),  # 非 hex 字符
]


@pytest.mark.parametrize("value", [None, 42, b"\x00" * 64])
def test_read_rejects_non_string_sha256_before_io(value: object) -> None:
    repository = CountingRepository()
    probe = CountingProbe()
    source = ContentAddressedMediaBlobSource(repository=repository, probe=probe)
    with pytest.raises(InvalidArgumentError) as exc_info:
        source.read(media_id="0" * 64, sha256=value)  # type: ignore[arg-type]
    assert exc_info.value.details == {"field": "sha256", "reason": _REASON_NOT_A_STRING}
    assert repository.calls == []
    assert probe.calls == []


@pytest.mark.parametrize(("value", "reason"), _BAD_SHA256_SHAPES)
def test_read_rejects_non_strict_lowercase_sha256_before_io(
    value: object, reason: str
) -> None:
    """严格 64 位小写 sha256：大写/长短/空白/非 hex 一律在 IO 前拒绝。"""
    repository = CountingRepository()
    probe = CountingProbe()
    source = ContentAddressedMediaBlobSource(repository=repository, probe=probe)
    with pytest.raises(InvalidArgumentError) as exc_info:
        source.read(media_id="0" * 64, sha256=value)  # type: ignore[arg-type]
    assert exc_info.value.details == {"field": "sha256", "reason": reason}
    assert repository.calls == []
    assert probe.calls == []


def test_read_rejects_non_string_media_id_before_io() -> None:
    digest = sha_of(_encode("jpeg"))
    repository = CountingRepository()
    source = ContentAddressedMediaBlobSource(repository=repository, probe=CountingProbe())
    with pytest.raises(InvalidArgumentError) as exc_info:
        source.read(media_id=None, sha256=digest)  # type: ignore[arg-type]
    assert exc_info.value.details == {"field": "media_id", "reason": _REASON_NOT_A_STRING}
    assert repository.calls == []


@pytest.mark.parametrize(
    "media_id",
    [
        "media-hero-0001",  # 非 hex 媒体身份（非内容寻址媒体）
        "0" * 63 + "f",  # 大小写变体同 hex 的另一个地址
        "",
        "0" * 64,  # 合法 hex 但 ≠ 请求地址
    ],
)
def test_read_rejects_media_id_not_equal_to_sha256_before_io(media_id: str) -> None:
    digest = sha_of(_encode("png"))
    repository = CountingRepository()
    probe = CountingProbe()
    source = ContentAddressedMediaBlobSource(repository=repository, probe=probe)
    with pytest.raises(InvalidArgumentError) as exc_info:
        source.read(media_id=media_id, sha256=digest)
    assert exc_info.value.details == {
        "field": "media_id",
        "reason": _REASON_IDENTITY_MISMATCH,
    }
    assert repository.calls == []
    assert probe.calls == []


# ---------------------------------------------------------------------------
# 5. 依赖结果/行为异常（fail-closed，不回显正文）
# ---------------------------------------------------------------------------


def test_read_fails_closed_on_non_bytes_repository_result() -> None:
    """仓库返回值违背契约（非 bytes|None）→ 稳定内部错误，probe 不调用。"""
    digest = sha_of(_encode("jpeg"))
    repository = CountingRepository(result="not-bytes")
    probe = CountingProbe()
    source = ContentAddressedMediaBlobSource(repository=repository, probe=probe)
    with pytest.raises(CommerceOpsError) as exc_info:
        source.read(media_id=digest, sha256=digest)
    error = exc_info.value
    assert error.code is ErrorCode.INTERNAL_ERROR
    assert error.details == {"reason": _REASON_INVALID_READ_RESULT}
    assert repository.calls == [digest]
    assert probe.calls == []


def test_read_fails_closed_on_content_hash_drift() -> None:
    """仓库返回 bytes 的内容哈希与请求地址漂移 → 稳定内部错误，probe 不调用。"""
    stored = _encode("png")
    digest = sha_of(b"some-other-address-content")
    assert sha_of(stored) != digest
    repository = CountingRepository(result=stored)
    probe = CountingProbe()
    source = ContentAddressedMediaBlobSource(repository=repository, probe=probe)
    with pytest.raises(CommerceOpsError) as exc_info:
        source.read(media_id=digest, sha256=digest)
    error = exc_info.value
    assert error.code is ErrorCode.INTERNAL_ERROR
    assert error.details == {"reason": _REASON_CONTENT_HASH_MISMATCH}
    assert repository.calls == [digest]
    assert probe.calls == []


def test_read_passes_through_probe_rejection_of_empty_content() -> None:
    """仓库在空内容地址返回 b'' → 探测器既有内容级拒绝原样透传（稳定）。"""
    digest = sha_of(b"")
    repository = CountingRepository(result=b"")
    probe = RecordingInner(PillowGalleryImageProbe())
    source = ContentAddressedMediaBlobSource(repository=repository, probe=probe)
    with pytest.raises(ValidationFailedError) as exc_info:
        source.read(media_id=digest, sha256=digest)
    assert exc_info.value.code is ErrorCode.VALIDATION_FAILED
    assert exc_info.value.details == {
        "field": "content",
        "reason": "empty",
        "fields": [],
    }
    assert repository.calls == [digest]
    assert probe.calls == 1  # RecordingInner.calls 为整数计数


def test_read_empty_content_under_foreign_address_is_hash_drift() -> None:
    """空 bytes 但地址 ≠ 空内容哈希：先判定内容寻址漂移（内部错误）。"""
    digest = sha_of(_encode("jpeg"))
    repository = CountingRepository(result=b"")
    probe = CountingProbe()
    source = ContentAddressedMediaBlobSource(repository=repository, probe=probe)
    with pytest.raises(CommerceOpsError) as exc_info:
        source.read(media_id=digest, sha256=digest)
    assert exc_info.value.details == {"reason": _REASON_CONTENT_HASH_MISMATCH}
    assert probe.calls == []


def test_read_rejects_unmappable_decoded_format() -> None:
    """探测器解码出未知格式（image_format 不可映射）→ fail-closed 稳定错误。"""
    digest = sha_of(_encode("jpeg"))
    repository = CountingRepository(result=_encode("jpeg"))
    probe = CountingProbe(image_format="gif")  # 探测器输出面外的格式码
    source = ContentAddressedMediaBlobSource(repository=repository, probe=probe)
    with pytest.raises(ValidationFailedError) as exc_info:
        source.read(media_id=digest, sha256=digest)
    error = exc_info.value
    assert error.code is ErrorCode.VALIDATION_FAILED
    assert error.details == {
        "field": "image_format",
        "reason": _REASON_UNSUPPORTED_FORMAT,
        "fields": [],
    }
    # 公开输出不回显格式值/内容正文。
    public = error.to_public()
    assert "gif" not in str(public)
    assert "gif" not in str(error)
    assert repository.calls == [digest]
    assert len(probe.calls) == 1


def test_read_rejects_unusable_probe_result() -> None:
    """探测器结果缺 image_format / 值非 str（契约违背）→ 稳定内部错误。"""
    digest = sha_of(_encode("webp"))
    for facts in (SimpleNamespace(), SimpleNamespace(image_format=None),
                  SimpleNamespace(image_format=42)):
        repository = CountingRepository(result=_encode("webp"))
        probe = CountingProbe(facts=facts)
        source = ContentAddressedMediaBlobSource(repository=repository, probe=probe)
        with pytest.raises(CommerceOpsError) as exc_info:
            source.read(media_id=digest, sha256=digest)
        assert exc_info.value.code is ErrorCode.INTERNAL_ERROR
        assert exc_info.value.details == {"reason": _REASON_INVALID_PROBE_RESULT}


# ---------------------------------------------------------------------------
# 6. 依赖错误语义：既有 CommerceOpsError 原样透传 / 未知异常 fail-closed
# ---------------------------------------------------------------------------


def test_repository_commerce_ops_error_passes_through_unchanged() -> None:
    """仓库抛既有 CommerceOpsError（此处 NotFoundError）→ 同一实例原样透传。"""
    digest = sha_of(_encode("jpeg"))
    marker = NotFoundError("media blob not found", details={"reason": "missing"})
    repository = CountingRepository(error=marker)
    source = ContentAddressedMediaBlobSource(repository=repository, probe=CountingProbe())
    with pytest.raises(NotFoundError) as exc_info:
        source.read(media_id=digest, sha256=digest)
    assert exc_info.value is marker


def test_probe_commerce_ops_error_passes_through_unchanged() -> None:
    """探测器抛既有 CommerceOpsError（内容级 ValidationFailedError）→ 同一实例。"""
    digest = sha_of(_encode("jpeg"))
    marker = ValidationFailedError(
        "image content could not be decoded",
        details={"field": "content", "reason": "undecodable"},
    )
    repository = CountingRepository(result=_encode("jpeg"))
    probe = CountingProbe(error=marker)
    source = ContentAddressedMediaBlobSource(repository=repository, probe=probe)
    with pytest.raises(ValidationFailedError) as exc_info:
        source.read(media_id=digest, sha256=digest)
    assert exc_info.value is marker


class _DependencyBoom(Exception):
    """未知依赖异常（携带秘密哨兵正文；公开输出不得回显）。"""


def test_unknown_repository_exception_fails_closed_without_echo() -> None:
    """仓库抛未知异常 → 稳定内部错误；公开输出不回显正文；内部保留 __cause__。"""
    secret = "SEKRET-REPO-VALUE-cafe-0123"
    digest = sha_of(_encode("jpeg"))
    boom = _DependencyBoom(secret)
    repository = CountingRepository(error=boom)
    probe = CountingProbe()
    source = ContentAddressedMediaBlobSource(repository=repository, probe=probe)
    with pytest.raises(CommerceOpsError) as exc_info:
        source.read(media_id=digest, sha256=digest)
    error = exc_info.value
    assert error.code is ErrorCode.INTERNAL_ERROR
    assert error.details == {"reason": _REASON_DEPENDENCY_FAILURE}
    assert error.__cause__ is boom  # 内部因果链（供受控日志）保留
    public = error.to_public()
    assert secret not in str(public)
    assert secret not in str(error)
    assert secret not in repr(error)
    assert repository.calls == [digest]
    assert probe.calls == []


def test_unknown_probe_exception_fails_closed_without_echo() -> None:
    """探测器抛未知异常 → 稳定内部错误；公开输出不回显正文。"""
    secret = "SEKRET-PROBE-VALUE-9f2c"
    digest = sha_of(_encode("png"))
    boom = _DependencyBoom(secret)
    repository = CountingRepository(result=_encode("png"))
    probe = CountingProbe(error=boom)
    source = ContentAddressedMediaBlobSource(repository=repository, probe=probe)
    with pytest.raises(CommerceOpsError) as exc_info:
        source.read(media_id=digest, sha256=digest)
    error = exc_info.value
    assert error.code is ErrorCode.INTERNAL_ERROR
    assert error.details == {"reason": _REASON_DEPENDENCY_FAILURE}
    assert error.__cause__ is boom
    assert secret not in str(error.to_public())
    assert secret not in str(error)
    assert repository.calls == [digest]
    assert len(probe.calls) == 1


# ---------------------------------------------------------------------------
# 7. 端到端：真实上传 Port 以本 Source 为 blob_source 消费（README 验收）
# ---------------------------------------------------------------------------


def _upload_ready_digest(real_repo, fmt: str = "png") -> tuple[str, bytes]:
    content = _encode(fmt)
    digest = sha_of(content)
    real_repo.put(content)
    return digest, content


def _mercado_source(real_repo) -> ContentAddressedMediaBlobSource:
    return ContentAddressedMediaBlobSource(
        repository=real_repo, probe=PillowGalleryImageProbe()
    )


def test_mercado_uploader_consumes_content_addressed_source(real_repo) -> None:
    """MercadoMediaUploader 以本 Source 为 blob_source：READY、单次调用、参数正确。"""
    digest, content = _upload_ready_digest(real_repo, "jpeg")
    resolver = DictAccountResolver(
        {ACCOUNT_KEY_ML: make_account(key=ACCOUNT_KEY_ML, channel=Channel.MERCADO_LIBRE)}
    )
    client = RecordingPictureClient(picture_id="884728-MLC9999999999_1")
    uploader = MercadoMediaUploader(
        account_resolver=resolver,
        blob_source=_mercado_source(real_repo),
        client=client,
    )

    outcome = uploader.upload(
        channel_account_key=ACCOUNT_KEY_ML,
        media_id=digest,
        sha256=digest,
    )

    assert outcome.status is UploadStatus.READY
    assert outcome.external_picture_id == "884728-MLC9999999999_1"
    assert client.calls == [(content, "image/jpeg", CRED_REF)]  # 原样 bytes + 受控 MIME


def test_paris_uploader_consumes_content_addressed_source(real_repo) -> None:
    """ParisMediaUploader 以本 Source 为 blob_source：READY、确定性文件名、单次调用。"""
    digest, content = _upload_ready_digest(real_repo, "png")
    url = "https://cdn.paris.example.net/temp/8f2c0a1b-uploaded.png"
    resolver = DictAccountResolver(
        {ACCOUNT_KEY_PARIS: make_account(key=ACCOUNT_KEY_PARIS, channel=Channel.PARIS)}
    )
    client = RecordingTempMediaClient(url=url)
    uploader = ParisMediaUploader(
        account_resolver=resolver,
        blob_source=_mercado_source(real_repo),
        client=client,
    )

    outcome = uploader.upload(
        channel_account_key=ACCOUNT_KEY_PARIS,
        media_id=digest,
        sha256=digest,
    )

    assert outcome.status is UploadStatus.READY
    assert outcome.external_picture_id == url
    # 内容寻址确定性文件名：<sha256>.png（multipart Content-Type 与 MIME 一致）。
    assert client.calls == [(content, f"{digest}.png")]
