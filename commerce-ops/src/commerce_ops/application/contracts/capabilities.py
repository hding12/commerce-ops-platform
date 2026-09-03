"""角色与能力合同（S1-01，V2 设计 5.2）。

Capability 固定 7 个字符串值，不得增删改（新增须 Codex 审核）：

    read、product.write、pricing.write、ai.invoke、channel.sync、channel.publish、admin

角色固定 4 个（等级单调 viewer → editor → publisher → admin），能力集合严格单调递增：

- viewer：``{read, channel.sync}`` —— Viewer 可浏览并可**只读**同步/查看渠道状态，
  **不可发布**（不含 ``channel.publish``）。
- editor：viewer ∪ ``{product.write, pricing.write, ai.invoke}``。
- publisher：editor ∪ ``{channel.publish}``。
- admin：publisher ∪ ``{admin}``（即全部 7 项）。

关于 ``channel.sync`` 归属：V2 设计把「查看渠道状态/审核状态/错误」列为 Viewer 的
只读能力，且渠道状态页按设计在进入时触发只读查询（Observed Snapshot，可丢弃缓存，
非业务事实），故把该只读同步能力放入 Viewer；备选方案（仅 Editor+ 可 sync）记录于此，
Codex 验收时可复核，但任何调整不得破坏「Viewer 不可 channel.publish」的硬约束。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from .errors import InvalidArgumentError


class Capability(StrEnum):
    """应用能力集合（冻结 7 项，字符串值为稳定机器码）。"""

    READ = "read"
    PRODUCT_WRITE = "product.write"
    PRICING_WRITE = "pricing.write"
    AI_INVOKE = "ai.invoke"
    CHANNEL_SYNC = "channel.sync"
    CHANNEL_PUBLISH = "channel.publish"
    ADMIN = "admin"


class Role(StrEnum):
    """固定四角色（等级关系 viewer → editor → publisher → admin）。"""

    VIEWER = "viewer"
    EDITOR = "editor"
    PUBLISHER = "publisher"
    ADMIN = "admin"


ROLE_ORDER: tuple[Role, ...] = (
    Role.VIEWER,
    Role.EDITOR,
    Role.PUBLISHER,
    Role.ADMIN,
)

_VIEWER_CAPABILITIES = frozenset({Capability.READ, Capability.CHANNEL_SYNC})
_EDITOR_CAPABILITIES = _VIEWER_CAPABILITIES | frozenset(
    {Capability.PRODUCT_WRITE, Capability.PRICING_WRITE, Capability.AI_INVOKE}
)
_PUBLISHER_CAPABILITIES = _EDITOR_CAPABILITIES | frozenset({Capability.CHANNEL_PUBLISH})
_ADMIN_CAPABILITIES = frozenset(Capability)  # 全部 7 项

ROLE_CAPABILITIES: Mapping[Role, frozenset[Capability]] = MappingProxyType(
    {
        Role.VIEWER: _VIEWER_CAPABILITIES,
        Role.EDITOR: _EDITOR_CAPABILITIES,
        Role.PUBLISHER: _PUBLISHER_CAPABILITIES,
        Role.ADMIN: _ADMIN_CAPABILITIES,
    }
)

ROLE_RANK: Mapping[Role, int] = MappingProxyType(
    {role: index + 1 for index, role in enumerate(ROLE_ORDER)}
)


def role_rank(role: Role) -> int:
    """返回角色的等级序号（viewer=1 … admin=4）。"""
    if not isinstance(role, Role):
        raise InvalidArgumentError(
            "role must be a Role member",
            details={"field": "role", "reason": "invalid_role"},
        )
    return ROLE_RANK[role]


def is_at_least(role: Role, minimum: Role) -> bool:
    """判断 ``role`` 的等级是否不低于 ``minimum``（单调等级关系）。"""
    return role_rank(role) >= role_rank(minimum)


def capabilities_for_role(role: Role) -> frozenset[Capability]:
    """返回角色固定能力集合（frozenset，不可变）。"""
    if not isinstance(role, Role):
        raise InvalidArgumentError(
            "role must be a Role member",
            details={"field": "role", "reason": "invalid_role"},
        )
    return ROLE_CAPABILITIES[role]


def parse_role(token: Any) -> Role:
    """解析角色 token（``viewer``/``editor``/``publisher``/``admin``）。"""
    if isinstance(token, Role):
        return token
    if not isinstance(token, str):
        raise InvalidArgumentError(
            "role token must be a string",
            details={"field": "role", "reason": "invalid_type"},
        )
    try:
        return Role(token.strip())
    except ValueError as exc:
        raise InvalidArgumentError(
            "unknown role token",
            details={"field": "role", "reason": "unknown_role"},
        ) from exc


def parse_capability(token: Any) -> Capability:
    """解析单个能力 token（必须是冻结 7 项之一）。"""
    if isinstance(token, Capability):
        return token
    if not isinstance(token, str):
        raise InvalidArgumentError(
            "capability token must be a string",
            details={"field": "capabilities", "reason": "invalid_type"},
        )
    try:
        return Capability(token.strip())
    except ValueError as exc:
        raise InvalidArgumentError(
            "unknown capability token",
            details={"field": "capabilities", "reason": "unknown_capability"},
        ) from exc


def parse_capabilities(tokens: Iterable[Any]) -> frozenset[Capability]:
    """解析能力 token 集合为不可变 frozenset；未知 token 一律拒绝。"""
    return frozenset(parse_capability(token) for token in tokens)
