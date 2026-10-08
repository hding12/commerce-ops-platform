"""受限渠道替换 CLI：默认预览，真实 OS 身份，经 Application 持久化 Job。"""
from __future__ import annotations

from typing import Protocol, runtime_checkable

from commerce_ops.application.contracts import ExecutionContext, Role, Source, capabilities_for_role
from commerce_ops.application.contracts.errors import ConfigurationError


@runtime_checkable
class ChannelReplacementPort(Protocol):
    def preview_replacement(self, context: object, *, plan_id: object,
                            previous_listing_keys: object) -> dict: ...

    def prepare_replacement(self, context: object, *, plan_id: object,
                            previous_listing_keys: object, expected_fingerprint: object,
                            reason: object) -> dict: ...


def configure_parser(actions) -> None:
    parser = actions.add_parser(
        "replacement", help="停用链接受控替换：预览或显式准备删除任务（Admin）",
        description="默认只读预览；--apply 创建受控删除任务，不直接发布新链接。",
    )
    parser.add_argument("--plan-id", required=True, help="已审核的新发布草稿 ID")
    parser.add_argument("--previous-listing-key", action="append", required=True,
                        help="待替换的旧 listing_key；每个链接重复一次")
    parser.add_argument("--apply", action="store_true", help="显式提交删除任务")
    parser.add_argument("--expected-fingerprint", help="预览返回的指纹；应用时必填")
    parser.add_argument("--reason", help="明确操作原因；应用时必填")


def handle(namespace, context) -> int:
    from .channel_accounts import _emit_json

    context.authorization.require_system_operator()
    service = context.replacements
    if callable(service) and not isinstance(service, ChannelReplacementPort):
        service = service()
    if not isinstance(service, ChannelReplacementPort):
        raise ConfigurationError("渠道替换服务不可用。", details={"reason": "replacement_unavailable"})
    apply_now = namespace.apply
    if apply_now and (not namespace.expected_fingerprint or not namespace.reason
                      or not namespace.reason.strip()):
        raise ConfigurationError("--apply 必须提供预览指纹和操作原因。",
                                 details={"reason": "replacement_confirmation_required"})
    execution = ExecutionContext(actor=context.actor(), source=Source.CLI,
                                 capabilities=capabilities_for_role(Role.ADMIN))
    args = {"plan_id": namespace.plan_id,
            "previous_listing_keys": tuple(namespace.previous_listing_key)}
    if apply_now:
        result = service.prepare_replacement(
            execution, **args, expected_fingerprint=namespace.expected_fingerprint,
            reason=namespace.reason,
        )
    else:
        result = service.preview_replacement(execution, **args)
    _emit_json({"schema_version": 1, "kind": "commerce-ops-channel-replacement",
                "applied": apply_now, "result": result})
    return 0
