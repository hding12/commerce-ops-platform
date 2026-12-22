"""Web FastAPI 依赖（S3-04A）。

中间件把解析好的 ``GateState`` 写入 ``scope["state"]``（FastAPI ``request.state``
自动可见）；本模块据此构造不可变 ``ExecutionContext``（capabilities 来自角色映射），
并提供 ``require_capability`` 能力依赖。后端 Capability 是授权唯一判定基础。
"""

from __future__ import annotations

from typing import Callable

from fastapi import Request

from commerce_ops.application.contracts import (
    Capability,
    ExecutionContext,
    PermissionDeniedError,
    Role,
    Source,
)
from commerce_ops.application.contracts.capabilities import capabilities_for_role

# source=web；request_id 由 Web 边缘（中间件）生成。
_WEB_SOURCE = Source.WEB


def web_execution_context(request: Request) -> ExecutionContext:
    """从中间件写入的 GateState 构造不可变 ExecutionContext（fail-closed）。"""
    state = request.state
    role = getattr(state, "role", None)
    actor = getattr(state, "actor", None)
    if not isinstance(role, Role) or not isinstance(actor, str):
        raise PermissionDeniedError(
            "request identity was not established",
            details={"reason": "missing_identity"},
        )
    capabilities = capabilities_for_role(role)
    machine_scopes = getattr(state, "machine_scopes", None)
    if machine_scopes is not None:
        allowed = {Capability.READ}
        scope_capabilities = {
            "sales.read": frozenset({Capability.READ, Capability.PRODUCT_WRITE}),
            "sales.export": frozenset({Capability.READ, Capability.PRODUCT_WRITE}),
            "catalog.classify": frozenset({Capability.PRODUCT_WRITE}),
            "catalog.manage": frozenset({Capability.ADMIN}),
            "inventory.closed_release": frozenset({Capability.ADMIN}),
            "channel.sync": frozenset({Capability.CHANNEL_SYNC}),
            "channel.ai": frozenset({Capability.AI_INVOKE}),
            "channel.draft": frozenset({Capability.PRODUCT_WRITE}),
            "channel.price": frozenset({Capability.PRICING_WRITE}),
            "channel.publish": frozenset({Capability.CHANNEL_PUBLISH}),
            "channel.stock.read": frozenset({Capability.READ}),
            "channel.stock.draft": frozenset({Capability.PRODUCT_WRITE}),
            "channel.stock.execute": frozenset({Capability.CHANNEL_PUBLISH}),
            "inventory.write": frozenset({Capability.PRODUCT_WRITE}),
            "inventory.allocate": frozenset({Capability.PRODUCT_WRITE}),
            "size_grid.read": frozenset({Capability.READ}),
            "size_grid.draft": frozenset({Capability.READ, Capability.PRODUCT_WRITE}),
            "size_grid.publish": frozenset({Capability.READ, Capability.CHANNEL_PUBLISH}),
            "product.structure.read": frozenset({Capability.READ}),
            "product.sizes.write": frozenset({Capability.READ, Capability.PRODUCT_WRITE}),
            "product.packaging.read": frozenset({Capability.READ}),
            "product.packaging.write": frozenset({Capability.PRODUCT_WRITE}),
            "intake.write": frozenset({Capability.PRODUCT_WRITE}),
            "product.structure.write": frozenset({Capability.PRODUCT_WRITE}),
            "product.mcp.measurements": frozenset({Capability.READ, Capability.PRODUCT_WRITE}),
            "product.media.write": frozenset({Capability.PRODUCT_WRITE}),
            "product.source.write": frozenset({Capability.PRODUCT_WRITE, Capability.ADMIN}),
            "product.text.write": frozenset({Capability.PRODUCT_WRITE, Capability.ADMIN}),
            "product.facts.write": frozenset({Capability.PRODUCT_WRITE, Capability.ADMIN}),
            "product.dimensions.write": frozenset({Capability.PRODUCT_WRITE, Capability.ADMIN}),
            "product.archive": frozenset({Capability.PRODUCT_WRITE}),
            "inventory.cost.write": frozenset({Capability.PRICING_WRITE}),
            "channel.link.read": frozenset({Capability.ADMIN}),
            "channel.link.write": frozenset({Capability.ADMIN}),
            "channel.family_append.read": frozenset({Capability.ADMIN}),
            "channel.family_append.draft": frozenset({Capability.ADMIN, Capability.CHANNEL_PUBLISH}),
            "channel.family_append.execute": frozenset({Capability.ADMIN, Capability.CHANNEL_PUBLISH}),
            "channel.hero.read": frozenset({Capability.READ}),
            "channel.hero.draft": frozenset({Capability.CHANNEL_PUBLISH}),
            "channel.hero.execute": frozenset({Capability.CHANNEL_PUBLISH}),
            "channel.content.read": frozenset({Capability.READ}),
            "channel.content.draft": frozenset({Capability.PRODUCT_WRITE}),
            "channel.content.execute": frozenset({Capability.CHANNEL_PUBLISH}),
            "channel.paris_content.read": frozenset({Capability.ADMIN}),
            "channel.paris_content.draft": frozenset({Capability.ADMIN}),
            "channel.paris_content.execute": frozenset({Capability.ADMIN}),
        }
        for scope_name, scoped_capabilities in scope_capabilities.items():
            if scope_name in machine_scopes:
                allowed.update(scoped_capabilities)
        capabilities = capabilities.intersection(allowed)
    return ExecutionContext(
        actor=actor,
        source=_WEB_SOURCE,
        capabilities=capabilities,
        request_id=getattr(state, "request_id", None),
        idempotency_key=getattr(state, "idempotency_key", None),
    )


def require_capability(capability: Capability) -> Callable[[Request], ExecutionContext]:
    """返回一个依赖：要求当前请求具备指定能力，否则抛 PermissionDeniedError。"""
    if not isinstance(capability, Capability):
        raise ValueError("capability must be a Capability member")
    expected = capability

    def dependency(request: Request) -> ExecutionContext:
        ctx = web_execution_context(request)
        if not ctx.has_capability(expected):
            raise PermissionDeniedError(
                "actor lacks required capability",
                details={"capability": expected.value, "reason": "insufficient_capability"},
            )
        return ctx

    return dependency
