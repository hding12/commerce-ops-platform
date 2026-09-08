"""S7-03A 应用层安全验收集 —— 共享合成工具（仅供测试）。

本模块只包含**合成值**（伪造 token、固定时钟、内存 Port 假实现），供同目录
验收测试复用；不读取、不复制、不引用任何 workspace / secrets / state / 正式
数据根，也不执行网络请求。所有假实现只实现被测方消费的最小 Port 方法。

复用纪律：这里只放跨用例共享的极小结构；各验收文件自带的 stub/recorder 放在
各自文件内，避免把某个模块的假实现泄漏为通用设施。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Iterable

from commerce_ops.application.contracts import (
    Capability,
    ExecutionContext,
    Role,
    Source,
    capabilities_for_role,
)

#: 合成 CSRF secret（≥16 字节；绝不来自真实凭证）。
SYNTHETIC_CSRF_SECRET = "s7-03a-acceptance-synthetic-csrf-secret-0123456789"

#: 固定时间基准（timezone-aware UTC；测试不读系统时钟）。
T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def utc_after(seconds: float = 0.0) -> datetime:
    """从 T0 偏移 seconds 的固定 aware UTC 时间。"""
    from datetime import timedelta

    return T0 + timedelta(seconds=seconds)


class FixedClock:
    """确定性时钟：按给定序列逐次返回值，耗尽后停留在最后值。

    每个 ``now()`` 调用消费一个值，便于编排「签发时刻 → 校验时刻 → 过期时刻」。
    """

    def __init__(self, values: Iterable[float] = (0.0,)) -> None:
        self._values = [float(value) for value in values]
        if not self._values:
            self._values = [0.0]
        self._calls = 0

    def now(self) -> float:
        index = min(self._calls, len(self._values) - 1)
        self._calls += 1
        return self._values[index]

    @property
    def calls(self) -> int:
        return self._calls


def make_context(
    actor: str,
    role: object,
    *,
    source: Source = Source.WEB,
    request_id: str | None = None,
    idempotency_key: str | None = None,
    triggered_by: str | None = None,
) -> ExecutionContext:
    """按角色构造 ExecutionContext（capabilities 走权威能力映射）。"""
    if isinstance(role, str):
        role = Role(role)
    return ExecutionContext(
        actor=actor,
        source=source,
        capabilities=capabilities_for_role(role),
        request_id=request_id,
        idempotency_key=idempotency_key,
        triggered_by=triggered_by,
    )


def make_worker_context(
    job_type: str,
    role: object,
    *,
    triggered_by: str = "dana",
) -> ExecutionContext:
    """构造合法 worker ExecutionContext（``actor = system:<job_type>``）。"""
    return make_context(
        f"system:{job_type}",
        role,
        source=Source.WORKER,
        idempotency_key=None,
        triggered_by=triggered_by,
    )


# ---------------------------------------------------------------------------
# 维护只读门禁的持久存储假实现（只实现被测 Port 消费的方法）
# ---------------------------------------------------------------------------


class MemorySystemStateRepository:
    """SystemStateRepository 内存假实现（get/replace；初始可注入状态）。"""

    def __init__(self, state: Any = None) -> None:
        from commerce_ops.application.system import SystemRuntimeState

        self._state = state if state is not None else SystemRuntimeState.default()

    def get(self) -> Any:
        return self._state

    def replace(self, state: Any) -> None:
        self._state = state


class MemoryStateAuditRepository:
    """SystemStateAuditRepository 内存假实现：状态+审计同一次写入。

    与真实 SQLite 实现一样，``replace_with_audit`` 让后续 ``get`` 读到新状态
    （通过引用共享状态源），并记录成功事件。
    """

    def __init__(self, state_source: MemorySystemStateRepository | None = None) -> None:
        self._state_source = state_source
        self.last_state: Any = None
        self.events: list[Any] = []

    def replace_with_audit(self, state: Any, event: Any) -> None:
        if self._state_source is not None:
            self._state_source.replace(state)
        self.last_state = state
        self.events.append(event)


class MemoryAuditRepository:
    """AuditEventRepository 内存假实现：追加记录 denied/failure 审计事件。"""

    def __init__(self) -> None:
        self.events: list[Any] = []

    def append(self, event: Any) -> None:
        self.events.append(event)

    def get(self, event_id: str) -> Any | None:
        for event in self.events:
            if getattr(event, "event_id", None) == event_id:
                return event
        return None

    def list(self, *, limit: int) -> list[Any]:
        return list(self.events)[-limit:]


def build_memory_write_gate(*, state: Any = None) -> Any:
    """装配真实 ``MaintenanceWriteGate`` + 内存存储假实现。

    返回 ``(gate, system_state_repo, state_audit_repo, audit_repo)``，方便测试
    直接改状态或核对审计记录。
    """
    from commerce_ops.application.system import MaintenanceWriteGate

    system_state = MemorySystemStateRepository(state=state)
    state_audit = MemoryStateAuditRepository(state_source=system_state)
    audit = MemoryAuditRepository()
    gate = MaintenanceWriteGate(
        system_state_repository=system_state,
        state_audit_repository=state_audit,
        audit_repository=audit,
    )
    return gate, system_state, state_audit, audit


# ---------------------------------------------------------------------------
# 记录型通用容器（记录被调用方法名与次数；用于「拒绝先于任何业务 IO」断言）
# ---------------------------------------------------------------------------


class Recorder:
    """把任意注入对象的方法调用记入 ``calls`` 的简单封装基类。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    def _record(self, name: str, args: tuple[Any, ...]) -> None:
        self.calls.append((name, args))

    def count(self, name: str) -> int:
        return sum(1 for called, _ in self.calls if called == name)

    @property
    def total(self) -> int:
        return len(self.calls)


def capability_names(context: ExecutionContext) -> list[str]:
    """确定性排序的能力字符串（断言跨模块一致时复用）。"""
    return sorted(capability.value for capability in context.capabilities)


__all__ = [
    "SYNTHETIC_CSRF_SECRET",
    "T0",
    "utc_after",
    "FixedClock",
    "make_context",
    "make_worker_context",
    "MemorySystemStateRepository",
    "MemoryStateAuditRepository",
    "MemoryAuditRepository",
    "build_memory_write_gate",
    "Recorder",
    "capability_names",
]
