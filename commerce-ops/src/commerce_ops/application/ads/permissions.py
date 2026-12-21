"""Ads Application 权限合同；只做确定性授权判断，不访问账号存储。"""

from __future__ import annotations

import re
from typing import Protocol, runtime_checkable

from commerce_ops.application.contracts import (
    Capability,
    ExecutionContext,
    PermissionDeniedError,
    Source,
)
from commerce_ops.application.contracts.errors import InvalidArgumentError

_ACTIONS = frozenset({"read", "draft", "execute", "manage_access"})
_IDENTITY_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_IDENTITY_WHITESPACE_RE = re.compile(r"\s")


def _clean_account_key(value: object) -> str:
    if not isinstance(value, str):
        raise InvalidArgumentError(
            "channel_account_key must be a string",
            details={"field": "channel_account_key", "reason": "not_a_string"},
        )
    cleaned = value.strip()
    if not cleaned:
        raise InvalidArgumentError(
            "channel_account_key must not be empty",
            details={"field": "channel_account_key", "reason": "empty"},
        )
    if _IDENTITY_CONTROL_RE.search(cleaned):
        raise InvalidArgumentError(
            "channel_account_key must not contain control characters",
            details={"field": "channel_account_key", "reason": "control_characters"},
        )
    if _IDENTITY_WHITESPACE_RE.search(cleaned):
        raise InvalidArgumentError(
            "channel_account_key must not contain whitespace",
            details={"field": "channel_account_key", "reason": "whitespace"},
        )
    return cleaned


@runtime_checkable
class AdsAccountGrants(Protocol):
    """按 actor 和渠道账号键查询 Ads 账号授权的只读 Port。"""

    def can_access(self, actor: str, channel_account_key: str) -> bool:
        """actor 是否获准访问该渠道账号的 Ads 数据。"""
        ...


def require_ads_access(
    ctx: ExecutionContext,
    channel_account_key: str,
    *,
    grants: AdsAccountGrants,
    action: str,
) -> None:
    """校验 Ads 的角色、入口来源及账号授权。

    Admin 可访问任意格式合法的账号键。其它用户的 read/draft 必须同时具有
    READ、精确账号 grant；draft 还要求 PRODUCT_WRITE。execute 与 manage_access
    始终要求 WEB/CLI 来源和 ADMIN。账号存在性由调用方的 Application 服务另外检查。
    """
    if not isinstance(ctx, ExecutionContext):
        raise InvalidArgumentError(
            "context must be an ExecutionContext",
            details={"field": "context", "reason": "invalid_type"},
        )
    account_key = _clean_account_key(channel_account_key)
    if not isinstance(action, str) or action not in _ACTIONS:
        raise InvalidArgumentError(
            "unsupported Ads action",
            details={"field": "action", "reason": "invalid_action"},
        )
    if not isinstance(ctx.source, Source) or ctx.source not in (Source.WEB, Source.CLI):
        raise PermissionDeniedError(
            "Ads user operations require a web or CLI context",
            details={"reason": "unsupported_source"},
        )
    # 仅在商品只读投影内允许指定店铺的本地指标。写入和通用机器入口继续拒绝。
    from ..system.product_access import ProductReadContext
    if isinstance(ctx, ProductReadContext):
        if (action == "read" and any(ctx.permits(section, account_key) for section in
                ("product.metrics.read", "product.ads.read", "product.profit.read"))
                and (ctx.admin_owner or grants.can_access(ctx.owner, account_key) is True)):
            return
        raise PermissionDeniedError("无此店铺的广告读取权限")
    if ctx.actor.startswith("machine:"):
        raise PermissionDeniedError(
            "Ads operations are not available to machine identities",
            details={"reason": "machine_identity_forbidden"},
        )
    if not isinstance(grants, AdsAccountGrants):
        raise InvalidArgumentError(
            "Ads account grants dependency is invalid",
            details={"field": "grants", "reason": "dependency_invalid"},
        )

    is_admin = ctx.has_capability(Capability.ADMIN)
    if action in ("execute", "manage_access"):
        if not is_admin:
            raise PermissionDeniedError(
                "Ads execution and access management require ADMIN",
                details={"reason": "admin_required", "action": action},
            )
        return

    if action == "draft" and not ctx.has_capability(Capability.PRODUCT_WRITE):
        raise PermissionDeniedError(
            "Ads draft preparation requires PRODUCT_WRITE",
            details={"reason": "insufficient_capability", "capability": Capability.PRODUCT_WRITE.value},
        )
    if is_admin:
        return
    if not ctx.has_capability(Capability.READ):
        raise PermissionDeniedError(
            "Ads account access requires READ",
            details={"reason": "insufficient_capability", "capability": Capability.READ.value},
        )
    if grants.can_access(ctx.actor, account_key) is not True:
        raise PermissionDeniedError(
            "actor is not authorized for this Ads account",
            details={"reason": "account_access_denied"},
        )
