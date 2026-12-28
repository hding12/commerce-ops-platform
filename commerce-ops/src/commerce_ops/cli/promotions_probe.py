"""Admin-only explicit read probe for Mercado Libre Promotions."""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from typing import Any, Callable, Sequence

from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import CommerceOpsError, ErrorCode
from commerce_ops.cli._errors import ExitCode
from commerce_ops.application.promotions_probe import PromotionsProbeService


@dataclass(frozen=True, slots=True)
class CommandContext:
    service: PromotionsProbeService
    authorization: Any
    actor: Callable[[], str]


def build_parser(*, prog: str = "commerce-ops promotions-probe") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=prog, description="Admin 专用美客多 Promotions 只读验证")
    parser.add_argument("--account-key", required=True, help="本地已启用的 Mercado Libre 账号键")
    parser.add_argument("--kind", required=True, choices=("seller", "campaign-items", "campaign-detail", "item"))
    parser.add_argument("--resource-id", help="campaign-items、campaign-detail 或 item 查询所需资源 ID")
    parser.add_argument("--promotion-type", choices=("DEAL", "MARKETPLACE_CAMPAIGN", "PRICE_DISCOUNT", "SELLER_CAMPAIGN",
                                                      "SMART", "LIGHTNING", "DOD", "VOLUME", "PRICE_MATCHING"),
                        help="campaign-items 或 campaign-detail 必填，例如 DEAL")
    parser.add_argument("--limit", type=int, default=50)
    parser.add_argument("--cursor")
    return parser


def build_default_context(*, config: Any | None = None) -> CommandContext:
    from commerce_ops.infrastructure.caddy import SystemOperatorAuthorization

    authorization = SystemOperatorAuthorization()
    authorization.require_system_operator()
    from commerce_ops.cli.bootstrap import open_runtime, resolve_config
    from commerce_ops.cli.channel_composition import _default_credential_resolver
    from commerce_ops.adapters.channel.credential_injection import MercadoStringTokenProvider
    from mercado_ops.adapters.v2.transport import UrllibJsonTransport
    from commerce_ops.infrastructure.promotions_probe import MercadoPromotionsProbe

    runtime = open_runtime(config if config is not None else resolve_config())
    from .usage_composition import meter
    resolver = _default_credential_resolver(runtime)
    gateway = MercadoPromotionsProbe(token_provider=MercadoStringTokenProvider(resolver), transport=meter(runtime, UrllibJsonTransport(), "促销诊断"))
    return CommandContext(PromotionsProbeService(accounts=runtime.channel_store, gateway=gateway),
                          authorization, authorization.principal_username)


def run(argv: Sequence[str] | None = None, *, context: CommandContext | None = None) -> int:
    try:
        ns = build_parser().parse_args(list(sys.argv[1:] if argv is None else argv))
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 0
    try:
        selected = context if context is not None else build_default_context()
        selected.authorization.require_system_operator()
        result = selected.service.query(
            ExecutionContext(selected.actor(), Source.CLI, frozenset({Capability.ADMIN})),
            ns.account_key, ns.kind, resource_id=ns.resource_id, limit=ns.limit, cursor=ns.cursor,
            promotion_type=ns.promotion_type)
        sys.stdout.write(json.dumps({"schema_version": 1, "kind": "mercado-promotions-probe", **result},
                                    ensure_ascii=True, sort_keys=True, separators=(",", ":")) + "\n")
        return int(ExitCode.OK)
    except CommerceOpsError as exc:
        # Only fixed public application messages/reasons are emitted; never repr or causes.
        sys.stderr.write(json.dumps({"error": exc.public_code, "message": exc.message, "details": exc.details},
                                    ensure_ascii=True, sort_keys=True, separators=(",", ":")) + "\n")
        return int(ExitCode.CONFIGURATION if exc.code is ErrorCode.CONFIGURATION else ExitCode.ERROR)
    except KeyboardInterrupt:
        return int(ExitCode.SIGINT)
    except Exception:
        sys.stderr.write('{"error":"internal_error","message":"内部错误。"}\n')
        return int(ExitCode.ERROR)


__all__ = ["CommandContext", "build_parser", "build_default_context", "run"]


if __name__ == "__main__":
    raise SystemExit(run())
