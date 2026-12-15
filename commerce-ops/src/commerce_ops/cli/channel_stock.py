"""Reusable Admin CLI for the same channel-stock Application used by the UI."""
import json
from pathlib import Path
from commerce_ops.application.contracts import ExecutionContext, Role, Source, capabilities_for_role, InvalidArgumentError
from .main import Command


def _default_context():
    from .channel_accounts import build_default_context
    from .bootstrap import open_runtime, resolve_config
    from .channel_inventory_composition import build_direct_channel_stock_service, build_channel_inventory_catalog_service
    operator = build_default_context()
    operator.authorization.require_system_operator()
    runtime = open_runtime(resolve_config())
    context = ExecutionContext(actor=operator.actor(), source=Source.CLI, capabilities=capabilities_for_role(Role.ADMIN))
    return context, build_direct_channel_stock_service(runtime), build_channel_inventory_catalog_service(runtime)


def _configure(parser):
    parser.add_argument('action', choices=['catalog', 'read', 'preview', 'confirm', 'get', 'list', 'reconcile'])
    parser.add_argument('--account', required=True)
    parser.add_argument('--input', help='包含 targets 和预览 reason 的 JSON 文件')
    parser.add_argument('--plan-id')
    parser.add_argument('--expected-version', type=int)
    parser.add_argument('--idempotency-key')


def channel_stock_command(context_factory=None):
    def run(args):
        from dataclasses import replace
        context, service, catalog = (context_factory or _default_context)()
        context = replace(context, idempotency_key=args.idempotency_key)
        body = None
        if args.action in {'read', 'preview'}:
            if not args.input:
                raise InvalidArgumentError('JSON input is required')
            try:
                with Path(args.input).open('rb') as stream:
                    raw = stream.read(65537)
                if len(raw) > 65536:
                    raise ValueError()
                body = json.loads(raw)
                allowed = {'targets', 'reason'} if args.action == 'preview' else {'targets'}
                if not isinstance(body, dict) or set(body) != allowed:
                    raise ValueError()
            except (OSError, ValueError):
                raise InvalidArgumentError('Stock request JSON is invalid') from None
        if args.action == 'catalog':
            result = catalog.catalog(context, args.account)
        elif args.action == 'read':
            result = service.read(context, args.account, body['targets'])
        elif args.action == 'preview':
            result = service.preview(context, args.account, body['targets'], body['reason'])
        elif args.action == 'list':
            result = service.list(context, args.account)
        else:
            if not args.plan_id:
                raise InvalidArgumentError('plan-id is required')
            if args.action == 'confirm':
                if args.expected_version is None:
                    raise InvalidArgumentError('expected-version is required')
                result = service.confirm(context, args.account, args.plan_id, args.expected_version)
            else:
                result = getattr(service, args.action)(context, args.account, args.plan_id)
        print(json.dumps({'data': result}, ensure_ascii=False))
        return 0
    return Command(name='channel-stock', help='店铺库存读取、预览、确认与对账（Admin）', handler=run, configure=_configure)
