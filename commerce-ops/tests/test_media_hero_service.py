"""S4-02B ``application.media.hero_service`` 定向测试（先冻结后实现）。

覆盖（全部为内存 fake 与合成 HeroVersion / HeroProductContext；无真实 IO）：

- 公共导出与固定 op token；动作枚举八值冻结；状态枚举冻结。
- 模块纯度：hero_service 只导入标准库 / ``application.contracts`` /
  ``application.media.hero`` / ``application.product.hero``；不导入
  adapters / infrastructure / web / cli / system / mutation / core.v2 /
  路径 / 环境变量（AST 审计 + 进程模块加载审计）。
- 命令 DTO：八动作各自载荷形状（缺 required / 出现 extra → fail-closed）；
  Idempotency-Key 非空；CLONE 的 source 与目标 id 必须不同；repr 恒
  ``<redacted>``。
- 请求 DTO：create（previous=None + current DRAFT）/ save（previous/current
  齐备、身份与创建审计一致、时间单调）/ delete（previous DRAFT + current=None）
  三种原子写入形状 fail-closed；``source_version_id`` 仅 clone；非终态
  ``MutationStatus.PENDING`` 拒绝出现在提交结果。
- 服务固定顺序：Capability → 维护门禁 → 读取；Viewer / 维护只读在任何版本/
  上下文读取前被拒（内容 no-op 同样拦截）。
- 八动作成功路径：CREATE 空 DRAFT（调用方给定 id/name，时间为注入时钟）；
  CLONE 只接受 READY/ARCHIVED 来源；RENAME/SET/REMOVE 走 CAS save；PROMOTE
  从 Product context 读完整活动 variant 集合；ARCHIVE 只 READY；DELETE 只删
  DRAFT。每类失败路径零提交。
- Product context / Blob 校验：product 缺失 / 上下文商品不一致 / unknown
  variant / inactive variant / Blob 缺失 → 稳定错误，零提交。
- 三类内容 no-op（同名改名、同 SHA 绑定、移除未绑定 variant）→ ``NO_CHANGE``
  零提交（仍先过门禁）。
- 重复请求透传：同一命令两次执行重建**相同** HeroMutationRequest 并恰一次/
  恰两次交给提交器；提交器返回 replayed 时结果投影 ``replayed=True`` 且只含
  安全身份。
- 依赖违约：reader / product context / submitter / 时钟 返回类型或身份违约 →
  fail-closed 稳定错误。
- 结果/错误脱敏：动态 id/名称/SHA/mutation_id 永不进入 ``repr``、公开错误与
  ``to_public``。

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

from commerce_ops.application.contracts import (
    Capability,
    ConfigurationError,
    ErrorCode,
    ExecutionContext,
    InvalidArgumentError,
    InvalidStateError,
    MutationStatus,
    NotFoundError,
    PermissionDeniedError,
    Source,
)
from commerce_ops.application.media.hero import HeroVersion, HeroVersionStatus
from commerce_ops.application.media.hero_service import (
    HERO_MUTATION_OPERATION,
    HeroMutationAction,
    HeroMutationApplyStatus,
    HeroMutationClock,
    HeroMutationCommand,
    HeroMutationRequest,
    HeroMutationResult,
    HeroMutationService,
    HeroMutationSubmitter,
    HeroProductContext,
    HeroProductContextQuery,
    HeroSubmitResult,
    HeroVersionReader,
    HeroWriteGate,
)
from commerce_ops.application.product.hero import HeroVersionBinding

_SRC = Path(__file__).resolve().parents[1] / "src"
_MODULE_PATH = _SRC / "commerce_ops" / "application" / "media" / "hero_service.py"

UTC = dt.timezone.utc
T0 = dt.datetime(2026, 9, 6, 8, 0, 0, tzinfo=UTC)
T1 = T0 + dt.timedelta(seconds=1)
T2 = T0 + dt.timedelta(seconds=2)

PRODUCT_KEY = "bufandas-suaves"
OTHER_PRODUCT = "poleras-algodon"


def sha(tag: int) -> str:
    """唯一小写 sha256 标签（tag 0..9 → '0X' + '0'*62）。"""
    assert 0 <= tag <= 9
    return f"0{tag}" + "0" * 62


def binding(variant_id: str = "v1", tag: int = 1) -> HeroVersionBinding:
    return HeroVersionBinding(variant_id=variant_id, sha256=sha(tag))


def draft(
    *,
    hero_version_id: str = "hero-9001",
    product_key: str = PRODUCT_KEY,
    version_name: str = "首版主图",
    bindings: tuple[HeroVersionBinding, ...] = (),
    created_by: str = "alice",
    created_at: dt.datetime = T0,
    status: HeroVersionStatus = HeroVersionStatus.DRAFT,
    updated_at: dt.datetime | None = None,
) -> HeroVersion:
    return HeroVersion(
        hero_version_id=hero_version_id,
        product_key=product_key,
        version_name=version_name,
        bindings=bindings,
        created_by=created_by,
        created_at=created_at,
        status=status,
        updated_at=updated_at,
    )


def ready_v12(hero_version_id: str = "hero-9001") -> HeroVersion:
    """覆盖 v1/v2 的 READY 版本（经 promote 规范路径产生）。"""
    return draft(
        hero_version_id=hero_version_id,
        bindings=(binding("v1", 1), binding("v2", 2)),
        updated_at=T0,
    ).promote(active_variant_ids=["v1", "v2"], at=T0)


def ctx(
    *,
    actor: str = "alice",
    caps: tuple[Capability, ...] = (Capability.READ, Capability.PRODUCT_WRITE),
    idempotency_key: str = "idem-hero-0001",
    source: Source = Source.WEB,
    request_id: str = "req-hero-0001",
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
    action: HeroMutationAction | str,
    context: ExecutionContext | None = None,
    mutation_id: str = "mut-hero-0001",
    product_key: str = PRODUCT_KEY,
    hero_version_id: str = "hero-9001",
    **overrides: Any,
) -> HeroMutationCommand:
    """构造带标准身份字段的命令；overrides 覆盖/追加动作载荷字段。"""
    kwargs: dict[str, Any] = dict(overrides)
    kwargs.setdefault("mutation_id", mutation_id)
    kwargs.setdefault("product_key", product_key)
    kwargs.setdefault("hero_version_id", hero_version_id)
    return HeroMutationCommand(
        action=action,
        context=context if context is not None else ctx(),
        **kwargs,
    )


# ---------------------------------------------------------------------------
# 内存 fake（类方法形态，保证 runtime_checkable isinstance 成立）
# ---------------------------------------------------------------------------


class RecordingReader:
    """版本只读 fake：按 hero_version_id 返回预置快照并记录调用。"""

    def __init__(self, versions: dict[str, HeroVersion]) -> None:
        self.versions = dict(versions)
        self.calls: list[str] = []

    def get(self, hero_version_id: str) -> HeroVersion | None:
        self.calls.append(hero_version_id)
        return self.versions.get(hero_version_id)


class RecordingContextQuery:
    """Product context 查询 fake：记录调用并返回预置上下文/None。"""

    def __init__(self) -> None:
        self.contexts: dict[str, HeroProductContext] = {}
        self.calls: list[str] = []

    def get_context(self, product_key: str) -> HeroProductContext | None:
        self.calls.append(product_key)
        return self.contexts.get(product_key)


class MemoryBlobs:
    """内容寻址 MediaBlob 存在性 fake（实现完整 Port 面）。"""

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

    def add(self, sha256: str) -> None:
        self.blobs[sha256] = b"stub-content"


class RecordingGate:
    """维护门禁 fake：可注入拒绝错误；记录调用。"""

    def __init__(self) -> None:
        self.calls: list[tuple[ExecutionContext, str]] = []
        self.error: PermissionDeniedError | None = None

    def require_write_allowed(self, context: ExecutionContext,
                              operation: str) -> None:
        self.calls.append((context, operation))
        if self.error is not None:
            raise self.error


class FixedClock:
    """显式时钟 fake：按序吐出预置值；值耗尽/异常行为可注入。"""

    def __init__(self, values: list[object]) -> None:
        self.values = list(values)
        self.calls: list[object] = []

    def now(self) -> object:
        if not self.values:
            raise AssertionError("unexpected clock read")
        value = self.values.pop(0)
        self.calls.append(value)
        if isinstance(value, BaseException):
            raise value
        return value


class RecordingSubmitter:
    """Hero 原子提交 fake：记录请求；内层返回预置结果/抛错。"""

    def __init__(self, inner: Any = None) -> None:
        self.inner = inner
        self.requests: list[HeroMutationRequest] = []
        self.error: Exception | None = None

    def execute(self, request: HeroMutationRequest) -> HeroSubmitResult:
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        if self.inner is not None:
            return self.inner.execute(request)
        return applied_result(request)


def applied_result(request: HeroMutationRequest) -> HeroSubmitResult:
    """默认提交结果：completed、非重放，身份取自请求。"""
    return HeroSubmitResult(
        mutation_id=request.mutation_id,
        product_key=_identity_product(request),
        hero_version_id=_identity_version(request),
        status=MutationStatus.COMPLETED,
        replayed=False,
    )


def _identity_product(request: HeroMutationRequest) -> str:
    if request.current is not None:
        return request.current.product_key
    assert request.previous is not None
    return request.previous.product_key


def _identity_version(request: HeroMutationRequest) -> str:
    if request.current is not None:
        return request.current.hero_version_id
    assert request.previous is not None
    return request.previous.hero_version_id


def product_context(
    *,
    product_key: str = PRODUCT_KEY,
    variant_ids: frozenset[str] | None = None,
    active_variant_ids: frozenset[str] | None = None,
) -> HeroProductContext:
    known = variant_ids if variant_ids is not None else frozenset({"v1", "v2"})
    active = (active_variant_ids if active_variant_ids is not None
              else frozenset({"v1", "v2"}))
    return HeroProductContext(
        product_key=product_key,
        variant_ids=known,
        active_variant_ids=active,
    )


def build_ports(
    *,
    versions: dict[str, HeroVersion] | None = None,
    contexts: dict[str, HeroProductContext] | None = None,
    submitter: Any = None,
    clock: FixedClock | None = None,
    gate: RecordingGate | None = None,
    blobs: MemoryBlobs | None = None,
    reader: Any = None,
) -> tuple[HeroMutationService, dict[str, Any]]:
    reader = (reader if reader is not None
              else RecordingReader(versions if versions is not None else {}))
    context_query = RecordingContextQuery()
    if contexts is not None:
        context_query.contexts.update(contexts)
    blob_store = blobs if blobs is not None else MemoryBlobs()
    recorded_submitter = (submitter if submitter is not None
                          else RecordingSubmitter())
    recorded_gate = gate if gate is not None else RecordingGate()
    recorded_clock = clock if clock is not None else FixedClock([T1])
    service = HeroMutationService(
        versions=reader,
        product_contexts=context_query,
        media_blobs=blob_store,
        submitter=recorded_submitter,
        maintenance_gate=recorded_gate,
        clock=recorded_clock,
    )
    fakes = {
        "reader": reader,
        "contexts": context_query,
        "blobs": blob_store,
        "submitter": recorded_submitter,
        "gate": recorded_gate,
        "clock": recorded_clock,
    }
    return service, fakes


def _not_echoed(value: object, error: Exception) -> bool:
    """公开错误不回显给定输入值（非字符串/空串天然不可能被 echo）。"""
    if not isinstance(value, str) or not value:
        return True
    return value not in repr(error.to_public())


# ---------------------------------------------------------------------------
# 公共面 / 模块纯度
# ---------------------------------------------------------------------------


def test_public_symbols_and_operation_token() -> None:
    module = importlib.import_module(
        "commerce_ops.application.media.hero_service")
    for name in (
        "HERO_MUTATION_OPERATION",
        "HeroMutationAction",
        "HeroMutationApplyStatus",
        "HeroMutationCommand",
        "HeroMutationRequest",
        "HeroSubmitResult",
        "HeroMutationResult",
        "HeroMutationService",
        "HeroVersionReader",
        "HeroProductContext",
        "HeroProductContextQuery",
        "HeroMutationClock",
        "HeroMutationSubmitter",
        "HeroWriteGate",
    ):
        assert name in module.__all__
        assert getattr(module, name) is getattr(module, name)
    assert HERO_MUTATION_OPERATION == "media.hero.mutate"


def test_actions_and_statuses_are_frozen_str_enums() -> None:
    assert {item.value for item in HeroMutationAction} == {
        "create_draft", "clone_draft", "rename_draft", "set_binding",
        "remove_binding", "promote", "archive", "delete_draft",
    }
    assert {item.value for item in HeroMutationApplyStatus} == {
        "no_change", "applied", "needs_review",
    }
    assert HeroMutationAction("rename_draft") is HeroMutationAction.RENAME_DRAFT
    assert HeroMutationApplyStatus("no_change") \
        is HeroMutationApplyStatus.NO_CHANGE


def test_module_imports_only_stdlib_and_frozen_application_contracts() -> None:
    """AST 导入审计：只允许标准库 / contracts / media.hero / product.hero。"""
    tree = ast.parse(_MODULE_PATH.read_text(encoding="utf-8"),
                     filename=str(_MODULE_PATH))
    allowed_prefixes = (
        "commerce_ops.application.contracts",
        "commerce_ops.application.media.hero",
        "commerce_ops.application.product.hero",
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
                    f"absolute import outside stdlib: {node.module}")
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
        "core.v2",
        "runtime",
    )
    assert all(not name.startswith(prefix) for name in seen for prefix in banned)


def test_module_does_not_pull_heavy_packages() -> None:
    before = set(sys.modules)
    importlib.import_module("commerce_ops.application.media.hero_service")
    newly_loaded = sorted(set(sys.modules) - before)
    for name in newly_loaded:
        assert not name.startswith("commerce_ops.infrastructure"), name
        assert not name.startswith("commerce_ops.adapters"), name
        assert not name.startswith("commerce_ops.web"), name
        assert not name.startswith("commerce_ops.cli"), name
        assert not name.startswith("commerce_ops.application.mutation"), name
        assert not name.startswith("commerce_ops.application.system"), name


def test_ports_are_runtime_checkable_protocols() -> None:
    import typing

    for protocol in (
        HeroVersionReader,
        HeroProductContextQuery,
        HeroMutationSubmitter,
        HeroMutationClock,
        HeroWriteGate,
    ):
        assert isinstance(protocol, type)
        assert issubclass(protocol, typing.Protocol)
        assert getattr(protocol, "_is_protocol", False)
        assert getattr(protocol, "_is_runtime_protocol", False)


def test_real_shaped_objects_conform_to_ports() -> None:
    assert isinstance(RecordingReader({}), HeroVersionReader)
    assert isinstance(RecordingContextQuery(), HeroProductContextQuery)
    assert isinstance(RecordingSubmitter(), HeroMutationSubmitter)
    assert isinstance(FixedClock([T1]), HeroMutationClock)
    assert isinstance(RecordingGate(), HeroWriteGate)
    assert isinstance(MemoryBlobs(), __import__(
        "commerce_ops.application.contracts", fromlist=["MediaBlobRepository"]
    ).MediaBlobRepository)


def test_service_constructor_rejects_wrong_dependency_types() -> None:
    def build(**kwargs: Any) -> None:
        values: dict[str, Any] = {
            "versions": RecordingReader({}),
            "product_contexts": RecordingContextQuery(),
            "media_blobs": MemoryBlobs(),
            "submitter": RecordingSubmitter(),
            "maintenance_gate": RecordingGate(),
            "clock": FixedClock([T1]),
        }
        values.update(kwargs)
        HeroMutationService(**values)

    build()
    with pytest.raises(InvalidArgumentError) as exc:
        build(versions=None)  # type: ignore[arg-type]
    assert exc.value.details["reason"] == "dependency_invalid"
    with pytest.raises(InvalidArgumentError) as exc:
        build(product_contexts=object())  # type: ignore[arg-type]
    assert exc.value.details["field"] == "product_contexts"
    with pytest.raises(InvalidArgumentError) as exc:
        build(media_blobs=object())  # type: ignore[arg-type]
    assert exc.value.details["field"] == "media_blobs"
    with pytest.raises(InvalidArgumentError) as exc:
        build(submitter=object())  # type: ignore[arg-type]
    assert exc.value.details["field"] == "submitter"
    with pytest.raises(InvalidArgumentError) as exc:
        build(maintenance_gate=object())  # type: ignore[arg-type]
    assert exc.value.details["field"] == "maintenance_gate"
    with pytest.raises(InvalidArgumentError) as exc:
        build(clock=object())  # type: ignore[arg-type]
    assert exc.value.details["field"] == "clock"


# ---------------------------------------------------------------------------
# 命令 DTO：身份 / 形状 fail-closed
# ---------------------------------------------------------------------------


def test_command_requires_non_empty_idempotency_key() -> None:
    context = ctx(idempotency_key=None)
    with pytest.raises(InvalidArgumentError) as exc:
        base_command(action=HeroMutationAction.RENAME_DRAFT,
                     context=context, version_name="Nuevo")
    assert exc.value.details["field"] == "idempotency_key"
    assert exc.value.details["reason"] == "idempotency_key_missing"


def test_command_rejects_unknown_action_and_parses_string_actions() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        base_command(action="reorder", version_name="x")
    assert exc.value.details["reason"] == "unknown_action"
    with pytest.raises(InvalidArgumentError) as exc:
        base_command(action=object())  # type: ignore[arg-type]
    assert exc.value.details["reason"] == "unknown_action"
    parsed = base_command(action="rename_draft", version_name="x")
    assert parsed.action is HeroMutationAction.RENAME_DRAFT


def test_command_requires_per_action_payload_fields() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        base_command(action=HeroMutationAction.CREATE_DRAFT)
    assert exc.value.details["field"] == "version_name"
    assert exc.value.details["reason"] == "missing_field"
    with pytest.raises(InvalidArgumentError) as exc:
        base_command(action=HeroMutationAction.RENAME_DRAFT)
    assert exc.value.details["field"] == "version_name"
    with pytest.raises(InvalidArgumentError) as exc:
        base_command(action=HeroMutationAction.CLONE_DRAFT,
                     version_name="Copia")
    assert exc.value.details["field"] == "source_version_id"
    with pytest.raises(InvalidArgumentError) as exc:
        base_command(action=HeroMutationAction.SET_BINDING)
    assert exc.value.details["field"] == "binding"
    with pytest.raises(InvalidArgumentError) as exc:
        base_command(action=HeroMutationAction.REMOVE_BINDING)
    assert exc.value.details["field"] == "variant_id"


def test_command_rejects_foreign_payload_fields_per_action() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        base_command(action=HeroMutationAction.CREATE_DRAFT,
                     version_name="v1", binding=binding())
    assert exc.value.details["field"] == "binding"
    assert exc.value.details["reason"] == "extra_field"
    with pytest.raises(InvalidArgumentError) as exc:
        base_command(action=HeroMutationAction.RENAME_DRAFT,
                     version_name="v1", variant_id="v9")
    assert exc.value.details["field"] == "variant_id"
    with pytest.raises(InvalidArgumentError) as exc:
        base_command(action=HeroMutationAction.PROMOTE,
                     version_name="v1")
    assert exc.value.details["field"] == "version_name"
    with pytest.raises(InvalidArgumentError) as exc:
        base_command(action=HeroMutationAction.ARCHIVE,
                     binding=binding())
    assert exc.value.details["field"] == "binding"
    with pytest.raises(InvalidArgumentError) as exc:
        base_command(action=HeroMutationAction.DELETE_DRAFT,
                     variant_id="v9")
    assert exc.value.details["field"] == "variant_id"


def test_command_clone_source_must_differ_from_new_identity() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        base_command(action=HeroMutationAction.CLONE_DRAFT,
                     hero_version_id="hero-9001",
                     source_version_id="hero-9001",
                     version_name="Copia")
    assert exc.value.details["reason"] == "same_as_source"


def test_command_rejects_wrong_payload_types() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        base_command(action=HeroMutationAction.SET_BINDING,
                     binding="no-binding")  # type: ignore[arg-type]
    assert exc.value.details["field"] == "binding"
    with pytest.raises(InvalidArgumentError) as exc:
        base_command(action=HeroMutationAction.RENAME_DRAFT,
                     version_name=123)  # type: ignore[arg-type]
    assert exc.value.details["field"] == "version_name"
    with pytest.raises(InvalidArgumentError) as exc:
        base_command(action=HeroMutationAction.REMOVE_BINDING,
                     variant_id="")
    assert exc.value.details["field"] == "variant_id"
    assert exc.value.details["reason"] == "empty"


def test_command_and_result_repr_are_redacted() -> None:
    command = base_command(
        action=HeroMutationAction.CREATE_DRAFT,
        mutation_id="secret-mut",
        product_key="producto-secreto",
        hero_version_id="hero-secreto",
        version_name="Nombre Secreto",
    )
    assert "secret-mut" not in repr(command)
    assert "producto-secreto" not in repr(command)
    assert "hero-secreto" not in repr(command)
    assert "Nombre Secreto" not in repr(command)


# ---------------------------------------------------------------------------
# HeroMutationRequest DTO：create / save / delete 三种原子写入形状
# ---------------------------------------------------------------------------


def test_request_create_shape_and_source_rule() -> None:
    created = draft(bindings=())
    request = HeroMutationRequest(
        mutation_id="mut-1",
        operation=HERO_MUTATION_OPERATION,
        action=HeroMutationAction.CREATE_DRAFT,
        context=ctx(),
        previous=None,
        current=created,
    )
    assert request.previous is None
    assert request.current is created
    assert request.source_version_id is None
    # create 不允许 previous 快照。
    with pytest.raises(InvalidArgumentError):
        HeroMutationRequest(
            mutation_id="mut-1",
            operation=HERO_MUTATION_OPERATION,
            action=HeroMutationAction.CREATE_DRAFT,
            context=ctx(),
            previous=draft(),
            current=created,
        )
    # create 的 current 必须是 DRAFT。
    ready = draft(bindings=(binding(),)).promote(
        active_variant_ids=["v1"], at=T1)
    with pytest.raises(InvalidStateError):
        HeroMutationRequest(
            mutation_id="mut-1",
            operation=HERO_MUTATION_OPERATION,
            action=HeroMutationAction.CREATE_DRAFT,
            context=ctx(),
            previous=None,
            current=ready,
        )
    # CLONE 必须带 source_version_id 且不同于 current 身份。
    cloned = draft(hero_version_id="hero-9002", bindings=(binding(),))
    with pytest.raises(InvalidArgumentError):
        HeroMutationRequest(
            mutation_id="mut-1",
            operation=HERO_MUTATION_OPERATION,
            action=HeroMutationAction.CLONE_DRAFT,
            context=ctx(),
            previous=None,
            current=cloned,
            source_version_id=None,
        )
    with pytest.raises(InvalidArgumentError):
        HeroMutationRequest(
            mutation_id="mut-1",
            operation=HERO_MUTATION_OPERATION,
            action=HeroMutationAction.CLONE_DRAFT,
            context=ctx(),
            previous=None,
            current=cloned,
            source_version_id="hero-9002",
        )


def test_request_save_shape_consistency() -> None:
    previous = draft()
    renamed = previous.rename("Nuevo_Nombre", at=T1)
    request = HeroMutationRequest(
        mutation_id="mut-1",
        operation=HERO_MUTATION_OPERATION,
        action=HeroMutationAction.RENAME_DRAFT,
        context=ctx(),
        previous=previous,
        current=renamed,
    )
    assert request.previous is previous
    assert request.current is renamed
    # 身份/商品漂移 → fail-closed。
    with pytest.raises(InvalidStateError):
        HeroMutationRequest(
            mutation_id="mut-1",
            operation=HERO_MUTATION_OPERATION,
            action=HeroMutationAction.RENAME_DRAFT,
            context=ctx(),
            previous=draft(),
            current=draft(hero_version_id="hero-9999"),
        )
    with pytest.raises(InvalidStateError):
        HeroMutationRequest(
            mutation_id="mut-1",
            operation=HERO_MUTATION_OPERATION,
            action=HeroMutationAction.RENAME_DRAFT,
            context=ctx(),
            previous=previous,
            current=draft(product_key=OTHER_PRODUCT),
        )
    # 缺少 previous / current → fail-closed。
    with pytest.raises(InvalidArgumentError):
        HeroMutationRequest(
            mutation_id="mut-1",
            operation=HERO_MUTATION_OPERATION,
            action=HeroMutationAction.ARCHIVE,
            context=ctx(),
            previous=previous,
            current=None,
        )


def test_request_delete_shape_and_draft_only() -> None:
    draft_target = draft()
    request = HeroMutationRequest(
        mutation_id="mut-1",
        operation=HERO_MUTATION_OPERATION,
        action=HeroMutationAction.DELETE_DRAFT,
        context=ctx(),
        previous=draft_target,
        current=None,
    )
    assert request.previous is draft_target
    assert request.current is None
    # delete 不允许 current。
    with pytest.raises(InvalidArgumentError):
        HeroMutationRequest(
            mutation_id="mut-1",
            operation=HERO_MUTATION_OPERATION,
            action=HeroMutationAction.DELETE_DRAFT,
            context=ctx(),
            previous=draft_target,
            current=draft(),
        )
    # delete 只允许 DRAFT。
    with pytest.raises(InvalidStateError):
        HeroMutationRequest(
            mutation_id="mut-1",
            operation=HERO_MUTATION_OPERATION,
            action=HeroMutationAction.DELETE_DRAFT,
            context=ctx(),
            previous=ready_v12(),
            current=None,
        )


def test_request_rejects_garbage_identity_and_pending_submit() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        HeroMutationRequest(
            mutation_id="",
            operation=HERO_MUTATION_OPERATION,
            action=HeroMutationAction.ARCHIVE,
            context=ctx(),
            previous=draft(),
            current=draft(hero_version_id="hero-9999"),
        )
    assert exc.value.details["field"] == "mutation_id"
    # operation 必须严格等于冻结常数（不只是 token 形状合法）。
    for wrong_operation in ("NOT an op", "media.detail.update",
                            "media.hero.mutate.extra"):
        with pytest.raises(InvalidArgumentError) as exc:
            HeroMutationRequest(
                mutation_id="mut-1",
                operation=wrong_operation,
                action=HeroMutationAction.ARCHIVE,
                context=ctx(),
                previous=draft(),
                current=draft(hero_version_id="hero-9001"),
            )
        assert exc.value.details["field"] == "operation"
        assert exc.value.details["reason"] == "operation_mismatch"
        assert wrong_operation not in repr(exc.value.to_public())
    # 提交结果拒绝 pending。
    with pytest.raises(InvalidStateError):
        HeroSubmitResult(
            mutation_id="mut-1",
            product_key=PRODUCT_KEY,
            hero_version_id="hero-9001",
            status=MutationStatus.PENDING,
            replayed=False,
        )


def test_request_requires_non_empty_idempotency_key() -> None:
    """请求 DTO 独立要求 context.idempotency_key 非空（不回显任何值）。"""
    context_no_key = ctx(idempotency_key=None)
    with pytest.raises(InvalidArgumentError) as exc:
        HeroMutationRequest(
            mutation_id="mut-1",
            operation=HERO_MUTATION_OPERATION,
            action=HeroMutationAction.ARCHIVE,
            context=context_no_key,
            previous=draft(),
            current=draft(hero_version_id="hero-9001"),
        )
    assert exc.value.details["field"] == "idempotency_key"
    assert exc.value.details["reason"] == "idempotency_key_missing"


def test_reader_returning_different_identity_fails_closed() -> None:
    """reader 返回的版本 id 与请求 id 漂移 = 依赖身份违约。"""
    class DriftingReader:
        def get(self, hero_version_id: str) -> HeroVersion | None:
            return draft(hero_version_id="hero-otro")

    service, _fakes = build_ports(reader=DriftingReader())
    with pytest.raises(InvalidStateError) as exc:
        service.execute(base_command(action=HeroMutationAction.ARCHIVE))
    assert exc.value.details["reason"] == "reader_invalid"


def test_request_repr_redacted() -> None:
    previous = draft(version_name="Nombre_Privado")
    renamed = previous.rename("Otro_Privado", at=T1)
    request = HeroMutationRequest(
        mutation_id="mut-secreto",
        operation=HERO_MUTATION_OPERATION,
        action=HeroMutationAction.RENAME_DRAFT,
        context=ctx(),
        previous=previous,
        current=renamed,
    )
    assert "mut-secreto" not in repr(request)
    assert "Nombre_Privado" not in repr(request)


# ---------------------------------------------------------------------------
# 授权 / 门禁（任何 IO 之前，含 no-op）
# ---------------------------------------------------------------------------


def test_viewer_is_denied_before_any_read() -> None:
    service, fakes = build_ports(versions={"hero-9001": draft()})
    viewer = ctx(caps=(Capability.READ,))
    with pytest.raises(PermissionDeniedError) as exc:
        service.execute(base_command(action=HeroMutationAction.ARCHIVE,
                                     context=viewer))
    assert exc.value.public_code == ErrorCode.FORBIDDEN.value
    assert exc.value.details["reason"] == "product_write_required"
    assert fakes["reader"].calls == []
    assert fakes["contexts"].calls == []
    assert fakes["submitter"].requests == []
    assert fakes["gate"].calls == []


def test_maintenance_read_only_is_enforced_before_any_read() -> None:
    service, fakes = build_ports(versions={"hero-9001": draft()})
    assert isinstance(fakes["gate"], RecordingGate)
    fakes["gate"].error = PermissionDeniedError(
        "operation is not allowed while the system is in maintenance "
        "read-only mode",
        details={"reason": "maintenance_read_only"})
    with pytest.raises(PermissionDeniedError) as exc:
        service.execute(base_command(action=HeroMutationAction.ARCHIVE))
    assert exc.value.details["reason"] == "maintenance_read_only"
    assert fakes["reader"].calls == []
    assert fakes["submitter"].requests == []
    assert fakes["gate"].calls == [(ctx(), HERO_MUTATION_OPERATION)]


def test_no_change_content_cannot_bypass_capability_or_gate() -> None:
    service, fakes = build_ports(versions={"hero-9001": draft()})
    viewer = ctx(caps=(Capability.READ,))
    with pytest.raises(PermissionDeniedError):
        service.execute(base_command(action=HeroMutationAction.RENAME_DRAFT,
                                     context=viewer,
                                     version_name="首版主图"))
    fakes["gate"].error = PermissionDeniedError(
        "denied", details={"reason": "maintenance_read_only"})
    with pytest.raises(PermissionDeniedError):
        service.execute(base_command(action=HeroMutationAction.RENAME_DRAFT,
                                     version_name="首版主图"))
    assert fakes["reader"].calls == []
    assert fakes["submitter"].requests == []


# ---------------------------------------------------------------------------
# 版本读取：缺失 / 错 product / reader 违约
# ---------------------------------------------------------------------------


def test_missing_target_version_is_not_found() -> None:
    service, fakes = build_ports()
    with pytest.raises(NotFoundError) as exc:
        service.execute(base_command(action=HeroMutationAction.ARCHIVE))
    assert exc.value.public_code == ErrorCode.NOT_FOUND.value
    assert exc.value.details["reason"] == "version_missing"
    assert fakes["submitter"].requests == []


def test_reader_returning_wrong_type_fails_closed() -> None:
    class BadReader:
        def get(self, hero_version_id: str) -> object:
            return "not-a-version"

    service, _fakes = build_ports(reader=BadReader())  # type: ignore[arg-type]
    with pytest.raises(InvalidStateError) as exc:
        service.execute(base_command(action=HeroMutationAction.ARCHIVE))
    assert exc.value.details["reason"] == "reader_invalid"


def test_create_draft_invalid_name_fails_before_submit() -> None:
    service, fakes = build_ports(clock=FixedClock([T1]))
    with pytest.raises(InvalidArgumentError) as exc:
        service.execute(base_command(
            action=HeroMutationAction.CREATE_DRAFT,
            hero_version_id="hero-nuevo",
            version_name="con espacio"))
    assert exc.value.details["reason"] == "hero_version_name_invalid"
    assert fakes["submitter"].requests == []


def test_rename_invalid_name_fails_before_submit() -> None:
    service, fakes = build_ports(versions={"hero-9001": draft()},
                                 clock=FixedClock([T1]))
    with pytest.raises(InvalidArgumentError) as exc:
        service.execute(base_command(
            action=HeroMutationAction.RENAME_DRAFT,
            version_name="invalido!"))
    assert exc.value.details["reason"] == "hero_version_name_invalid"
    assert fakes["submitter"].requests == []


def test_reader_version_product_mismatch_fails_closed() -> None:
    service, _fakes = build_ports(versions={
        "hero-9001": draft(product_key=OTHER_PRODUCT)})
    with pytest.raises(InvalidStateError) as exc:
        service.execute(base_command(action=HeroMutationAction.ARCHIVE))
    assert exc.value.details["reason"] == "product_key_mismatch"
    assert "poleras-algodon" not in repr(exc.value.to_public())


# ---------------------------------------------------------------------------
# CREATE_DRAFT / CLONE_DRAFT
# ---------------------------------------------------------------------------


def test_create_draft_generates_empty_draft_with_clock_time() -> None:
    service, fakes = build_ports(clock=FixedClock([T1]))
    command = base_command(
        action=HeroMutationAction.CREATE_DRAFT,
        hero_version_id="hero-nuevo",
        version_name="Borrador_Nuevo",
        mutation_id="mut-create-1",
    )
    result = service.execute(command)
    assert result.status is HeroMutationApplyStatus.APPLIED
    assert result.replayed is False
    assert result.product_key == PRODUCT_KEY
    assert result.hero_version_id == "hero-nuevo"
    assert result.mutation_id == "mut-create-1"
    assert len(fakes["submitter"].requests) == 1
    request = fakes["submitter"].requests[0]
    assert request.action is HeroMutationAction.CREATE_DRAFT
    assert request.previous is None
    assert request.current is not None
    assert request.current.status is HeroVersionStatus.DRAFT
    assert request.current.bindings == ()
    assert request.current.hero_version_id == "hero-nuevo"
    assert request.current.product_key == PRODUCT_KEY
    assert request.current.version_name == "Borrador_Nuevo"
    assert request.current.created_by == "alice"
    assert request.current.created_at == T1
    assert request.current.updated_at == T1
    # CREATE 不读取任何版本 / 商品上下文。
    assert fakes["reader"].calls == []
    assert fakes["contexts"].calls == []


def test_clone_draft_rejects_missing_source_and_wrong_product() -> None:
    service, fakes = build_ports()
    with pytest.raises(NotFoundError):
        service.execute(base_command(
            action=HeroMutationAction.CLONE_DRAFT,
            hero_version_id="hero-copia",
            source_version_id="hero-inexistente",
            version_name="Copia"))
    # 来源属另一商品 → fail-closed。
    service2, fakes2 = build_ports(versions={
        "hero-origen": draft(hero_version_id="hero-origen",
                             product_key=OTHER_PRODUCT,
                             bindings=(binding("v1", 1),))})
    with pytest.raises(InvalidStateError) as exc:
        service2.execute(base_command(
            action=HeroMutationAction.CLONE_DRAFT,
            product_key=PRODUCT_KEY,
            hero_version_id="hero-copia",
            source_version_id="hero-origen",
            version_name="Copia"))
    assert exc.value.details["reason"] == "product_key_mismatch"
    assert fakes2["submitter"].requests == []


def test_clone_draft_rejects_draft_source_via_domain() -> None:
    service, fakes = build_ports(versions={
        "hero-origen": draft(hero_version_id="hero-origen",
                             bindings=(binding("v1", 1),))})
    with pytest.raises(InvalidStateError) as exc:
        service.execute(base_command(
            action=HeroMutationAction.CLONE_DRAFT,
            hero_version_id="hero-copia",
            source_version_id="hero-origen",
            version_name="Copia"))
    assert exc.value.details["reason"] == "clone_requires_ready_or_archived"
    assert fakes["submitter"].requests == []


def test_clone_draft_success_reuses_bindings_and_sets_source() -> None:
    service, fakes = build_ports(
        versions={"hero-origen": ready_v12(hero_version_id="hero-origen")},
        clock=FixedClock([T1]),
    )
    result = service.execute(base_command(
        action=HeroMutationAction.CLONE_DRAFT,
        hero_version_id="hero-copia",
        source_version_id="hero-origen",
        version_name="Copia_2",
        mutation_id="mut-clone-1"))
    assert result.status is HeroMutationApplyStatus.APPLIED
    request = fakes["submitter"].requests[0]
    assert request.action is HeroMutationAction.CLONE_DRAFT
    assert request.previous is None
    assert request.source_version_id == "hero-origen"
    assert request.current is not None
    assert request.current.status is HeroVersionStatus.DRAFT
    assert request.current.hero_version_id == "hero-copia"
    assert request.current.product_key == PRODUCT_KEY
    assert request.current.version_name == "Copia_2"
    assert request.current.created_by == "alice"
    assert request.current.created_at == T1
    # 复用来源绑定（同一 HeroVersionBinding 引用 = 内容寻址复用，不复制 Blob）。
    assert request.current.bindings == ready_v12().bindings
    assert fakes["reader"].calls == ["hero-origen"]


# ---------------------------------------------------------------------------
# RENAME_DRAFT
# ---------------------------------------------------------------------------


def test_rename_draft_submits_save_with_previous_and_current() -> None:
    target = draft(version_name="Antiguo")
    service, fakes = build_ports(versions={"hero-9001": target},
                                 clock=FixedClock([T1]))
    result = service.execute(base_command(
        action=HeroMutationAction.RENAME_DRAFT,
        version_name="Nuevo_Nombre",
        mutation_id="mut-rename-1"))
    assert result.status is HeroMutationApplyStatus.APPLIED
    request = fakes["submitter"].requests[0]
    assert request.action is HeroMutationAction.RENAME_DRAFT
    assert request.previous is target
    assert request.current is not None
    assert request.current.hero_version_id == target.hero_version_id
    assert request.current.product_key == target.product_key
    assert request.current.version_name == "Nuevo_Nombre"
    assert request.current.updated_at == T1
    assert request.current.created_by == target.created_by
    assert request.current.created_at == target.created_at
    assert fakes["reader"].calls == ["hero-9001"]
    assert fakes["contexts"].calls == []


def test_rename_to_same_name_is_no_change_zero_submit() -> None:
    service, fakes = build_ports(versions={"hero-9001": draft()},
                                 clock=FixedClock([T1]))
    result = service.execute(base_command(
        action=HeroMutationAction.RENAME_DRAFT,
        version_name="首版主图"))
    assert result.status is HeroMutationApplyStatus.NO_CHANGE
    assert result.mutation_id is None
    assert result.replayed is False
    assert result.hero_version_id == "hero-9001"
    assert fakes["submitter"].requests == []


def test_rename_ready_version_is_rejected_by_domain() -> None:
    service, fakes = build_ports(versions={"hero-9001": ready_v12()},
                                 clock=FixedClock([T1]))
    with pytest.raises(InvalidStateError) as exc:
        service.execute(base_command(
            action=HeroMutationAction.RENAME_DRAFT,
            version_name="Nuevo"))
    assert exc.value.details["reason"] == "rename_requires_draft"
    assert fakes["submitter"].requests == []


# ---------------------------------------------------------------------------
# SET_BINDING（Product context / Blob 校验）
# ---------------------------------------------------------------------------


def test_set_binding_success_with_active_variant_and_blob() -> None:
    target = draft()
    service, fakes = build_ports(
        versions={"hero-9001": target},
        contexts={PRODUCT_KEY: product_context()},
        clock=FixedClock([T1]),
    )
    fakes["blobs"].add(sha(3))
    result = service.execute(base_command(
        action=HeroMutationAction.SET_BINDING,
        binding=binding("v1", 3),
        mutation_id="mut-set-1"))
    assert result.status is HeroMutationApplyStatus.APPLIED
    request = fakes["submitter"].requests[0]
    assert request.action is HeroMutationAction.SET_BINDING
    assert request.previous is target
    assert request.current is not None
    assert request.current.bindings == (binding("v1", 3),)
    assert fakes["contexts"].calls == [PRODUCT_KEY]
    assert fakes["blobs"].checked == [sha(3)]


def test_set_binding_replaces_existing_binding_with_new_sha() -> None:
    target = draft(bindings=(binding("v1", 1),))
    service, fakes = build_ports(
        versions={"hero-9001": target},
        contexts={PRODUCT_KEY: product_context()},
        clock=FixedClock([T1]),
    )
    fakes["blobs"].add(sha(4))
    result = service.execute(base_command(
        action=HeroMutationAction.SET_BINDING,
        binding=binding("v1", 4)))
    assert result.status is HeroMutationApplyStatus.APPLIED
    request = fakes["submitter"].requests[0]
    assert request.current is not None
    assert request.current.bindings == (binding("v1", 4),)


def test_set_binding_same_sha_is_no_change_zero_submit() -> None:
    """同 SHA 重复绑定 = 内容 no-op → NO_CHANGE 零 submit。

    即使候选与现有绑定内容相同，服务仍须先读取并核验 Product context（商品
    存在、variant 已知且活动）与 MediaBlob 存在，全部通过后才返回 NO_CHANGE。
    """
    target = draft(bindings=(binding("v1", 1),))
    service, fakes = build_ports(
        versions={"hero-9001": target},
        contexts={PRODUCT_KEY: product_context()},
        clock=FixedClock([T1]),
    )
    fakes["blobs"].add(sha(1))
    result = service.execute(base_command(
        action=HeroMutationAction.SET_BINDING,
        binding=binding("v1", 1)))
    assert result.status is HeroMutationApplyStatus.NO_CHANGE
    assert fakes["submitter"].requests == []
    # no-op 仍先读取并核验 Product context 与 Blob。
    assert fakes["contexts"].calls == [PRODUCT_KEY]
    assert fakes["blobs"].checked == [sha(1)]


def test_set_binding_same_sha_product_missing_is_rejected() -> None:
    """同 SHA no-op 反例：product 上下文缺失 → NotFound（零 submit）。"""
    target = draft(bindings=(binding("v1", 1),))
    service, fakes = build_ports(versions={"hero-9001": target},
                                 clock=FixedClock([T1]))
    with pytest.raises(NotFoundError) as exc:
        service.execute(base_command(
            action=HeroMutationAction.SET_BINDING,
            binding=binding("v1", 1)))
    assert exc.value.details["reason"] == "product_missing"
    assert fakes["submitter"].requests == []


def test_set_binding_same_sha_inactive_variant_is_rejected() -> None:
    """同 SHA no-op 反例：variant 已知但当前非活动 → InvalidState（零 submit）。"""
    target = draft(bindings=(binding("v1", 1),))
    service, fakes = build_ports(
        versions={"hero-9001": target},
        contexts={PRODUCT_KEY: product_context(
            variant_ids=frozenset({"v1", "v2"}),
            active_variant_ids=frozenset({"v2"}))},
        clock=FixedClock([T1]),
    )
    with pytest.raises(InvalidStateError) as exc:
        service.execute(base_command(
            action=HeroMutationAction.SET_BINDING,
            binding=binding("v1", 1)))
    assert exc.value.details["reason"] == "variant_inactive"
    assert fakes["submitter"].requests == []


def test_set_binding_same_sha_missing_blob_is_rejected() -> None:
    """同 SHA no-op 反例：Blob 缺失 → NotFound（零 submit）。"""
    target = draft(bindings=(binding("v1", 1),))
    service, fakes = build_ports(
        versions={"hero-9001": target},
        contexts={PRODUCT_KEY: product_context()},
        clock=FixedClock([T1]),
    )
    with pytest.raises(NotFoundError) as exc:
        service.execute(base_command(
            action=HeroMutationAction.SET_BINDING,
            binding=binding("v1", 1)))
    assert exc.value.details["reason"] == "media_blob_missing"
    assert fakes["submitter"].requests == []


def test_set_binding_product_missing_is_not_found() -> None:
    service, fakes = build_ports(versions={"hero-9001": draft()},
                                 clock=FixedClock([T1]))
    with pytest.raises(NotFoundError) as exc:
        service.execute(base_command(
            action=HeroMutationAction.SET_BINDING,
            binding=binding("v1", 3)))
    assert exc.value.details["reason"] == "product_missing"
    assert fakes["submitter"].requests == []


def test_set_binding_product_context_mismatch_fails_closed() -> None:
    service, _fakes = build_ports(
        versions={"hero-9001": draft()},
        contexts={PRODUCT_KEY: product_context(product_key=OTHER_PRODUCT)},
        clock=FixedClock([T1]),
    )
    with pytest.raises(InvalidStateError) as exc:
        service.execute(base_command(
            action=HeroMutationAction.SET_BINDING,
            binding=binding("v1", 3)))
    assert exc.value.details["reason"] == "context_invalid"
    assert "poleras-algodon" not in repr(exc.value.to_public())


def test_set_binding_unknown_variant_is_not_found() -> None:
    service, _fakes = build_ports(
        versions={"hero-9001": draft()},
        contexts={PRODUCT_KEY: product_context(
            variant_ids=frozenset({"v1", "v2"}))},
        clock=FixedClock([T1]),
    )
    with pytest.raises(NotFoundError) as exc:
        service.execute(base_command(
            action=HeroMutationAction.SET_BINDING,
            binding=binding("v999", 3)))
    assert exc.value.details["reason"] == "unknown_variant"
    assert "v999" not in repr(exc.value.to_public())


def test_set_binding_inactive_variant_is_invalid_state() -> None:
    service, _fakes = build_ports(
        versions={"hero-9001": draft()},
        contexts={PRODUCT_KEY: product_context(
            variant_ids=frozenset({"v1", "v2"}),
            active_variant_ids=frozenset({"v2"}))},
        clock=FixedClock([T1]),
    )
    with pytest.raises(InvalidStateError) as exc:
        service.execute(base_command(
            action=HeroMutationAction.SET_BINDING,
            binding=binding("v1", 3)))
    assert exc.value.details["reason"] == "variant_inactive"


def test_set_binding_missing_blob_is_not_found() -> None:
    service, _fakes = build_ports(
        versions={"hero-9001": draft()},
        contexts={PRODUCT_KEY: product_context()},
        clock=FixedClock([T1]),
    )
    with pytest.raises(NotFoundError) as exc:
        service.execute(base_command(
            action=HeroMutationAction.SET_BINDING,
            binding=binding("v1", 5)))
    assert exc.value.details["reason"] == "media_blob_missing"
    assert "050000" not in repr(exc.value.to_public())


def test_set_binding_ready_version_is_rejected_by_domain() -> None:
    service, fakes = build_ports(versions={"hero-9001": ready_v12()},
                                 clock=FixedClock([T1]))
    with pytest.raises(InvalidStateError) as exc:
        service.execute(base_command(
            action=HeroMutationAction.SET_BINDING,
            binding=binding("v1", 3)))
    assert exc.value.details["reason"] == "edit_requires_draft"
    assert fakes["submitter"].requests == []


# ---------------------------------------------------------------------------
# REMOVE_BINDING
# ---------------------------------------------------------------------------


def test_remove_binding_success_submits_save() -> None:
    target = draft(bindings=(binding("v1", 1), binding("v2", 2)))
    service, fakes = build_ports(versions={"hero-9001": target},
                                 clock=FixedClock([T1]))
    result = service.execute(base_command(
        action=HeroMutationAction.REMOVE_BINDING,
        variant_id="v1",
        mutation_id="mut-remove-1"))
    assert result.status is HeroMutationApplyStatus.APPLIED
    request = fakes["submitter"].requests[0]
    assert request.action is HeroMutationAction.REMOVE_BINDING
    assert request.previous is target
    assert request.current is not None
    assert request.current.bindings == (binding("v2", 2),)


def test_remove_unbound_variant_is_no_change_zero_submit() -> None:
    target = draft(bindings=(binding("v2", 2),))
    service, fakes = build_ports(versions={"hero-9001": target},
                                 clock=FixedClock([T1]))
    result = service.execute(base_command(
        action=HeroMutationAction.REMOVE_BINDING,
        variant_id="v1"))
    assert result.status is HeroMutationApplyStatus.NO_CHANGE
    assert fakes["submitter"].requests == []


# ---------------------------------------------------------------------------
# PROMOTE（Product context 活动集合）
# ---------------------------------------------------------------------------


def test_promote_reads_full_active_set_and_submits_ready() -> None:
    target = draft(bindings=(binding("v1", 1), binding("v2", 2)))
    service, fakes = build_ports(
        versions={"hero-9001": target},
        contexts={PRODUCT_KEY: product_context()},
        clock=FixedClock([T1]),
    )
    result = service.execute(base_command(
        action=HeroMutationAction.PROMOTE,
        mutation_id="mut-promote-1"))
    assert result.status is HeroMutationApplyStatus.APPLIED
    request = fakes["submitter"].requests[0]
    assert request.action is HeroMutationAction.PROMOTE
    assert request.previous is target
    assert request.current is not None
    assert request.current.status is HeroVersionStatus.READY
    assert request.current.updated_at == T1
    assert fakes["contexts"].calls == [PRODUCT_KEY]


def test_promote_missing_coverage_is_rejected_by_domain() -> None:
    target = draft(bindings=(binding("v1", 1),))  # v2 未绑定
    service, fakes = build_ports(
        versions={"hero-9001": target},
        contexts={PRODUCT_KEY: product_context()},
        clock=FixedClock([T1]),
    )
    with pytest.raises(InvalidStateError) as exc:
        service.execute(base_command(action=HeroMutationAction.PROMOTE))
    assert exc.value.details["reason"] == "missing_binding"
    assert fakes["submitter"].requests == []


def test_promote_product_missing_is_not_found() -> None:
    target = draft(bindings=(binding("v1", 1), binding("v2", 2)))
    service, _fakes = build_ports(versions={"hero-9001": target},
                                  clock=FixedClock([T1]))
    with pytest.raises(NotFoundError) as exc:
        service.execute(base_command(action=HeroMutationAction.PROMOTE))
    assert exc.value.details["reason"] == "product_missing"


def test_promote_ready_version_is_rejected_by_domain() -> None:
    service, fakes = build_ports(
        versions={"hero-9001": ready_v12()},
        contexts={PRODUCT_KEY: product_context()},
        clock=FixedClock([T1]),
    )
    with pytest.raises(InvalidStateError) as exc:
        service.execute(base_command(action=HeroMutationAction.PROMOTE))
    assert exc.value.details["reason"] == "promote_requires_draft"
    assert fakes["submitter"].requests == []


def test_promote_empty_active_variants_is_rejected_by_domain() -> None:
    target = draft()
    service, _fakes = build_ports(
        versions={"hero-9001": target},
        contexts={PRODUCT_KEY: product_context(
            active_variant_ids=frozenset())},
        clock=FixedClock([T1]),
    )
    with pytest.raises(InvalidArgumentError) as exc:
        service.execute(base_command(action=HeroMutationAction.PROMOTE))
    assert exc.value.details["reason"] == "empty_active_variants"


# ---------------------------------------------------------------------------
# ARCHIVE / DELETE_DRAFT
# ---------------------------------------------------------------------------


def test_archive_ready_submits_save_and_keeps_bindings() -> None:
    target = ready_v12()
    service, fakes = build_ports(versions={"hero-9001": target},
                                 clock=FixedClock([T1]))
    result = service.execute(base_command(
        action=HeroMutationAction.ARCHIVE,
        mutation_id="mut-archive-1"))
    assert result.status is HeroMutationApplyStatus.APPLIED
    request = fakes["submitter"].requests[0]
    assert request.action is HeroMutationAction.ARCHIVE
    assert request.previous is target
    assert request.current is not None
    assert request.current.status is HeroVersionStatus.ARCHIVED
    # 归档保留绑定（不隐式解绑 / 不删除 Blob）。
    assert request.current.bindings == target.bindings
    assert fakes["blobs"].checked == []


def test_archive_draft_is_rejected_by_domain() -> None:
    service, fakes = build_ports(versions={"hero-9001": draft()},
                                 clock=FixedClock([T1]))
    with pytest.raises(InvalidStateError) as exc:
        service.execute(base_command(action=HeroMutationAction.ARCHIVE))
    assert exc.value.details["reason"] == "archive_requires_ready"
    assert fakes["submitter"].requests == []


def test_delete_draft_submits_delete_shape() -> None:
    target = draft()
    service, fakes = build_ports(versions={"hero-9001": target},
                                 clock=FixedClock([T1]))
    result = service.execute(base_command(
        action=HeroMutationAction.DELETE_DRAFT,
        mutation_id="mut-delete-1"))
    assert result.status is HeroMutationApplyStatus.APPLIED
    request = fakes["submitter"].requests[0]
    assert request.action is HeroMutationAction.DELETE_DRAFT
    assert request.previous is target
    assert request.current is None
    # 删除不读取时钟、不删除 Blob、不读取 Product context。
    assert fakes["clock"].calls == []
    assert fakes["blobs"].checked == []
    assert fakes["contexts"].calls == []


def test_delete_ready_or_archived_is_invalid_state() -> None:
    service, fakes = build_ports(versions={"hero-9001": ready_v12()},
                                 clock=FixedClock([T1]))
    with pytest.raises(InvalidStateError) as exc:
        service.execute(base_command(action=HeroMutationAction.DELETE_DRAFT))
    assert exc.value.details["reason"] == "delete_requires_draft"
    assert fakes["submitter"].requests == []


def test_delete_missing_version_is_not_found() -> None:
    service, _fakes = build_ports()
    with pytest.raises(NotFoundError):
        service.execute(base_command(action=HeroMutationAction.DELETE_DRAFT))


# ---------------------------------------------------------------------------
# 提交器违约 / 时钟违约
# ---------------------------------------------------------------------------


def test_clock_failures_are_configuration_errors() -> None:
    service, fakes = build_ports(
        versions={"hero-9001": draft()},
        clock=FixedClock([ValueError("boom")]))
    with pytest.raises(ConfigurationError) as exc:
        service.execute(base_command(action=HeroMutationAction.ARCHIVE))
    assert exc.value.details["reason"] == "clock_failure"
    assert "boom" not in repr(exc.value.to_public())

    service2, _fakes = build_ports(
        versions={"hero-9001": draft()},
        clock=FixedClock(["2026-01-01"]))
    with pytest.raises(ConfigurationError) as exc:
        service2.execute(base_command(action=HeroMutationAction.ARCHIVE))
    assert exc.value.details["reason"] == "clock_invalid_type"

    naive = dt.datetime(2026, 1, 1, 8, 0, 0)
    service3, _fakes = build_ports(
        versions={"hero-9001": draft()},
        clock=FixedClock([naive]))
    with pytest.raises(ConfigurationError) as exc:
        service3.execute(base_command(action=HeroMutationAction.ARCHIVE))
    assert exc.value.details["reason"] == "clock_naive"


def test_submitter_wrong_return_type_fails_closed() -> None:
    class BadSubmitter:
        def execute(self, request: HeroMutationRequest) -> object:
            return "not-a-result"

    service, _fakes = build_ports(versions={"hero-9001": ready_v12()},
                                  clock=FixedClock([T1]),
                                  submitter=BadSubmitter())
    with pytest.raises(InvalidStateError) as exc:
        service.execute(base_command(action=HeroMutationAction.ARCHIVE))
    assert exc.value.details["reason"] == "submitter_invalid"


def test_submitter_identity_mismatch_fails_closed() -> None:
    class WrongIdentitySubmitter:
        def execute(self, request: HeroMutationRequest) -> HeroSubmitResult:
            return HeroSubmitResult(
                mutation_id="mut-otro",
                product_key=request.current.product_key
                if request.current is not None else PRODUCT_KEY,
                hero_version_id="hero-9001",
                status=MutationStatus.COMPLETED,
                replayed=False,
            )

    service, _fakes = build_ports(versions={"hero-9001": ready_v12()},
                                  clock=FixedClock([T1]),
                                  submitter=WrongIdentitySubmitter())
    with pytest.raises(InvalidStateError) as exc:
        service.execute(base_command(
            action=HeroMutationAction.ARCHIVE,
            mutation_id="mut-arch-1"))
    assert exc.value.details["reason"] == "submitter_invalid"


def test_submitter_stable_errors_propagate_unwrapped() -> None:
    """提交器抛出的既有稳定错误原样透传，不包装、不捕获异常 repr。"""
    from commerce_ops.application.contracts import ConflictError

    class ConflictSubmitter:
        def __init__(self) -> None:
            self.calls = 0

        def execute(self, request: HeroMutationRequest) -> HeroSubmitResult:
            self.calls += 1
            raise ConflictError(
                "this mutation id is already used by a different request",
                details={"reason": "duplicate_mutation_id"})

    submitter = ConflictSubmitter()
    service, fakes = build_ports(versions={"hero-9001": ready_v12()},
                                 clock=FixedClock([T1]),
                                 submitter=submitter)
    with pytest.raises(ConflictError) as exc:
        service.execute(base_command(
            action=HeroMutationAction.ARCHIVE,
            mutation_id="mut-arch-1"))
    assert exc.value.details["reason"] == "duplicate_mutation_id"
    # 提交器确实被恰一次调用（错误发生在提交器内）。
    assert submitter.calls == 1
    assert fakes["reader"].calls == ["hero-9001"]


# ---------------------------------------------------------------------------
# 幂等重放 / 重复请求透传 / needs_review 投影
# ---------------------------------------------------------------------------


def test_repeated_identical_create_rebuilds_same_request() -> None:
    """相同命令两次执行（同一固定时钟）重建相同请求并交给提交器。"""
    store: list[HeroMutationRequest] = []

    class ReplayingSubmitter:
        def __init__(self) -> None:
            self.count = 0

        def execute(self, request: HeroMutationRequest) -> HeroSubmitResult:
            store.append(request)
            self.count += 1
            replayed = self.count > 1
            return HeroSubmitResult(
                mutation_id=request.mutation_id,
                product_key=request.current.product_key,
                hero_version_id=request.current.hero_version_id,
                status=MutationStatus.COMPLETED,
                replayed=replayed,
            )

    submitter = ReplayingSubmitter()
    service, fakes = build_ports(clock=FixedClock([T0, T0]),
                                 submitter=submitter)
    command = base_command(
        action=HeroMutationAction.CREATE_DRAFT,
        hero_version_id="hero-replay",
        version_name="Replay",
        mutation_id="mut-replay-1")
    first = service.execute(command)
    second = service.execute(command)
    assert first.status is HeroMutationApplyStatus.APPLIED
    assert first.replayed is False
    assert second.status is HeroMutationApplyStatus.APPLIED
    assert second.replayed is True
    assert second.mutation_id == command.mutation_id
    assert second.hero_version_id == "hero-replay"
    assert len(store) == 2
    assert store[0] == store[1]
    assert store[0].current is not None and store[1].current is not None
    assert store[0].current.bindings == store[1].current.bindings
    assert store[0].current.created_at == store[1].current.created_at


def test_repeated_save_request_passthrough_replayed() -> None:
    """重复 save 请求仍重建同一请求并透传提交器；replayed 投影到结果。"""
    store: list[HeroMutationRequest] = []

    class ReplayingSubmitter:
        def __init__(self) -> None:
            self.count = 0

        def execute(self, request: HeroMutationRequest) -> HeroSubmitResult:
            store.append(request)
            self.count += 1
            return HeroSubmitResult(
                mutation_id=request.mutation_id,
                product_key=_identity_product(request),
                hero_version_id=_identity_version(request),
                status=MutationStatus.COMPLETED,
                replayed=self.count > 1,
            )

    target = draft(version_name="Antiguo")
    service, fakes = build_ports(
        versions={"hero-9001": target},
        clock=FixedClock([T1, T1]),
        submitter=ReplayingSubmitter(),
    )
    command = base_command(
        action=HeroMutationAction.RENAME_DRAFT,
        version_name="Nuevo",
        mutation_id="mut-rename-replay")
    first = service.execute(command)
    second = service.execute(command)
    assert first.replayed is False
    assert second.status is HeroMutationApplyStatus.APPLIED
    assert second.replayed is True
    assert len(store) == 2
    assert store[0] == store[1]
    # 服务只读取命令指定版本（两次同 id），从不读取 current/default。
    assert fakes["reader"].calls == ["hero-9001", "hero-9001"]


def test_needs_review_result_is_projected() -> None:
    class ReviewSubmitter:
        def execute(self, request: HeroMutationRequest) -> HeroSubmitResult:
            return HeroSubmitResult(
                mutation_id=request.mutation_id,
                product_key=_identity_product(request),
                hero_version_id=_identity_version(request),
                status=MutationStatus.NEEDS_REVIEW,
                replayed=True,
            )

    service, _fakes = build_ports(versions={"hero-9001": draft()},
                                  clock=FixedClock([T1]),
                                  submitter=ReviewSubmitter())
    result = service.execute(base_command(
        action=HeroMutationAction.RENAME_DRAFT,
        version_name="Nuevo"))
    assert result.status is HeroMutationApplyStatus.NEEDS_REVIEW
    assert result.replayed is True
    assert result.mutation_id == "mut-hero-0001"


# ---------------------------------------------------------------------------
# 公开投影 / 脱敏
# ---------------------------------------------------------------------------


def test_public_projection_never_leaks_media_content() -> None:
    noop_service, _noop_fakes = build_ports(
        versions={"hero-9001": draft(version_name="Nombre_Privado")},
        clock=FixedClock([T1]))
    service, fakes = build_ports(
        versions={"hero-9001": draft()},
        contexts={PRODUCT_KEY: product_context()},
        clock=FixedClock([T1]),
    )
    fakes["blobs"].add(sha(3))
    result = service.execute(base_command(
        action=HeroMutationAction.SET_BINDING,
        binding=binding("v1", 3),
        mutation_id="mut-set-1"))
    public = result.to_public()
    assert set(public) == {
        "status", "action", "product_key", "hero_version_id",
        "mutation_id", "replayed",
    }
    text = repr(public)
    assert sha(3) not in text
    assert "v1" not in text
    assert result.status.value == "applied"
    assert public["mutation_id"] == "mut-set-1"
    assert public["hero_version_id"] == "hero-9001"
    # NO_CHANGE 投影不含 mutation 身份。
    no_change = noop_service.execute(base_command(
        action=HeroMutationAction.RENAME_DRAFT,
        version_name="Nombre_Privado"))
    no_change_public = no_change.to_public()
    assert no_change_public["status"] == "no_change"
    assert no_change_public["mutation_id"] is None
    assert no_change_public["replayed"] is False


def test_result_constructor_fails_closed_on_inconsistent_shape() -> None:
    kwargs: dict[str, Any] = {
        "status": HeroMutationApplyStatus.NO_CHANGE,
        "action": HeroMutationAction.ARCHIVE,
        "product_key": PRODUCT_KEY,
        "hero_version_id": "hero-9001",
        "mutation_id": "mut-1",
    }
    with pytest.raises(InvalidArgumentError):
        HeroMutationResult(**kwargs)
    with pytest.raises(InvalidArgumentError):
        HeroMutationResult(
            status=HeroMutationApplyStatus.APPLIED,
            action=HeroMutationAction.ARCHIVE,
            product_key=PRODUCT_KEY,
            hero_version_id="hero-9001",
        )
    with pytest.raises(InvalidArgumentError):
        HeroMutationResult(
            status=HeroMutationApplyStatus.NO_CHANGE,
            action=HeroMutationAction.ARCHIVE,
            product_key=PRODUCT_KEY,
            hero_version_id="hero-9001",
            replayed=True,
        )


def test_error_messages_never_echo_dynamic_values() -> None:
    secret_name = "秘密名称 100"
    secret_id = "hero-top-secret"
    command = base_command(
        action=HeroMutationAction.RENAME_DRAFT,
        version_name=secret_name,
        hero_version_id=secret_id,
        mutation_id="mut-secret-1",
    )
    # 不存在版本 → NotFoundError，message/details 均不携带任何动态值。
    service, _fakes = build_ports()
    with pytest.raises(NotFoundError) as exc:
        service.execute(command)
    assert _not_echoed(secret_name, exc.value)
    assert _not_echoed(secret_id, exc.value)
    assert _not_echoed("mut-secret-1", exc.value)
    assert _not_echoed(PRODUCT_KEY, exc.value)


def test_product_context_dto_validation_and_redaction() -> None:
    context = product_context()
    assert context.product_key == PRODUCT_KEY
    assert context.is_active("v1")
    assert context.is_known("v2")
    assert "v1" not in repr(context)
    with pytest.raises(InvalidArgumentError):
        HeroProductContext(
            product_key=PRODUCT_KEY,
            variant_ids=frozenset({"v1"}),
            active_variant_ids=frozenset({"v1", "v2"}),
        )
    with pytest.raises(InvalidArgumentError):
        HeroProductContext(
            product_key="",
            variant_ids=frozenset({"v1"}),
            active_variant_ids=frozenset(),
        )
