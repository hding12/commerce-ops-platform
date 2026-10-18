"""Admin-only CLI for assigning and inspecting Ads account grants."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from typing import Any, Callable, Protocol, Sequence

from commerce_ops.application.ads.access_service import AdsAccessService
from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import CommerceOpsError, ConfigurationError, ErrorCode, InvalidArgumentError
from commerce_ops.cli._errors import ExitCode

NAME = "ads"
HELP = "广告只读账号授权管理"
_ACTION = "ads_access_action"


class SystemOperator(Protocol):
    def require_system_operator(self) -> None: ...


class AdsAccessPort(Protocol):
    def grant(self, context: ExecutionContext, username: str, channel_account_key: str, *, expected_revision: int, idempotency_key: str) -> Any: ...
    def revoke(self, context: ExecutionContext, username: str, channel_account_key: str, *, expected_revision: int, idempotency_key: str) -> Any: ...
    def list_grants(self, context: ExecutionContext, channel_account_key: str | None = None) -> Any: ...


@dataclass(frozen=True, slots=True)
class AdsAccessCommandContext:
    access: AdsAccessPort
    authorization: SystemOperator
    actor: Callable[[], str]

    def __post_init__(self) -> None:
        if any(not callable(getattr(self.access, name, None)) for name in ("grant", "revoke", "list_grants")):
            raise ConfigurationError("Ads access service is invalid", details={"reason": "dependency_invalid"})
        if not callable(getattr(self.authorization, "require_system_operator", None)) or not callable(self.actor):
            raise ConfigurationError("Ads operator authorization is invalid", details={"reason": "dependency_invalid"})


def configure(parser: argparse.ArgumentParser) -> None:
    groups = parser.add_subparsers(dest="ads_group", metavar="GROUP")
    sync = groups.add_parser("sync-run", help="运行独立广告分析同步进程")
    sync.add_argument("--once", action="store_true", help="执行一次调度和采集后退出")
    access = groups.add_parser("access", help="管理 Ads 账号 read grant")
    actions = access.add_subparsers(dest=_ACTION, metavar="ACTION")
    for name in ("grant", "revoke"):
        leaf = actions.add_parser(name, help="授予或撤销用户的 Ads 账号访问权限")
        leaf.add_argument("--username", required=True)
        leaf.add_argument("--account-key", required=True)
        leaf.add_argument("--expected-revision", required=True, type=_nonnegative_int)
        leaf.add_argument("--idempotency-key", required=True)
    listing = actions.add_parser("list", help="列出 Ads 账号授权")
    listing.add_argument("--account-key")


def _nonnegative_int(value: str) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError("expected revision must be a non-negative integer") from exc
    if parsed < 0:
        raise argparse.ArgumentTypeError("expected revision must be a non-negative integer")
    return parsed


def _emit(payload: object) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":")) + "\n")


def _dispatch(namespace: argparse.Namespace, context: AdsAccessCommandContext | None) -> int:
    if getattr(namespace, "ads_group", None) == "sync-run":
        from .ads_sync import run_sync
        return run_sync(once=namespace.once)
    action = getattr(namespace, _ACTION, None)
    if action not in ("grant", "revoke", "list"):
        build_parser().print_help(sys.stdout)
        return int(ExitCode.OK)
    selected = context if context is not None else build_default_context()
    selected.authorization.require_system_operator()
    actor = selected.actor()
    execution = ExecutionContext(actor, Source.CLI, frozenset({Capability.ADMIN}))
    if action == "list":
        _emit({"schema_version": 1, "kind": "commerce-ops-ads-access-list",
               "items": selected.access.list_grants(execution, namespace.account_key)})
    else:
        result = getattr(selected.access, action)(
            execution, namespace.username, namespace.account_key,
            expected_revision=namespace.expected_revision,
            idempotency_key=namespace.idempotency_key,
        )
        _emit({"schema_version": 1, "kind": f"commerce-ops-ads-access-{action}", "result": result})
    return int(ExitCode.OK)


def build_parser(*, prog: str = "commerce-ops ads") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=prog, description="广告账号只读授权管理")
    configure(parser)
    return parser


def build_context(*, access: AdsAccessPort, authorization: SystemOperator,
                  actor: Callable[[], str]) -> AdsAccessCommandContext:
    return AdsAccessCommandContext(access, authorization, actor)


def build_default_context(*, config: Any | None = None) -> AdsAccessCommandContext:
    from commerce_ops.cli.bootstrap import open_runtime, resolve_config
    from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository
    from commerce_ops.infrastructure.caddy import SystemOperatorAuthorization
    from commerce_ops.infrastructure.sqlite.ads_read_repository import SQLiteAdsReadRepository

    runtime = open_runtime(config if config is not None else resolve_config())
    authorization = SystemOperatorAuthorization()
    repository = SQLiteAdsReadRepository(runtime.database, SQLiteAuditEventRepository(runtime.database))
    return build_context(
        access=AdsAccessService(store=repository, write_gate=runtime.maintenance_gate),
        authorization=authorization, actor=authorization.principal_username,
    )


def run(argv: Sequence[str] | None = None, *, context: AdsAccessCommandContext | None = None) -> int:
    parser = build_parser()
    try:
        namespace = parser.parse_args(list(sys.argv[1:] if argv is None else argv))
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 0
    try:
        return _dispatch(namespace, context)
    except CommerceOpsError as exc:
        sys.stderr.write(exc.message + "\n")
        return int(ExitCode.CONFIGURATION if exc.code is ErrorCode.CONFIGURATION else ExitCode.ERROR)
    except KeyboardInterrupt:
        return int(ExitCode.SIGINT)
    except Exception:
        sys.stderr.write("发生未预期的内部错误。\n")
        return int(ExitCode.ERROR)


def register(registrar: Any, *, context: AdsAccessCommandContext | None = None) -> Any:
    from commerce_ops.cli.main import Command
    registrar.register(Command(name=NAME, help=HELP, description="Ads 只读账号 grant 维护。",
                               handler=lambda namespace: _dispatch(namespace, context), configure=configure))
    return registrar


__all__ = ["NAME", "HELP", "AdsAccessCommandContext", "AdsAccessPort", "configure", "build_parser", "build_context",
           "build_default_context", "run", "register"]
