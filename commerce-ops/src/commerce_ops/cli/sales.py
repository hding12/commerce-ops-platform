"""受控销售同步与机器账号授权 CLI；帮助路径零 I/O。"""
from __future__ import annotations

import argparse
import json
from contextlib import contextmanager
from pathlib import Path

from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import CommerceOpsError, ConfigurationError


def configure(parser):
    actions = parser.add_subparsers(dest="sales_action")
    sync = actions.add_parser("sync", help="同步启用账号的订单与物流最小投影")
    sync.add_argument("--account-key", help="省略时遍历已启用美客多账号")
    listing = actions.add_parser("access-list", help="查看销售机器账号授权与版本")
    listing.add_argument("--credential-id")
    for action in ("grant", "revoke"):
        grant = actions.add_parser(action, help="显式管理机器凭证的销售账号范围")
        grant.add_argument("--credential-id", required=True)
        grant.add_argument("--account-key", required=True)
        grant.add_argument("--expected-revision", type=int, required=True)
        grant.add_argument("--idempotency-key", required=True)


@contextmanager
def sync_lock(paths):
    """独立非阻塞进程锁；不复用渠道 Worker 或全局 mutation 锁。"""
    import fcntl
    import os
    import stat
    from commerce_ops.infrastructure.paths import DataPaths
    if not isinstance(paths, DataPaths):
        raise TypeError("paths must be DataPaths")
    lock_path = Path(paths.require_ready("db")) / "sales-sync.lock"
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ConfigurationError("销售同步锁不可用", details={"reason": "invalid_sync_lock"})
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ConfigurationError("已有销售同步任务正在执行", details={"reason": "sales_sync_running"}) from None
        yield
    finally:
        os.close(descriptor)


def dispatch(args, *, service=None, authorization=None, data_paths=None):
    if not args.sales_action:
        return 0
    if authorization is None:
        from commerce_ops.infrastructure.caddy import SystemOperatorAuthorization
        authorization = SystemOperatorAuthorization()
    authorization.require_system_operator()
    if service is None:
        from .bootstrap import open_runtime, resolve_config
        from .sales_composition import build_sales_service
        runtime = open_runtime(resolve_config())
        service = build_sales_service(runtime)
        data_paths = runtime.data_paths
    ctx = ExecutionContext(authorization.principal_username(), Source.CLI,
                           frozenset({Capability.ADMIN, Capability.READ, Capability.PRODUCT_WRITE}))
    if args.sales_action == "access-list":
        print(json.dumps(service.list_machine_account_grants(ctx, args.credential_id), ensure_ascii=False, default=str))
        return 0
    if args.sales_action != "sync":
        result = service.grant_machine_account(
            ctx, "machine:" + args.credential_id, args.account_key,
            args.sales_action == "grant", expected_revision=args.expected_revision,
            idempotency_key=args.idempotency_key,
        )
        print(json.dumps(result, ensure_ascii=False, default=str))
        return 0
    if data_paths is None:
        raise ConfigurationError("销售同步数据根未配置", details={"reason": "missing_data_root"})
    results = []
    with sync_lock(data_paths):
        accounts = service.accounts(ctx)
        keys = [args.account_key] if args.account_key else [a["channel_account_key"] for a in accounts]
        for key in keys:
            try:
                result = service.sync_account(ctx, key)
                results.append({"account_key": key, "status": result.get("status", "unknown")})
            except CommerceOpsError as exc:
                results.append({"account_key": key, "status": "failed", "reason": exc.details.get("reason", "sync_failed")})
            except Exception:
                results.append({"account_key": key, "status": "failed", "reason": "sync_failed"})
    print(json.dumps({"accounts": results}, ensure_ascii=False))
    return 1 if any(row["status"] == "failed" for row in results) else 0


def register(registrar):
    from .main import Command
    registrar.register(Command(name="sales", help="销售查询同步与机器账号授权",
                               description="只同步销售最小投影；不修改正式订单或库存。",
                               handler=dispatch, configure=configure))
    return registrar
