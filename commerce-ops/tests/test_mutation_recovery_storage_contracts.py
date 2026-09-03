"""S1-04D 启动恢复专用 Mutation UoW 合同测试（application/mutation/recovery_storage.py）。

覆盖：``MutationRecoveryUnitOfWork``（runtime_checkable Protocol，公共面**只**暴露
``resume_success(metadata, audit_event, completed_at) -> MutationJournalRecord``，
与正常提交 ``MutationUnitOfWork`` 分离、不得放宽 ``finalize_success`` 的严格
INSERT 语义）的公共导出、精确协议属性集、方法签名与类型引用、runtime 结构性
conform / non-conform（含与正常 UoW 的双向不互认）、纯合同 AST 边界（模块只含
docstring + 标准库/既有 Application 导入 + 单个 Protocol 类；方法为 docstring +
裸 Ellipsis 纯桩；无任何调用/赋值/实现代码），以及 docstring 冻结语义（同一事务
内读 pending journal + immutable intent、metadata/audit **缺失则插入、已存在则与
确定性预期逐字段精确一致**、既有匹配记录不得重复插入/不得被改写、journal
pending→completed、任一步冲突或失败**整体回滚**、``build_completion_audit_event``
确定性重建与 ``journal.created_at`` 恢复时间锚、``completed_at`` 由调用方显式提供
timezone-aware、合同不读取时钟、返回最终 completed journal）。

本测试只用内存对象与模块源码 AST 静态检查，不执行任何 IO；不读取或写入任何正式
data root、workspace、state、secrets、日志或媒体文件；不使用 except
Exception/pass 或条件 skip 掩盖失败。
"""

from __future__ import annotations

import ast
import datetime as dt
import importlib
import inspect
import sys
from pathlib import Path
from typing import get_type_hints

import commerce_ops.application.mutation as mutation
from commerce_ops.application.audit import AuditEvent
from commerce_ops.application.contracts import (
    MutationJournalRecord,
    MutationStatus,
    RevisionMetadata,
)
from commerce_ops.application.mutation import (
    MutationIntentRepository,
    MutationRecoveryUnitOfWork,
    MutationUnitOfWork,
)

_SRC = Path(__file__).resolve().parents[1] / "src"
_RECOVERY_STORAGE_PATH = _SRC / "commerce_ops" / "application" / "mutation" / "recovery_storage.py"


def _recovery_storage_source() -> ast.Module:
    return ast.parse(
        _RECOVERY_STORAGE_PATH.read_text(encoding="utf-8"), filename=str(_RECOVERY_STORAGE_PATH)
    )


# ------------------------------------------------------------------ 公共导出


def test_recovery_symbol_exported_from_mutation_public_surface() -> None:
    assert "MutationRecoveryUnitOfWork" in mutation.__all__
    assert mutation.MutationRecoveryUnitOfWork is MutationRecoveryUnitOfWork


def test_recovery_module_import_adds_no_third_party_modules() -> None:
    before = set(sys.modules)
    importlib.import_module("commerce_ops.application.mutation.recovery_storage")
    newly_loaded = sorted(set(sys.modules) - before)
    third_party = [
        name
        for name in newly_loaded
        if not name.startswith("commerce_ops")
        and name not in sys.stdlib_module_names
        and not name.startswith("_")
    ]
    assert third_party == []


def test_recovery_imports_only_stdlib_and_existing_application_contracts() -> None:
    """AST 导入审计：合同层只允许标准库 / __future__ / 既有 Application 包。"""
    tree = _recovery_storage_source()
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
                assert not resolved.startswith("commerce_ops.application.system")
                seen.append(resolved)
    assert len(seen) >= 4  # __future__ + typing + datetime + ..contracts + ..audit
    assert all(not name.startswith("commerce_ops.infrastructure") for name in seen)
    assert all("sqlite" not in name.lower() for name in seen)


def test_recovery_module_contains_only_protocol_declaration() -> None:
    """模块体只能是 docstring + imports + 单个 Protocol 类；类内只允许 docstring
    与纯 stub 方法（无赋值、无调用、无实现逻辑，因此不可能定义路径/SQL/时钟/序列化
    或放宽正常提交语义）。"""
    tree = _recovery_storage_source()
    class_names: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(
            node.value.value, str
        ):
            continue  # 模块 docstring
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            continue
        assert isinstance(node, ast.ClassDef), f"unexpected module statement: {type(node).__name__}"
        class_names.append(node.name)
        assert node.name == "MutationRecoveryUnitOfWork"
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
            assert stmt.name == "resume_success"
            # 方法体只允许 docstring + 可选的裸 Ellipsis（纯声明桩）
            for sub in stmt.body:
                if isinstance(sub, ast.Expr) and isinstance(sub.value, ast.Constant) and isinstance(
                    sub.value.value, str
                ):
                    continue
                assert isinstance(sub, ast.Expr) and isinstance(
                    sub.value, ast.Constant
                ) and sub.value.value is Ellipsis
    assert class_names == ["MutationRecoveryUnitOfWork"]
    # 全文件不允许任何函数调用 / 赋值语句（无时钟读取、无存储调用、无实现代码）
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)]
    assigns = [
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign))
    ]
    assert calls == []
    assert assigns == []


def test_recovery_module_docstring_declares_pure_contract_boundaries() -> None:
    module_doc = mutation.recovery_storage.__doc__ or ""
    assert module_doc
    for token in (
        "MutationRecoveryUnitOfWork",
        "resume_success",
        "不读取时钟",
        "timezone-aware",
        "completed_at",
        "路径",
        "SQL",
        "序列化",
        "infrastructure",
        "同一事务",
        "回滚",
        "storage.py",
        "MutationUnitOfWork",
        "不修改",
        "不放松",
        "finalize_success",
        "INSERT",
        "缺失则插入",
        "精确一致",
        "重复插入",
        "幂等",
    ):
        assert token in module_doc, f"module docstring must freeze: {token}"


# ------------------------------------------------------------------ 协议面


def test_recovery_uow_protocol_surface_is_frozen() -> None:
    """恢复 UoW 公共面只暴露 resume_success 一个方法。"""
    assert hasattr(MutationRecoveryUnitOfWork, "__protocol_attrs__")
    assert set(MutationRecoveryUnitOfWork.__protocol_attrs__) == {"resume_success"}


def test_recovery_uow_exposes_no_normal_commit_or_storage_methods() -> None:
    """与正常提交 UoW / Repository 面完全分离：不得出现正常提交或读写方法。"""
    attrs = set(MutationRecoveryUnitOfWork.__protocol_attrs__)
    assert "resume_success" in attrs
    for other in (
        "create_pending",
        "finalize_success",
        "get",
        "list",
        "create",
        "update",
        "delete",
        "save",
        "put",
        "upsert",
        "insert",
        "mark_completed",
        "mark_needs_review",
    ):
        assert other not in attrs, f"recovery UoW must not expose: {other}"


def test_normal_uow_surface_excludes_resume_success() -> None:
    """双向分离：正常提交 MutationUnitOfWork 的面不得出现恢复专用方法。"""
    assert hasattr(MutationUnitOfWork, "__protocol_attrs__")
    assert set(MutationUnitOfWork.__protocol_attrs__) == {"create_pending", "finalize_success"}
    assert "resume_success" not in set(MutationUnitOfWork.__protocol_attrs__)


def test_recovery_uow_is_runtime_checkable_protocol() -> None:
    import typing

    assert isinstance(MutationRecoveryUnitOfWork, type)
    assert issubclass(MutationRecoveryUnitOfWork, typing.Protocol)
    assert getattr(MutationRecoveryUnitOfWork, "_is_protocol", False)
    assert getattr(MutationRecoveryUnitOfWork, "_is_runtime_protocol", False)


# ------------------------------------------------------------------ 运行时结构性 conform


class _FakeRecoveryUnitOfWork:
    """最小结构性桩：只声明协议要求的方法；不含任何存储语义 / IO。"""

    def resume_success(
        self,
        metadata: RevisionMetadata,
        audit_event: AuditEvent,
        completed_at: dt.datetime,
    ) -> MutationJournalRecord:
        return _completed_journal()


class _RecoveryMissingResume:
    """只有正常提交方法、缺 resume_success —— 不得 conform 恢复 UoW。"""

    def create_pending(self, *args: object, **kwargs: object) -> MutationJournalRecord:  # type: ignore[misc]
        return _completed_journal()

    def finalize_success(
        self,
        metadata: RevisionMetadata,
        audit_event: AuditEvent,
        completed_at: dt.datetime,
    ) -> MutationJournalRecord:
        return _completed_journal()


class _NormalOnlyUnitOfWork:
    """只实现正常提交 MutationUnitOfWork 两个方法的桩。"""

    def create_pending(self, *args: object, **kwargs: object) -> MutationJournalRecord:  # type: ignore[misc]
        return _completed_journal()

    def finalize_success(
        self,
        metadata: RevisionMetadata,
        audit_event: AuditEvent,
        completed_at: dt.datetime,
    ) -> MutationJournalRecord:
        return _completed_journal()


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


def test_recovery_protocol_is_runtime_checkable_structural() -> None:
    # runtime_checkable：对 conforming 桩 isinstance 成立；缺方法的桩不成立
    assert isinstance(_FakeRecoveryUnitOfWork(), MutationRecoveryUnitOfWork)
    assert not isinstance(_RecoveryMissingResume(), MutationRecoveryUnitOfWork)


def test_recovery_and_normal_uow_are_structurally_disjoint() -> None:
    """恢复 UoW 与正常提交 UoW 结构上互不认领（面分离的运行时保证）。"""
    # 只实现正常提交方法的桩不得被当作恢复 UoW
    assert not isinstance(_NormalOnlyUnitOfWork(), MutationRecoveryUnitOfWork)
    # 只实现 resume_success 的桩不得被当作正常提交 UoW / Intent 只读 Repository
    assert not isinstance(_FakeRecoveryUnitOfWork(), MutationUnitOfWork)
    assert not isinstance(_FakeRecoveryUnitOfWork(), MutationIntentRepository)


def test_recovery_conforming_object_may_carry_implementation_helpers() -> None:
    """conform 判定只检查协议面方法存在；实现对象允许额外私有辅助方法。"""

    class _RecoveryWithHelpers:
        def resume_success(
            self,
            metadata: RevisionMetadata,
            audit_event: AuditEvent,
            completed_at: dt.datetime,
        ) -> MutationJournalRecord:
            return _completed_journal()

        def _read_intent_locked(self) -> object:
            return None

    assert isinstance(_RecoveryWithHelpers(), MutationRecoveryUnitOfWork)


# ------------------------------------------------------------------ 方法签名


def test_resume_success_signature() -> None:
    hints = get_type_hints(MutationRecoveryUnitOfWork.resume_success)
    assert hints["metadata"] is RevisionMetadata
    assert hints["audit_event"] is AuditEvent
    assert hints["completed_at"] is dt.datetime
    assert hints["return"] is MutationJournalRecord
    params = inspect.signature(MutationRecoveryUnitOfWork.resume_success).parameters
    assert list(params) == ["self", "metadata", "audit_event", "completed_at"]
    # 三个参数都必须由调用方提供（无缺省 → 合同不替调用方取时钟）
    for name in ("metadata", "audit_event", "completed_at"):
        assert params[name].default is inspect.Parameter.empty


# ------------------------------------------------------------------ docstring 冻结语义


def test_recovery_class_docstring_freezes_separation_and_atomic_semantics() -> None:
    doc = MutationRecoveryUnitOfWork.__doc__ or ""
    for token in (
        "resume_success",
        "pending",
        "intent",
        "metadata",
        "audit",
        "同一事务",
        "插入",
        "精确一致",
        "重复插入",
        "回滚",
        "completed_at",
        "timezone-aware",
        "不读取时钟",
        "completed",
    ):
        assert token in doc, f"MutationRecoveryUnitOfWork docstring must freeze: {token}"


def test_resume_success_docstring_freezes_recovery_semantics() -> None:
    doc = MutationRecoveryUnitOfWork.resume_success.__doc__ or ""
    for token in (
        "同一事务",
        "原子",
        "回滚",
        "pending",
        "PENDING",
        "intent",
        "immutable",
        "缺失",
        "插入",
        "已存在",
        "逐字段",
        "完全一致",
        "精确一致",
        "不得重复插入",
        "不得被改写",
        "不覆盖",
        "journal.created_at",
        "build_completion_audit_event",
        "success",
        "completed_at",
        "timezone-aware",
        "显式",
        "不读取时钟",
        "completed",
        "NotFoundError",
        "InvalidStateError",
        "ConfigurationError",
        "InvalidArgumentError",
        "ConflictError",
    ):
        assert token in doc, f"resume_success docstring must freeze: {token}"


def test_resume_success_docstring_freezes_rollback_and_idempotency() -> None:
    """docstring 必须冻结：任一步冲突或失败整体回滚、不留半完成状态；既有匹配
    记录不得重复插入或改写（幂等补齐）；并发/重复恢复只有一方能完成迁移。"""
    doc = MutationRecoveryUnitOfWork.resume_success.__doc__ or ""
    assert "整体回滚" in doc
    assert "半完成" in doc
    for token in ("幂等", "重复插入", "改写", "并发", "fail-closed"):
        assert token in doc, f"resume_success docstring must freeze: {token}"
