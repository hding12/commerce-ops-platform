"""Admin-only full-store MLC promotions census (JSON Lines)."""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from typing import Any, Callable, Sequence

from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import CommerceOpsError, ErrorCode
from commerce_ops.application.promotions_census import PromotionsCensusService
from commerce_ops.cli._errors import ExitCode


@dataclass(frozen=True, slots=True)
class CommandContext:
    service: PromotionsCensusService
    authorization: Any
    actor: Callable[[], str]


def build_parser(*, prog: str = "commerce-ops promotions-census") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=prog, description="Admin 专用全店商品促销资格只读普查")
    parser.add_argument("--account-key", required=True, help="本地已启用的 Mercado Libre 账号键")
    return parser


def build_default_context(*, config: Any | None = None) -> CommandContext:
    from commerce_ops.infrastructure.caddy import SystemOperatorAuthorization

    authorization = SystemOperatorAuthorization()
    authorization.require_system_operator()
    from commerce_ops.cli.bootstrap import open_runtime, resolve_config
    from commerce_ops.cli.channel_composition import _default_credential_resolver
    from commerce_ops.adapters.channel.credential_injection import MercadoStringTokenProvider
    from mercado_ops.adapters.v2.transport import UrllibJsonTransport
    from commerce_ops.infrastructure.promotions_census import MercadoPromotionsCensus

    runtime = open_runtime(config if config is not None else resolve_config())
    from .usage_composition import meter
    resolver = _default_credential_resolver(runtime)
    gateway = MercadoPromotionsCensus(token_provider=MercadoStringTokenProvider(resolver),
                                      transport=meter(runtime, UrllibJsonTransport(), "促销诊断"))
    return CommandContext(PromotionsCensusService(accounts=runtime.channel_store, gateway=gateway),
                          authorization, authorization.principal_username)


def _emit(record: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(record, ensure_ascii=True, sort_keys=True,
                                separators=(",", ":")) + "\n")
    sys.stdout.flush()


def run(argv: Sequence[str] | None = None, *, context: CommandContext | None = None) -> int:
    try:
        ns = build_parser().parse_args(list(sys.argv[1:] if argv is None else argv))
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 0
    try:
        selected = context if context is not None else build_default_context()
        selected.authorization.require_system_operator()
        selected.service.run(
            ExecutionContext(selected.actor(), Source.CLI, frozenset({Capability.ADMIN})),
            ns.account_key, _emit)
        return int(ExitCode.OK)
    except CommerceOpsError as exc:
        # The public Application error contains no upstream response body or credentials.
        sys.stderr.write(json.dumps({"error": exc.public_code, "message": exc.message,
                                     "details": exc.details}, ensure_ascii=True,
                                    sort_keys=True, separators=(",", ":")) + "\n")
        return int(ExitCode.CONFIGURATION if exc.code is ErrorCode.CONFIGURATION else ExitCode.ERROR)
    except KeyboardInterrupt:
        return int(ExitCode.SIGINT)
    except Exception:
        sys.stderr.write('{"error":"internal_error","message":"内部错误。"}\n')
        return int(ExitCode.ERROR)


__all__ = ["CommandContext", "build_parser", "build_default_context", "run"]


if __name__ == "__main__":
    raise SystemExit(run())
