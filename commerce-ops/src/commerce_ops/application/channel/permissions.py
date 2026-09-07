"""渠道操作的能力门禁 helper（S6-01，V2 5.2）。

角色 → 能力固定映射见 ``application.contracts.capabilities``；本模块把渠道动作映射
为能力检查，**所有入口（Web/CLI/Worker 之外的 UI 不承担授权）必须以
``ExecutionContext`` capability 显式校验**——不能只靠 UI 隐藏按钮。

能力边界（V2 5.2 与设计 §12/§13）：

- Viewer：``read`` + ``channel.sync`` —— 可浏览渠道数据、可触发**只读**同步/观测
  （Observed Snapshot 查询），**不可 publish**（无 ``channel.publish``）。
- Editor：Viewer + ``product.write``/``pricing.write``/``ai.invoke`` —— 可创建/编辑
  草稿（Listing Plan/Submission 草稿）与录入渠道售价，**不可**确认发布/重提。
- Publisher/Admin：Editor + ``channel.publish`` —— 才能确认发布/重提/取消等生产
  渠道操作。

每个 guard 只依赖 ``ExecutionContext.has_capability``；缺失即抛
``PermissionDeniedError``（details 携带缺失 capability 与稳定 reason，不回显
actor/输入值）。动作级封装见 ``operations.py``（guard 后调用纯迁移函数）。
"""

from __future__ import annotations

from commerce_ops.application.contracts.capabilities import Capability
from commerce_ops.application.contracts.context import ExecutionContext
from commerce_ops.application.contracts.errors import PermissionDeniedError


def _require(ctx: ExecutionContext, capability: Capability) -> None:
    if not isinstance(ctx, ExecutionContext):
        raise PermissionDeniedError(
            "channel operation requires an execution context",
            details={"field": "ctx", "reason": "invalid_context"},
        )
    if not isinstance(capability, Capability):
        raise PermissionDeniedError(
            "invalid capability",
            details={"field": "capability", "reason": "invalid_capability"},
        )
    if not ctx.has_capability(capability):
        raise PermissionDeniedError(
            "actor lacks the required channel capability",
            details={
                "field": "capabilities",
                "reason": "missing_capability",
                "capability": capability.value,
            },
        )


def require_channel_read(ctx: ExecutionContext) -> None:
    """浏览渠道数据需要 ``read``（Viewer 即具备）。"""
    _require(ctx, Capability.READ)


def require_channel_sync(ctx: ExecutionContext) -> None:
    """触发渠道**只读**同步/状态观测需要 ``channel.sync``（Viewer 即具备）。

    Viewer 可 sync（Observed Snapshot 是可丢弃查询缓存，非业务事实）但不可
    publish（硬约束见 ``application/contracts/capabilities.py`` docstring）。
    """
    _require(ctx, Capability.CHANNEL_SYNC)


def require_listing_editor(ctx: ExecutionContext) -> None:
    """创建/编辑渠道草稿（Listing Plan / Submission 草稿）需要 ``product.write``。

    Editor 及以上角色具备；Viewer 不具备（不能创建/编辑草稿）。
    """
    _require(ctx, Capability.PRODUCT_WRITE)


def require_price_editor(ctx: ExecutionContext) -> None:
    """录入渠道售价需要 ``pricing.write``。

    AI 上下文（只有 ``ai.invoke``）结构上无法通过本门禁 —— AI **不得**生成或修改
    价格（V2 12.2/18.2）。Editor 及以上角色具备。
    """
    _require(ctx, Capability.PRICING_WRITE)


def require_publisher(ctx: ExecutionContext) -> None:
    """确认发布/重提/取消等**生产渠道动作**需要 ``channel.publish``。

    仅 Publisher/Admin 具备；Viewer/Editor 一律拒绝（fail-closed）。
    """
    _require(ctx, Capability.CHANNEL_PUBLISH)


def require_admin(ctx: ExecutionContext) -> None:
    """账号级维护（创建/停用 Channel Account、凭证相关）需要 ``admin``。"""
    _require(ctx, Capability.ADMIN)
