"""S7-01 ``application.media.detail_precondition`` 定向测试（先写后实现）。

覆盖 ``DetailMediaPreconditionChecker``——``MutationExecutor`` 业务前置检查 Port
（``MutationPreconditionChecker``）的 Detail Media Use Case **生产实现**：

- 公共导出与 runtime conform：``DetailMediaPreconditionChecker`` 从模块
  ``__all__`` 导出并 isinstance-conform
  ``application.mutation.MutationPreconditionChecker``（可真实注入
  ``MutationExecutor``）；无状态（零构造参数、空 ``__slots__``）。遵守
  ``application.media`` 包面冻结纪律：包 ``__all__`` 保持仅 hero 领域符号，
  新生产符号只在本模块导出（与 hero_service/gallery_service 同一模式）。
- 模块纯度：detail_precondition 只导入标准库 /
  ``application.contracts`` / ``application.mutation.contracts`` /
  同子包 ``detail_service`` 冻结常量；不导入 adapters / infrastructure /
  web / cli / worker / system 实现 / 路径 / 环境变量 / 时钟（AST 导入审计 +
  源码 token 审计）。
- operation 门禁：只接受冻结 ``media.detail.update``（与 ``detail_service``
  同一权威常量）；其它 operation（含同族 ``media.gallery.register``、
  ``media.hero.mutate`` 与 ``product.apply``）在 Revision 链全对时仍 fail-closed
  （``InvalidArgumentError``，``unsupported_operation``）——绝不无条件放行。
- 持锁重查一致性（detail media 更新永远扩展既有 Revision，绝不可能是首版）：
  latest 缺失 → ``ConflictError``（``parent_revision_missing``）；product_key
  漂移、父修订漂移、序号漂移 → ``ConflictError``
  （``revision_chain_mismatch``）；首版形状请求（revision_number == 1）同样
  fail-closed。
- 防御类型违约：request 非 ``MutationRequest`` / latest 非
  ``RevisionMetadata|None`` → 稳定错误（绝不裸 AttributeError 泄漏）。
- 合法请求零副作用通过：check 返回 None、可重复调用、不改变任何输入。
- 错误脱敏：任何动态 mutation_id / product_key / revision id / number /
  operation 值不进入公开错误 message / str / repr / details。
- 真实 ``MutationExecutor`` 集成：合法 detail media 请求持锁通过并成功提交
  （无 allow-all 替身）；外来 operation 请求被拒且零 journal / intent /
  stage / promote / metadata 写入。

本测试只用内存对象与模块源码 AST 静态检查，不执行任何 IO；不读取或写入任何
正式 data root、workspace、state、secrets、日志或媒体文件；不用
``except Exception/pass``、条件 skip 或 monkeypatch 核心不变量。
"""

from __future__ import annotations

import ast
import importlib
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from commerce_ops.application.contracts import (
    Capability,
    CommerceOpsError,
    ConflictError,
    ErrorCode,
    ExecutionContext,
    InvalidArgumentError,
    InvalidStateError,
    MutationStatus,
    RevisionMetadata,
    RevisionSnapshot,
    Source,
)
from commerce_ops.application.media.detail_precondition import (
    DetailMediaPreconditionChecker,
)
from commerce_ops.application.media.detail_service import DETAIL_MEDIA_OPERATION
from commerce_ops.application.mutation import (
    MutationExecutor,
    MutationPreconditionChecker,
)
from commerce_ops.application.mutation.contracts import MutationRequest

from test_mutation_executor import (
    _FakeClock,
    _FakeFileRepository,
    _FakeJournalRepository,
    _FakeRevisionRepository,
    _FakeUnitOfWork,
    _FakeWriteGate,
    _FakeWriteLock,
    _fixed_time,
)

_SRC = Path(__file__).resolve().parents[1] / "src"
_MODULE_PATH = _SRC / "commerce_ops" / "application" / "media" / \
    "detail_precondition.py"

_KEY = "buf-0001"
_PARENT_REVISION = "rev-0001"
_NEW_REVISION = "rev-0002"

_MANIFEST = json.dumps({"schema_version": 1, "media": []}).encode("utf-8")


# ---------------------------------------------------------------------------
# 合成 MutationRequest / RevisionMetadata 助手（内存对象，无 IO）
# ---------------------------------------------------------------------------


def _product_json(product_key: str = _KEY) -> bytes:
    return json.dumps(
        {"product_key": product_key, "title": "Calcetines algodón"},
        ensure_ascii=False,
    ).encode("utf-8")


def _snapshot(
    *, product_key: str = _KEY, revision_id: str = _NEW_REVISION,
) -> RevisionSnapshot:
    return RevisionSnapshot(
        product_key=product_key,
        revision_id=revision_id,
        product_json=_product_json(product_key),
        media_manifest_json=_MANIFEST,
    )


def _context() -> ExecutionContext:
    return ExecutionContext(
        actor="alice",
        source=Source.WEB,
        capabilities=[Capability.READ, Capability.PRODUCT_WRITE],
        request_id="req-0001",
        idempotency_key="ikey-0001",
    )


def _request(
    *,
    operation: str = DETAIL_MEDIA_OPERATION,
    product_key: str = _KEY,
    snapshot_revision_id: str = _NEW_REVISION,
    revision_number: int = 2,
    parent_revision_id: str | None = _PARENT_REVISION,
) -> MutationRequest:
    return MutationRequest(
        mutation_id="mut-0001",
        operation=operation,
        context=_context(),
        snapshot=_snapshot(product_key=product_key,
                           revision_id=snapshot_revision_id),
        revision_number=revision_number,
        parent_revision_id=parent_revision_id,
        change_reason="Actualizar imágenes",
        restored_from_revision_id=None,
    )


def _latest(
    *,
    revision_id: str = _PARENT_REVISION,
    product_key: str = _KEY,
    revision_number: int = 1,
    parent_revision_id: str | None = None,
) -> RevisionMetadata:
    return RevisionMetadata(
        revision_id=revision_id,
        product_key=product_key,
        revision_number=revision_number,
        parent_revision_id=parent_revision_id,
        product_sha256="a" * 64,
        media_manifest_sha256="b" * 64,
        mutation_id="seed-mut",
        changed_by="seeder",
        change_reason="seed",
        restored_from_revision_id=None,
        created_at=_fixed_time(seconds=1),
    )


def _checker() -> DetailMediaPreconditionChecker:
    return DetailMediaPreconditionChecker()


def _assert_no_dynamic_leak(exc: BaseException, dynamic: set[str]) -> None:
    """错误 message / str / repr / details 不得包含任何动态输入值。"""
    surface = "".join([
        str(exc), repr(exc), json.dumps(exc.to_public()),
    ])
    for token in dynamic:
        assert token not in surface, f"dynamic value leaked: {token!r}"


# ---------------------------------------------------------------------------
# 公共导出 / runtime conform / 纯度
# ---------------------------------------------------------------------------


def test_public_exports_and_operation_token() -> None:
    module = importlib.import_module(
        "commerce_ops.application.media.detail_precondition")
    assert "DetailMediaPreconditionChecker" in module.__all__
    assert module.DetailMediaPreconditionChecker is DetailMediaPreconditionChecker
    # 包面冻结纪律：application.media.__all__ 保持既有冻结面（仅 hero 领域
    # 符号），新生产符号只在本模块导出（与 hero_service/gallery_service 同）。
    package = importlib.import_module("commerce_ops.application.media")
    assert set(package.__all__) == {"HeroVersion", "HeroVersionStatus"}
    assert DETAIL_MEDIA_OPERATION == "media.detail.update"


def test_checker_is_runtime_conform_mutation_precondition_checker() -> None:
    """真实生产实现必须 runtime conform 执行器注入 Port（非 allow-all 替身）。"""
    import typing

    checker = _checker()
    assert isinstance(checker, MutationPreconditionChecker)
    assert issubclass(MutationPreconditionChecker, typing.Protocol)
    assert getattr(MutationPreconditionChecker, "_is_protocol", False)
    assert getattr(MutationPreconditionChecker, "_is_runtime_protocol", False)
    # 无状态：零构造参数、空 __slots__；实例不携带任何可变状态。
    assert DetailMediaPreconditionChecker.__slots__ == ()
    checker2 = DetailMediaPreconditionChecker()
    assert checker2 is not checker


def test_module_imports_only_stdlib_and_application_contracts() -> None:
    """AST 导入审计：只允许标准库 / Application 合同 / detail_service 常量。"""
    tree = ast.parse(_MODULE_PATH.read_text(encoding="utf-8"),
                     filename=str(_MODULE_PATH))
    allowed_absolute_prefixes = (
        "commerce_ops.application.contracts",
        "commerce_ops.application.mutation.contracts",
        "commerce_ops.application.media.detail_service",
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
                        and node.module.startswith(allowed_absolute_prefixes))
                )
                assert is_allowed, (
                    f"absolute import outside stdlib/contracts: {node.module}")
                seen.append(node.module or "")
            else:
                parts = "commerce_ops.application.media".split(".")
                assert node.level <= len(parts)
                root = ".".join(parts[: len(parts) - node.level + 1])
                resolved = f"{root}.{node.module}" if node.module else root
                assert resolved.startswith(allowed_absolute_prefixes), (
                    f"import outside allowed Application modules: {resolved}")
                seen.append(resolved)
    assert len(seen) >= 4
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


def test_module_source_has_no_io_path_env_or_clock_tokens() -> None:
    tree = ast.parse(_MODULE_PATH.read_text(encoding="utf-8"),
                     filename=str(_MODULE_PATH))
    banned_names = {
        "os", "sys", "pathlib", "Path", "sqlite3", "subprocess", "hashlib",
        "open", "environ", "getenv", "socket", "http", "urllib", "requests",
        "datetime", "time", "uuid",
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


# ---------------------------------------------------------------------------
# 合法请求：零副作用通过
# ---------------------------------------------------------------------------


def test_valid_detail_media_request_passes_with_zero_side_effects() -> None:
    checker = _checker()
    request = _request()
    latest = _latest(revision_id=_PARENT_REVISION, revision_number=1)
    assert checker.check(request, latest) is None
    # 可重复调用（幂等、无状态），输入不被改写。
    assert checker.check(request, latest) is None
    assert request.operation == DETAIL_MEDIA_OPERATION
    assert request.snapshot.product_key == _KEY
    assert request.snapshot.revision_id == _NEW_REVISION
    assert request.revision_number == 2
    assert request.parent_revision_id == _PARENT_REVISION
    assert latest.revision_id == _PARENT_REVISION
    # 多实例行为一致（无共享状态）。
    assert _checker().check(request, latest) is None


def test_valid_request_requires_latest_to_match_each_chain_field() -> None:
    """合法组合核对：非首版请求 + latest(product_key/父修订/序号-1) 全一致。"""
    checker = _checker()
    request = _request(revision_number=5, parent_revision_id="rev-0004")
    # 合法：latest 与声明父修订完全一致。
    checker.check(
        request,
        _latest(revision_id="rev-0004", revision_number=4,
                parent_revision_id="rev-0003"),
    )
    # 合法组合不区分 latest 自身是否有父（latest 只描述商品头部事实）。
    checker.check(request, _latest(revision_id="rev-0004", revision_number=4))


# ---------------------------------------------------------------------------
# operation 门禁：只接受冻结 detail media operation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("operation", [
    "media.gallery.register",   # 同 media.* 族但非 detail
    "media.hero.mutate",        # 同 media.* 族但非 detail
    "product.apply",            # 其它 Use Case
    "inventory.adjust",         # 任意合法 token 形状
])
def test_foreign_operation_fails_closed_even_with_matching_chain(
    operation: str,
) -> None:
    """Revision 链全对也绝不放行外来 operation（无条件 allow checker 属冒充）。"""
    checker = _checker()
    request = _request(operation=operation)
    latest = _latest(revision_id=_PARENT_REVISION, revision_number=1)
    with pytest.raises(InvalidArgumentError) as exc:
        checker.check(request, latest)
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    assert exc.value.details["field"] == "operation"
    assert exc.value.details["reason"] == "unsupported_operation"
    assert exc.value.message == "unsupported detail media precondition operation"
    # 错误不回显 operation / product / revision 动态值。
    _assert_no_dynamic_leak(exc.value, {operation, _KEY, _PARENT_REVISION})


# ---------------------------------------------------------------------------
# latest 缺失 / 首版形状 / 漂移 fail-closed
# ---------------------------------------------------------------------------


def test_missing_latest_fails_closed() -> None:
    checker = _checker()
    request = _request()
    with pytest.raises(ConflictError) as exc:
        checker.check(request, None)
    assert exc.value.code is ErrorCode.CONFLICT
    assert exc.value.details["reason"] == "parent_revision_missing"
    assert exc.value.message == (
        "the product has no latest revision; a detail media update requires "
        "an existing parent revision")
    _assert_no_dynamic_leak(
        exc.value, {_KEY, _PARENT_REVISION, _NEW_REVISION, "mut-0001"})


def test_first_revision_shaped_detail_request_fails_closed() -> None:
    """detail media 更新永不可能是首版：revision_number == 1 一律拒绝。"""
    checker = _checker()
    first = _request(revision_number=1, parent_revision_id=None,
                     snapshot_revision_id="rev-0001")
    # 商品尚无任何 Revision（首版形状 + latest 缺失）→ parent_revision_missing。
    with pytest.raises(ConflictError) as exc:
        checker.check(first, None)
    assert exc.value.details["reason"] == "parent_revision_missing"
    # 商品已有 Revision（首版形状 + latest 存在）→ 序号漂移 fail-closed。
    with pytest.raises(ConflictError) as exc:
        checker.check(first, _latest(revision_id="rev-0001", revision_number=1))
    assert exc.value.details["reason"] == "revision_chain_mismatch"


def test_product_key_drift_fails_closed() -> None:
    checker = _checker()
    request = _request()
    drifted = _latest(revision_id=_PARENT_REVISION, revision_number=1,
                      product_key="other-0001")
    with pytest.raises(ConflictError) as exc:
        checker.check(request, drifted)
    assert exc.value.code is ErrorCode.CONFLICT
    assert exc.value.details["reason"] == "revision_chain_mismatch"
    _assert_no_dynamic_leak(exc.value, {"other-0001", _KEY, _PARENT_REVISION})


def test_parent_revision_drift_fails_closed() -> None:
    checker = _checker()
    request = _request(parent_revision_id="rev-0009")
    drifted = _latest(revision_id="rev-0008", revision_number=1)
    with pytest.raises(ConflictError) as exc:
        checker.check(request, drifted)
    assert exc.value.code is ErrorCode.CONFLICT
    assert exc.value.details["reason"] == "revision_chain_mismatch"
    _assert_no_dynamic_leak(
        exc.value, {"rev-0008", "rev-0009", _KEY, _PARENT_REVISION})


def test_revision_number_drift_fails_closed() -> None:
    checker = _checker()
    # latest 落后于声明父修订：请求声称父为 rev-0002(序号 2)，头部仍在
    # rev-0001(序号 1)（revision_id 与序号同时不符）。
    behind = _latest(revision_id=_PARENT_REVISION, revision_number=1)
    with pytest.raises(ConflictError) as exc:
        checker.check(_request(revision_number=3,
                               snapshot_revision_id="rev-0003",
                               parent_revision_id="rev-0002"), behind)
    assert exc.value.details["reason"] == "revision_chain_mismatch"
    # 父修订与序号一致但头部已前移（并发提交后头部前进）→ 序号不符。
    ahead = _latest(revision_id="rev-0099", revision_number=99)
    with pytest.raises(ConflictError) as exc:
        checker.check(_request(), ahead)
    assert exc.value.code is ErrorCode.CONFLICT
    assert exc.value.details["reason"] == "revision_chain_mismatch"
    assert exc.value.message == (
        "the latest revision does not match the declared parent of this "
        "detail media update")
    _assert_no_dynamic_leak(exc.value, {"rev-0099", "99"})


# ---------------------------------------------------------------------------
# 防御类型违约（fail-closed，绝不裸异常泄漏）
# ---------------------------------------------------------------------------


def test_request_type_violation_fails_closed() -> None:
    checker = _checker()
    with pytest.raises(InvalidArgumentError) as exc:
        checker.check(object(), _latest())  # type: ignore[arg-type]
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    assert exc.value.details["field"] == "request"
    assert exc.value.details["reason"] == "invalid_type"
    assert exc.value.message == "request must be a validated MutationRequest"
    with pytest.raises(InvalidArgumentError):
        checker.check(None, _latest())  # type: ignore[arg-type]


def test_latest_type_violation_fails_closed() -> None:
    checker = _checker()
    request = _request()
    # 非 None 非 RevisionMetadata（含形状相同但不合规的对象）→ 稳定错误，
    # 绝不因属性访问抛 AttributeError。
    with pytest.raises(InvalidStateError) as exc:
        checker.check(request, "rev-0001")  # type: ignore[arg-type]
    assert exc.value.code is ErrorCode.INVALID_STATE
    assert exc.value.details["field"] == "latest"
    assert exc.value.details["reason"] == "latest_invalid"
    with pytest.raises(InvalidStateError):
        checker.check(request, {"product_key": _KEY})  # type: ignore[arg-type]
    with pytest.raises(InvalidStateError):
        checker.check(request, [])  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 错误脱敏（全失败面汇总）
# ---------------------------------------------------------------------------


def test_all_failure_surfaces_never_echo_dynamic_values() -> None:
    """错误 message / str / repr / details 只含静态文本与固定 token。"""
    checker = _checker()
    dynamic = {
        "mut-0001", "ikey-0001", "req-0001", _KEY, _PARENT_REVISION,
        _NEW_REVISION, "other-0001", "rev-0008", "rev-0099",
        "media.gallery.register", "product.apply", "alice",
    }
    failing_calls: list[tuple[Any, Any]] = [
        # (request, latest)：每一对都触发一种 fail-closed。
        (_request(operation="product.apply"), _latest()),
        (_request(), None),
        (_request(), _latest(product_key="other-0001")),
        (_request(parent_revision_id="rev-0009"),
         _latest(revision_id="rev-0008")),
        (_request(), _latest(revision_id="rev-0099", revision_number=99)),
        (object(), _latest()),  # type: ignore[arg-type]
        (_request(), "rev-0001"),  # type: ignore[arg-type]
    ]
    for request, latest in failing_calls:
        with pytest.raises(CommerceOpsError) as exc:
            checker.check(request, latest)
        _assert_no_dynamic_leak(exc.value, dynamic)


# ---------------------------------------------------------------------------
# 真实 MutationExecutor 集成（生产检查器替换测试替身注入）
# ---------------------------------------------------------------------------


def _real_executor_rig(
    checker: DetailMediaPreconditionChecker,
) -> tuple[MutationExecutor, dict[str, Any]]:
    """装配注入 ``DetailMediaPreconditionChecker`` 的真实 ``MutationExecutor``。"""
    trace: list[tuple[str, object]] = []
    lock = _FakeWriteLock(trace, wait_seconds=0.125)
    probe = lambda: lock.held
    gate = _FakeWriteGate(trace, probe)
    clock = _FakeClock(trace, probe,
                       [_fixed_time(seconds=10), _fixed_time(seconds=20)])
    store: dict[str, object] = {}
    journal = _FakeJournalRepository(trace, probe, store)  # type: ignore[arg-type]
    uow = _FakeUnitOfWork(trace, probe, store)  # type: ignore[arg-type]
    files = _FakeFileRepository(trace, probe)
    revisions = _FakeRevisionRepository(trace, probe)
    executor = MutationExecutor(
        write_lock=lock,
        maintenance_gate=gate,
        journal_repository=journal,
        intent_repository=uow,
        revision_metadata_repository=revisions,
        snapshot_repository=files,
        unit_of_work=uow,
        precondition_checker=checker,
        clock=clock,
    )
    fakes = {
        "lock": lock,
        "journal": journal,
        "uow": uow,
        "files": files,
        "revisions": revisions,
    }
    return executor, fakes


def _seed_latest(fakes: dict[str, Any]) -> None:
    fakes["revisions"].create(_latest(revision_id=_PARENT_REVISION,
                                      revision_number=1))


def test_real_executor_accepts_valid_detail_mutation_with_checker() -> None:
    """真实 executor + 生产检查器：合法 detail media 请求持锁通过并成功提交。"""
    executor, fakes = _real_executor_rig(_checker())
    _seed_latest(fakes)
    result = executor.execute(_request())
    assert result.status is MutationStatus.COMPLETED
    assert result.replayed is False
    assert result.mutation_id == "mut-0001"
    assert result.product_key == _KEY
    assert result.revision_id == _NEW_REVISION
    # 提交只发生一次（metadata 写一次、promote 一次、锁进出各一次）。
    assert len(fakes["uow"].metadata_written) == 1
    assert len(fakes["files"].promoted) == 1
    assert fakes["lock"].enters == 1
    assert fakes["lock"].exits == 1
    assert fakes["lock"].held is False
    record = fakes["journal"].store["mut-0001"]
    assert record.status is MutationStatus.COMPLETED
    assert record.operation == DETAIL_MEDIA_OPERATION
    assert len(fakes["uow"].intents) == 1


def test_real_executor_rejects_foreign_operation_zero_writes() -> None:
    """真实 executor + 生产检查器：外来 operation 在提交前被拒，零写入。"""
    executor, fakes = _real_executor_rig(_checker())
    _seed_latest(fakes)
    request = _request(operation="media.gallery.register")
    with pytest.raises(InvalidArgumentError) as exc:
        executor.execute(request)
    assert exc.value.details["field"] == "operation"
    assert exc.value.details["reason"] == "unsupported_operation"
    # 零持久证据：无 journal / intent / metadata / stage / promote。
    assert fakes["journal"].store == {}
    assert fakes["uow"].intents == {}
    assert fakes["uow"].metadata_written == []
    assert fakes["uow"].audit_written == []
    assert fakes["files"].stages == []
    assert fakes["files"].promoted == []
    assert len(fakes["files"].discarded) == 0
    # 锁已释放（失败路径不持锁）。
    assert fakes["lock"].held is False
    assert fakes["lock"].exits == 1
