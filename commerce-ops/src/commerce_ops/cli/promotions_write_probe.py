"""Admin-only explicit CLI for the single-contract Promotions write test."""
from __future__ import annotations

import argparse
import json
import os
import stat
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Sequence

from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import CommerceOpsError, ErrorCode, InvalidArgumentError
from commerce_ops.application.promotions_write_probe import PromotionTestContract, PromotionsWriteProbe
from commerce_ops.cli._errors import ExitCode


@dataclass(frozen=True, slots=True)
class CommandContext:
    service: PromotionsWriteProbe
    authorization: Any
    actor: Callable[[], str]


def build_parser(*, prog: str = "commerce-ops promotions-write-probe") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=prog, description="Admin 专用单合同 Promotions 写入验证")
    parser.add_argument("--authorization-file", required=True, help="权限为 0600 的单测试合同 JSON")
    parser.add_argument("--step", required=True, choices=("join", "modify", "exit"))
    parser.add_argument("--reconcile", action="store_true", help="只读核对指定步骤的已持久化发送意图")
    parser.add_argument("--confirm", action="store_true", help="明确确认执行授权合同中的单一步骤")
    return parser


def _load_contract(path: str) -> PromotionTestContract:
    file_path = Path(path)
    try:
        info = file_path.lstat()
    except OSError as exc:
        raise InvalidArgumentError("authorization file is unavailable", details={"reason": "authorization_file_unavailable"}) from exc
    if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600 or info.st_uid != os.geteuid():
        raise InvalidArgumentError("authorization file must be a regular 0600 file", details={"reason": "authorization_file_permissions"})
    try:
        raw = file_path.read_text(encoding="utf-8")
        value = json.loads(raw)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise InvalidArgumentError("authorization file is invalid", details={"reason": "authorization_file_invalid"}) from exc
    return PromotionTestContract.from_mapping(value)


def build_default_context(*, config: Any | None = None) -> CommandContext:
    from commerce_ops.infrastructure.caddy import SystemOperatorAuthorization

    authorization = SystemOperatorAuthorization()
    authorization.require_system_operator()
    from commerce_ops.cli.bootstrap import open_runtime, resolve_config
    from commerce_ops.cli.channel_composition import _default_credential_resolver
    from commerce_ops.adapters.channel.credential_injection import MercadoStringTokenProvider
    from mercado_ops.adapters.v2.transport import UrllibJsonTransport
    from commerce_ops.infrastructure.promotions_write_probe import MercadoPromotionsWriteGateway

    runtime = open_runtime(config if config is not None else resolve_config())
    from .usage_composition import meter
    resolver = _default_credential_resolver(runtime)
    gateway = MercadoPromotionsWriteGateway(token_provider=MercadoStringTokenProvider(resolver),
                                             transport=meter(runtime, UrllibJsonTransport(), "促销诊断"))
    service = PromotionsWriteProbe(accounts=runtime.channel_store, audit=runtime.audit_repository,
                                  write_gate=runtime.maintenance_gate, gateway=gateway)
    return CommandContext(service, authorization, authorization.principal_username)


def run(argv: Sequence[str] | None = None, *, context: CommandContext | None = None) -> int:
    try:
        ns = build_parser().parse_args(list(sys.argv[1:] if argv is None else argv))
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 0
    try:
        # Gate the real invocation before opening runtime, reading contracts, or
        # resolving a credential. Injected contexts are rechecked as well.
        selected = context if context is not None else build_default_context()
        selected.authorization.require_system_operator()
        contract = _load_contract(ns.authorization_file)
        execution = ExecutionContext(selected.actor(), Source.CLI, frozenset({Capability.ADMIN}))
        if ns.reconcile:
            result = selected.service.reconcile(execution, contract, ns.step)
        else:
            result = selected.service.execute(execution, contract, ns.step, confirm=ns.confirm)
        sys.stdout.write(json.dumps({"schema_version": 1, "kind": "mercado-promotions-write-probe", **result},
                                    ensure_ascii=True, sort_keys=True, separators=(",", ":")) + "\n")
        return int(ExitCode.OK)
    except CommerceOpsError as exc:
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
