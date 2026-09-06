"""角色解析 Port（S3-04A）。

Web 身份只接受受信回环代理覆盖的 ``X-Authenticated-User``；由调用方（或后续
用户存储适配）注入的 ``UserAccessResolver`` 把该 actor 解析为固定四角色之一。

- ``UserAccessResolver``：只读 ``typing.Protocol``，不承担 I/O/存储实现。
- ``resolve`` 返回 ``Role`` 成员时视为有效；返回 ``None`` 表示缺失/禁用/未知
  用户，一律 fail-closed（Web 门禁拒绝为该请求构造任何能力）。
- ``FixedUserAccessResolver``：给定 actor→Role 映射的内存实现，用于装配与测试；
  构造时即校验角色 token，未知角色在构造期拒绝，避免运行期漂移。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Protocol, runtime_checkable

from commerce_ops.application.contracts import Role
from commerce_ops.application.contracts.capabilities import parse_role
from commerce_ops.application.contracts.errors import InvalidArgumentError


@runtime_checkable
class UserAccessResolver(Protocol):
    """把受信代理身份解析为角色的 Port（缺失/禁用/未知返回 None）。"""

    def resolve(self, actor: str) -> Role | None:
        """返回 actor 的有效角色；无法建立有效身份时返回 None。"""
        ...


class FixedUserAccessResolver:
    """基于只读 actor→Role 映射的角色解析器（内存实现；用于装配/测试）。"""

    __slots__ = ("_roles",)

    def __init__(self, roles: Mapping[str, Any]) -> None:
        if not isinstance(roles, Mapping):
            raise InvalidArgumentError(
                "roles must be a mapping of actor to role",
                details={"field": "roles", "reason": "invalid_type"},
            )
        resolved: dict[str, Role] = {}
        for actor, role in roles.items():
            if not isinstance(actor, str) or not actor.strip():
                raise InvalidArgumentError(
                    "actor keys must be non-empty strings",
                    details={"field": "roles", "reason": "invalid_actor"},
                )
            parsed = parse_role(role)
            if not isinstance(parsed, Role):
                raise InvalidArgumentError(
                    "role must be a Role member",
                    details={"field": "roles", "reason": "invalid_role"},
                )
            resolved[actor.strip()] = parsed
        self._roles = resolved

    def resolve(self, actor: str) -> Role | None:
        if not isinstance(actor, str):
            return None
        return self._roles.get(actor)

    def __repr__(self) -> str:
        return f"FixedUserAccessResolver(users={sorted(self._roles)})"
