"""Admin CLI for controlled recovery of ambiguous Paris batch publishes."""
from __future__ import annotations

import argparse
import dataclasses
import enum
import json
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from typing import Any

from commerce_ops.application.contracts import ExecutionContext, Role, Source, capabilities_for_role
from commerce_ops.application.contracts.errors import CommerceOpsError, InvalidArgumentError
from commerce_ops.infrastructure.caddy.lifecycle import SystemOperatorAuthorization

LOGISTICS_ATTRIBUTES = {
    "length_cm": "bdde5cb4-fa04-4b24-ba01-a7d9ce9e64c1",
    "width_cm": "4c72189a-8d02-48ee-b667-5bddf1c70418",
    "height_cm": "6b3eccfa-06d2-4676-aad3-2a91d2f9b815",
    "weight_g": "22274b1a-4bbe-4491-82dd-c5e266d60366",
}


def _json_value(value: Any) -> Any:
    """Serialize Application DTOs as structured JSON, never repr strings."""
    public = getattr(value, "to_public", None)
    if callable(public):
        return _json_value(public())
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {field.name: _json_value(getattr(value, field.name))
                for field in dataclasses.fields(value)}
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, enum.Enum):
        return value.value
    if isinstance(value, dict):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    return value


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m commerce_ops.cli.paris_publish_recovery")
    sub = p.add_subparsers(dest="action", required=True)
    listing = sub.add_parser("list")
    listing.add_argument("--source-plan-id", required=True)
    prepare = sub.add_parser("prepare")
    prepare.add_argument("--source-plan-id", required=True)
    prepare.add_argument("--submission-id", required=True, action="append")
    prepare.add_argument("--plan-id", required=True)
    prepare.add_argument("--idempotency-key", required=True)
    patch = sub.add_parser("patch-logistics")
    patch.add_argument("--plan-id", required=True)
    patch.add_argument("--logistics-file", required=True)
    patch.add_argument("--idempotency-key", required=True)
    preview = sub.add_parser("preview")
    preview.add_argument("--plan-id", required=True)
    confirm = sub.add_parser("confirm")
    confirm.add_argument("--plan-id", required=True)
    confirm.add_argument("--expected-source-fingerprint", required=True)
    confirm.add_argument("--manual-not-found", action="store_true", required=True)
    confirm.add_argument("--accept-duplicate-risk", action="store_true", required=True)
    confirm.add_argument("--reason", required=True)
    confirm.add_argument("--idempotency-key", required=True)
    return p


def _logistics(path: str) -> dict[str, int]:
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        raise InvalidArgumentError("logistics file must contain valid JSON", details={"field": "logistics_file", "reason": "invalid_json"}) from None
    if not isinstance(value, dict) or set(value) != set(LOGISTICS_ATTRIBUTES):
        raise InvalidArgumentError("logistics must contain exactly the four supported fields", details={"field": "logistics_file", "reason": "invalid_fields"})
    if any(type(value[k]) is not int or value[k] <= 0 for k in LOGISTICS_ATTRIBUTES):
        raise InvalidArgumentError("logistics values must be positive integers", details={"field": "logistics_file", "reason": "invalid_value"})
    return value


def run_action(args: argparse.Namespace, *, recovery: Any, commands: Any,
               payload_composer: Any, query: Any, plan_checks: Any,
               context: ExecutionContext) -> Any:
    if args.action == "list":
        return recovery.list_units(context, args.source_plan_id)
    if args.action == "prepare":
        return recovery.create_draft(context, args.source_plan_id, args.submission_id,
            plan_id=args.plan_id, idempotency_key=args.idempotency_key)
    if args.action == "patch-logistics":
        recovery.preview(context, args.plan_id)
        values = _logistics(args.logistics_file)
        plan = query.get_plan(context, args.plan_id)
        if plan is None:
            raise InvalidArgumentError("recovery plan was not found", details={"field": "plan_id", "reason": "not_found"})
        attrs = dict(plan.content.attributes or {})
        attrs.update({LOGISTICS_ATTRIBUTES[k]: str(v) for k, v in values.items()})
        content = replace(plan.content, attributes=attrs)
        updated = commands.update_plan_draft(context, plan_id=args.plan_id, content=content,
            members=plan.members, hero_version_refs=plan.hero_version_refs)
        return {"plan_id": updated.plan_id, "status": updated.status.value,
                "logistics": values}
    if args.action == "preview":
        recovery_preview = recovery.preview(context, args.plan_id)
        plan = query.get_plan(context, args.plan_id)
        validation = plan_checks.run(plan)
        payloads = payload_composer.compose(replace(plan, validation=validation))
        return {"recovery": recovery_preview, "validation": validation.to_public(),
                "payload_count": len(payloads.items)}
    preview = recovery.preview(context, args.plan_id)
    confirmation = {"expected_source_fingerprint": args.expected_source_fingerprint,
        "manual_not_found": args.manual_not_found,
        "duplicate_risk_acknowledged": args.accept_duplicate_risk, "reason": args.reason}
    recovery.validate_confirmation(context, args.plan_id, confirmation)
    plan = query.get_plan(context, args.plan_id)
    validation = plan_checks.run(plan)
    plan = commands.update_plan_draft(context, plan_id=args.plan_id, validation=validation,
                                      at=getattr(args, "at", None))
    payloads = payload_composer.compose(plan)  # inspect/prepare media before confirmation
    result = commands.confirm_plan(context, plan_id=args.plan_id, payloads=payloads,
                                   recovery_confirmation=confirmation, at=getattr(args, "at", None))
    return {"preview": preview, "result": result}


def build_services(runtime: Any) -> Any:
    """Build the same real ChannelApiServices composition used by CLI operations."""
    from commerce_ops.application.ai import AiCapability, ProfileSnapshot, ProviderKind
    from commerce_ops.cli.channel_composition import build_channel_api_services
    profile = ProfileSnapshot(profile_key="unused_recovery_profile", task_type="channel_category_assistance",
        provider_kind=ProviderKind.OPENAI_COMPATIBLE, base_url="https://invalid.example/v1", model="unused",
        prompt_version="1", schema_version="1", capabilities=frozenset({AiCapability.TEXT}),
        parameters={}, credential_ref="unused")
    return build_channel_api_services(runtime, ai_profile=profile)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        authorization = SystemOperatorAuthorization()
        authorization.require_system_operator()
        from commerce_ops.cli.bootstrap import open_runtime, resolve_config
        from commerce_ops.cli.channel_accounts import build_default_context
        from commerce_ops.application.channel.paris_publish_recovery import ParisPublishRecoveryService

        operator = build_default_context()
        operator.authorization.require_system_operator()
        runtime = open_runtime(resolve_config())
        services = build_services(runtime)
        key = getattr(args, "idempotency_key", None)
        context = ExecutionContext(actor=operator.actor(), source=Source.CLI,
            capabilities=capabilities_for_role(Role.ADMIN), idempotency_key=key)
        result = run_action(args,
            recovery=ParisPublishRecoveryService(store=runtime.channel_store, write_gate=runtime.maintenance_gate),
            commands=services.commands, payload_composer=services.payload_composer,
            query=services.query, plan_checks=services.plan_checks, context=context)
        print(json.dumps(_json_value({"schema_version": 1, "action": args.action, "result": result}),
                         ensure_ascii=False))
        return 0
    except CommerceOpsError as exc:
        print(json.dumps({"schema_version": 1, "error": exc.to_public()}, ensure_ascii=False))
        return 1
    except Exception:
        print(json.dumps({"schema_version": 1, "error": {"code": "internal_error",
            "message": "Paris publish recovery failed.", "details": {}}}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
