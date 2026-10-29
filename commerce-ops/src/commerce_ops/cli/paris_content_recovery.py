"""Standalone Admin CLI for a single, explicitly acknowledged Paris UNKNOWN recovery."""
from __future__ import annotations

import argparse

from commerce_ops.application.contracts import ExecutionContext, Role, Source, capabilities_for_role
from commerce_ops.application.contracts.errors import CommerceOpsError
from commerce_ops.infrastructure.caddy.lifecycle import SystemOperatorAuthorization


def build_parser():
    parser = argparse.ArgumentParser(prog="python -m commerce_ops.cli.paris_content_recovery")
    actions = parser.add_subparsers(dest="action", required=True)
    for action in ("preview", "confirm", "reconcile"):
        item = actions.add_parser(action)
        item.add_argument("--account-key", required=True)
        item.add_argument("--plan-id", required=True)
        if action in {"preview", "confirm"}:
            item.add_argument("--expected-version", required=True, type=int)
            item.add_argument("--reason", required=True)
            item.add_argument("--idempotency-key", required=True)
        if action == "confirm":
            item.add_argument("--accept-unknown-risk", action="store_true", required=True,
                              help="acknowledge that the original timed-out PATCH may still apply later")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    from .channel_accounts import _emit_json
    try:
        authorization = SystemOperatorAuthorization()
        authorization.require_system_operator()
        from .bootstrap import open_runtime, resolve_config
        from .paris_content_composition import build_paris_content_service
        from commerce_ops.application.channel.paris_content_recovery import ParisContentRecoveryService

        runtime = open_runtime(resolve_config())
        service = ParisContentRecoveryService(content_service=build_paris_content_service(runtime))
        context = ExecutionContext(actor=authorization.principal_username(), source=Source.CLI,
            capabilities=capabilities_for_role(Role.ADMIN),
            idempotency_key=getattr(args, "idempotency_key", None))
        if args.action == "preview":
            result = service.preview(context, args.account_key, args.plan_id,
                expected_version=args.expected_version, reason=args.reason)
        elif args.action == "confirm":
            result = service.confirm(context, args.account_key, args.plan_id,
                expected_version=args.expected_version, accept_unknown_risk=args.accept_unknown_risk, reason=args.reason)
        else:
            result = service.reconcile(context, args.account_key, args.plan_id)
        _emit_json({"schema_version": 1, "kind": "commerce-ops-paris-content-manual-recovery",
                    "action": args.action, "result": result})
        return 0
    except CommerceOpsError as exc:
        _emit_json({"schema_version": 1, "error": exc.to_public()})
        return 1
    except Exception:
        _emit_json({"schema_version": 1, "error": {"code": "internal_error", "message": "Manual recovery failed.", "details": {}}})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
