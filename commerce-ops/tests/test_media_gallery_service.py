"""S4-02C2 ``application.media.gallery_service`` 定向测试（先写后实现）。

覆盖（全部为合成 bytes / 内存 fake probe / blob / repository / submitter /
product query；零真实 IO；不读取或写入任何正式 data root / workspace / state /
secrets / 日志 / 媒体文件 / 环境变量）：

- 公共导出与 ``GALLERY_REGISTER_OPERATION`` token；模块纯度（AST 导入审计只允许
  标准库 + ``application.contracts`` + ``application.media.assets``；不导入
  product_ingest / Pillow / infrastructure / adapters / web / cli / mutation
  执行器 / hero / detail_service / SQLite / 路径 / 网络库；无 IO/环境/泄漏 token）。
- Port：``GalleryImageProbe`` / ``GalleryWriteGate`` / ``ProductExistenceQuery`` /
  ``GalleryMutationSubmitter`` 均 runtime_checkable；结构 conform 对象过 isinstance；
  服务构造期依赖类型不合一律 ``InvalidArgumentError``（dependency_invalid）。
- ``GalleryImageFacts``：只含稳定 image_format/width/height，构造校验与 repr 脱敏。
- ``GalleryUploadCommand``：不可变；要求 ExecutionContext 与**非空** Idempotency-Key；
  空内容/非法 basename 在构造期（任何 IO 前）稳定拒绝；禁止客户端传 sha/格式/尺寸/
  created_at/内部 asset_id/路径（不存在这些构造参数）；repr 恒为 ``<redacted>``。
- ``GalleryRegistrationRequest``：不携带 created_at / bytes / Path / Repository；
  含 mutation_id/operation/context/product_key/sha256/basename/image_format/
  width/height/byte_size；operation 冻结为 ``media.gallery.register``；
  **独立要求** ``context.idempotency_key`` 非空（直接构造无 key 在提交器前稳定
  ``InvalidArgumentError``/``idempotency_key_missing``）；构造校验与 repr 脱敏。
- ``GalleryRegistrationResult`` / ``GalleryAssetView`` /
  ``GalleryUploadResult`` 构造校验、UTC 规范化与 ``to_public`` 安全投影。
- ``MediaContent``：read 内部结果只承载 bytes；repr 脱敏且**无通用公开 JSON
  序列化**（``as_public`` 拒绝）。
- 上传固定流程：方图/竖图成功且顺序固定（capability → 门禁 → product 存在 →
  probe → 尺寸门槛 → 内容 SHA → ``Blob.put`` 幂等 → 恰一次 submitter），请求载荷
  与 context/字节数/内容 SHA 一致，结果身份核对通过且 ``created_at``/``replayed``
  来自提交器（服务不读时钟、不伪造时间或临时正式 Asset）。
- 门槛：横图 / 799 最小边拒绝（``not_square_or_portrait`` / ``below_min_side``），
  800 边界通过；拒绝发生在任何 Blob / submit IO 之前。
- 错误面：Viewer（缺 product.write / read）与维护只读在**任何读取前**被拒；
  product 缺失 → ``NotFoundError``（零 probe/blob/submit）；probe 失败稳定透传；
  probe 返回类型违约 → ``InvalidStateError``（probe_invalid）；Blob SHA 漂移 /
  返回类型违约 → ``InvalidStateError``（blob_sha_mismatch）且**不提交**；submitter
  类型/身份违约 fail-closed；submitter 错误原样透传且**不删除已落盘 Blob**；
  product query 返回类型违约 fail-closed。
- 查询服务：``list``/``read`` 先查 READ 能力并确认 product 存在；list 逐项核对
  ``product_key`` 归属、排序透传、投影剔除 actor/产品绑定；read 先经 Repository
  验证关联且 ``asset.product_key``/``asset.sha256`` 与请求一致（任一漂移 → 固定
  ``InvalidStateError``/``gallery_repository_invalid`` 且**不探测 Blob**，防跨
  商品内容泄露）、缺 Blob fail-closed、返回 ``MediaContent``；Viewer/缺 product/
  坏参数零存储 IO。
- 错误脱敏：任何动态 basename / product_key / mutation_id / sha / actor / 内容 /
  时间正文不进入公开错误、``str`` 与 ``repr``；结果/请求/视图 ``repr`` 恒为
  ``<redacted>``。

不使用 ``except Exception/pass``、条件 skip 或 monkeypatch 核心不变量。
"""

from __future__ import annotations

import ast
import dataclasses
import datetime as dt
import hashlib
import importlib
import inspect
import sys
from pathlib import Path
from typing import Any

import pytest

from commerce_ops.application.contracts import (
    Capability,
    ErrorCode,
    ExecutionContext,
    InvalidArgumentError,
    InvalidStateError,
    MediaBlobRepository,
    NotFoundError,
    PermissionDeniedError,
    Source,
    ValidationFailedError,
    as_public,
)
from commerce_ops.application.media.assets import (
    GALLERY_ENTRY_ISSUE_MIN_SIDE,
    GALLERY_ENTRY_ISSUE_ORIENTATION,
    ProductGalleryAsset,
    ProductGalleryRepository,
)
from commerce_ops.application.media.gallery_service import (
    GALLERY_REGISTER_OPERATION,
    GalleryAssetView,
    GalleryImageFacts,
    GalleryImageProbe,
    GalleryMutationSubmitter,
    GalleryQueryService,
    GalleryRegistrationRequest,
    GalleryRegistrationResult,
    GalleryUploadCommand,
    GalleryUploadResult,
    GalleryUploadService,
    GalleryWriteGate,
    MediaContent,
    ProductExistenceQuery,
)

_SRC = Path(__file__).resolve().parents[1] / "src"
_MODULE_PATH = _SRC / "commerce_ops" / "application" / "media" / "gallery_service.py"

_KEY = "calzas-rojas"
_MUTATION = "mut-0001"
UTC = dt.timezone.utc
T0 = dt.datetime(2026, 9, 6, 8, 0, 0, tzinfo=UTC)

# 合成上传内容（可重复解码为方图 png 的任意 stub；byte_size = len）。
CONTENT = b"\x89PNG\r\n\x1a\n" + b"gallery-synthetic-square-800x800" * 4
PORTRAIT_CONTENT = b"\x89PNG\r\n\x1a\n" + b"gallery-synthetic-portrait" * 7
LANDSCAPE_CONTENT = b"\x89PNG\r\n\x1a\n" + b"gallery-synthetic-landscape" * 3


def sha_of(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def sha_tag(seed: int) -> str:
    """可排序唯一小写 sha256（seed 0..255 → '00'..'ff' + '0'*62）。"""
    assert 0 <= seed <= 255
    return f"{seed:02x}" + "0" * 62


def asset(
    *,
    product_key: str = _KEY,
    sha256: str = sha_tag(1),
    basename: str = "foto-principal.jpg",
    image_format: str = "jpeg",
    width: int = 1200,
    height: int = 1600,
    byte_size: int = 4096,
    created_by: str = "alice",
    created_at: dt.datetime = T0,
) -> ProductGalleryAsset:
    return ProductGalleryAsset(
        product_key=product_key,
        sha256=sha256,
        basename=basename,
        image_format=image_format,
        width=width,
        height=height,
        byte_size=byte_size,
        created_by=created_by,
        created_at=created_at,
    )


def ctx(
    *,
    actor: str = "alice",
    caps: tuple[Capability, ...] = (Capability.READ, Capability.PRODUCT_WRITE),
    idempotency_key: str = "idem-0001",
    source: Source = Source.WEB,
    request_id: str = "req-0001",
) -> ExecutionContext:
    return ExecutionContext(
        actor=actor,
        source=source,
        capabilities=list(caps),
        request_id=request_id,
        idempotency_key=idempotency_key,
    )


def facts(*, image_format: str = "png", width: int = 800, height: int = 800) -> GalleryImageFacts:
    return GalleryImageFacts(image_format=image_format, width=width, height=height)


def command(
    *,
    context: ExecutionContext | None = None,
    mutation_id: str = _MUTATION,
    product_key: str = _KEY,
    basename: str = "foto-principal.jpg",
    content: bytes = CONTENT,
    **overrides: Any,
) -> GalleryUploadCommand:
    values: dict[str, Any] = dict(overrides)
    values.setdefault("context", context if context is not None else ctx())
    values.setdefault("mutation_id", mutation_id)
    values.setdefault("product_key", product_key)
    values.setdefault("basename", basename)
    values.setdefault("content", content)
    return GalleryUploadCommand(**values)


def registration_result(
    *,
    mutation_id: str = _MUTATION,
    product_key: str = _KEY,
    sha256: str | None = None,
    created_at: dt.datetime = T0,
    replayed: bool = False,
) -> GalleryRegistrationResult:
    return GalleryRegistrationResult(
        mutation_id=mutation_id,
        product_key=product_key,
        sha256=sha256 if sha256 is not None else sha_of(CONTENT),
        created_at=created_at,
        replayed=replayed,
    )


# ---------------------------------------------------------------------------
# 内存 fake（类方法形态，保证 runtime_checkable isinstance 成立）
# ---------------------------------------------------------------------------


_UNSET = object()


class RecordingProbe:
    """GalleryImageProbe 记录 fake；按内容返回 canned 事实或抛错/违约。"""

    def __init__(
        self,
        by_content: dict[bytes, GalleryImageFacts] | None = None,
        default: GalleryImageFacts | None = None,
        *,
        error: Any = None,
        bad_return: Any = None,
    ) -> None:
        self.by_content = dict(by_content or {})
        self.default = default if default is not None else facts()
        self.error = error
        self.bad_return = bad_return
        self.calls: list[bytes] = []

    def probe(self, content: bytes) -> GalleryImageFacts:
        self.calls.append(content)
        if self.error is not None:
            raise self.error
        if self.bad_return is not None:
            return self.bad_return  # type: ignore[return-value]
        return self.by_content.get(content, self.default)


class RecordingExistence:
    """ProductExistenceQuery 记录 fake；present 开关 / 违约返回。"""

    def __init__(self, *, present: bool = True, bad_return: Any = _UNSET) -> None:
        self.present = present
        self.bad_return = bad_return
        self.calls: list[str] = []

    def exists(self, product_key: str) -> bool:
        self.calls.append(product_key)
        if self.bad_return is not _UNSET:
            return self.bad_return  # type: ignore[return-value]
        return self.present


class RecordingGate:
    """GalleryWriteGate 记录 fake；可注入拒绝错误。"""

    def __init__(self) -> None:
        self.calls: list[tuple[ExecutionContext, str]] = []
        self.error: Any = None

    def require_write_allowed(self, context: ExecutionContext, operation: str) -> None:
        self.calls.append((context, operation))
        if self.error is not None:
            raise self.error


class MemoryBlobs:
    """内容寻址媒体 Blob 内存 fake（put/get/contains；幂等，无 delete）。

    默认按内容计算 SHA（与真实实现同一语义）；可注入 ``put_returns`` /
    ``get_returns`` 违约返回值以验证依赖违约 fail-closed。
    """

    def __init__(self) -> None:
        self.blobs: dict[str, bytes] = {}
        self.put_calls: list[bytes] = []
        self.get_calls: list[str] = []
        self.contains_calls: list[str] = []
        self.put_returns: Any = _UNSET
        self.get_returns: Any = _UNSET

    def put(self, blob: bytes) -> str:
        self.put_calls.append(blob)
        if self.put_returns is not _UNSET:
            return self.put_returns  # type: ignore[return-value]
        digest = hashlib.sha256(blob).hexdigest()
        self.blobs[digest] = blob
        return digest

    def get(self, sha256: str) -> bytes | None:
        self.get_calls.append(sha256)
        if self.get_returns is not _UNSET:
            return self.get_returns  # type: ignore[return-value]
        return self.blobs.get(sha256)

    def contains(self, sha256: str) -> bool:
        self.contains_calls.append(sha256)
        return sha256 in self.blobs


class MemoryGalleryRepository:
    """ProductGalleryRepository 内存 fake（get/list/register；幂等重放）。"""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], ProductGalleryAsset] = {}
        self.get_calls: list[tuple[str, str]] = []
        self.list_calls: list[str] = []
        self.register_calls: list[ProductGalleryAsset] = []
        self.list_returns: Any = None
        self.get_returns: Any = None

    def get(self, product_key: str, sha256: str) -> ProductGalleryAsset | None:
        self.get_calls.append((product_key, sha256))
        if self.get_returns is not None:
            return self.get_returns  # type: ignore[return-value]
        return self.rows.get((product_key, sha256))

    def list(self, product_key: str):
        self.list_calls.append(product_key)
        if self.list_returns is not None:
            return self.list_returns
        items = [item for (key, _), item in self.rows.items() if key == product_key]
        return tuple(sorted(items, key=lambda item: (item.created_at, item.sha256)))

    def register(self, asset_obj: ProductGalleryAsset) -> ProductGalleryAsset:
        self.register_calls.append(asset_obj)
        self.rows[(asset_obj.product_key, asset_obj.sha256)] = asset_obj
        return asset_obj


class RecordingSubmitter:
    """GalleryMutationSubmitter 记录 fake；canned 结果 / 违约 / 抛错。"""

    def __init__(self) -> None:
        self.requests: list[GalleryRegistrationRequest] = []
        self.error: Any = None
        self.result: GalleryRegistrationResult | None = None
        self.bad_return: Any = None

    def submit(
        self, request: GalleryRegistrationRequest,
    ) -> GalleryRegistrationResult:
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        if self.bad_return is not None:
            return self.bad_return  # type: ignore[return-value]
        if self.result is not None:
            return self.result
        return registration_result(
            mutation_id=request.mutation_id,
            product_key=request.product_key,
            sha256=request.sha256,
        )


def build_upload_ports(
    *,
    probe: RecordingProbe | None = None,
    existence: RecordingExistence | None = None,
    blobs: MemoryBlobs | None = None,
    submitter: RecordingSubmitter | None = None,
    gate: RecordingGate | None = None,
) -> tuple[GalleryUploadService, dict[str, Any]]:
    """装配上传服务测试 Port；返回 (service, named fakes)。"""
    recorded_probe = probe if probe is not None else RecordingProbe()
    recorded_existence = existence if existence is not None else RecordingExistence()
    recorded_blobs = blobs if blobs is not None else MemoryBlobs()
    recorded_submitter = submitter if submitter is not None else RecordingSubmitter()
    recorded_gate = gate if gate is not None else RecordingGate()
    service = GalleryUploadService(
        image_probe=recorded_probe,
        existence=recorded_existence,
        media_blobs=recorded_blobs,
        submitter=recorded_submitter,
        maintenance_gate=recorded_gate,
    )
    fakes = {
        "probe": recorded_probe,
        "existence": recorded_existence,
        "blobs": recorded_blobs,
        "submitter": recorded_submitter,
        "gate": recorded_gate,
    }
    return service, fakes


def build_query_ports(
    *,
    gallery: MemoryGalleryRepository | None = None,
    blobs: MemoryBlobs | None = None,
    existence: RecordingExistence | None = None,
) -> tuple[GalleryQueryService, dict[str, Any]]:
    """装配查询服务测试 Port；返回 (service, named fakes)。"""
    recorded_gallery = gallery if gallery is not None else MemoryGalleryRepository()
    recorded_blobs = blobs if blobs is not None else MemoryBlobs()
    recorded_existence = existence if existence is not None else RecordingExistence()
    service = GalleryQueryService(
        gallery=recorded_gallery,
        media_blobs=recorded_blobs,
        existence=recorded_existence,
    )
    fakes = {
        "gallery": recorded_gallery,
        "blobs": recorded_blobs,
        "existence": recorded_existence,
    }
    return service, fakes


# ---------------------------------------------------------------------------
# 模块纯度 / 公共面
# ---------------------------------------------------------------------------


def test_public_symbols_and_operation_token() -> None:
    module = importlib.import_module(
        "commerce_ops.application.media.gallery_service")
    for name in (
        "GALLERY_REGISTER_OPERATION",
        "GalleryAssetView",
        "GalleryImageFacts",
        "GalleryImageProbe",
        "GalleryMutationSubmitter",
        "GalleryQueryService",
        "GalleryRegistrationRequest",
        "GalleryRegistrationResult",
        "GalleryUploadCommand",
        "GalleryUploadResult",
        "GalleryUploadService",
        "GalleryWriteGate",
        "MediaContent",
        "ProductExistenceQuery",
    ):
        assert name in module.__all__
        assert getattr(module, name) is not None
    assert GALLERY_REGISTER_OPERATION == "media.gallery.register"


def test_module_imports_only_stdlib_contracts_and_assets() -> None:
    """AST 导入审计：只允许标准库 / application.contracts / media.assets。"""
    tree = ast.parse(_MODULE_PATH.read_text(encoding="utf-8"),
                     filename=str(_MODULE_PATH))
    allowed_prefixes = (
        "commerce_ops.application.contracts",
        "commerce_ops.application.media.assets",
    )
    seen: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                seen.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0:
                is_allowed = (
                    node.module == "__future__"
                    or (node.module is not None
                        and node.module.split(".")[0] in sys.stdlib_module_names)
                    or (node.module is not None
                        and node.module.startswith(allowed_prefixes))
                )
                assert is_allowed, f"import outside stdlib/contracts/assets: {node.module}"
                seen.append(node.module or "")
            else:
                base = "commerce_ops.application.media"
                parts = base.split(".")
                assert node.level <= len(parts)
                root = ".".join(parts[: len(parts) - node.level + 1])
                resolved = f"{root}.{node.module}" if node.module else root
                assert resolved.startswith(allowed_prefixes), (
                    f"import outside allowed Application packages: {resolved}")
                seen.append(resolved)
    assert len(seen) >= 6
    banned = (
        "commerce_ops.adapters",
        "commerce_ops.infrastructure",
        "commerce_ops.web",
        "commerce_ops.cli",
        "commerce_ops.application.system",
        "commerce_ops.application.mutation",
        "commerce_ops.application.intake",
        "commerce_ops.application.product",
        "commerce_ops.application.media.hero",
        "commerce_ops.application.media.repository",
        "commerce_ops.application.media.detail_service",
        "core",
        "product_ingest",
        "sqlite",
        "PIL",
        "requests",
        "urllib",
    )
    assert all(
        not name.startswith(prefix) for name in seen for prefix in banned)


def test_module_source_has_no_io_path_env_or_repr_leak_tokens() -> None:
    tree = ast.parse(_MODULE_PATH.read_text(encoding="utf-8"),
                     filename=str(_MODULE_PATH))
    # hashlib 明确允许（本服务由内容计算 SHA）；其余 IO/路径/环境/网络名禁用。
    banned_names = {
        "os", "sys", "pathlib", "Path", "sqlite3", "subprocess",
        "open", "environ", "getenv", "socket", "http", "urllib", "requests",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            assert node.id not in banned_names, f"banned name used: {node.id}"
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                assert root not in banned_names, f"banned import root: {root}"
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            root = node.module.split(".")[0]
            assert root not in banned_names, f"banned import root: {root}"


def test_ports_are_runtime_checkable_protocols() -> None:
    import typing

    for protocol in (
        GalleryImageProbe,
        GalleryWriteGate,
        ProductExistenceQuery,
        GalleryMutationSubmitter,
    ):
        assert isinstance(protocol, type)
        assert issubclass(protocol, typing.Protocol)
        assert getattr(protocol, "_is_protocol", False)
        assert getattr(protocol, "_is_runtime_protocol", False)


def test_real_shaped_objects_conform_to_ports() -> None:
    assert isinstance(RecordingProbe(), GalleryImageProbe)
    assert isinstance(RecordingGate(), GalleryWriteGate)
    assert isinstance(RecordingExistence(), ProductExistenceQuery)
    assert isinstance(RecordingSubmitter(), GalleryMutationSubmitter)
    assert isinstance(MemoryBlobs(), MediaBlobRepository)
    assert isinstance(MemoryGalleryRepository(), ProductGalleryRepository)


def test_service_constructors_reject_wrong_dependency_types() -> None:
    def build_upload(**kwargs: Any) -> None:
        values: dict[str, Any] = {
            "image_probe": RecordingProbe(),
            "existence": RecordingExistence(),
            "media_blobs": MemoryBlobs(),
            "submitter": RecordingSubmitter(),
            "maintenance_gate": RecordingGate(),
        }
        values.update(kwargs)
        GalleryUploadService(**values)

    def build_query(**kwargs: Any) -> None:
        values: dict[str, Any] = {
            "gallery": MemoryGalleryRepository(),
            "media_blobs": MemoryBlobs(),
            "existence": RecordingExistence(),
        }
        values.update(kwargs)
        GalleryQueryService(**values)

    build_upload()
    build_query()
    with pytest.raises(InvalidArgumentError) as exc:
        build_upload(image_probe=object())  # type: ignore[arg-type]
    assert exc.value.details["reason"] == "dependency_invalid"
    with pytest.raises(InvalidArgumentError) as exc:
        build_upload(existence=None)  # type: ignore[arg-type]
    assert exc.value.details["field"] == "existence"
    with pytest.raises(InvalidArgumentError) as exc:
        build_upload(media_blobs=object())  # type: ignore[arg-type]
    assert exc.value.details["field"] == "media_blobs"
    with pytest.raises(InvalidArgumentError) as exc:
        build_upload(submitter=object())  # type: ignore[arg-type]
    assert exc.value.details["field"] == "submitter"
    with pytest.raises(InvalidArgumentError) as exc:
        build_upload(maintenance_gate=object())  # type: ignore[arg-type]
    assert exc.value.details["field"] == "maintenance_gate"
    with pytest.raises(InvalidArgumentError) as exc:
        build_query(gallery=object())  # type: ignore[arg-type]
    assert exc.value.details["field"] == "gallery"
    with pytest.raises(InvalidArgumentError) as exc:
        build_query(media_blobs=None)  # type: ignore[arg-type]
    assert exc.value.details["field"] == "media_blobs"


# ---------------------------------------------------------------------------
# GalleryImageFacts（probe 输出事实）
# ---------------------------------------------------------------------------


def test_probe_facts_are_frozen_and_validated() -> None:
    item = facts(image_format="png", width=800, height=1600)
    assert item.image_format == "png"
    assert item.width == 800
    assert item.height == 1600
    with pytest.raises(dataclasses.FrozenInstanceError):
        item.width = 900  # type: ignore[misc]
    # 坏值构造一律稳定拒绝（不回显输入）。
    for bad, field in (("JPEG", "image_format"), ("jpeg/png", "image_format"),
                       (0, "width"), (-5, "height"), (True, "width"),
                       (1.5, "height")):
        with pytest.raises(InvalidArgumentError) as exc:
            kwargs = {"image_format": "png", "width": 800, "height": 800}
            kwargs[field] = bad
            GalleryImageFacts(**kwargs)
        assert exc.value.details["field"] == field
    assert "内部" not in repr(item)
    assert repr(item) == "GalleryImageFacts(<redacted>)"


# ---------------------------------------------------------------------------
# GalleryUploadCommand DTO
# ---------------------------------------------------------------------------


def test_command_field_contract_and_redacted_repr() -> None:
    names = [field.name for field in __import__("dataclasses").fields(
        GalleryUploadCommand)]
    assert names == ["context", "mutation_id", "product_key", "basename",
                     "content"]
    # 客户端禁止传 sha/格式/尺寸/created_at/内部 asset_id/路径 → 不存在参数。
    with pytest.raises(TypeError):
        command(sha256=sha_tag(1))  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        command(image_format="png")  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        command(created_at=T0)  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        command(asset_id="a-1")  # type: ignore[call-arg]
    text = repr(command(basename="秘密-内部.jpg", product_key="p-内部",
                        mutation_id="m-内部"))
    assert "GalleryUploadCommand(<redacted>)" == text
    for leaked in ("秘密-内部.jpg", "p-内部", "m-内部", "alice", "idem-0001"):
        assert leaked not in text


def test_command_requires_context_and_idempotency_key_before_any_io() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        GalleryUploadCommand(context=None, mutation_id=_MUTATION,  # type: ignore[arg-type]
                             product_key=_KEY, basename="a.jpg",
                             content=b"x")
    assert exc.value.details["reason"] == "request_invalid"
    no_key = ctx(idempotency_key=None)
    with pytest.raises(InvalidArgumentError) as exc:
        command(context=no_key)
    assert exc.value.details["field"] == "idempotency_key"
    assert exc.value.details["reason"] == "idempotency_key_missing"


def test_command_rejects_empty_content_and_non_bytes() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        command(content=b"")
    assert exc.value.details["field"] == "content"
    assert exc.value.details["reason"] == "empty"
    with pytest.raises(InvalidArgumentError) as exc:
        command(content="texto")  # type: ignore[arg-type]
    assert exc.value.details["field"] == "content"


def test_command_rejects_illegal_basename_before_any_io() -> None:
    for bad in ("dir/foto.jpg", "dir\\foto.jpg", "foto\n.jpg", "", "   ",
                "x" * 256, None, 42):
        with pytest.raises(InvalidArgumentError) as exc:
            command(basename=bad)  # type: ignore[arg-type]
        assert exc.value.details["field"] == "basename"
    # 首尾空白剥离后存储（与素材合同同一规则）。
    assert command(basename="  foto principal.jpg  ").basename == "foto principal.jpg"


def test_command_cleans_identity_tokens() -> None:
    cmd = command(product_key="  calzas-rojas ", mutation_id=" mut-0001 ",
                  basename="a.jpg", content=b"stub")
    assert cmd.product_key == "calzas-rojas"
    assert cmd.mutation_id == "mut-0001"
    with pytest.raises(InvalidArgumentError) as exc:
        command(product_key="")
    assert exc.value.details["reason"] == "empty"
    with pytest.raises(InvalidArgumentError) as exc:
        command(mutation_id="ok\nkey")
    assert exc.value.details["reason"] == "control_characters"


# ---------------------------------------------------------------------------
# GalleryRegistrationRequest / Result / 视图 / MediaContent DTO
# ---------------------------------------------------------------------------


def _registration_request(**overrides: Any) -> GalleryRegistrationRequest:
    values: dict[str, Any] = dict(overrides)
    values.setdefault("mutation_id", _MUTATION)
    values.setdefault("operation", GALLERY_REGISTER_OPERATION)
    values.setdefault("context", ctx())
    values.setdefault("product_key", _KEY)
    values.setdefault("sha256", sha_of(CONTENT))
    values.setdefault("basename", "foto-principal.jpg")
    values.setdefault("image_format", "png")
    values.setdefault("width", 800)
    values.setdefault("height", 800)
    values.setdefault("byte_size", len(CONTENT))
    return GalleryRegistrationRequest(**values)


def test_registration_request_field_contract_and_no_created_at() -> None:
    names = [field.name for field in __import__("dataclasses").fields(
        GalleryRegistrationRequest)]
    assert names == [
        "mutation_id", "operation", "context", "product_key", "sha256",
        "basename", "image_format", "width", "height", "byte_size",
    ]
    # 不携带 created_at / bytes / Path / Repository。
    with pytest.raises(TypeError):
        _registration_request(created_at=T0)  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        _registration_request(content=b"x")  # type: ignore[call-arg]
    text = " ".join(field.type for field in __import__("dataclasses").fields(
        GalleryRegistrationRequest))
    for forbidden in ("bytes", "Path", "Repository", "datetime"):
        assert forbidden not in text, forbidden
    assert repr(_registration_request()) == "GalleryRegistrationRequest(<redacted>)"
    request = _registration_request(product_key="p-内部", basename="秘密.jpg",
                                    mutation_id="m-内部")
    assert "p-内部" not in repr(request)
    assert "秘密.jpg" not in repr(request)


def test_registration_request_validates_every_field() -> None:
    cases = [
        ("operation", "media.gallery.delete", "unsupported_operation"),
        ("operation", None, "invalid_type"),
        ("sha256", "A" + "0" * 63, "invalid_sha256"),
        ("basename", "dir/foto.jpg", "invalid_chars"),
        ("image_format", "JPEG", "invalid_format"),
        ("width", 0, "not_positive"),
        ("height", -1, "not_positive"),
        ("byte_size", 1.5, "invalid_type"),
        ("product_key", "", "empty"),
        ("mutation_id", "ok\nkey", "control_characters"),
    ]
    for field, bad, reason in cases:
        with pytest.raises(InvalidArgumentError) as exc:
            _registration_request(**{field: bad})
        assert exc.value.details == {"field": field, "reason": reason}, field
    with pytest.raises(InvalidArgumentError):
        _registration_request(context=object())  # type: ignore[arg-type]


def test_registration_result_validated_and_public() -> None:
    result = registration_result(replayed=True)
    assert result.created_at == T0
    assert result.replayed is True
    assert repr(result) == "GalleryRegistrationResult(<redacted>)"
    with pytest.raises(InvalidArgumentError) as exc:
        registration_result(created_at=dt.datetime(2026, 9, 6, 8, 0, 0))
    assert exc.value.details["field"] == "created_at"
    with pytest.raises(InvalidArgumentError) as exc:
        registration_result(replayed=1)  # type: ignore[arg-type]
    assert exc.value.details["field"] == "replayed"
    public = result.to_public()
    assert public == {
        "mutation_id": _MUTATION,
        "product_key": _KEY,
        "sha256": sha_of(CONTENT),
        "created_at": "2026-09-06T08:00:00+00:00",
        "replayed": True,
    }


def test_registration_request_requires_idempotency_key_independently() -> None:
    """请求构造独立要求非空 Idempotency-Key（不依赖 GalleryUploadCommand）。"""
    no_key = ctx(idempotency_key=None)
    with pytest.raises(InvalidArgumentError) as exc:
        _registration_request(context=no_key)
    assert exc.value.details == {"field": "idempotency_key",
                                 "reason": "idempotency_key_missing"}
    # 公开错误不回显任何动态值。
    public = str(exc.value.to_public())
    for leaked in (_KEY, _MUTATION, sha_of(CONTENT), "foto-principal.jpg",
                   "alice"):
        assert leaked not in public


def test_upload_service_request_always_carries_the_command_idempotency_key() -> None:
    """服务构造的请求透传命令的幂等键（命令层已保证非空）。"""
    service, fakes = build_upload_ports()
    service.upload(command(context=ctx(idempotency_key="idem-abc-123")))
    request = fakes["submitter"].requests[0]
    assert request.context.idempotency_key == "idem-abc-123"


def test_asset_view_projection_drops_actor_and_to_public() -> None:
    item = asset(created_by="alice-内部", basename="foto-内部.jpg")
    view = GalleryAssetView.from_asset(item)
    assert view.sha256 == item.sha256
    assert view.basename == item.basename
    assert view.image_format == item.image_format
    assert view.width == item.width
    assert view.height == item.height
    assert view.byte_size == item.byte_size
    assert view.created_at == item.created_at
    # 无 actor / 无 Product 绑定 / 无媒体字节。
    assert not hasattr(view, "created_by")
    assert not hasattr(view, "product_key")
    assert not hasattr(view, "content")
    assert repr(view) == "GalleryAssetView(<redacted>)"
    public = view.to_public()
    assert set(public) == {"sha256", "basename", "image_format", "width",
                           "height", "byte_size", "created_at"}
    assert public["created_at"].endswith("+00:00")
    for leaked in ("alice-内部", item.product_key):
        assert leaked not in repr(view)
    assert "alice-内部" not in str(public)


def test_media_content_is_internal_and_not_public_serializable() -> None:
    media = MediaContent(sha256=sha_of(CONTENT), image_format="png",
                         content=CONTENT)
    assert media.content == CONTENT
    assert media.image_format == "png"
    assert repr(media) == "MediaContent(<redacted>)"
    assert "gallery-synthetic" not in repr(media)
    # 无通用公开 JSON 序列化：as_public 对 bytes 拒绝。
    assert not hasattr(media, "to_public")
    with pytest.raises(TypeError):
        as_public(media)
    with pytest.raises(InvalidArgumentError) as exc:
        MediaContent(sha256="x", image_format="png", content=b"")  # type: ignore[arg-type]
    assert exc.value.details["field"] == "sha256"
    with pytest.raises(InvalidArgumentError) as exc:
        MediaContent(sha256=sha_of(CONTENT), image_format="png",
                     content="texto")  # type: ignore[arg-type]
    assert exc.value.details["field"] == "content"


def test_upload_result_validated_and_public() -> None:
    result = GalleryUploadResult(
        mutation_id=_MUTATION,
        product_key=_KEY,
        sha256=sha_of(CONTENT),
        basename="foto-principal.jpg",
        image_format="png",
        width=800,
        height=800,
        byte_size=len(CONTENT),
        created_at=T0,
        replayed=False,
    )
    assert repr(result) == "GalleryUploadResult(<redacted>)"
    public = result.to_public()
    assert set(public) == {"mutation_id", "product_key", "sha256", "basename",
                           "image_format", "width", "height", "byte_size",
                           "created_at", "replayed"}
    assert public["created_at"] == "2026-09-06T08:00:00+00:00"
    # 不含 actor / bytes / 路径 / 异常对象。
    for forbidden in ("alice", "actor", "content"):
        assert forbidden not in public
    with pytest.raises(InvalidArgumentError):
        GalleryUploadResult(  # 类型错误字段 fail-closed
            mutation_id=_MUTATION, product_key=_KEY, sha256=sha_of(CONTENT),
            basename="a.jpg", image_format="png", width=800, height=800,
            byte_size=1, created_at=T0, replayed="no")  # type: ignore[arg-type]
    # 未知字段在构造签名上不存在（客户端不可传内部/派生字段）。
    with pytest.raises(TypeError):
        GalleryUploadResult(
            mutation_id=_MUTATION, product_key=_KEY, sha256=sha_of(CONTENT),
            basename="a.jpg", image_format="png", width=800, height=800,
            byte_size=1, created_at=T0, replayed=False, extra=1)  # type: ignore[call-arg]


# ---------------------------------------------------------------------------
# 上传成功路径（方图 / 竖图；固定顺序；幂等 put；恰一次 submit）
# ---------------------------------------------------------------------------


def test_upload_square_success_full_fixed_flow() -> None:
    service, fakes = build_upload_ports()
    cmd = command(content=CONTENT, basename="  foto principal.jpg  ")
    result = service.upload(cmd)
    expected_sha = sha_of(CONTENT)
    # 结果身份/事实与内容一致；created_at 来自提交器（服务不读时钟）。
    assert result.mutation_id == _MUTATION
    assert result.product_key == _KEY
    assert result.sha256 == expected_sha
    assert result.basename == "foto principal.jpg"
    assert result.image_format == "png"
    assert result.width == 800
    assert result.height == 800
    assert result.byte_size == len(CONTENT)
    assert result.created_at == T0
    assert result.replayed is False
    # 各依赖调用恰一次且顺序固定：exists → probe → put → submit。
    assert fakes["existence"].calls == [_KEY]
    assert fakes["probe"].calls == [CONTENT]
    assert fakes["blobs"].put_calls == [CONTENT]
    assert fakes["blobs"].blobs[expected_sha] == CONTENT
    assert len(fakes["submitter"].requests) == 1
    request = fakes["submitter"].requests[0]
    assert request.mutation_id == _MUTATION
    assert request.operation == GALLERY_REGISTER_OPERATION
    assert request.context is cmd.context
    assert request.product_key == _KEY
    assert request.sha256 == expected_sha
    assert request.basename == "foto principal.jpg"
    assert request.image_format == "png"
    assert request.width == 800
    assert request.height == 800
    assert request.byte_size == len(CONTENT)
    # 请求不携带 created_at（提交器生成）。
    assert not hasattr(request, "created_at")
    assert fakes["gate"].calls == [(cmd.context, GALLERY_REGISTER_OPERATION)]


def test_upload_portrait_success_and_put_before_submit() -> None:
    probe = RecordingProbe(by_content={PORTRAIT_CONTENT: facts(width=800, height=1600)})
    service, fakes = build_upload_ports(probe=probe)
    result = service.upload(command(content=PORTRAIT_CONTENT))
    assert result.width == 800
    assert result.height == 1600
    assert result.sha256 == sha_of(PORTRAIT_CONTENT)
    # Blob.put 确实发生在 submit 之前（内容寻址幂等；登记引用已落盘内容）。
    assert fakes["blobs"].put_calls == [PORTRAIT_CONTENT]
    assert fakes["blobs"].blobs[sha_of(PORTRAIT_CONTENT)] == PORTRAIT_CONTENT
    assert len(fakes["submitter"].requests) == 1


def test_upload_content_addressed_put_is_idempotent() -> None:
    blobs = MemoryBlobs()
    blobs.blobs[sha_of(CONTENT)] = CONTENT  # 同内容已存在
    service, fakes = build_upload_ports(blobs=blobs)
    service.upload(command(content=CONTENT))
    # put 幂等：重复 put 返回相同 SHA，不重复占用，仍只提交一次。
    assert len(fakes["blobs"].put_calls) == 1
    assert fakes["submitter"].requests[0].sha256 == sha_of(CONTENT)
    assert fakes["blobs"].blobs[sha_of(CONTENT)] == CONTENT


def test_upload_replay_passthrough() -> None:
    submitter = RecordingSubmitter()
    later = dt.datetime(2026, 9, 6, 9, 0, 0, tzinfo=UTC)
    submitter.result = registration_result(created_at=later, replayed=True)
    service, fakes = build_upload_ports(submitter=submitter)
    result = service.upload(command(content=CONTENT))
    # 重放标记与首次提交时间原样透传（不因重试/时钟变化生成新请求冲突）。
    assert result.replayed is True
    assert result.created_at == later
    assert len(fakes["submitter"].requests) == 1
    assert fakes["blobs"].put_calls == [CONTENT]


def test_upload_never_fabricates_created_at_or_temp_asset() -> None:
    probe = RecordingProbe(default=facts(width=1000, height=1400))
    submitter = RecordingSubmitter()
    crafted = dt.datetime(2026, 9, 6, 23, 59, 59, tzinfo=UTC)
    submitter.result = registration_result(
        sha256=sha_of(PORTRAIT_CONTENT), created_at=crafted, replayed=False)
    service, _fakes = build_upload_ports(probe=probe, submitter=submitter)
    result = service.upload(command(content=PORTRAIT_CONTENT))
    # created_at 只能来自提交器持久化结果；服务不读时钟、不伪造临时正式 Asset。
    assert result.created_at == crafted


# ---------------------------------------------------------------------------
# 上传门槛（横图 / 799 拒绝；800 通过）—— 零 Blob/submit IO
# ---------------------------------------------------------------------------


def test_upload_rejects_landscape_before_any_blob_or_submit_io() -> None:
    probe = RecordingProbe(by_content={
        LANDSCAPE_CONTENT: facts(width=1200, height=800)})
    service, fakes = build_upload_ports(probe=probe)
    with pytest.raises(ValidationFailedError) as exc:
        service.upload(command(content=LANDSCAPE_CONTENT))
    assert exc.value.public_code == ErrorCode.VALIDATION_FAILED.value
    assert exc.value.details["field"] == "dimensions"
    assert exc.value.details["reason"] == GALLERY_ENTRY_ISSUE_ORIENTATION
    assert fakes["probe"].calls == [LANDSCAPE_CONTENT]
    assert fakes["blobs"].put_calls == []
    assert fakes["submitter"].requests == []


def test_upload_rejects_799_min_side_before_any_blob_or_submit_io() -> None:
    probe = RecordingProbe(by_content={
        PORTRAIT_CONTENT: facts(width=799, height=800)})
    service, fakes = build_upload_ports(probe=probe)
    with pytest.raises(ValidationFailedError) as exc:
        service.upload(command(content=PORTRAIT_CONTENT))
    assert exc.value.details["field"] == "dimensions"
    assert exc.value.details["reason"] == GALLERY_ENTRY_ISSUE_MIN_SIDE
    assert fakes["blobs"].put_calls == []
    assert fakes["submitter"].requests == []


def test_upload_accepts_800_boundary() -> None:
    probe = RecordingProbe(by_content={
        CONTENT: facts(width=800, height=1200)})
    service, fakes = build_upload_ports(probe=probe)
    result = service.upload(command(content=CONTENT))
    assert result.width == 800
    assert result.height == 1200
    assert len(fakes["submitter"].requests) == 1


# ---------------------------------------------------------------------------
# 上传授权 / 门禁（任何 IO 之前）
# ---------------------------------------------------------------------------


def test_upload_viewer_denied_before_any_io() -> None:
    service, fakes = build_upload_ports()
    viewer = ctx(caps=(Capability.READ,))
    with pytest.raises(PermissionDeniedError) as exc:
        service.upload(command(context=viewer))
    assert exc.value.public_code == ErrorCode.FORBIDDEN.value
    assert exc.value.details["reason"] == "product_write_required"
    assert fakes["gate"].calls == []
    assert fakes["existence"].calls == []
    assert fakes["probe"].calls == []
    assert fakes["blobs"].put_calls == []
    assert fakes["submitter"].requests == []


def test_upload_maintenance_read_only_enforced_before_any_io() -> None:
    service, fakes = build_upload_ports()
    assert isinstance(fakes["gate"], RecordingGate)
    fakes["gate"].error = PermissionDeniedError(
        "operation is not allowed while the system is in maintenance "
        "read-only mode",
        details={"reason": "maintenance_read_only"})
    with pytest.raises(PermissionDeniedError) as exc:
        service.upload(command(context=ctx()))
    assert exc.value.details["reason"] == "maintenance_read_only"
    assert fakes["existence"].calls == []
    assert fakes["probe"].calls == []
    assert fakes["blobs"].put_calls == []
    assert fakes["submitter"].requests == []
    # 门禁使用固定 operation token。
    assert fakes["gate"].calls == [(ctx(), GALLERY_REGISTER_OPERATION)]


def test_upload_missing_product_is_not_found_with_zero_media_io() -> None:
    service, fakes = build_upload_ports(
        existence=RecordingExistence(present=False))
    with pytest.raises(NotFoundError) as exc:
        service.upload(command())
    assert exc.value.public_code == ErrorCode.NOT_FOUND.value
    assert exc.value.details == {"field": "product_key",
                                 "reason": "product_missing"}
    assert fakes["probe"].calls == []
    assert fakes["blobs"].put_calls == []
    assert fakes["submitter"].requests == []


def test_upload_product_query_type_breach_fails_closed() -> None:
    service, _fakes = build_upload_ports(
        existence=RecordingExistence(bad_return=None))
    with pytest.raises(InvalidStateError) as exc:
        service.upload(command())
    assert exc.value.details == {"field": "existence",
                                 "reason": "product_query_invalid"}
    service2, fakes2 = build_upload_ports(
        existence=RecordingExistence(bad_return="yes"))
    with pytest.raises(InvalidStateError):
        service2.upload(command())
    assert fakes2["probe"].calls == []


# ---------------------------------------------------------------------------
# probe / Blob 违约
# ---------------------------------------------------------------------------


def test_upload_probe_failure_passes_through_stably() -> None:
    probe_error = ValidationFailedError(
        "the media content is not a decodable image",
        details={"reason": "undecodable"})
    service, fakes = build_upload_ports(
        probe=RecordingProbe(error=probe_error))
    with pytest.raises(ValidationFailedError) as exc:
        service.upload(command())
    assert exc.value.details["reason"] == "undecodable"
    assert fakes["blobs"].put_calls == []
    assert fakes["submitter"].requests == []


def test_upload_probe_wrong_return_type_fails_closed() -> None:
    service, fakes = build_upload_ports(
        probe=RecordingProbe(bad_return="not-facts"))
    with pytest.raises(InvalidStateError) as exc:
        service.upload(command())
    assert exc.value.details == {"field": "image_probe",
                                 "reason": "probe_invalid"}
    assert fakes["blobs"].put_calls == []
    assert fakes["submitter"].requests == []


def test_upload_blob_sha_drift_fails_closed_without_submit() -> None:
    blobs = MemoryBlobs()
    blobs.put_returns = sha_tag(9)  # 与内容计算 SHA 不同
    service, fakes = build_upload_ports(blobs=blobs)
    with pytest.raises(InvalidStateError) as exc:
        service.upload(command(content=CONTENT))
    assert exc.value.details["reason"] == "blob_sha_mismatch"
    assert len(fakes["blobs"].put_calls) == 1
    assert fakes["submitter"].requests == []


def test_upload_blob_put_wrong_return_type_fails_closed() -> None:
    blobs = MemoryBlobs()
    blobs.put_returns = None
    service, fakes = build_upload_ports(blobs=blobs)
    with pytest.raises(InvalidStateError) as exc:
        service.upload(command())
    assert exc.value.details["reason"] == "blob_sha_mismatch"
    assert fakes["submitter"].requests == []


# ---------------------------------------------------------------------------
# submitter 违约 / 透传 / 失败保留 Blob
# ---------------------------------------------------------------------------


def test_upload_submitter_wrong_return_type_fails_closed() -> None:
    submitter = RecordingSubmitter()
    submitter.bad_return = "garbage"
    service, fakes = build_upload_ports(submitter=submitter)
    with pytest.raises(InvalidStateError) as exc:
        service.upload(command())
    assert exc.value.details == {"field": "submitter",
                                 "reason": "submitter_invalid"}
    assert len(fakes["submitter"].requests) == 1


def test_upload_submitter_identity_violation_fails_closed() -> None:
    submitter = RecordingSubmitter()
    submitter.result = registration_result(
        mutation_id="mut-otra", sha256=sha_tag(5))
    service, fakes = build_upload_ports(submitter=submitter)
    with pytest.raises(InvalidStateError) as exc:
        service.upload(command())
    assert exc.value.details["reason"] == "submitter_invalid"
    assert len(fakes["submitter"].requests) == 1


def test_upload_submitter_error_passes_through_and_keeps_blob() -> None:
    conflict = __import__(
        "commerce_ops.application.contracts", fromlist=["ConflictError"]
    ).ConflictError(
        "the gallery registration conflicts with an existing record",
        details={"reason": "conflict_facts"})
    submitter = RecordingSubmitter()
    submitter.error = conflict
    blobs = MemoryBlobs()
    service, fakes = build_upload_ports(submitter=submitter, blobs=blobs)
    with pytest.raises(Exception) as exc_info:
        service.upload(command(content=CONTENT))
    assert exc_info.value is conflict
    # 提交失败允许留下无引用 Blob；服务绝不删除（无 delete 语义）。
    assert fakes["blobs"].put_calls == [CONTENT]
    assert fakes["blobs"].blobs[sha_of(CONTENT)] == CONTENT
    assert len(fakes["submitter"].requests) == 1


# ---------------------------------------------------------------------------
# GalleryQueryService.list
# ---------------------------------------------------------------------------


def _list_assets(*items: ProductGalleryAsset) -> MemoryGalleryRepository:
    repo = MemoryGalleryRepository()
    for item in items:
        repo.register(item)
    return repo


def test_list_requires_read_capability_with_zero_io() -> None:
    service, fakes = build_query_ports()
    viewer = ctx(caps=(Capability.CHANNEL_SYNC,))
    with pytest.raises(PermissionDeniedError) as exc:
        service.list(_KEY, viewer)
    assert exc.value.details["reason"] == "read_required"
    assert fakes["existence"].calls == []
    assert fakes["gallery"].list_calls == []


def test_list_missing_product_is_not_found_with_zero_gallery_io() -> None:
    service, fakes = build_query_ports(
        existence=RecordingExistence(present=False))
    with pytest.raises(NotFoundError) as exc:
        service.list(_KEY, ctx())
    assert exc.value.details == {"field": "product_key",
                                 "reason": "product_missing"}
    assert fakes["gallery"].list_calls == []


def test_list_returns_projection_without_actor_in_repository_order() -> None:
    repo = _list_assets(
        asset(sha256=sha_tag(3), basename="tercera.jpg", created_at=T0),
        asset(sha256=sha_tag(1), basename="primera.jpg",
              created_at=dt.datetime(2026, 9, 6, 7, 0, 0, tzinfo=UTC)),
    )
    service, fakes = build_query_ports(gallery=repo)
    views = service.list(_KEY, ctx())
    # 排序透传存储顺序（本 fake 已按 created_at/sha 排序；服务不得重排）。
    assert [view.sha256 for view in views] == [sha_tag(1), sha_tag(3)]
    first = views[0]
    assert first.basename == "primera.jpg"
    assert first.image_format == "jpeg"
    assert first.width == 1200
    assert first.height == 1600
    assert first.byte_size == 4096
    assert first.created_at == dt.datetime(2026, 9, 6, 7, 0, 0, tzinfo=UTC)
    assert not hasattr(first, "created_by")
    assert fakes["existence"].calls == [_KEY]
    assert fakes["gallery"].list_calls == [_KEY]
    assert fakes["blobs"].get_calls == []


def test_list_empty_product_returns_empty_tuple() -> None:
    service, fakes = build_query_ports()
    assert service.list(_KEY, ctx()) == ()
    assert fakes["gallery"].list_calls == [_KEY]


def test_list_repository_type_breach_fails_closed() -> None:
    repo = MemoryGalleryRepository()
    repo.list_returns = "no-una-lista"
    service, _fakes = build_query_ports(gallery=repo)
    with pytest.raises(InvalidStateError) as exc:
        service.list(_KEY, ctx())
    assert exc.value.details == {"field": "gallery",
                                 "reason": "gallery_repository_invalid"}
    repo2 = MemoryGalleryRepository()
    repo2.list_returns = [object()]
    service2, _fakes = build_query_ports(gallery=repo2)
    with pytest.raises(InvalidStateError) as exc:
        service2.list(_KEY, ctx())
    assert exc.value.details["reason"] == "gallery_repository_invalid"


def test_list_rejects_foreign_product_asset_fails_closed() -> None:
    """list 逐项核对归属：返回其它 product 的素材行 → 固定漂移错误（零 Blob IO）。"""
    repo = MemoryGalleryRepository()
    repo.list_returns = (asset(product_key="otro-producto", sha256=sha_tag(2)),)
    service, fakes = build_query_ports(gallery=repo)
    with pytest.raises(InvalidStateError) as exc:
        service.list(_KEY, ctx())
    assert exc.value.details == {"field": "gallery",
                                 "reason": "gallery_repository_invalid"}
    assert fakes["gallery"].list_calls == [_KEY]
    assert fakes["blobs"].get_calls == []


def test_list_rejects_mixed_foreign_asset_even_when_requested_product_exists() -> None:
    """同一次 list 里混入其它 product 的行也必须整体 fail-closed。"""
    repo = MemoryGalleryRepository()
    repo.list_returns = (
        asset(sha256=sha_tag(1)),
        asset(product_key="otro-producto", sha256=sha_tag(2)),
    )
    service, fakes = build_query_ports(gallery=repo)
    with pytest.raises(InvalidStateError) as exc:
        service.list(_KEY, ctx())
    assert exc.value.details["reason"] == "gallery_repository_invalid"
    assert fakes["blobs"].get_calls == []


def test_list_rejects_bad_product_key_before_any_io() -> None:
    service, fakes = build_query_ports()
    with pytest.raises(InvalidArgumentError):
        service.list("", ctx())
    with pytest.raises(InvalidArgumentError):
        service.list("  \t ", ctx())
    with pytest.raises(InvalidArgumentError):
        service.list("ok\nkey", ctx())
    assert fakes["existence"].calls == []
    assert fakes["gallery"].list_calls == []


def test_list_rejects_non_context_with_zero_io() -> None:
    service, fakes = build_query_ports()
    with pytest.raises(InvalidArgumentError) as exc:
        service.list(_KEY, None)  # type: ignore[arg-type]
    assert exc.value.details["reason"] == "request_invalid"
    assert fakes["existence"].calls == []
    assert fakes["gallery"].list_calls == []


# ---------------------------------------------------------------------------
# GalleryQueryService.read（先关联后 Blob；缺关联不探测；缺 Blob fail-closed）
# ---------------------------------------------------------------------------


def test_read_success_verifies_association_before_blob() -> None:
    blobs = MemoryBlobs()
    stored = asset(sha256=sha_tag(1), image_format="png", width=800, height=800)
    blobs.blobs[sha_tag(1)] = CONTENT
    repo = _list_assets(stored)
    service, fakes = build_query_ports(gallery=repo, blobs=blobs)
    media = service.read(_KEY, sha_tag(1), ctx())
    assert isinstance(media, MediaContent)
    assert media.sha256 == sha_tag(1)
    assert media.image_format == "png"
    assert media.content == CONTENT
    # 顺序：existence → gallery.get（关联）→ blobs.get（媒体）。
    assert fakes["existence"].calls == [_KEY]
    assert fakes["gallery"].get_calls == [(_KEY, sha_tag(1))]
    assert fakes["blobs"].get_calls == [sha_tag(1)]


def test_read_missing_association_never_probes_blob() -> None:
    service, fakes = build_query_ports()
    with pytest.raises(NotFoundError) as exc:
        service.read(_KEY, sha_tag(1), ctx())
    assert exc.value.details == {"field": "sha256",
                                 "reason": "asset_not_found"}
    assert fakes["gallery"].get_calls == [(_KEY, sha_tag(1))]
    assert fakes["blobs"].get_calls == []  # 缺关联不得探测 Blob


def test_read_missing_blob_fails_closed() -> None:
    repo = _list_assets(asset(sha256=sha_tag(1)))
    service, fakes = build_query_ports(gallery=repo)
    with pytest.raises(NotFoundError) as exc:
        service.read(_KEY, sha_tag(1), ctx())
    assert exc.value.details == {"reason": "media_blob_missing"}
    assert fakes["gallery"].get_calls == [(_KEY, sha_tag(1))]
    assert fakes["blobs"].get_calls == [sha_tag(1)]


def test_read_requires_read_capability_with_zero_io() -> None:
    service, fakes = build_query_ports()
    no_read = ctx(actor="bob", caps=(Capability.PRODUCT_WRITE,))
    with pytest.raises(PermissionDeniedError) as exc:
        service.read(_KEY, sha_tag(1), no_read)
    assert exc.value.details["reason"] == "read_required"
    assert fakes["existence"].calls == []
    assert fakes["gallery"].get_calls == []
    assert fakes["blobs"].get_calls == []


def test_thumbnail_requires_read_before_renderer_and_checks_asset_first() -> None:
    class Renderer:
        def __init__(self) -> None:
            self.calls: list[tuple[bytes, str]] = []

        def render(self, content: bytes, *, sha256: str) -> bytes:
            self.calls.append((content, sha256))
            return b"derived-webp"

    source_sha = hashlib.sha256(CONTENT).hexdigest()
    renderer = Renderer()
    blobs = MemoryBlobs()
    blobs.blobs[source_sha] = CONTENT
    repo = _list_assets(asset(sha256=source_sha, image_format="png", width=800, height=800))
    service, fakes = build_query_ports(gallery=repo, blobs=blobs)
    service = GalleryQueryService(
        gallery=fakes["gallery"], media_blobs=fakes["blobs"],
        existence=fakes["existence"], thumbnail_renderer=renderer,
    )
    no_read = ctx(caps=(Capability.PRODUCT_WRITE,))
    with pytest.raises(PermissionDeniedError):
        service.read_thumbnail(_KEY, source_sha, no_read)
    assert renderer.calls == []
    result = service.read_thumbnail(_KEY, source_sha, ctx())
    assert result.image_format == "webp"
    assert result.sha256 == hashlib.sha256(b"derived-webp").hexdigest()
    assert renderer.calls == [(CONTENT, source_sha)]
    assert fakes["gallery"].get_calls == [(_KEY, source_sha)]


@pytest.mark.parametrize("failure", ["product_missing", "asset_missing", "foreign_product", "sha_drift"])
def test_thumbnail_authorization_and_association_failures_never_call_renderer(failure: str) -> None:
    class Renderer:
        def __init__(self) -> None:
            self.calls = 0

        def render(self, content: bytes, *, sha256: str) -> bytes:
            self.calls += 1
            return b"derived"

    source_sha = hashlib.sha256(CONTENT).hexdigest()
    blobs = MemoryBlobs()
    blobs.blobs[source_sha] = CONTENT
    repo = _list_assets(asset(sha256=source_sha))
    existence = RecordingExistence(present=failure != "product_missing")
    if failure == "foreign_product":
        repo.get_returns = asset(product_key="other-product", sha256=source_sha)
    elif failure == "sha_drift":
        repo.get_returns = asset(sha256=sha_tag(99))
    elif failure == "asset_missing":
        repo = MemoryGalleryRepository()
    renderer = Renderer()
    service = GalleryQueryService(
        gallery=repo, media_blobs=blobs, existence=existence,
        thumbnail_renderer=renderer,
    )
    expected = (NotFoundError if failure in {"product_missing", "asset_missing"}
                else InvalidStateError)
    with pytest.raises(expected):
        service.read_thumbnail(_KEY, source_sha, ctx())
    assert renderer.calls == 0


def test_thumbnail_cached_bytes_do_not_bypass_read_revocation() -> None:
    class Renderer:
        def __init__(self) -> None:
            self.calls = 0

        def render(self, content: bytes, *, sha256: str) -> bytes:
            self.calls += 1
            return b"derived"

    source_sha = hashlib.sha256(CONTENT).hexdigest()
    blobs = MemoryBlobs()
    blobs.blobs[source_sha] = CONTENT
    renderer = Renderer()
    service = GalleryQueryService(
        gallery=_list_assets(asset(sha256=source_sha)), media_blobs=blobs,
        existence=RecordingExistence(), thumbnail_renderer=renderer,
    )
    service.read_thumbnail(_KEY, source_sha, ctx())
    with pytest.raises(PermissionDeniedError):
        service.read_thumbnail(_KEY, source_sha, ctx(caps=(Capability.PRODUCT_WRITE,)))
    assert renderer.calls == 1


@pytest.mark.parametrize("bad_result", [None, "not-bytes", b""])
def test_thumbnail_renderer_invalid_result_is_stable(bad_result: object) -> None:
    class Renderer:
        def render(self, content: bytes, *, sha256: str):
            return bad_result

    source_sha = hashlib.sha256(CONTENT).hexdigest()
    blobs = MemoryBlobs()
    blobs.blobs[source_sha] = CONTENT
    service = GalleryQueryService(
        gallery=_list_assets(asset(sha256=source_sha)), media_blobs=blobs,
        existence=RecordingExistence(), thumbnail_renderer=Renderer(),
    )
    with pytest.raises(InvalidStateError) as exc:
        service.read_thumbnail(_KEY, source_sha, ctx())
    assert exc.value.details == {"field": "thumbnail", "reason": "renderer_invalid"}


def test_read_allows_viewer_then_missing_association_is_not_found() -> None:
    # viewer 有 read 能力 → 通过授权与存在性检查；随后缺关联 → NotFound。
    service, fakes = build_query_ports()
    viewer = ctx(caps=(Capability.READ,))
    with pytest.raises(NotFoundError) as exc:
        service.read(_KEY, sha_tag(1), viewer)
    assert exc.value.details["reason"] == "asset_not_found"
    assert fakes["existence"].calls == [_KEY]
    assert fakes["gallery"].get_calls == [(_KEY, sha_tag(1))]
    assert fakes["blobs"].get_calls == []


def test_read_missing_product_with_zero_gallery_io() -> None:
    service, fakes = build_query_ports(
        existence=RecordingExistence(present=False))
    with pytest.raises(NotFoundError) as exc:
        service.read(_KEY, sha_tag(1), ctx())
    assert exc.value.details["reason"] == "product_missing"
    assert fakes["gallery"].get_calls == []
    assert fakes["blobs"].get_calls == []


def test_read_rejects_bad_sha_before_any_io() -> None:
    service, fakes = build_query_ports()
    for bad in ("A" + "0" * 63, "0" * 63, "", "g" * 64):
        with pytest.raises(InvalidArgumentError):
            service.read(_KEY, bad, ctx())
    assert fakes["existence"].calls == []
    assert fakes["gallery"].get_calls == []
    assert fakes["blobs"].get_calls == []


def test_read_blob_wrong_return_type_fails_closed() -> None:
    blobs = MemoryBlobs()
    blobs.get_returns = "no-bytes"
    repo = _list_assets(asset(sha256=sha_tag(1)))
    service, _fakes = build_query_ports(gallery=repo, blobs=blobs)
    with pytest.raises(InvalidStateError) as exc:
        service.read(_KEY, sha_tag(1), ctx())
    assert exc.value.details["reason"] == "media_blob_invalid"


def test_read_repository_type_breach_fails_closed() -> None:
    repo = MemoryGalleryRepository()
    repo.get_returns = "garbage"
    service, fakes = build_query_ports(gallery=repo)
    with pytest.raises(InvalidStateError) as exc:
        service.read(_KEY, sha_tag(1), ctx())
    assert exc.value.details["reason"] == "gallery_repository_invalid"
    assert fakes["blobs"].get_calls == []  # 违约对象不算关联 → 不探测 Blob


def test_read_rejects_foreign_product_asset_without_probing_blob() -> None:
    """read 漂移防护：返回归属其它 product 的素材 → 固定错误且绝不读取 Blob。"""
    repo = MemoryGalleryRepository()
    repo.get_returns = asset(product_key="otro-producto", sha256=sha_tag(1))
    blobs = MemoryBlobs()
    blobs.blobs[sha_tag(1)] = CONTENT  # Blob 存在；若被探测则会命中——必须零探测
    service, fakes = build_query_ports(gallery=repo, blobs=blobs)
    with pytest.raises(InvalidStateError) as exc:
        service.read(_KEY, sha_tag(1), ctx())
    assert exc.value.details == {"field": "gallery",
                                 "reason": "gallery_repository_invalid"}
    assert fakes["gallery"].get_calls == [(_KEY, sha_tag(1))]
    assert fakes["blobs"].get_calls == []


def test_read_rejects_asset_sha_drift_without_probing_blob() -> None:
    """read 漂移防护：返回素材 sha256 与请求不符 → 固定错误且绝不读取 Blob。"""
    repo = MemoryGalleryRepository()
    repo.get_returns = asset(product_key=_KEY, sha256=sha_tag(2))
    blobs = MemoryBlobs()
    blobs.blobs[sha_tag(2)] = CONTENT
    service, fakes = build_query_ports(gallery=repo, blobs=blobs)
    with pytest.raises(InvalidStateError) as exc:
        service.read(_KEY, sha_tag(1), ctx())
    assert exc.value.details == {"field": "gallery",
                                 "reason": "gallery_repository_invalid"}
    assert fakes["gallery"].get_calls == [(_KEY, sha_tag(1))]
    assert fakes["blobs"].get_calls == []


def test_read_repository_storage_error_passes_through() -> None:
    configuration_error = __import__(
        "commerce_ops.application.contracts", fromlist=["ConfigurationError"]
    ).ConfigurationError(
        "a stored gallery record is corrupt",
        details={"reason": "corrupt_stored_record"})

    class RaisingRepo(MemoryGalleryRepository):
        def get(self, product_key: str, sha256: str):
            self.get_calls.append((product_key, sha256))
            raise configuration_error

    service, _fakes = build_query_ports(gallery=RaisingRepo())
    with pytest.raises(Exception) as exc_info:
        service.read(_KEY, sha_tag(1), ctx())
    assert exc_info.value is configuration_error


# ---------------------------------------------------------------------------
# 错误脱敏（动态值永不进入公开错误 / str / repr）
# ---------------------------------------------------------------------------


def test_service_errors_never_echo_dynamic_values() -> None:
    service, fakes = build_upload_ports(
        existence=RecordingExistence(present=False))
    secret_key = "calzas-秘密-内部"
    secret_mutation = "mut-内部-0001"
    with pytest.raises(NotFoundError) as exc:
        service.upload(command(product_key=secret_key, mutation_id=secret_mutation))
    public = str(exc.value.to_public())
    for leaked in (secret_key, secret_mutation):
        assert leaked not in public
    assert fakes["probe"].calls == []

    # 横图拒绝不回显任何输入。
    probe = RecordingProbe(by_content={
        LANDSCAPE_CONTENT: facts(width=2000, height=1500)})
    service2, _fakes = build_upload_ports(probe=probe)
    with pytest.raises(ValidationFailedError) as exc:
        service2.upload(command(product_key=secret_key, basename="秘密.jpg",
                                content=LANDSCAPE_CONTENT))
    public = str(exc.value.to_public())
    for leaked in (secret_key, "秘密.jpg", "2000", "1500"):
        assert leaked not in public


def test_query_errors_never_echo_dynamic_values() -> None:
    service, _fakes = build_query_ports(
        existence=RecordingExistence(present=False))
    secret_key = "producto-secreto-内部"
    with pytest.raises(NotFoundError) as exc:
        service.read(secret_key, sha_tag(1), ctx())
    assert secret_key not in str(exc.value.to_public())


def test_command_and_dto_repr_never_leak_content_or_identity() -> None:
    cmd = command(basename="foto-内部.png", product_key="p-内部",
                  mutation_id="m-内部", content=CONTENT)
    for leaked in ("foto-内部.png", "p-内部", "m-内部", "alice", "idem-0001",
                   CONTENT.decode("latin-1")):
        assert leaked not in repr(cmd)
    view = GalleryAssetView.from_asset(asset(basename="x-内部.png"))
    assert "x-内部.png" not in repr(view)
    media = MediaContent(sha256=sha_of(CONTENT), image_format="png",
                         content=CONTENT)
    assert "gallery-synthetic" not in repr(media)
    assert str(media) == "MediaContent(<redacted>)"


def test_public_signatures_reject_client_derived_fields() -> None:
    """客户端入口只暴露冻结字段：命令/请求不含 sha/尺寸/created_at/bytes/路径。"""
    command_params = set(inspect.signature(GalleryUploadCommand).parameters)
    assert command_params == {"context", "mutation_id", "product_key",
                              "basename", "content"}
    for forbidden in ("sha256", "created_at", "image_format", "width",
                      "height", "byte_size", "asset_id", "path"):
        assert forbidden not in command_params, forbidden
    request_params = set(inspect.signature(GalleryRegistrationRequest).parameters)
    for forbidden in ("created_at", "content", "bytes", "path",
                      "repository"):
        assert forbidden not in request_params, forbidden
