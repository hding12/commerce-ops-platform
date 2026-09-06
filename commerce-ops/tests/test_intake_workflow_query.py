"""IntakeQueryService 只读查询服务（S3-04）定向单元测试。

全部内存 fake（线性 CAS Session Repository），不触碰正式 state / secrets /
媒体 / 网络 / 数据库。

覆盖（任务合同 + 验收点）：

- Viewer（含 read）查询成功：返回**持久**领域 ``IntakeSession``（不可变对象、
  与 seed 同一引用），不暴露编码或 Repository 实现，无任何写调用。
- 缺 ``READ`` 能力：在**任何 Repository IO 前**拒绝（``PermissionDeniedError``，
  get 计数保持 0），零保存。
- Session 缺失：稳定 ``NotFoundError``（reason ``session_not_found``）。
- 上下文 / ``session_id`` 形状非法：稳定 ``InvalidArgumentError``。
- 错误不回显业务值：details 只含 field / reason。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from commerce_ops.application.contracts import (
    ExecutionContext,
    InvalidArgumentError,
    NotFoundError,
    PermissionDeniedError,
    Source,
)
from commerce_ops.application.intake import IntakeSession, IntakeSessionStatus
from commerce_ops.application.intake.workflow_query import IntakeQueryService

UTC = timezone.utc


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _times() -> tuple[datetime, datetime]:
    base = _now() - timedelta(minutes=3)
    return base, base + timedelta(minutes=1)


def _canon(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _draft_session(session_id: str = "isn-0001") -> IntakeSession:
    t0, t1 = _times()
    return IntakeSession(
        session_id=session_id,
        created_by="user-42",
        input_manifest_json=_canon({"lang": "es-CL"}),
        status=IntakeSessionStatus.DRAFT,
        version=0,
        created_at=t0,
        updated_at=t1,
    )


def _viewer_context(actor: str = "bob") -> ExecutionContext:
    return ExecutionContext(
        actor=actor, source=Source.WEB, capabilities=["read", "channel.sync"], request_id="req-viewer"
    )


def _no_read_context() -> ExecutionContext:
    # 显式无 read（channel.sync 不足以查询）。
    return ExecutionContext(
        actor="readerless", source=Source.WEB, capabilities=["channel.sync"], request_id="req-noread"
    )


class _FakeSessions:
    def __init__(self) -> None:
        self._store: dict[str, IntakeSession] = {}
        self.get_count = 0
        self.save_count = 0

    def seed(self, session: IntakeSession) -> None:
        self._store[session.session_id] = session

    def create(self, session: IntakeSession) -> None:
        self._store[session.session_id] = session

    def get(self, session_id: str) -> IntakeSession | None:
        self.get_count += 1
        return self._store.get(session_id)

    def save(self, session: IntakeSession, expected_version: int) -> None:
        self.save_count += 1

    def get_by_mutation_id(self, mutation_id: str) -> IntakeSession | None:
        return None


def _service(repo: _FakeSessions) -> IntakeQueryService:
    return IntakeQueryService(sessions=repo)


# ---------------------------------------------------------------------------
# 正向：Viewer 查询成功（只读，返回持久领域对象）
# ---------------------------------------------------------------------------


def test_viewer_query_success_returns_persisted_domain_session() -> None:
    repo = _FakeSessions()
    seeded = _draft_session()
    repo.seed(seeded)
    service = _service(repo)

    result = service.get("isn-0001", _viewer_context())

    # 返回的是持久领域对象本身（不可变、同引用），无编码 / Repository 包装。
    assert type(result) is IntakeSession
    assert result is seeded
    assert result.session_id == "isn-0001"
    assert result.status is IntakeSessionStatus.DRAFT
    assert repo.get_count == 1
    # 只读：绝不触发任何写调用。
    assert repo.save_count == 0
    # 领域对象 repr 已脱敏（不泄漏动态内容 / 存储实现）。
    assert "IntakeSession(<redacted>)" in repr(result)


def test_query_editor_context_with_read_succeeds() -> None:
    repo = _FakeSessions()
    repo.seed(_draft_session())
    service = _service(repo)
    editor = ExecutionContext(
        actor="alice", source=Source.WEB,
        capabilities=["read", "product.write", "ai.invoke", "pricing.write", "channel.sync"],
    )
    result = service.get("isn-0001", editor)
    assert result.session_id == "isn-0001"
    assert repo.save_count == 0


# ---------------------------------------------------------------------------
# 反例：缺 READ 在 IO 前拒绝（零 IO）
# ---------------------------------------------------------------------------


def test_query_without_read_rejected_before_any_io() -> None:
    repo = _FakeSessions()
    repo.seed(_draft_session())
    service = _service(repo)

    with pytest.raises(PermissionDeniedError) as excinfo:
        service.get("isn-0001", _no_read_context())

    assert excinfo.value.details == {"reason": "read_required"}
    # 能力门禁在任何 Repository IO 之前：get 一次都没被调用。
    assert repo.get_count == 0
    assert repo.save_count == 0


# ---------------------------------------------------------------------------
# 反例：缺失 / 形状非法
# ---------------------------------------------------------------------------


def test_query_missing_session_returns_not_found() -> None:
    repo = _FakeSessions()
    service = _service(repo)

    with pytest.raises(NotFoundError) as excinfo:
        service.get("isn-0001", _viewer_context())

    assert excinfo.value.details == {"field": "session_id", "reason": "session_not_found"}
    assert repo.get_count == 1


def test_query_rejects_non_execution_context() -> None:
    repo = _FakeSessions()
    service = _service(repo)

    with pytest.raises(InvalidArgumentError) as excinfo:
        service.get("isn-0001", {"actor": "nope"})

    assert excinfo.value.details == {"field": "context", "reason": "request_invalid"}
    assert repo.get_count == 0


def test_query_rejects_invalid_session_id() -> None:
    repo = _FakeSessions()
    service = _service(repo)

    # 含路径分隔符 / 空白的非法 token → 形状校验失败（在 IO 前，不回显输入值）。
    with pytest.raises(InvalidArgumentError) as excinfo:
        service.get("../../etc/passwd", _viewer_context())

    assert excinfo.value.details["field"] == "session_id"
    assert "reason" in excinfo.value.details
    assert repo.get_count == 0


def test_query_rejects_invalid_dependency_at_construction() -> None:
    with pytest.raises(InvalidArgumentError):
        IntakeQueryService(sessions="not-a-repository")
