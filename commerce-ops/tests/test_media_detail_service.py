"""S4-02A ``application.media.detail_service`` 定向测试（先写后实现）。

覆盖（全部为内存 fake 与合成 Product / MediaRef；无真实 IO）：

- 公共导出：``DETAIL_MEDIA_OPERATION`` / ``DetailMediaAction`` /
  ``DetailMediaApplyStatus`` / ``DetailMediaCommand`` / ``DetailMediaResult`` /
  ``DetailMediaService`` / 四个最小 runtime_checkable Port。
- 模块纯度：detail_service 只导入标准库 / ``core.v2`` 公共 API /
  ``application.contracts`` / ``application.mutation.contracts``；不导入
  adapters / infrastructure / web / system 实现 / 路径 / 环境变量（AST 审计 +
  进程模块加载审计）。
- 命令 DTO：动作固定枚举（字符串可解析）；载荷字段互斥（不属于该动作的字段
  出现 fail-closed）；未知动作 / 未知或多余形状拒绝；``SET_ORDERED`` 需要显式
  ``media_refs``（空元组 = 清空）且只接受已校验 ``MediaRef``；``REPLACE_AT`` /
  ``MOVE`` 需要非负索引；``APPLY_SOURCE_TO_ALL`` 只接受 ``source_variant_id``；
  幂等键非空、``new_revision_id != source_revision_id``、``source_revision_number
  >= 1``；repr 恒为 ``<redacted>``。
- 服务依赖注入门禁（类型不合一律拒绝）。
- 固定执行顺序：Capability → 维护门禁 → loader（只读 source Revision，不读
  latest）→ core.v2 纯操作 → product_key 不漂移 → Blob 存在性 → no-op →
  快照工厂 → 恰一次 submitter。结果公开投影只含安全运行信息。
- 四动作成功提交：顺序/重复逐字保留；替换；移动；应用到全部活动 Variant
  （归档 Style/Variant 永不触碰；列表从源 Revision Product 读取）。
- no-op 零写入：SET 相同列表 / REPLACE 相同引用 / MOVE from==to / APPLY 全量
  已一致 → ``NO_CHANGE``，不调用 snapshot factory / submitter。
- 错误面：Viewer 与维护只读在**任何内容读取前**被拒（no-op 同样拦截）；source
  Revision 缺失 → ``NotFoundError``；loader 类型/产品错 → 固定安全错误；Blob
  缺失零写入；core.v2 DomainError（归档 Variant/Style、未知 variant、非法索引）
  → 对应稳定码并保留安全 field/reason；结果/快照/submitter 违约 fail-closed。
- 幂等与重放：**真实** ``MutationExecutor`` 集成——相同已完成请求重放必须重建
  同一 ``MutationRequest`` 并返回 ``replayed=True``；服务只读 source Revision，
  不因 latest 前移提前拒绝；冲突错误原样透传。
- 错误脱敏：任何动态 ID/SHA/文件名/正文不进入公开错误、``str`` 与 ``repr``。

只使用内存对象与模块源码 AST 静态检查；不读取或写入任何正式 data root /
workspace / state / secrets / 日志 / 媒体文件；不用 ``except Exception/pass``、
条件 skip 或 monkeypatch 核心不变量。
"""

from __future__ import annotations

import ast
import datetime as dt
import importlib
import sys
from pathlib import Path
from typing import Any

import pytest

from core.v2 import (
    DEFAULT_KEY,
    ItemStatus,
    MediaRef,
    Product,
    Style,
    Variant,
    VariantDims,
)
from runtime.v2_product_store import decode_product_revision_documents

from commerce_ops.adapters.product_core.revision_adapter import (
    ProductCoreRevisionAdapter,
)
from commerce_ops.application.contracts import (
    Capability,
    CommerceOpsError,
    ConflictError,
    ErrorCode,
    ExecutionContext,
    InvalidArgumentError,
    InvalidStateError,
    MutationStatus,
    NotFoundError,
    PermissionDeniedError,
    RevisionSnapshot,
    Source,
)
from commerce_ops.application.media.detail_service import (
    DETAIL_MEDIA_OPERATION,
    DetailMediaAction,
    DetailMediaApplyStatus,
    DetailMediaCommand,
    DetailMediaResult,
    DetailMediaService,
    DetailMutationSubmitter,
    DetailProductLoader,
    DetailSnapshotFactory,
    DetailWriteGate,
)
from commerce_ops.application.mutation import MutationExecutor
from commerce_ops.application.mutation.contracts import MutationRequest, MutationResult

from test_mutation_executor import (
    _FakeClock,
    _FakeJournalRepository,
    _FakePreconditionChecker,
    _FakeRevisionRepository,
    _FakeUnitOfWork,
    _FakeWriteGate,
    _FakeWriteLock,
    _fixed_time,
)
from test_product_core_revision_adapter import MemoryRevisionRepository

_SRC = Path(__file__).resolve().parents[1] / "src"
_MODULE_PATH = _SRC / "commerce_ops" / "application" / "media" / "detail_service.py"

_KEY = "buf-0001"
_SOURCE_REVISION = "rev-0100"
_SOURCE_NUMBER = 3
_NEW_REVISION = "rev-0101"


# ---------------------------------------------------------------------------
# 合成商品 / MediaRef 助手（只使用 core.v2 public API）
# ---------------------------------------------------------------------------


def sha_tag(seed: int) -> str:
    """可排序唯一小写 sha256（seed 0..255 → '00'..'ff' + '0'*62）。"""
    assert 0 <= seed <= 255
    return f"{seed:02x}" + "0" * 62


def ref(seed: int, filename: str | None = None) -> MediaRef:
    return MediaRef(sha_tag(seed), filename)


def variant(
    variant_id: str,
    variant_key: str,
    refs: tuple[MediaRef, ...],
    *,
    status: ItemStatus = ItemStatus.ACTIVE,
    color: str | None = None,
    size: str | None = None,
) -> Variant:
    return Variant(
        variant_id=variant_id,
        variant_key=variant_key,
        status=status,
        dimensions=VariantDims(color=color, size=size),
        detail_media_refs=refs,
    )


def style(
    style_id: str,
    style_key: str,
    name: str,
    variants: tuple[Variant, ...],
    *,
    status: ItemStatus = ItemStatus.ACTIVE,
) -> Style:
    return Style(
        style_id=style_id,
        style_key=style_key,
        name=name,
        status=status,
        variants=variants,
    )


def standard_product() -> Product:
    """两个活动 Style；含归档遮蔽/复用的合成商品。

    - ``DEFAULT`` style：``v-11``（azul，有序列表含重复项）、``v-12``（verde）。
    - ``accesorios`` style：``v-21``（negro）、``v-22``（rojo，空列表）。
    """
    return Product(
        product_id="p-1",
        product_key=_KEY,
        product_type_key="bufandas",
        adapter_version="1",
        name="Bufandas suaves",
        styles=(
            style("s-1", DEFAULT_KEY, "Dinosaurio", (
                variant("v-11", "azul",
                        (ref(1, "detalle-azul-1.png"), ref(2, "detalle-2.jpg"),
                         ref(1, "detalle-azul-1.png")),
                        color="azul", size="m"),
                variant("v-12", "verde",
                        (ref(1, "detalle-1.jpg"), ref(3, "detalle-verde.png")),
                        color="verde", size="l"),
            )),
            style("s-2", "accesorios", "Accesorios", (
                variant("v-21", "negro", (ref(3, "detalle-3.jpg"),),
                        color="negro", size="uni"),
                variant("v-22", "rojo", (), color="rojo", size="uni"),
            )),
        ),
    )


def product_with_archived() -> Product:
    """含归档 Style（遮蔽活动 Variant）与归档 Variant 的合成商品。

    - ``DEFAULT`` style：``v-11``（azul，活动）、``v-12``（verde，归档）。
    - ``viejo`` style（归档）：``v-21``（negro，子状态 ACTIVE 被遮蔽）。
    - ``actuales`` style（活动）：``v-22``（rojo，活动，详情列表与 v-11 不同）。
    """
    return Product(
        product_id="p-2",
        product_key=_KEY,
        product_type_key="bufandas",
        adapter_version="1",
        name="Bufandas suaves",
        styles=(
            style("s-1", DEFAULT_KEY, "Dinosaurio", (
                variant("v-11", "azul", (ref(1, "a.png"),),
                        color="azul", size="m"),
                variant("v-12", "verde", (ref(2, "b.png"),),
                        status=ItemStatus.ARCHIVED, color="verde", size="l"),
            )),
            style("s-2", "viejo", "Viejo", (
                variant("v-21", "negro", (ref(3, "c.png"),),
                        color="negro", size="uni"),
            ), status=ItemStatus.ARCHIVED),
            style("s-3", "actuales", "Actuales", (
                variant("v-22", "rojo", (ref(4, "d.png"),),
                        color="rojo", size="uni"),
            )),
        ),
    )


def variant_refs(product: Product, variant_id: str) -> tuple[MediaRef, ...]:
    for style_item in product.styles:
        for variant_item in style_item.variants:
            if variant_item.variant_id == variant_id:
                return variant_item.detail_media_refs
    raise AssertionError(f"variant not present: {variant_id}")


def all_refs(product: Product) -> tuple[MediaRef, ...]:
    collected: list[MediaRef] = []
    for style_item in product.styles:
        for variant_item in style_item.variants:
            collected.extend(variant_item.detail_media_refs)
    return tuple(collected)


# ---------------------------------------------------------------------------
# ExecutionContext / 命令 / 结果构造助手
# ---------------------------------------------------------------------------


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


def base_command(
    *,
    action: DetailMediaAction | str,
    context: ExecutionContext | None = None,
    mutation_id: str = "mut-0001",
    **overrides: Any,
) -> DetailMediaCommand:
    """构造带标准身份字段的命令；overrides 覆盖/追加动作载荷字段。"""
    kwargs: dict[str, Any] = dict(overrides)
    kwargs.setdefault("product_key", _KEY)
    kwargs.setdefault("source_revision_id", _SOURCE_REVISION)
    kwargs.setdefault("source_revision_number", _SOURCE_NUMBER)
    kwargs.setdefault("new_revision_id", _NEW_REVISION)
    kwargs.setdefault("change_reason", "Ordenar detalles")
    return DetailMediaCommand(
        action=action,
        context=context if context is not None else ctx(),
        mutation_id=mutation_id,
        **kwargs,
    )


def set_command(**overrides: Any) -> DetailMediaCommand:
    kwargs = dict(overrides)
    kwargs.setdefault("variant_id", "v-11")
    kwargs.setdefault("media_refs", (ref(1, "a.png"), ref(2, "b.png")))
    return base_command(action=DetailMediaAction.SET_ORDERED, **kwargs)


def replace_command(**overrides: Any) -> DetailMediaCommand:
    kwargs = dict(overrides)
    kwargs.setdefault("variant_id", "v-11")
    kwargs.setdefault("index", 1)
    kwargs.setdefault("media_ref", ref(4, "nuevo.png"))
    return base_command(action=DetailMediaAction.REPLACE_AT, **kwargs)


def move_command(**overrides: Any) -> DetailMediaCommand:
    kwargs = dict(overrides)
    kwargs.setdefault("variant_id", "v-11")
    kwargs.setdefault("from_index", 0)
    kwargs.setdefault("to_index", 2)
    return base_command(action=DetailMediaAction.MOVE, **kwargs)


def apply_all_command(**overrides: Any) -> DetailMediaCommand:
    kwargs = dict(overrides)
    kwargs.setdefault("source_variant_id", "v-11")
    return base_command(action=DetailMediaAction.APPLY_SOURCE_TO_ALL, **kwargs)


def product_result() -> MutationResult:
    return MutationResult(
        mutation_id="mut-0001",
        operation=DETAIL_MEDIA_OPERATION,
        product_key=_KEY,
        revision_id=_NEW_REVISION,
        status=MutationStatus.COMPLETED,
        replayed=False,
        lock_wait_seconds=0.25,
        completed_at=_fixed_time(seconds=20),
    )


# ---------------------------------------------------------------------------
# 内存 fake（类方法形态，保证 runtime_checkable isinstance 成立）
# ---------------------------------------------------------------------------


class RecordingLoader:
    """记录每次调用的 source Revision loader（内层可为真实适配器）。"""

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.calls: list[tuple[str, str]] = []

    def get(self, product_key: str, revision_id: str) -> Product | None:
        self.calls.append((product_key, revision_id))
        return self.inner.get(product_key, revision_id)


class RecordingFactory:
    """记录每次调用的 snapshot factory（内层可为真实适配器）。"""

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.calls: list[tuple[Product, str]] = []

    def make_snapshot(self, product: Product, revision_id: str) -> RevisionSnapshot:
        self.calls.append((product, revision_id))
        return self.inner.make_snapshot(product, revision_id)


class RecordingGate:
    """维护只读门禁记录 fake；可注入拒绝错误。"""

    def __init__(self) -> None:
        self.calls: list[tuple[ExecutionContext, str]] = []
        self.error: CommerceOpsError | None = None

    def require_write_allowed(self, context: ExecutionContext, operation: str) -> None:
        self.calls.append((context, operation))
        if self.error is not None:
            raise self.error


class RecordingSubmitter:
    """Mutation 提交器记录 fake；内层返回 canned 结果或抛错。"""

    def __init__(self, inner: Any = None) -> None:
        self.inner = inner
        self.requests: list[MutationRequest] = []
        self.error: CommerceOpsError | None = None

    def execute(self, request: MutationRequest) -> MutationResult:
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        if self.inner is None:
            return product_result()
        return self.inner.execute(request)


class MemoryBlobs:
    """内容寻址媒体 Blob 存在性内存 fake（put/get/contains）。"""

    def __init__(self) -> None:
        self.blobs: dict[str, bytes] = {}
        self.checked: list[str] = []

    def put(self, blob: bytes) -> str:
        import hashlib

        digest = hashlib.sha256(blob).hexdigest()
        self.blobs[digest] = blob
        return digest

    def get(self, sha256: str) -> bytes | None:
        return self.blobs.get(sha256)

    def contains(self, sha256: str) -> bool:
        self.checked.append(sha256)
        return sha256 in self.blobs

    def add_refs(self, *refs: MediaRef) -> None:
        for media_ref in refs:
            # 真实存储按内容寻址；测试直接以 MediaRef 的内容 sha 注册存在性。
            self.blobs[media_ref.sha256] = b"stub-content"


def build_ports(
    *,
    product: Product,
    loader: Any = None,
    factory: Any = None,
    blobs: MemoryBlobs | None = None,
    submitter: Any = None,
    gate: RecordingGate | None = None,
) -> tuple[DetailMediaService, dict[str, Any]]:
    """装配测试用 Port 与环境；返回 (service, named fakes)。"""
    repository = MemoryRevisionRepository()
    adapter = ProductCoreRevisionAdapter(repository)
    snapshot = adapter.make_snapshot(product, _SOURCE_REVISION)
    repository.promote(repository.stage(snapshot))
    recorded_loader = RecordingLoader(loader if loader is not None else adapter)
    recorded_factory = RecordingFactory(factory if factory is not None else adapter)
    blob_store = blobs if blobs is not None else MemoryBlobs()
    blob_store.add_refs(*all_refs(product))
    recorded_submitter = submitter if submitter is not None else RecordingSubmitter()
    recorded_gate = gate if gate is not None else RecordingGate()
    service = DetailMediaService(
        loader=recorded_loader,
        snapshot_factory=recorded_factory,
        media_blobs=blob_store,
        submitter=recorded_submitter,
        maintenance_gate=recorded_gate,
    )
    fakes = {
        "repository": repository,
        "adapter": adapter,
        "loader": recorded_loader,
        "factory": recorded_factory,
        "blobs": blob_store,
        "submitter": recorded_submitter,
        "gate": recorded_gate,
    }
    return service, fakes


def decode_snapshot(snapshot: RevisionSnapshot) -> Product:
    return decode_product_revision_documents(
        snapshot.product_json, snapshot.media_manifest_json)


# ---------------------------------------------------------------------------
# 模块纯度 / 公共面
# ---------------------------------------------------------------------------


def test_public_symbols_and_operation_token() -> None:
    module = importlib.import_module(
        "commerce_ops.application.media.detail_service")
    for name in (
        "DETAIL_MEDIA_OPERATION",
        "DetailMediaAction",
        "DetailMediaApplyStatus",
        "DetailMediaCommand",
        "DetailMediaResult",
        "DetailMediaService",
        "DetailProductLoader",
        "DetailSnapshotFactory",
        "DetailMutationSubmitter",
        "DetailWriteGate",
    ):
        assert name in module.__all__
        assert getattr(module, name) is getattr(module, name)
    assert DETAIL_MEDIA_OPERATION == "media.detail.update"


def test_actions_and_statuses_are_frozen_str_enums() -> None:
    assert {item.value for item in DetailMediaAction} == {
        "set_ordered", "replace_at", "move", "apply_source_to_all", "set_shared_ordered",
    }
    assert {item.value for item in DetailMediaApplyStatus} == {
        "no_change", "applied", "needs_review",
    }
    assert DetailMediaAction("set_ordered") is DetailMediaAction.SET_ORDERED
    assert DetailMediaApplyStatus("no_change") is DetailMediaApplyStatus.NO_CHANGE


def test_module_imports_only_stdlib_core_v2_and_application_contracts() -> None:
    """AST 导入审计：detail_service 只允许标准库 / core.v2 / Application 合同。"""
    tree = ast.parse(_MODULE_PATH.read_text(encoding="utf-8"),
                     filename=str(_MODULE_PATH))
    allowed_prefixes = (
        "core.v2",
        "commerce_ops.application.contracts",
        "commerce_ops.application.mutation.contracts",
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
                        and node.module in sys.stdlib_module_names)
                    or (node.module is not None
                        and node.module.startswith(allowed_prefixes))
                )
                assert is_allowed, (
                    f"absolute import outside stdlib/core.v2: {node.module}")
                seen.append(node.module or "")
            else:
                base = "commerce_ops.application.media"
                parts = base.split(".")
                assert node.level <= len(parts)
                root = ".".join(parts[: len(parts) - node.level + 1])
                resolved = f"{root}.{node.module}" if node.module else root
                assert resolved.startswith(allowed_prefixes), (
                    f"import outside allowed Application packages: {resolved}"
                )
                seen.append(resolved)
    assert len(seen) >= 6
    banned = (
        "commerce_ops.adapters",
        "commerce_ops.infrastructure",
        "commerce_ops.web",
        "commerce_ops.cli",
        "commerce_ops.application.system",
        "commerce_ops.application.media.hero",
        "commerce_ops.application.media.repository",
    )
    assert all(
        not name.startswith(prefix) for name in seen for prefix in banned)


def test_module_source_has_no_io_path_env_or_repr_leak_tokens() -> None:
    tree = ast.parse(_MODULE_PATH.read_text(encoding="utf-8"),
                     filename=str(_MODULE_PATH))
    banned_names = {
        "os", "sys", "pathlib", "Path", "sqlite3", "subprocess", "hashlib",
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
        DetailProductLoader,
        DetailSnapshotFactory,
        DetailMutationSubmitter,
        DetailWriteGate,
    ):
        assert isinstance(protocol, type)
        assert issubclass(protocol, typing.Protocol)
        assert getattr(protocol, "_is_protocol", False)
        assert getattr(protocol, "_is_runtime_protocol", False)


def test_real_shaped_objects_conform_to_ports() -> None:
    adapter = ProductCoreRevisionAdapter(MemoryRevisionRepository())
    assert isinstance(adapter, DetailProductLoader)
    assert isinstance(adapter, DetailSnapshotFactory)
    assert isinstance(RecordingSubmitter(), DetailMutationSubmitter)
    assert isinstance(RecordingGate(), DetailWriteGate)
    assert isinstance(RecordingLoader(adapter), DetailProductLoader)
    assert isinstance(MemoryBlobs(), __import__(
        "commerce_ops.application.contracts", fromlist=["MediaBlobRepository"]
    ).MediaBlobRepository)


def test_service_constructor_rejects_wrong_dependency_types() -> None:
    repository = MemoryRevisionRepository()
    adapter = ProductCoreRevisionAdapter(repository)
    blobs = MemoryBlobs()
    submitter = RecordingSubmitter()
    gate = RecordingGate()

    def build(**kwargs: Any) -> None:
        values: dict[str, Any] = {
            "loader": adapter,
            "snapshot_factory": adapter,
            "media_blobs": blobs,
            "submitter": submitter,
            "maintenance_gate": gate,
        }
        values.update(kwargs)
        DetailMediaService(**values)

    build()
    with pytest.raises(InvalidArgumentError) as exc:
        build(loader=None)  # type: ignore[arg-type]
    assert exc.value.details["reason"] == "dependency_invalid"
    with pytest.raises(InvalidArgumentError) as exc:
        build(snapshot_factory=object())  # type: ignore[arg-type]
    assert exc.value.details["field"] == "snapshot_factory"
    with pytest.raises(InvalidArgumentError) as exc:
        build(media_blobs=object())  # type: ignore[arg-type]
    assert exc.value.details["field"] == "media_blobs"
    with pytest.raises(InvalidArgumentError) as exc:
        build(submitter=object())  # type: ignore[arg-type]
    assert exc.value.details["field"] == "submitter"
    with pytest.raises(InvalidArgumentError) as exc:
        build(maintenance_gate=object())  # type: ignore[arg-type]
    assert exc.value.details["field"] == "maintenance_gate"


def test_loader_only_reads_the_declared_source_revision() -> None:
    service, fakes = build_ports(product=standard_product())
    fakes["blobs"].blobs[ref(9, "x.png").sha256] = b"stub-content"
    service.execute(set_command(media_refs=(ref(9, "x.png"),)))
    assert fakes["loader"].calls == [(_KEY, _SOURCE_REVISION)]


# ---------------------------------------------------------------------------
# 命令 DTO：身份 / 形状 fail-closed
# ---------------------------------------------------------------------------


def test_command_requires_non_empty_idempotency_key() -> None:
    context = ctx(idempotency_key=None)
    with pytest.raises(InvalidArgumentError) as exc:
        base_command(action=DetailMediaAction.SET_ORDERED,
                     context=context)
    assert exc.value.details["field"] == "idempotency_key"
    assert exc.value.details["reason"] == "idempotency_key_missing"


def test_command_rejects_new_revision_equal_to_source() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        base_command(action=DetailMediaAction.MOVE,
                     new_revision_id=_SOURCE_REVISION,
                     variant_id="v-11", from_index=0, to_index=1)
    assert exc.value.details["reason"] == "same_as_source"


def test_command_rejects_invalid_source_revision_number() -> None:
    for value in (0, -1, True, "3"):
        with pytest.raises(InvalidArgumentError) as exc:
            base_command(action=DetailMediaAction.SET_ORDERED,
                         source_revision_number=value,
                         variant_id="v-11", media_refs=())
        assert exc.value.details["field"] == "source_revision_number"


def test_command_rejects_unknown_action_and_parses_string_actions() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        base_command(action="reorder")
    assert exc.value.details["reason"] == "unknown_action"
    with pytest.raises(InvalidArgumentError) as exc:
        base_command(action=object())  # type: ignore[arg-type]
    assert exc.value.details["reason"] == "unknown_action"
    parsed = base_command(action="apply_source_to_all", source_variant_id="v-11")
    assert parsed.action is DetailMediaAction.APPLY_SOURCE_TO_ALL


def test_command_set_requires_explicit_media_refs_and_accepts_clear() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        base_command(action=DetailMediaAction.SET_ORDERED, variant_id="v-11")
    assert exc.value.details["reason"] == "missing_field"
    # 显式空元组 = 清空（合法）。
    command = base_command(action=DetailMediaAction.SET_ORDERED,
                           variant_id="v-11", media_refs=())
    assert command.media_refs == ()


def test_command_rejects_foreign_media_items_in_media_refs() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        base_command(action=DetailMediaAction.SET_ORDERED,
                     variant_id="v-11",
                     media_refs=(ref(1), "file.png"))  # type: ignore[list-item]
    assert exc.value.details["field"] == "media_refs"
    assert exc.value.details["reason"] == "invalid_type"
    with pytest.raises(InvalidArgumentError) as exc:
        base_command(action=DetailMediaAction.SET_ORDERED,
                     variant_id="v-11", media_refs="a.png")  # type: ignore[arg-type]
    assert exc.value.details["reason"] == "invalid_type"


def test_command_payload_fields_are_mutually_exclusive() -> None:
    # SET 携带本动作不允许的载荷字段 → extra_field。
    with pytest.raises(InvalidArgumentError) as exc:
        base_command(action=DetailMediaAction.SET_ORDERED, variant_id="v-11",
                     media_refs=(ref(1),), source_variant_id="v-12")
    assert exc.value.details["reason"] == "extra_field"
    assert exc.value.details["field"] == "source_variant_id"
    with pytest.raises(InvalidArgumentError) as exc:
        base_command(action=DetailMediaAction.SET_ORDERED, variant_id="v-11",
                     media_refs=(ref(1),), index=0)
    assert exc.value.details["field"] == "index"
    with pytest.raises(InvalidArgumentError) as exc:
        base_command(action=DetailMediaAction.REPLACE_AT, variant_id="v-11",
                     index=0, media_ref=ref(1), media_refs=(ref(2),))
    assert exc.value.details["field"] == "media_refs"
    with pytest.raises(InvalidArgumentError) as exc:
        base_command(action=DetailMediaAction.MOVE, variant_id="v-11",
                     from_index=0, to_index=1, index=0)
    assert exc.value.details["field"] == "index"
    with pytest.raises(InvalidArgumentError) as exc:
        apply_all_command(variant_id="v-11")
    assert exc.value.details["field"] == "variant_id"


def test_command_requires_per_action_payload_fields() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        base_command(action=DetailMediaAction.REPLACE_AT, variant_id="v-11",
                     index=0)
    assert exc.value.details["field"] == "media_ref"
    with pytest.raises(InvalidArgumentError) as exc:
        base_command(action=DetailMediaAction.REPLACE_AT, variant_id="v-11",
                     media_ref=ref(1))
    assert exc.value.details["field"] == "index"
    with pytest.raises(InvalidArgumentError) as exc:
        base_command(action=DetailMediaAction.MOVE, variant_id="v-11",
                     to_index=1)
    assert exc.value.details["field"] == "from_index"
    with pytest.raises(InvalidArgumentError) as exc:
        base_command(action=DetailMediaAction.MOVE, variant_id="v-11",
                     from_index=0)
    assert exc.value.details["field"] == "to_index"
    with pytest.raises(InvalidArgumentError) as exc:
        base_command(action=DetailMediaAction.APPLY_SOURCE_TO_ALL)
    assert exc.value.details["field"] == "source_variant_id"


def test_command_rejects_non_positive_indexes() -> None:
    for value in (-1, True, "0"):
        with pytest.raises(InvalidArgumentError) as exc:
            base_command(action=DetailMediaAction.REPLACE_AT, variant_id="v-11",
                         index=value, media_ref=ref(1))
        assert exc.value.details["field"] == "index"
    with pytest.raises(InvalidArgumentError):
        base_command(action=DetailMediaAction.MOVE, variant_id="v-11",
                     from_index=-2, to_index=0)


def test_command_and_result_repr_are_redacted() -> None:
    command = set_command(mutation_id="secret-mut", media_refs=(ref(7, "secreto.png"),))
    assert "secret-mut" not in repr(command)
    assert "secreto.png" not in repr(command)
    assert "07" + "0" * 62 not in repr(command)
    assert repr(command) == "DetailMediaCommand(<redacted>)"
    result = DetailMediaResult(
        status=DetailMediaApplyStatus.APPLIED,
        action=DetailMediaAction.SET_ORDERED,
        product_key=_KEY,
        source_revision_id=_SOURCE_REVISION,
        source_revision_number=_SOURCE_NUMBER,
        mutation_id="secret-mut",
        revision_id=_NEW_REVISION,
        replayed=False,
        lock_wait_seconds=0.5,
    )
    assert repr(result) == "DetailMediaResult(<redacted>)"


# ---------------------------------------------------------------------------
# 成功流（每次 execute 恰一次提交；结果 / 载荷正确）
# ---------------------------------------------------------------------------


def _apply_and_capture(command: DetailMediaCommand, *, product: Product | None = None):
    """执行命令并返回 (service, fakes, result, submitted request, decoded product)。"""
    source = product if product is not None else standard_product()
    service, fakes = build_ports(product=source)
    _register_command_media(fakes, command)
    result = service.execute(command)
    assert len(fakes["submitter"].requests) == 1
    request = fakes["submitter"].requests[0]
    assert request.operation == DETAIL_MEDIA_OPERATION
    assert request.revision_number == _SOURCE_NUMBER + 1
    assert request.parent_revision_id == _SOURCE_REVISION
    assert request.snapshot.revision_id == _NEW_REVISION
    assert request.snapshot.product_key == _KEY
    assert request.context.idempotency_key == command.context.idempotency_key
    decoded = decode_snapshot(request.snapshot)
    return service, fakes, result, request, decoded


def _register_command_media(fakes: dict[str, Any], command: DetailMediaCommand) -> None:
    """把命令新引入的媒体引用注册进 Blob 存在性 fake（模拟浏览器已上传）。"""
    blobs = fakes["blobs"]
    for media_ref in command.media_refs:
        blobs.blobs[media_ref.sha256] = b"stub-content"
    if command.media_ref is not None:
        blobs.blobs[command.media_ref.sha256] = b"stub-content"


def test_set_ordered_submits_once_preserving_order_and_duplicates() -> None:
    media = (ref(1, "x.png"), ref(3, "y.png"), ref(1, "x.png"), ref(5, None))
    command = set_command(media_refs=media)
    service, fakes, result, _request, decoded = _apply_and_capture(command)
    assert result.status is DetailMediaApplyStatus.APPLIED
    assert result.replayed is False
    assert result.action is DetailMediaAction.SET_ORDERED
    assert result.mutation_id == "mut-0001"
    assert result.revision_id == _NEW_REVISION
    assert variant_refs(decoded, "v-11") == media
    assert fakes["factory"].calls[0][1] == _NEW_REVISION
    # 其他 Variant 媒体逐字保留（对象未被触碰）。
    assert variant_refs(decoded, "v-21") == variant_refs(
        standard_product(), "v-21")


def test_set_ordered_empty_list_clears_variant() -> None:
    command = set_command(media_refs=())
    _service, _fakes, result, _request, decoded = _apply_and_capture(command)
    assert result.status is DetailMediaApplyStatus.APPLIED
    assert variant_refs(decoded, "v-11") == ()


def test_replace_at_replaces_single_item() -> None:
    command = replace_command(index=1, media_ref=ref(9, "reemplazo.png"))
    _service, _fakes, result, _request, decoded = _apply_and_capture(command)
    assert result.status is DetailMediaApplyStatus.APPLIED
    assert variant_refs(decoded, "v-11") == (
        ref(1, "detalle-azul-1.png"), ref(9, "reemplazo.png"),
        ref(1, "detalle-azul-1.png"))


def test_move_reorders_list() -> None:
    command = move_command(from_index=0, to_index=2)
    _service, _fakes, result, _request, decoded = _apply_and_capture(command)
    assert result.status is DetailMediaApplyStatus.APPLIED
    assert variant_refs(decoded, "v-11") == (
        ref(2, "detalle-2.jpg"), ref(1, "detalle-azul-1.png"),
        ref(1, "detalle-azul-1.png"))


def test_apply_source_to_all_reads_source_revision_list() -> None:
    # source v-11 有序列表（含重复项）应逐字应用到两个活动 Style 的全部活动
    # Variant；归档内容不触碰由单独测试覆盖。
    command = apply_all_command(source_variant_id="v-11")
    _service, _fakes, result, _request, decoded = _apply_and_capture(command)
    assert result.status is DetailMediaApplyStatus.APPLIED
    source_list = variant_refs(standard_product(), "v-11")
    for variant_id in ("v-11", "v-12", "v-21", "v-22"):
        assert variant_refs(decoded, variant_id) == source_list
    # 命令本身只携带 source_variant_id，无任意媒体列表（浏览器无需提交）。
    assert command.media_refs == ()
    assert command.media_ref is None


def test_apply_source_to_all_never_touches_archived_targets() -> None:
    product = product_with_archived()
    service, fakes = build_ports(product=product)
    # source 取活动 v-11；归档 Style 遮蔽的活动 v-21、归档 Variant v-12 永不触碰，
    # 活动 v-22（列表不同）被更新。
    result = service.execute(
        apply_all_command(source_variant_id="v-11"))
    assert result.status is DetailMediaApplyStatus.APPLIED
    request = fakes["submitter"].requests[0]
    decoded = decode_snapshot(request.snapshot)
    source_list = variant_refs(product, "v-11")
    assert variant_refs(decoded, "v-11") == source_list
    assert variant_refs(decoded, "v-22") == source_list
    assert variant_refs(decoded, "v-12") == (ref(2, "b.png"),)
    assert variant_refs(decoded, "v-21") == (ref(3, "c.png"),)


# ---------------------------------------------------------------------------
# no-op：NO_CHANGE 零写入
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("command_builder", "label"),
    [
        (lambda: set_command(
            media_refs=(ref(1, "detalle-azul-1.png"), ref(2, "detalle-2.jpg"),
                        ref(1, "detalle-azul-1.png"))), "set_same"),
        (lambda: replace_command(index=0,
                                 media_ref=ref(1, "detalle-azul-1.png")),
         "replace_same"),
        (lambda: move_command(from_index=1, to_index=1), "move_noop"),
        (lambda: move_command(from_index=0, to_index=0), "move_noop2"),
    ],
)
def test_no_change_actions_return_no_change_with_zero_writes(
        command_builder: Any, label: str) -> None:
    service, fakes = build_ports(product=standard_product())
    command = command_builder()
    result = service.execute(command)
    assert result.status is DetailMediaApplyStatus.NO_CHANGE, label
    assert result.replayed is False
    assert result.lock_wait_seconds == 0.0
    assert result.mutation_id is None
    assert result.revision_id is None
    assert fakes["submitter"].requests == []
    assert fakes["factory"].calls == []
    assert fakes["loader"].calls == [(_KEY, _SOURCE_REVISION)]
    # 无变化仍过 capability/门禁（见门禁测试），并且 Blob 存在性已复核。
    assert len(fakes["gate"].calls) == 1


def test_no_change_apply_to_all_when_every_target_already_matches() -> None:
    product = standard_product()
    source_list = variant_refs(product, "v-11")
    # 让全部活动 Variant 已持有与 v-11 相同的列表：v-12 目前不同，先对齐再验证。
    from core.v2 import media as core_media
    aligned = core_media.apply_detail_media_to_active_variants(
        product, source_list)
    service, fakes = build_ports(product=aligned)
    result = service.execute(apply_all_command(source_variant_id="v-11"))
    assert result.status is DetailMediaApplyStatus.NO_CHANGE
    assert fakes["submitter"].requests == []
    assert fakes["factory"].calls == []
    # 未读 latest；只读 source Revision。
    assert fakes["loader"].calls == [(_KEY, _SOURCE_REVISION)]


def test_no_change_result_is_stable_on_repeat_calls() -> None:
    service, fakes = build_ports(product=standard_product())
    command = move_command(from_index=0, to_index=0)
    first = service.execute(command)
    second = service.execute(command)
    assert first.status is DetailMediaApplyStatus.NO_CHANGE
    assert second.status is DetailMediaApplyStatus.NO_CHANGE
    assert fakes["submitter"].requests == []
    assert fakes["factory"].calls == []


def test_public_projection_never_leaks_media_content() -> None:
    service, _fakes = build_ports(product=standard_product())
    result = service.execute(move_command(from_index=0, to_index=2))
    public = result.to_public()
    assert set(public) == {
        "status", "action", "product_key", "source_revision_id",
        "source_revision_number", "mutation_id", "revision_id",
        "replayed", "lock_wait_seconds",
    }
    text = repr(public)
    assert sha_tag(1) not in text and "detalle" not in text
    assert result.status.value == "applied"
    assert public["revision_id"] == _NEW_REVISION
    # NO_CHANGE 投影不含 mutation/revision 身份。
    no_change = service.execute(move_command(from_index=1, to_index=1))
    no_change_public = no_change.to_public()
    assert no_change_public["status"] == "no_change"
    assert no_change_public["mutation_id"] is None
    assert no_change_public["revision_id"] is None
    assert no_change_public["replayed"] is False


def test_result_constructor_fails_closed_on_inconsistent_shape() -> None:
    kwargs: dict[str, Any] = {
        "status": DetailMediaApplyStatus.NO_CHANGE,
        "action": DetailMediaAction.SET_ORDERED,
        "product_key": _KEY,
        "source_revision_id": _SOURCE_REVISION,
        "source_revision_number": _SOURCE_NUMBER,
        "mutation_id": "mut-1",
        "revision_id": _NEW_REVISION,
    }
    with pytest.raises(InvalidArgumentError):
        DetailMediaResult(**kwargs)
    with pytest.raises(InvalidArgumentError):
        DetailMediaResult(
            status=DetailMediaApplyStatus.APPLIED,
            action=DetailMediaAction.MOVE,
            product_key=_KEY,
            source_revision_id=_SOURCE_REVISION,
            source_revision_number=_SOURCE_NUMBER,
        )
    with pytest.raises(InvalidArgumentError):
        DetailMediaResult(
            status=DetailMediaApplyStatus.NO_CHANGE,
            action=DetailMediaAction.MOVE,
            product_key=_KEY,
            source_revision_id=_SOURCE_REVISION,
            source_revision_number=_SOURCE_NUMBER,
            replayed=True,
        )


# ---------------------------------------------------------------------------
# 授权 / 门禁（任何 IO 之前，含 no-op）
# ---------------------------------------------------------------------------


def test_viewer_is_denied_before_any_read() -> None:
    service, fakes = build_ports(product=standard_product())
    viewer = ctx(caps=(Capability.READ,))
    with pytest.raises(PermissionDeniedError) as exc:
        service.execute(set_command(context=viewer))
    assert exc.value.public_code == ErrorCode.FORBIDDEN.value
    assert exc.value.details["reason"] == "product_write_required"
    assert fakes["loader"].calls == []
    assert fakes["submitter"].requests == []
    assert fakes["gate"].calls == []


def test_maintenance_read_only_is_enforced_before_any_read() -> None:
    service, fakes = build_ports(product=standard_product())
    assert isinstance(fakes["gate"], RecordingGate)
    fakes["gate"].error = PermissionDeniedError(
        "operation is not allowed while the system is in maintenance "
        "read-only mode",
        details={"reason": "maintenance_read_only"})
    with pytest.raises(PermissionDeniedError) as exc:
        service.execute(set_command(context=ctx()))
    assert exc.value.details["reason"] == "maintenance_read_only"
    assert fakes["loader"].calls == []
    assert fakes["submitter"].requests == []
    # 门禁使用固定 operation token。
    assert fakes["gate"].calls == [(ctx(), DETAIL_MEDIA_OPERATION)]


def test_no_change_content_cannot_bypass_capability_or_gate() -> None:
    service, fakes = build_ports(product=standard_product())
    viewer = ctx(caps=(Capability.READ,))
    with pytest.raises(PermissionDeniedError):
        service.execute(move_command(context=viewer, from_index=1, to_index=1))
    fakes["gate"].error = PermissionDeniedError(
        "denied", details={"reason": "maintenance_read_only"})
    with pytest.raises(PermissionDeniedError):
        service.execute(move_command(from_index=1, to_index=1))
    assert fakes["loader"].calls == []
    assert fakes["factory"].calls == []
    assert fakes["submitter"].requests == []


# ---------------------------------------------------------------------------
# source Revision / loader 违约
# ---------------------------------------------------------------------------


def test_missing_source_revision_is_not_found() -> None:
    class MissingLoader:
        def get(self, product_key: str, revision_id: str) -> Product | None:
            return None

    service, fakes = build_ports(product=standard_product(),
                                 loader=MissingLoader())
    with pytest.raises(NotFoundError) as exc:
        service.execute(set_command(media_refs=(ref(9, "x.png"),)))
    assert exc.value.public_code == ErrorCode.NOT_FOUND.value
    assert exc.value.details["reason"] == "source_revision_missing"
    assert fakes["submitter"].requests == []
    assert fakes["factory"].calls == []


def test_loader_returning_wrong_product_type_fails_closed() -> None:
    class BadLoader:
        def get(self, product_key: str, revision_id: str) -> object:
            return "not-a-product"

    service, _fakes = build_ports(product=standard_product(),
                                  loader=BadLoader())  # type: ignore[arg-type]
    with pytest.raises(InvalidStateError) as exc:
        service.execute(set_command(media_refs=(ref(9, "x.png"),)))
    assert exc.value.details["reason"] == "loader_invalid"


def test_loader_product_key_mismatch_fails_closed() -> None:
    wrong = standard_product()
    # 不可变 Product：构造同一内容但不同 product_key 的对象。
    wrong_product = Product(
        product_id=wrong.product_id,
        product_key="otro-producto",
        product_type_key=wrong.product_type_key,
        adapter_version=wrong.adapter_version,
        name=wrong.name,
        status=wrong.status,
        fields=wrong.fields,
        styles=wrong.styles,
        supplementary_facts=wrong.supplementary_facts,
    )

    class WrongKeyLoader:
        def get(self, product_key: str, revision_id: str) -> Product | None:
            return wrong_product

    service, _fakes = build_ports(product=standard_product(),
                                  loader=WrongKeyLoader())
    with pytest.raises(InvalidStateError) as exc:
        service.execute(set_command(media_refs=(ref(9, "x.png"),)))
    assert exc.value.details["reason"] == "product_key_mismatch"


def test_product_key_never_drifts_on_success() -> None:
    service, fakes = build_ports(product=standard_product())
    result = service.execute(move_command(from_index=0, to_index=2))
    assert result.product_key == _KEY
    assert fakes["factory"].calls[0][0].product_key == _KEY


# ---------------------------------------------------------------------------
# Blob 存在性（零写入 fail-closed）
# ---------------------------------------------------------------------------


def test_missing_blob_is_not_found_before_snapshot_or_submit() -> None:
    service, fakes = build_ports(product=standard_product())
    blobs = fakes["blobs"]
    missing = ref(99, "missing.png")
    assert not blobs.contains(missing.sha256)
    command = set_command(media_refs=(ref(1, "a.png"), missing))
    with pytest.raises(NotFoundError) as exc:
        service.execute(command)
    assert exc.value.public_code == ErrorCode.NOT_FOUND.value
    assert exc.value.details["reason"] == "media_blob_missing"
    assert sha_tag(99) not in str(exc.value)
    assert fakes["submitter"].requests == []
    assert fakes["factory"].calls == []


def test_no_change_also_requires_all_referenced_blobs_present() -> None:
    # 从 Blob 存储移除一个仍被结果引用的 blob（内容不变场景也 fail-closed）。
    service, fakes = build_ports(product=standard_product())
    target = all_refs(standard_product())[0]
    fakes["blobs"].blobs.pop(target.sha256)
    with pytest.raises(NotFoundError):
        service.execute(move_command(from_index=1, to_index=1))


# ---------------------------------------------------------------------------
# core.v2 DomainError 转换（稳定码 + 安全 field/reason，不回显动态值）
# ---------------------------------------------------------------------------


def test_archived_target_errors_are_mapped_to_invalid_state() -> None:
    service, _fakes = build_ports(product=product_with_archived())
    with pytest.raises(InvalidStateError) as exc:
        service.execute(set_command(variant_id="v-12",
                                    media_refs=(ref(9, "x.png"),)))
    assert exc.value.public_code == ErrorCode.INVALID_STATE.value
    assert exc.value.details["reason"] == "variant_archived"
    with pytest.raises(InvalidStateError) as exc:
        service.execute(set_command(variant_id="v-21",
                                    media_refs=(ref(9, "x.png"),)))
    assert exc.value.details["reason"] == "style_archived"


def test_unknown_variant_errors_are_mapped_to_invalid_argument() -> None:
    service, _fakes = build_ports(product=standard_product())
    with pytest.raises(InvalidArgumentError) as exc:
        service.execute(set_command(variant_id="v-999",
                                    media_refs=(ref(9, "x.png"),)))
    assert exc.value.public_code == ErrorCode.INVALID_ARGUMENT.value
    assert exc.value.details["field"] == "variant_id"
    assert exc.value.details["reason"] == "unknown_variant"
    assert "v-999" not in str(exc.value)
    assert "v-999" not in repr(exc.value.details)


def test_apply_source_to_all_unknown_source_is_mapped() -> None:
    service, _fakes = build_ports(product=standard_product())
    with pytest.raises(InvalidArgumentError) as exc:
        service.execute(apply_all_command(source_variant_id="v-404"))
    assert exc.value.details["field"] == "source_variant_id"
    assert exc.value.details["reason"] == "unknown_variant"
    assert "v-404" not in str(exc.value)


def test_invalid_index_errors_are_mapped() -> None:
    service, _fakes = build_ports(product=standard_product())
    with pytest.raises(InvalidArgumentError) as exc:
        service.execute(move_command(from_index=0, to_index=99))
    assert exc.value.details["field"] == "to_index"
    assert exc.value.details["reason"] == "invalid_index"
    with pytest.raises(InvalidArgumentError):
        service.execute(replace_command(index=99, media_ref=ref(4, "x.png")))


def test_domain_error_public_surface_never_echoes_dynamic_values() -> None:
    service, _fakes = build_ports(product=standard_product())
    media = (ref(4, "archivo-secreto.png"),)
    with pytest.raises(InvalidArgumentError) as exc:
        service.execute(set_command(variant_id="v-999", media_refs=media))
    public = str(exc.value.to_public())
    assert "archivo-secreto.png" not in public
    assert sha_tag(4) not in public
    assert _KEY not in public
    assert _SOURCE_REVISION not in public


# ---------------------------------------------------------------------------
# snapshot factory / submitter 违约
# ---------------------------------------------------------------------------


def test_snapshot_factory_identity_violation_fails_closed() -> None:
    class WrongIdentityFactory:
        def make_snapshot(self, product: Product,
                          revision_id: str) -> RevisionSnapshot:
            adapter = ProductCoreRevisionAdapter(MemoryRevisionRepository())
            return adapter.make_snapshot(product, "rev-otra")

    service, fakes = build_ports(product=standard_product(),
                                 factory=WrongIdentityFactory())
    with pytest.raises(InvalidStateError) as exc:
        service.execute(move_command(from_index=0, to_index=2))
    assert exc.value.details["reason"] == "snapshot_invalid"
    assert fakes["submitter"].requests == []


def test_snapshot_factory_type_violation_fails_closed() -> None:
    class BadFactory:
        def make_snapshot(self, product: Product,
                          revision_id: str) -> object:
            return object()

    service, _fakes = build_ports(product=standard_product(),
                                  factory=BadFactory())  # type: ignore[arg-type]
    with pytest.raises(InvalidStateError) as exc:
        service.execute(move_command(from_index=0, to_index=2))
    assert exc.value.details["reason"] == "snapshot_invalid"


def test_submitter_identity_violation_fails_closed() -> None:
    class DriftingSubmitter:
        def execute(self, request: MutationRequest) -> MutationResult:
            return MutationResult(
                mutation_id=request.mutation_id,
                operation=DETAIL_MEDIA_OPERATION,
                product_key=_KEY,
                revision_id="rev-distinta",
                status=MutationStatus.COMPLETED,
                replayed=False,
                lock_wait_seconds=0.0,
                completed_at=_fixed_time(seconds=5),
            )

    service, _fakes = build_ports(product=standard_product(),
                                  submitter=DriftingSubmitter())
    with pytest.raises(InvalidStateError) as exc:
        service.execute(move_command(from_index=0, to_index=2))
    assert exc.value.details["reason"] == "submitter_invalid"


def test_submitter_result_type_and_status_violations_fail_closed() -> None:
    class GarbageSubmitter:
        def execute(self, request: MutationRequest) -> object:
            return "garbage"

    service, _fakes = build_ports(product=standard_product(),
                                  submitter=GarbageSubmitter())  # type: ignore[arg-type]
    with pytest.raises(InvalidStateError) as exc:
        service.execute(move_command(from_index=0, to_index=2))
    assert exc.value.details["reason"] == "submitter_invalid"


def test_needs_review_result_is_projected() -> None:
    class ReviewSubmitter:
        def execute(self, request: MutationRequest) -> MutationResult:
            return MutationResult(
                mutation_id=request.mutation_id,
                operation=DETAIL_MEDIA_OPERATION,
                product_key=request.snapshot.product_key,
                revision_id=request.snapshot.revision_id,
                status=MutationStatus.NEEDS_REVIEW,
                replayed=True,
                lock_wait_seconds=1.5,
            )

    service, _fakes = build_ports(product=standard_product(),
                                  submitter=ReviewSubmitter())
    result = service.execute(move_command(from_index=0, to_index=2))
    assert result.status is DetailMediaApplyStatus.NEEDS_REVIEW
    assert result.replayed is True
    assert result.lock_wait_seconds == 1.5
    assert result.revision_id == _NEW_REVISION


def test_executor_errors_propagate_unwrapped() -> None:
    conflict = ConflictError(
        "this mutation id is already used by a different request",
        details={"reason": "duplicate_mutation_id"})
    submitter = RecordingSubmitter()
    submitter.error = conflict
    service, fakes = build_ports(product=standard_product(),
                                 submitter=submitter)
    with pytest.raises(ConflictError) as exc:
        service.execute(move_command(from_index=0, to_index=2))
    assert exc.value.details["reason"] == "duplicate_mutation_id"
    # 提交器确实被恰一次调用（错误发生在提交器内）。
    assert len(submitter.requests) == 1
    assert fakes["factory"].calls


# ---------------------------------------------------------------------------
# 真实 MutationExecutor 集成：重放 / 冲突 / 锁等待
# ---------------------------------------------------------------------------


def _real_executor_rig(repository: MemoryRevisionRepository):
    """装配真实 ``MutationExecutor``，共享同一 RevisionSnapshotRepository。"""
    trace: list[tuple[str, object]] = []
    lock = _FakeWriteLock(trace, wait_seconds=0.125)
    probe = lambda: lock.held
    gate = _FakeWriteGate(trace, probe)
    clock = _FakeClock(trace, probe,
                       [_fixed_time(seconds=10), _fixed_time(seconds=20)])
    store: dict[str, object] = {}
    journal = _FakeJournalRepository(trace, probe, store)  # type: ignore[arg-type]
    uow = _FakeUnitOfWork(trace, probe, store)  # type: ignore[arg-type]
    revisions = _FakeRevisionRepository(trace, probe)
    precondition = _FakePreconditionChecker(trace, probe)
    executor = MutationExecutor(
        write_lock=lock,
        maintenance_gate=gate,
        journal_repository=journal,
        intent_repository=uow,
        revision_metadata_repository=revisions,
        snapshot_repository=repository,
        unit_of_work=uow,
        precondition_checker=precondition,
        clock=clock,
    )
    return executor, journal, uow, revisions, lock


def _seed_revision_metadata(revisions: Any, *, product_key: str,
                            revision_id: str, revision_number: int) -> None:
    from commerce_ops.application.contracts import RevisionMetadata

    revisions.create(RevisionMetadata(
        revision_id=revision_id,
        product_key=product_key,
        revision_number=revision_number,
        parent_revision_id="rev-0000",
        product_sha256="a" * 64,
        media_manifest_sha256="a" * 64,
        mutation_id="seed-mut",
        changed_by="seeder",
        change_reason="seed",
        restored_from_revision_id=None,
        created_at=_fixed_time(seconds=1),
    ))


def test_replay_of_completed_mutation_returns_replayed_through_real_executor() -> None:
    """相同已完成请求重放必须重建同一 MutationRequest 并由 executor 返回 replayed。

    只读取命令指定的 source Revision（loader 两次调用均为 source），不因
    latest 前移而提前拒绝；重放不产生第二次正式提交。
    """
    repository = MemoryRevisionRepository()
    adapter = ProductCoreRevisionAdapter(repository)
    product = standard_product()
    snapshot = adapter.make_snapshot(product, _SOURCE_REVISION)
    repository.promote(repository.stage(snapshot))
    executor, journal, uow, revisions, lock = _real_executor_rig(repository)
    _seed_revision_metadata(revisions, product_key=_KEY,
                            revision_id=_SOURCE_REVISION,
                            revision_number=_SOURCE_NUMBER)

    blob_store = MemoryBlobs()
    blob_store.add_refs(*all_refs(product))
    loader = RecordingLoader(adapter)
    factory = RecordingFactory(adapter)
    submitter = RecordingSubmitter(executor)
    service = DetailMediaService(
        loader=loader,
        snapshot_factory=factory,
        media_blobs=blob_store,
        submitter=submitter,
        maintenance_gate=RecordingGate(),
    )
    command = set_command(
        media_refs=(ref(1, "a.png"), ref(2, "b.png"), ref(1, "a.png")))

    first = service.execute(command)
    assert first.status is DetailMediaApplyStatus.APPLIED
    assert first.replayed is False
    assert len(submitter.requests) == 1
    assert len(uow.metadata_written) == 1

    second = service.execute(command)
    assert second.status is DetailMediaApplyStatus.APPLIED
    assert second.replayed is True
    assert second.revision_id == _NEW_REVISION
    assert second.mutation_id == command.mutation_id
    # 重放路径不再新增正式提交（无第二次 metadata/finalize）。
    assert len(uow.metadata_written) == 1
    assert len(submitter.requests) == 2
    # 服务从不读取 latest：loader 只按 source Revision 读取。
    assert loader.calls == [(_KEY, _SOURCE_REVISION), (_KEY, _SOURCE_REVISION)]
    assert all(factory.calls[i][1] == _NEW_REVISION for i in range(2))


def test_replay_rebuilds_byte_identical_mutation_request() -> None:
    repository = MemoryRevisionRepository()
    adapter = ProductCoreRevisionAdapter(repository)
    product = standard_product()
    snapshot = adapter.make_snapshot(product, _SOURCE_REVISION)
    repository.promote(repository.stage(snapshot))
    executor, journal, uow, revisions, lock = _real_executor_rig(repository)
    _seed_revision_metadata(revisions, product_key=_KEY,
                            revision_id=_SOURCE_REVISION,
                            revision_number=_SOURCE_NUMBER)
    blob_store = MemoryBlobs()
    blob_store.add_refs(*all_refs(product))
    submitter = RecordingSubmitter(executor)
    service = DetailMediaService(
        loader=adapter,
        snapshot_factory=adapter,
        media_blobs=blob_store,
        submitter=submitter,
        maintenance_gate=RecordingGate(),
    )
    command = set_command(media_refs=(ref(3, "x.png"), ref(1, "y.png")))
    service.execute(command)
    service.execute(command)
    # 同一 mutation 两次提交请求的身份与内容（product/manifest bytes）逐字节一致：
    # executor 重放要求 intent 与 journal/payload_ref 完全一致，任何漂移都会冲突。
    assert len(submitter.requests) == 2
    first, second = submitter.requests[0], submitter.requests[1]
    assert first.mutation_id == second.mutation_id == command.mutation_id
    assert first.snapshot.revision_id == second.snapshot.revision_id
    assert first.snapshot.product_json == second.snapshot.product_json
    assert first.snapshot.media_manifest_json \
        == second.snapshot.media_manifest_json
    assert first.to_intent() == second.to_intent()


def test_conflicting_mutation_id_passes_through_executor_conflict() -> None:
    repository = MemoryRevisionRepository()
    adapter = ProductCoreRevisionAdapter(repository)
    product = standard_product()
    snapshot = adapter.make_snapshot(product, _SOURCE_REVISION)
    repository.promote(repository.stage(snapshot))
    executor, _journal, uow, revisions, _lock = _real_executor_rig(repository)
    _seed_revision_metadata(revisions, product_key=_KEY,
                            revision_id=_SOURCE_REVISION,
                            revision_number=_SOURCE_NUMBER)
    blob_store = MemoryBlobs()
    blob_store.add_refs(*all_refs(product))
    service = DetailMediaService(
        loader=adapter,
        snapshot_factory=adapter,
        media_blobs=blob_store,
        submitter=RecordingSubmitter(executor),
        maintenance_gate=RecordingGate(),
    )
    first = service.execute(set_command(media_refs=(ref(1, "a.png"),)))
    assert first.status is DetailMediaApplyStatus.APPLIED
    # 同一 mutation_id + 不同内容：executor 按 immutable intent 冲突 fail-closed。
    blob_store.blobs[ref(5, "otro.png").sha256] = b"stub-content"
    with pytest.raises(ConflictError) as exc:
        service.execute(set_command(
            mutation_id=first.mutation_id,
            media_refs=(ref(5, "otro.png"),)))
    assert exc.value.details["reason"] == "duplicate_mutation_id"
    assert len(uow.metadata_written) == 1


def test_identical_no_change_command_never_creates_journal_evidence() -> None:
    repository = MemoryRevisionRepository()
    adapter = ProductCoreRevisionAdapter(repository)
    product = standard_product()
    snapshot = adapter.make_snapshot(product, _SOURCE_REVISION)
    repository.promote(repository.stage(snapshot))
    executor, journal, uow, revisions, _lock = _real_executor_rig(repository)
    _seed_revision_metadata(revisions, product_key=_KEY,
                            revision_id=_SOURCE_REVISION,
                            revision_number=_SOURCE_NUMBER)
    blob_store = MemoryBlobs()
    blob_store.add_refs(*all_refs(product))
    submitter = RecordingSubmitter(executor)
    service = DetailMediaService(
        loader=adapter,
        snapshot_factory=adapter,
        media_blobs=blob_store,
        submitter=submitter,
        maintenance_gate=RecordingGate(),
    )
    result = service.execute(move_command(from_index=1, to_index=1))
    assert result.status is DetailMediaApplyStatus.NO_CHANGE
    assert submitter.requests == []
    assert uow.metadata_written == []
    assert uow.audit_written == []
    assert len(revisions._by_id) == 1  # 只有 seed 的 source metadata。
