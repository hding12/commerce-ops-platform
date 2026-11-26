"""Admin-only standalone CLI: explicit single-row ML hero UNKNOWN recovery."""
import argparse
from commerce_ops.application.contracts import ExecutionContext, Role, Source, capabilities_for_role
from commerce_ops.application.contracts.errors import CommerceOpsError
from commerce_ops.infrastructure.caddy.lifecycle import SystemOperatorAuthorization


def build_parser():
    parser=argparse.ArgumentParser(prog='python -m commerce_ops.cli.hero_shop_recovery')
    actions=parser.add_subparsers(dest='action',required=True)
    for action in ('preview','confirm'):
        p=actions.add_parser(action)
        for name in ('product-key','account-key','plan-id','item-id','idempotency-key'):
            p.add_argument('--'+name,required=True)
        p.add_argument('--expected-version',type=int,required=True)
        if action=='preview':
            p.add_argument('--row-id',required=True)
            p.add_argument('--reason',required=True)
        else:
            p.add_argument('--accept-unknown-risk',action='store_true',required=True)
    return parser


def main(argv=None):
    args=build_parser().parse_args(argv)
    from .channel_accounts import _emit_json
    try:
        authorization=SystemOperatorAuthorization(); authorization.require_system_operator()
        from .bootstrap import open_runtime, resolve_config
        from .hero_shop_composition import build_hero_shop_service
        from commerce_ops.application.channel.hero_shop_recovery import HeroShopRecoveryService
        runtime=open_runtime(resolve_config())
        service=HeroShopRecoveryService(build_hero_shop_service(runtime))
        ctx=ExecutionContext(authorization.principal_username(),Source.CLI,capabilities_for_role(Role.ADMIN),
            idempotency_key=args.idempotency_key)
        common=(ctx,args.product_key,args.account_key,args.plan_id)
        if args.action=='preview':
            result=service.preview(*common,args.row_id,item_id=args.item_id,
                expected_version=args.expected_version,reason=args.reason)
        else:
            result=service.confirm(*common,item_id=args.item_id,expected_version=args.expected_version,
                accept_unknown_risk=args.accept_unknown_risk)
        _emit_json({'kind':'commerce-ops-hero-manual-recovery','action':args.action,'data':result})
        return 0
    except CommerceOpsError as exc:
        _emit_json({'error':exc.to_public()});return 1
    except Exception:
        _emit_json({'error':{'code':'internal_error','message':'主图人工恢复未完成，请核对原任务。','details':{}}});return 1


if __name__=='__main__':
    raise SystemExit(main())
