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
    sync = actions.add_parser("sync", help="同步启用账号的订单与物流归档")
    sync.add_argument("--account-key", help="省略时遍历已启用销售账号")
    sync.add_argument("--include-history", action="store_true", help="续跑已经创建的历史补查任务")
    sync.add_argument("--reconcile-inventory", action="store_true", help="刷新详情后安全核对并扣除销售库存")
    export = actions.add_parser("export", help="导出售后查询投影 CSV")
    export.add_argument("--kind", choices=("aftersales",), default="aftersales")
    export.add_argument("--account-key", required=True)
    export.add_argument("--date-from", help="起始日期 YYYY-MM-DD")
    export.add_argument("--date-to", help="结束日期 YYYY-MM-DD")
    export.add_argument("--status", dest="statuses", action="append", help="可重复指定售后状态")
    export.add_argument("--search", help="按售后编号、订单号或标题筛选")
    export.add_argument("--needs-attention", action="store_true")
    for action in ("history-start", "history-run", "history-list"):
        history = actions.add_parser(action, help="创建、续跑或查询独立历史订单补查任务")
        history.add_argument("--account-key", required=True)
        if action == "history-start":
            history.add_argument("--date-from", required=True, help="起始日期 YYYY-MM-DD（智利时间，包含当天）")
            history.add_argument("--date-to", required=True, help="结束日期 YYYY-MM-DD（智利时间，包含当天）")
        if action == "history-run":
            history.add_argument("--task-id", required=True)
    for action in ("inventory-reconcile", "inventory-status"):
        inventory = actions.add_parser(action, help="核对销售扣库或查看永久扣库记录")
        inventory.add_argument("--account-key", required=True)
        inventory.add_argument("--order-id", required=True)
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


def dispatch(args, *, service=None, authorization=None, data_paths=None,
             history_service=None, inventory_service=None, order_refresh_service=None,
             paris_service=None, paris_account_keys=None):
    if not args.sales_action:
        return 0
    if authorization is None:
        from commerce_ops.infrastructure.caddy import SystemOperatorAuthorization
        authorization = SystemOperatorAuthorization()
    authorization.require_system_operator()
    feedback_workbench = None
    if service is None:
        from .bootstrap import open_runtime, resolve_config
        from .sales_composition import build_sales_service, build_sales_history_service, build_sales_inventory_service
        runtime = open_runtime(resolve_config())
        service = (build_sales_history_service(runtime) if args.sales_action.startswith("history-")
                   else build_sales_inventory_service(runtime) if args.sales_action.startswith("inventory-")
                   else build_sales_service(runtime))
        data_paths = runtime.data_paths
        if args.sales_action == "sync":
            from .paris_sales_composition import build_paris_sales_sync
            paris_service = build_paris_sales_sync(runtime, service)
            from .paris_sales_composition import build_sales_workbench
            feedback_workbench = build_sales_workbench(runtime, service)
            paris_account_keys = [a.channel_account_key for a in runtime.channel_store.list_accounts()
                                  if a.channel.value == "paris" and a.status.value == "enabled"]
            if getattr(args, "include_history", False):
                history_service = build_sales_history_service(runtime)
            if getattr(args, "reconcile_inventory", False):
                inventory_service = build_sales_inventory_service(runtime)
        if args.sales_action == "inventory-reconcile":
            order_refresh_service = build_sales_service(runtime)
    ctx = ExecutionContext(authorization.principal_username(), Source.CLI,
                           frozenset({Capability.ADMIN, Capability.READ, Capability.PRODUCT_WRITE}))
    if args.sales_action == "export":
        csv_text = service.export_csv(
            ctx, args.account_key, kind=args.kind, date_from=args.date_from, date_to=args.date_to,
            statuses=args.statuses, search=args.search, needs_attention=args.needs_attention,
        )
        print(csv_text, end="")
        return 0
    if args.sales_action.startswith("inventory-"):
        from dataclasses import asdict
        if args.sales_action == "inventory-status":
            result = service.get_order_result(ctx, args.account_key, args.order_id)
        else:
            if data_paths is None:
                raise ConfigurationError("销售同步数据根未配置", details={"reason": "missing_data_root"})
            with sync_lock(data_paths):
                if order_refresh_service is not None:
                    order_refresh_service.refresh_order(ctx, args.account_key, args.order_id)
                result = service.process_order(ctx, args.account_key, args.order_id)
        print(json.dumps(None if result is None else asdict(result), ensure_ascii=False, default=str))
        return 0
    if args.sales_action.startswith("history-"):
        if args.sales_action == "history-list":
            result = service.list(ctx, args.account_key)
        else:
            if data_paths is None:
                raise ConfigurationError("销售同步数据根未配置", details={"reason": "missing_data_root"})
            with sync_lock(data_paths):
                if args.sales_action == "history-start":
                    result = service.start(ctx, args.account_key, date_from=args.date_from, date_to=args.date_to)
                else:
                    result = service.run(ctx, args.account_key, args.task_id)
        print(json.dumps(result, ensure_ascii=False, default=str))
        return 1 if isinstance(result, dict) and result.get("status") == "failed" else 0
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
        paris_keys = list(paris_account_keys or [])
        keys = ([args.account_key] if args.account_key not in paris_keys else []) if args.account_key else [a["channel_account_key"] for a in accounts]
        for key in keys:
            try:
                result = service.sync_account(ctx, key)
                summary = {"account_key": key, "status": result.get("status", "unknown")}
                if result.get("aftersales"):
                    summary["aftersales"] = result["aftersales"]
                if getattr(args, "include_history", False):
                    if history_service is None:
                        raise ConfigurationError("历史同步服务未配置", details={"reason": "missing_history_service"})
                    tasks = history_service.list(ctx, key)
                    active = next((task for task in tasks if task.get("status") in {"pending", "running"}
                                   or (task.get("status") == "failed" and
                                       task.get("last_error_code") == "upstream_rate_limited")), None)
                    if active:
                        history = history_service.run(ctx, key, active["task_id"], max_pages=1, budget_seconds=60)
                        summary["history_status"] = history.get("status")
                        if history.get("last_error_code"):
                            summary["history_error"] = history["last_error_code"]
                if getattr(args, "reconcile_inventory", False):
                    if inventory_service is None:
                        raise ConfigurationError("库存核对服务未配置", details={"reason": "missing_inventory_service"})
                    from dataclasses import asdict
                    refresh = order_refresh_service or service
                    outcomes = inventory_service.process_pending(
                        ctx, key, limit=5,
                        refresh_order=refresh.refresh_order)
                    summary["inventory"] = [asdict(outcome) for outcome in outcomes]
                results.append(summary)
            except CommerceOpsError as exc:
                results.append({"account_key": key, "status": "failed", "reason": exc.details.get("reason", "sync_failed")})
            except Exception:
                results.append({"account_key": key, "status": "failed", "reason": "sync_failed"})
        # Paris has its own projections and never enters ML history/stock processing.
        for key in paris_keys:
            if args.account_key and args.account_key != key:
                continue
            try:
                result = paris_service.sync_account(ctx, key)
                results.append({"account_key": key, "channel": "paris", "status": result.get("status", "unknown")})
            except Exception:
                results.append({"account_key": key, "channel": "paris", "status": "failed", "reason": "sync_failed"})
        output = {"accounts":results}
        if feedback_workbench is not None:
            from commerce_ops.application.sales.feedback import sync_feedback
            selected = [k for k in paris_keys if not args.account_key or args.account_key==k]
            try:
                output["feedback"] = sync_feedback(ctx,feedback_workbench,keys,selected)
            except Exception:
                output["feedback"] = {"status":"failed"}
    feedback = output.get("feedback", {})
    failed = feedback.get("status") == "failed" or feedback.get("failed", 0) > 0
    for row in results:
        after = row.get("aftersales", {})
        # A locally deferred claim keeps its cursor. The next timer tick resumes it.
        deferred = (after.get("status") == "running" and after.get("budget_exhausted") is True
                    and after.get("last_error_code") == "local_quota_deferred")
        failed |= (row["status"] == "failed" or row.get("history_status") == "failed"
                   or after.get("status") == "failed" or (bool(after.get("last_error_code")) and not deferred))
    partial = feedback.get("budget_exhausted") or any(
        row.get("aftersales", {}).get("details_complete") is False or
        row.get("aftersales", {}).get("status") in ("pending", "running", "unknown")
        for row in results)
    output["status"] = "failed" if failed else "partial" if partial else "complete"
    print(json.dumps(output, ensure_ascii=False))
    return int(failed)


def register(registrar):
    from .main import Command
    registrar.register(Command(name="sales", help="销售查询同步与机器账号授权",
                               description="同步销售归档与查询投影；历史补查不修改正式订单或库存。",
                               handler=dispatch, configure=configure))
    return registrar
