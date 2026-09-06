"""Intake 只读查询服务（S3-04；Web 读取 Session 的受控 Application 入口）。

本模块在已冻结 ``review`` / ``contracts``（S3-03A）之上提供 **只读** 的 Session
查询服务 ``IntakeQueryService``：Web 用它按 ``session_id`` 获取当前持久
``IntakeSession``（用于渲染 / 刷新后恢复四步流程）。

职责边界与纪律：

- **只读**：本服务不做任何持久化 / 版本推进 / 生命周期变更，不调用
  ``IntakeSessionRepository.save`` / ``create``；它只读 ``get`` 一次并返回
  调用方拿到的**不可变领域对象**。
- **Capability 门禁在 IO 之前**：``get`` 在触碰 Repository 之前要求 ``READ``
  能力（Viewer 具备 `read`，故 Viewer 可查询；无 ``read`` 的上下文一律拒绝且
  不产生任何 IO）。
- **不暴露编码与存储实现**：返回的是持久 ``IntakeSession``（``repr`` 已脱敏、
  无 ``to_public``），Web 侧自行决定受保护投影；本层不导入 codec / SQLite /
  Web / 渠道实现，不做二次解码，不返回 Repository 对象或编码细节。
- 错误约定与 ``workflow_review`` 一致：缺 ``READ`` → ``PermissionDeniedError``
  （reason ``read_required``）；Session 缺失 → ``NotFoundError``（reason
  ``session_not_found``）；上下文 / ``session_id`` 形状非法 → 稳定
  ``InvalidArgumentError``（details 只含 field + reason，不回显业务值、正文、
  repr 或路径）。

本模块只用 Python 标准库 + 已冻结 ``application.contracts``（能力 / 错误 /
ExecutionContext）+ 同包 ``contracts``；**不导入** infrastructure / web /
worker / SQLite，不读取环境变量与数据根。
"""

from __future__ import annotations

from commerce_ops.application.contracts import (
    Capability,
    ExecutionContext,
    InvalidArgumentError,
    NotFoundError,
    PermissionDeniedError,
)

from .contracts import IntakeSession, IntakeSessionRepository, _clean_opaque

__all__ = [
    "IntakeQueryService",
]

# ---------------------------------------------------------------------------
# 稳定 reason（本模块私有；追加须 Codex 审核，错误不回显业务值）
# ---------------------------------------------------------------------------

#: 上下文 / 参数形状非法
_REASON_REQUEST_INVALID = "request_invalid"
#: 缺少 read 能力（任何 Repository IO 前判定）
_REASON_READ_REQUIRED = "read_required"
#: Session 不存在
_REASON_SESSION_NOT_FOUND = "session_not_found"


def _require_dependency(value: object, protocol: type, field: str) -> None:
    """构造期依赖契约检查（与既有 review/compile/apply 服务一致）。"""
    if not isinstance(value, protocol):
        raise InvalidArgumentError(
            f"{field} does not satisfy the required contract",
            details={"field": field, "reason": _REASON_REQUEST_INVALID},
        )


class IntakeQueryService:
    """Intake Session 只读查询服务。

    依赖：``sessions``（``IntakeSessionRepository``，唯一持久化 Port）。

    流程（顺序固定）：

    1. ``context`` / ``session_id`` 形状校验（纯参数校验，无 IO）；
    2. capability ``READ`` 在**任何 Repository IO 前**判定（无 read 拒绝，零 IO）；
    3. ``IntakeSessionRepository.get`` 一次；不存在 → ``NotFoundError``；
    4. 返回持久 ``IntakeSession``（不可变领域对象；不暴露编码 / Repository 实现）。

    本服务只读；不推进版本、不触发任何写路径。
    """

    __slots__ = ("_sessions",)

    def __init__(self, *, sessions: IntakeSessionRepository) -> None:
        _require_dependency(sessions, IntakeSessionRepository, "sessions")
        self._sessions = sessions

    def get(self, session_id: object, context: object) -> IntakeSession:
        if not isinstance(context, ExecutionContext):
            raise InvalidArgumentError(
                "context must be an ExecutionContext",
                details={"field": "context", "reason": _REASON_REQUEST_INVALID},
            )
        # capability READ 必须先于任何 Repository IO（Viewer 可读；无 read 拒绝）。
        if not context.has_capability(Capability.READ):
            raise PermissionDeniedError(
                "actor lacks the read capability",
                details={"reason": _REASON_READ_REQUIRED},
            )
        cleaned_id = _clean_opaque(session_id, field="session_id")
        session = self._sessions.get(cleaned_id)
        if session is None:
            raise NotFoundError(
                "no intake session found for the requested session_id",
                details={"field": "session_id", "reason": _REASON_SESSION_NOT_FOUND},
            )
        return session
