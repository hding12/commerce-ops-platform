"""Admin-only CLI for a one-shot review repair on an existing Paris listing."""
from __future__ import annotations

from typing import Protocol, runtime_checkable

from commerce_ops.application.contracts import ExecutionContext, Role, Source, capabilities_for_role
from commerce_ops.application.contracts.errors import ConfigurationError, InvalidArgumentError


@runtime_checkable
class ParisReviewRepairPort(Protocol):
    def preview(self, context: object, *, publish_submission_id: object): ...
    def confirm(self, context: object, *, publish_submission_id: object,
                expected_remote_fingerprint: object, reason: object): ...


def configure_parser(actions) -> None:
    parser = actions.add_parser(
        "review-repair",
        help="预览或明确确认已有 Paris listing 的一次官方内容重提",
        description="只处理成功发布来源对应的原 listing；默认预览，写入需显式 --confirm。",
    )
    parser.add_argument("--publish-submission-id", required=True)
    parser.add_argument("--confirm", action="store_true", help="明确确认并排队一次官方更新；审核状态另行核对")
    parser.add_argument("--refresh-media", action="store_true", help="旧参数保留；新公开流程不支持，换图请使用专用图片修复")
    parser.add_argument("--expected-fingerprint", help="确认时使用预览返回的远端指纹")
    parser.add_argument("--reason", help="确认原因，写入审计")
    parser.add_argument("--idempotency-key", help="此次确认的稳定幂等键")


def handle(namespace, context) -> int:
    from .channel_accounts import _emit_json

    context.authorization.require_system_operator()
    service = context.review_repairs
    if callable(service) and not isinstance(service, ParisReviewRepairPort):
        service = service()
    if not isinstance(service, ParisReviewRepairPort):
        raise ConfigurationError("Paris复审修复服务不可用。", details={"reason": "review_repair_unavailable"})
    execution = ExecutionContext(
        actor=context.actor(), source=Source.CLI,
        capabilities=capabilities_for_role(Role.ADMIN),
    )
    if namespace.confirm:
        missing = [name for name, value in (
            ("--expected-fingerprint", namespace.expected_fingerprint),
            ("--reason", namespace.reason),
            ("--idempotency-key", namespace.idempotency_key),
        ) if not isinstance(value, str) or not value.strip()]
        if missing:
            raise InvalidArgumentError(
                "confirmed Paris review repair requires an expected fingerprint, reason and idempotency key",
                details={"field": "confirmation", "reason": "required", "missing": missing},
            )
        confirm_method = getattr(service, "confirm", None)
        if not callable(confirm_method):
            raise ConfigurationError("Paris复审修复确认服务不可用。", details={"reason": "review_repair_confirm_unavailable"})
        execution = ExecutionContext(
            actor=context.actor(), source=Source.CLI,
            capabilities=capabilities_for_role(Role.ADMIN),
            idempotency_key=namespace.idempotency_key,
        )
        result = confirm_method(
            execution, publish_submission_id=namespace.publish_submission_id,
            expected_remote_fingerprint=namespace.expected_fingerprint,
            reason=namespace.reason,
            **({"refresh_media": True} if namespace.refresh_media else {}),
        )
    else:
        if any(value is not None for value in (
            namespace.expected_fingerprint, namespace.reason, namespace.idempotency_key,
        )):
            raise InvalidArgumentError(
                "confirmation fields require --confirm",
                details={"field": "confirmation", "reason": "confirm_flag_required"},
            )
        result = service.preview(
            execution, publish_submission_id=namespace.publish_submission_id,
            **({"refresh_media": True} if namespace.refresh_media else {}),
        )
    _emit_json({
        "schema_version": 1,
        "kind": "commerce-ops-paris-review-repair",
        "confirmed": bool(namespace.confirm),
        "result": result,
    })
    return 0
