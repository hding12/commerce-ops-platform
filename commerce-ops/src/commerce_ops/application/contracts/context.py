"""身份来源与 ExecutionContext 合同（S1-01，V2 设计 2.2、5.2）。

身份来源约定（V2 2.2）：

- Web：``actor`` = Reverse Proxy 认证用户；``source = web``。
- CLI：``actor`` = 当前 OS/SSH 用户或明确配置的内部身份；``source = cli``
  （CLI 为 Admin-only 维护入口）。
- Worker：``actor = system:<job_type>``；``source = worker``；
  ``triggered_by`` = 发起任务用户（必需）。

ExecutionContext 为不可变 DTO：

- ``actor`` 非空、不含控制字符；拒绝空身份。
- ``source`` 只能是 ``Source`` 成员；拒绝非法来源。
- ``capabilities`` 未显式提供时 fail-closed 取 viewer 能力集；显式空集合表示
  「无任何能力」（全部操作被拒），保持显式语义。
- worker 来源要求 ``actor`` 以 ``system:`` 开头且必须携带 ``triggered_by``。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from ._tokens import clean_optional_token, clean_required_token
from .capabilities import Capability, Role, capabilities_for_role, parse_capabilities
from .dto import as_public
from .errors import InvalidArgumentError

# job_type token：字母/数字开头，仅含 [A-Za-z0-9._-]，不允许空白/控制字符/冒号。
_JOB_TYPE_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


class Source(StrEnum):
    """ExecutionContext 的入口来源（固定三值）。"""

    WEB = "web"
    CLI = "cli"
    WORKER = "worker"

    @classmethod
    def parse(cls, token: Any) -> "Source":
        """解析来源 token；非法来源抛 InvalidArgumentError（信息不含 token 值）。"""
        if isinstance(token, Source):
            return token
        if not isinstance(token, str):
            raise InvalidArgumentError(
                "source must be a string",
                details={"field": "source", "reason": "invalid_type"},
            )
        try:
            return cls(token.strip())
        except ValueError as exc:
            raise InvalidArgumentError(
                "invalid execution source",
                details={"field": "source", "reason": "invalid_source"},
            ) from exc


@dataclass(frozen=True, slots=True)
class ExecutionContext:
    """一次业务操作的执行上下文（不可变；构造即校验）。"""

    actor: str
    source: Source
    capabilities: frozenset[Capability] | None = None
    request_id: str | None = None
    idempotency_key: str | None = None
    triggered_by: str | None = None

    def __post_init__(self) -> None:
        actor = clean_required_token(self.actor, field="actor")
        object.__setattr__(self, "actor", actor)
        if not isinstance(self.source, Source):
            raise InvalidArgumentError(
                "source must be a Source member",
                details={"field": "source", "reason": "invalid_source"},
            )
        if self.capabilities is None:
            resolved = capabilities_for_role(Role.VIEWER)
        else:
            resolved = parse_capabilities(self.capabilities)
        object.__setattr__(self, "capabilities", resolved)
        object.__setattr__(self, "request_id", clean_optional_token(self.request_id, field="request_id"))
        object.__setattr__(
            self, "idempotency_key", clean_optional_token(self.idempotency_key, field="idempotency_key")
        )
        triggered_by = clean_optional_token(self.triggered_by, field="triggered_by")
        object.__setattr__(self, "triggered_by", triggered_by)
        if self.source is Source.WORKER:
            if not _is_valid_worker_actor(self.actor):
                raise InvalidArgumentError(
                    "worker context actor must be 'system:<job_type>' with a "
                    "non-empty, whitespace-free job_type token",
                    details={"field": "actor", "reason": "invalid_worker_actor"},
                )
            if triggered_by is None:
                raise InvalidArgumentError(
                    "worker context requires triggered_by",
                    details={"field": "triggered_by", "reason": "missing"},
                )

    def has_capability(self, capability: Capability) -> bool:
        """判断上下文是否具备指定能力（后端授权的唯一判定基础）。"""
        return capability in self.capabilities

    def to_public(self) -> dict[str, Any]:
        """返回入口可安全序列化的公开结构（能力按字符串排序，确定性）。"""
        return as_public(self)


def _is_valid_worker_actor(actor: str) -> bool:
    """worker actor 形如 ``system:<job_type>``，job_type 为合法 token。"""
    prefix = "system:"
    if not actor.startswith(prefix):
        return False
    job_type = actor[len(prefix) :]
    return _JOB_TYPE_TOKEN_RE.fullmatch(job_type) is not None
