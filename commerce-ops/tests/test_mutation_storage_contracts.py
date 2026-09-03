"""S1-04C2A Mutation UoW / Intent 只读存储合同测试（application/mutation/storage.py）。

覆盖：``MutationIntentRepository``（runtime_checkable Protocol，只暴露
``get(mutation_id)``，禁止公开 create/update/delete 以免绕过 UoW）与
``MutationUnitOfWork``（固定 ``create_pending(intent, journal, artifact)`` /
``finalize_success(metadata, audit_event, completed_at)``）的公共导出、精确
协议属性集、方法签名与类型引用、runtime 结构性 conform / non-conform、docstring
冻结语义（同事务原子、journal 必须 pending、artifact 必须是 Files Port
``RevisionSnapshotRepository.plan(snapshot)`` 的结果、
``journal.payload_ref == artifact.payload_ref``、artifact 的 product/revision
身份与两份内容哈希同 intent、mutation/operation/idempotency 一致、冲突用既有
稳定错误类型；finalize_success 的 metadata 目标 mutation、完成 Audit 必须为该
mutation 的 success 完成事件、任一步失败整体回滚、completed_at 由调用方显式提供
timezone-aware、合同不读取时钟、不定义路径/SQL/序列化），以及模块只含标准库与
既有 Application DTO/Protocol 导入、没有任何实现代码或调用。

本测试只用内存对象与模块源码 AST 静态检查，不执行任何 IO；不读取或写入任何正式
data root、workspace、state、secrets、日志或媒体文件。
"""

from __future__ import annotations

import ast
import datetime as dt
import importlib
import inspect
import sys
from pathlib import Path
from typing import get_type_hints

import pytest

import commerce_ops.application.mutation as mutation
from commerce_ops.application.audit import AuditEvent
from commerce_ops.application.contracts import (
    MutationJournalRecord,
    MutationStatus,
    RevisionMetadata,
    StagedRevisionArtifact,
)
from commerce_ops.application.mutation import (
    MutationIntent,
    MutationIntentRepository,
    MutationUnitOfWork,
)

_SRC = Path(__file__).resolve().parents[1] / "src"
_STORAGE_PATH = _SRC / "commerce_ops" / "application" / "mutation" / "storage.py"


def _storage_source() -> ast.Module:
    return ast.parse(_STORAGE_PATH.read_text(encoding="utf-8"), filename=str(_STORAGE_PATH))


# ------------------------------------------------------------------ 公共导出


def test_storage_symbols_exported_from_mutation_public_surface() -> None:
    assert "MutationIntentRepository" in mutation.__all__
    assert "MutationUnitOfWork" in mutation.__all__
    assert mutation.MutationIntentRepository is MutationIntentRepository
    assert mutation.MutationUnitOfWork is MutationUnitOfWork


def test_storage_module_import_adds_no_third_party_modules() -> None:
    before = set(sys.modules)
    importlib.import_module("commerce_ops.application.mutation.storage")
    newly_loaded = sorted(set(sys.modules) - before)
    third_party = [
        name
        for name in newly_loaded
        if not name.startswith("commerce_ops")
        and name not in sys.stdlib_module_names
        and not name.startswith("_")
    ]
    assert third_party == []


def test_storage_imports_only_stdlib_and_existing_application_contracts() -> None:
    """AST 导入审计：合同层只允许标准库 / __future__ / 既有 Application 包。"""
    tree = _storage_source()
    allowed_prefixes = (
        "commerce_ops.application.contracts",
        "commerce_ops.application.audit",
        "commerce_ops.application.mutation",
    )
    seen: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                seen.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0:
                assert node.module == "__future__" or (
                    node.module is not None and node.module in sys.stdlib_module_names
                ), f"absolute import outside stdlib: {node.module}"
                seen.append(node.module or "")
            else:
                package = "commerce_ops.application.mutation"
                parts = package.split(".")
                assert node.level <= len(parts)
                base = ".".join(parts[: len(parts) - node.level + 1])
                resolved = f"{base}.{node.module}" if node.module else base
                assert resolved.startswith(allowed_prefixes), (
                    f"import outside allowed Application packages: {resolved}"
                )
                assert not resolved.startswith("commerce_ops.infrastructure")
                seen.append(resolved)
    assert len(seen) >= 4  # __future__ + .contracts + ..contracts + ..audit
    assert all(not name.startswith("commerce_ops.infrastructure") for name in seen)


def test_storage_module_contains_only_protocol_declarations() -> None:
    """模块体只能是 docstring + imports + 两个 Protocol 类；类内只允许 docstring
    与纯 stub 方法（无赋值、无调用、无实现逻辑，因此不可能定义路径/SQL/时钟/序列化）。"""
    tree = _storage_source()
    class_names: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            continue  # 模块 docstring
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            continue
        assert isinstance(node, ast.ClassDef), f"unexpected module statement: {type(node).__name__}"
        class_names.append(node.name)
        assert node.name in {"MutationIntentRepository", "MutationUnitOfWork"}
        decorators = {d.id for d in node.decorator_list if isinstance(d, ast.Name)}
        assert "runtime_checkable" in decorators
        assert any(isinstance(base, ast.Name) and base.id == "Protocol" for base in node.bases)
        for stmt in node.body:
            if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and isinstance(
                stmt.value.value, str
            ):
                continue  # 类 docstring
            assert isinstance(stmt, ast.FunctionDef), (
                f"{node.name} body must only declare methods, got {type(stmt).__name__}"
            )
            # 方法体只允许 docstring + 可选的裸 Ellipsis（纯声明桩）
            for sub in stmt.body:
                if isinstance(sub, ast.Expr) and isinstance(sub.value, ast.Constant) and isinstance(
                    sub.value.value, str
                ):
                    continue
                assert isinstance(sub, ast.Expr) and isinstance(sub.value, ast.Constant) and sub.value.value is Ellipsis
    assert class_names == ["MutationIntentRepository", "MutationUnitOfWork"]
    # 全文件不允许任何函数调用 / 赋值语句（无时钟读取、无存储调用、无实现）
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)]
    assigns = [node for node in ast.walk(tree) if isinstance(node, ast.Assign) or isinstance(node, ast.AnnAssign)]
    assert calls == []
    assert assigns == []


def test_module_docstring_declares_pure_contract_boundaries() -> None:
    module_doc = mutation.storage.__doc__ or ""
    assert module_doc
    for token in (
        "MutationIntentRepository",
        "MutationUnitOfWork",
        "不读取时钟",
        "timezone-aware",
        "completed_at",
        "路径",
        "SQL",
        "序列化",
        "infrastructure",
        "同一事务",
        "回滚",
    ):
        assert token in module_doc, f"module docstring must freeze: {token}"


# ------------------------------------------------------------------ 协议面


def test_intent_repository_is_runtime_checkable_and_get_only() -> None:
    assert hasattr(MutationIntentRepository, "__protocol_attrs__")
    assert set(MutationIntentRepository.__protocol_attrs__) == {"get"}


def test_intent_repository_forbids_public_writes() -> None:
    """只读 Port：任何公开写方法都不得出现在协议面上（防绕过 UoW）。"""
    attrs = set(MutationIntentRepository.__protocol_attrs__)
    assert "get" in attrs
    for write_name in ("create", "update", "delete", "save", "put", "upsert", "insert"):
        assert write_name not in attrs


def test_unit_of_work_protocol_surface_is_frozen() -> None:
    assert hasattr(MutationUnitOfWork, "__protocol_attrs__")
    assert set(MutationUnitOfWork.__protocol_attrs__) == {"create_pending", "finalize_success"}


def test_unit_of_work_exposes_no_read_or_repository_methods() -> None:
    attrs = set(MutationUnitOfWork.__protocol_attrs__)
    for other in ("get", "list", "create", "update", "delete", "mark_completed"):
        assert other not in attrs


# ------------------------------------------------------------------ 运行时结构性 conform


class _FakeIntentRepository:
    """最小结构性桩：只声明协议要求的方法；不含任何存储语义 / IO。"""

    def get(self, mutation_id: str) -> MutationIntent | None:
        return None


class _IntentRepositoryWithWriteExtras:
    """实现对象允许额外写方法；协议本身不暴露它们（见 __protocol_attrs__ 断言）。"""

    def get(self, mutation_id: str) -> MutationIntent | None:
        return None

    def create(self, intent: MutationIntent) -> None: ...
    def delete(self, mutation_id: str) -> None: ...


class _NoGetRepository:
    def put(self, intent: MutationIntent) -> None: ...


class _FakeUnitOfWork:
    def create_pending(
        self,
        intent: MutationIntent,
        journal: MutationJournalRecord,
        artifact: StagedRevisionArtifact,
    ) -> MutationJournalRecord:
        return journal

    def finalize_success(
        self,
        metadata: RevisionMetadata,
        audit_event: AuditEvent,
        completed_at: dt.datetime,
    ) -> MutationJournalRecord:
        return _completed_journal()


class _UnitOfWorkMissingCreate:
    def finalize_success(
        self,
        metadata: RevisionMetadata,
        audit_event: AuditEvent,
        completed_at: dt.datetime,
    ) -> MutationJournalRecord:
        return _completed_journal()


class _UnitOfWorkMissingFinalize:
    def create_pending(
        self,
        intent: MutationIntent,
        journal: MutationJournalRecord,
        artifact: StagedRevisionArtifact,
    ) -> MutationJournalRecord:
        return journal


def _completed_journal() -> MutationJournalRecord:
    return MutationJournalRecord(
        mutation_id="mut-0001",
        operation="product.apply",
        status=MutationStatus.COMPLETED,
        idempotency_key="idem-0001",
        payload_ref="stage-0001",
        created_at=_at(),
        updated_at=_at(seconds=1),
        completed_at=_at(seconds=1),
    )


def _at(seconds: int = 0) -> dt.datetime:
    return dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=dt.timezone.utc) + dt.timedelta(seconds=seconds)


def test_protocols_are_runtime_checkable_structural() -> None:
    # runtime_checkable：对 conforming 桩 isinstance 成立；缺方法的面结构上不成立
    assert isinstance(_FakeIntentRepository(), MutationIntentRepository)
    assert isinstance(_IntentRepositoryWithWriteExtras(), MutationIntentRepository)
    assert not isinstance(_NoGetRepository(), MutationIntentRepository)
    assert isinstance(_FakeUnitOfWork(), MutationUnitOfWork)
    assert not isinstance(_UnitOfWorkMissingCreate(), MutationUnitOfWork)
    assert not isinstance(_UnitOfWorkMissingFinalize(), MutationUnitOfWork)


# ------------------------------------------------------------------ 方法签名


def test_intent_repository_get_signature() -> None:
    hints = get_type_hints(MutationIntentRepository.get)
    assert hints["mutation_id"] is str
    assert hints["return"] == MutationIntent | None
    params = inspect.signature(MutationIntentRepository.get).parameters
    assert list(params) == ["self", "mutation_id"]


def test_create_pending_signature() -> None:
    hints = get_type_hints(MutationUnitOfWork.create_pending)
    assert hints["intent"] is MutationIntent
    assert hints["journal"] is MutationJournalRecord
    assert hints["artifact"] is StagedRevisionArtifact
    assert hints["return"] is MutationJournalRecord
    params = inspect.signature(MutationUnitOfWork.create_pending).parameters
    assert list(params) == ["self", "intent", "journal", "artifact"]
    # 三个参数都必须由调用方提供（无缺省）
    for name in ("intent", "journal", "artifact"):
        assert params[name].default is inspect.Parameter.empty


def test_finalize_success_signature() -> None:
    hints = get_type_hints(MutationUnitOfWork.finalize_success)
    assert hints["metadata"] is RevisionMetadata
    assert hints["audit_event"] is AuditEvent
    assert hints["completed_at"] is dt.datetime
    assert hints["return"] is MutationJournalRecord
    params = inspect.signature(MutationUnitOfWork.finalize_success).parameters
    assert list(params) == ["self", "metadata", "audit_event", "completed_at"]
    # completed_at 必须由调用方显式提供（无缺省 → 合同不替调用方取时钟）
    assert params["metadata"].default is inspect.Parameter.empty
    assert params["audit_event"].default is inspect.Parameter.empty
    assert params["completed_at"].default is inspect.Parameter.empty


# ------------------------------------------------------------------ docstring 冻结语义


def test_intent_repository_docstring_declares_read_only_via_uow() -> None:
    doc = MutationIntentRepository.__doc__ or ""
    for token in ("MutationIntent", "get", "UoW", "只暴露", "禁止", "create", "update", "delete", "绕过"):
        assert token in doc
    get_doc = MutationIntentRepository.get.__doc__ or ""
    assert "mutation_id" in get_doc
    assert "None" in get_doc


def test_create_pending_docstring_freezes_atomic_semantics() -> None:
    doc = MutationUnitOfWork.create_pending.__doc__ or ""
    for token in (
        "同一事务",
        "原子",
        "pending",
        "PENDING",
        "artifact",
        "StagedRevisionArtifact",
        "payload_ref",
        "plan",
        "product_key",
        "revision_id",
        "product_sha256",
        "media_manifest_sha256",
        "相同",
        "mutation_id",
        "operation",
        "idempotency",
        "一致",
        "ConflictError",
        "IdempotencyConflictError",
        "InvalidArgumentError",
        "InvalidStateError",
    ):
        assert token in doc, f"create_pending docstring must freeze: {token}"


def test_create_pending_docstring_freezes_plan_artifact_invariants() -> None:
    """Codex 收紧合同：create_pending 必须显式接收 Files Port plan 的 artifact。

    docstring 必须冻结：artifact 出自 ``RevisionSnapshotRepository.plan(snapshot)``
    （本层不自行派生 payload_ref）；``journal.payload_ref == artifact.payload_ref``；
    artifact 的 product_key/revision_id/两份 sha256 与 intent 相同；
    journal/intent 的 mutation_id/operation/idempotency 一致。
    """
    doc = MutationUnitOfWork.create_pending.__doc__ or ""
    # artifact 出处：Files Port plan(snapshot) 的结果，UoW 不复制 Files 派生算法
    assert "RevisionSnapshotRepository.plan" in doc
    assert "plan(snapshot)" in doc
    assert "不自行派生" in doc
    # payload_ref 一致性：journal.payload_ref == artifact.payload_ref（且非空）
    assert "journal.payload_ref" in doc
    assert "artifact.payload_ref" in doc
    # artifact 与 intent 的身份/哈希一致：product_key / revision_id / 两份 sha256
    for token in (
        "``product_key``",
        "``revision_id``",
        "``product_sha256``",
        "``media_manifest_sha256``",
        "相同",
    ):
        assert token in doc
    # journal/intent 幂等键与 mutation 身份一致
    assert "mutation_id" in doc
    assert "operation" in doc
    assert "idempotency_key" in doc
    assert "一致" in doc
    # 冲突仍用既有稳定错误类型
    assert "ConflictError" in doc
    assert "IdempotencyConflictError" in doc


def test_finalize_success_docstring_freezes_atomic_semantics() -> None:
    doc = MutationUnitOfWork.finalize_success.__doc__ or ""
    for token in (
        "同一事务",
        "原子",
        "回滚",
        "metadata",
        "mutation_id",
        "Audit",
        "success",
        "pending",
        "completed",
        "completed_at",
        "timezone-aware",
        "显式",
        "NotFoundError",
        "InvalidStateError",
        "ConflictError",
        "build_completion_audit_event",
    ):
        assert token in doc, f"finalize_success docstring must freeze: {token}"


def test_unit_of_work_class_docstring_freezes_contract_boundaries() -> None:
    doc = MutationUnitOfWork.__doc__ or ""
    for token in ("create_pending", "finalize_success", "completed_at", "timezone-aware", "不读取时钟", "回滚"):
        assert token in doc, f"MutationUnitOfWork docstring must freeze: {token}"
