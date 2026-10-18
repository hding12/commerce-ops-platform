"""Admin CLI for a single, confirmed Paris listing description append."""
from __future__ import annotations

from commerce_ops.application.contracts import ExecutionContext, Role, Source, capabilities_for_role
from commerce_ops.application.contracts.errors import ConfigurationError, InvalidArgumentError


def configure_parser(actions) -> None:
    parser = actions.add_parser(
        "paris-description-update",
        help="为一个已有 Paris listing 追加当前 SKU 尺码说明",
        description="预览后逐条确认；每个 listing 最多发送一次完整上下文 PATCH，结果未知只允许只读对账。",
    )
    commands = parser.add_subparsers(dest="paris_description_action", required=True)
    preview = commands.add_parser("preview", help="读取商品及最新尺码事实并生成预览")
    preview.add_argument("--account-key", required=True)
    preview.add_argument("--listing-key", required=True)
    preview.add_argument("--reason", required=True)
    preview.add_argument("--idempotency-key", required=True)
    confirm = commands.add_parser("confirm", help="确认预览并执行一次描述更新")
    confirm.add_argument("--account-key", required=True)
    confirm.add_argument("--plan-id", required=True)
    confirm.add_argument("--expected-version", required=True, type=int)
    confirm.add_argument("--idempotency-key", required=True)
    reconcile = commands.add_parser("reconcile", help="只读核对未知更新结果")
    reconcile.add_argument("--account-key", required=True)
    reconcile.add_argument("--plan-id", required=True)


def handle(namespace, context) -> int:
    from .channel_accounts import _emit_json

    context.authorization.require_system_operator()
    service = context.paris_description_updates
    if service is None:
        raise ConfigurationError("Paris description update is unavailable", details={"reason": "service_unavailable"})
    action = namespace.paris_description_action
    key = getattr(namespace, "idempotency_key", None)
    execution = ExecutionContext(
        actor=context.actor(), source=Source.CLI,
        capabilities=capabilities_for_role(Role.ADMIN), idempotency_key=key,
    )
    if action == "preview":
        result = service.preview(execution, namespace.account_key, namespace.listing_key, reason=namespace.reason)
    elif action == "confirm":
        result = service.confirm(execution, namespace.account_key, namespace.plan_id,
                                 expected_version=namespace.expected_version)
    elif action == "reconcile":
        result = service.reconcile(execution, namespace.account_key, namespace.plan_id)
    else:
        raise InvalidArgumentError("unknown Paris description action", details={"reason": "action_invalid"})
    _emit_json({"schema_version": 1, "kind": "commerce-ops-paris-description-update", "action": action, "result": result})
    return 0


__all__ = ["configure_parser", "handle"]
