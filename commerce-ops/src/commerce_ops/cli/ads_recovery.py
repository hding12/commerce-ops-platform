"""Independent Admin CLI for local Ads history recovery."""
from __future__ import annotations
import argparse, json, sys
from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import CommerceOpsError
from commerce_ops.infrastructure.caddy import SystemOperatorAuthorization

def build_parser():
    parser=argparse.ArgumentParser(prog="python -m commerce_ops.cli.ads_recovery")
    subs=parser.add_subparsers(dest="action",required=True)
    for action in ("preview","execute"):
        p=subs.add_parser(action)
        for name in ("account-key","date","source-version","expected-version","group-key"):
            p.add_argument("--"+name,required=True,action=("append" if name=="group-key" else "store"),type=(int if name in {"source-version","expected-version"} else str))
        if action=="execute":
            p.add_argument("--preview-hash",required=True);p.add_argument("--idempotency-key",required=True);p.add_argument("--confirm",action="store_true")
    return parser

def build_service(authorization=None):
    from commerce_ops.cli.bootstrap import open_runtime, resolve_config
    from commerce_ops.infrastructure.sqlite.ads_recovery_repository import SQLiteAdsRecoveryRepository
    from commerce_ops.application.ads.recovery_service import AdsHistoryRecoveryService
    authorization=authorization or SystemOperatorAuthorization();authorization.require_system_operator()
    runtime=open_runtime(resolve_config())
    return authorization, AdsHistoryRecoveryService(accounts=runtime.channel_store,
      store=SQLiteAdsRecoveryRepository(runtime.database,accounts=runtime.channel_store),write_gate=runtime.maintenance_gate)

def run(argv=None, *, service=None, authorization=None):
    try:
        ns=build_parser().parse_args(argv)
        if service is None: authorization,service=build_service(authorization)
        authorization.require_system_operator()
        context=ExecutionContext(authorization.principal_username(),Source.CLI,frozenset({Capability.ADMIN}))
        args=(context,ns.account_key,ns.date,ns.source_version,ns.expected_version,ns.group_key)
        if ns.action=="preview": result=service.preview(*args)
        else: result=service.execute(*args,ns.preview_hash,ns.idempotency_key,confirm=ns.confirm)
        print(json.dumps(result,sort_keys=True,separators=(",",":"),ensure_ascii=True));return 0
    except CommerceOpsError as exc:
        print(exc.message,file=sys.stderr);return 1
    except Exception:
        print("Ads recovery failed",file=sys.stderr);return 1

if __name__=="__main__": raise SystemExit(run())
