"""Explicit Admin operations for stored Paris renditions and bounded stock repair."""
import argparse
import json


def build_service(runtime, public_base_url, prepared_images_dir=None, *, profile=None, approved_bottom_crops=None, approved_foregrounds=None):
    from commerce_ops.application.channel.paris_derived_media import ParisDerivedMediaService
    from commerce_ops.infrastructure.media.paris_outpaint import PreparedParisOutpaintRenderer
    from commerce_ops.infrastructure.sqlite import SQLiteChannelStore
    from .media_composition import build_media_api_services
    from .paris_public_media import build_service as build_channel_media
    return ParisDerivedMediaService(channel_media=build_channel_media(runtime),
        store=SQLiteChannelStore(runtime.database), media_services=build_media_api_services(runtime),
        renderer=PreparedParisOutpaintRenderer(prepared_images_dir, profile=profile, approved_bottom_crops=approved_bottom_crops, approved_foregrounds=approved_foregrounds), public_base_url=public_base_url)


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['prepare', 'preview', 'confirm', 'stock-preview', 'stock-confirm'])
    parser.add_argument('--prepared-images-dir')
    parser.add_argument('--profile', choices=['paris-outpaint-v1', 'paris-outpaint-v2', 'paris-background-v2'], default='paris-outpaint-v1')
    parser.add_argument('--approved-foregrounds-file')
    parser.add_argument('--plan-id', help='legacy v1 single-SKU preparation only')
    parser.add_argument('--publish-submission-id')
    parser.add_argument('--public-base-url')
    parser.add_argument('--expected-fingerprint')
    parser.add_argument('--recovery-submission-id')
    parser.add_argument('--recover-preflight-conflict', action='store_true')
    parser.add_argument('--manual-recovery-reason')
    parser.add_argument('--accept-delayed-effects', action='store_true')
    parser.add_argument('--idempotency-key')
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args(argv)
    if args.action == 'prepare':
        if not ((args.publish_submission_id or args.plan_id) and args.apply and args.idempotency_key and args.prepared_images_dir):
            parser.error('prepare requires --publish-submission-id (or legacy v1 --plan-id), --prepared-images-dir, --apply and --idempotency-key')
        if args.publish_submission_id and args.plan_id:
            parser.error('prepare accepts either --publish-submission-id or --plan-id, not both')
        if args.profile != 'paris-outpaint-v1' and not args.publish_submission_id:
            parser.error('v2 prepare requires --publish-submission-id')
    elif not args.publish_submission_id:
        parser.error('a publish submission is required')
    if args.action.endswith('confirm') and not (args.apply and args.idempotency_key and args.expected_fingerprint):
        parser.error('confirm requires --apply, --expected-fingerprint and --idempotency-key')
    if not args.action.startswith('stock-') and not args.public_base_url:
        parser.error('a trusted --public-base-url is required')
    if not args.action.startswith('stock-') and args.profile == 'paris-background-v2' and not args.approved_foregrounds_file:
        parser.error('paris-background-v2 requires --approved-foregrounds-file')
    if args.approved_foregrounds_file and args.profile != 'paris-background-v2':
        parser.error('--approved-foregrounds-file requires paris-background-v2')
    if (args.recovery_submission_id or args.recover_preflight_conflict or args.manual_recovery_reason or args.accept_delayed_effects) and args.action not in ('preview', 'confirm'):
        parser.error('recovery is only available for media preview/confirm')
    if args.recover_preflight_conflict and not args.recovery_submission_id:
        parser.error('--recover-preflight-conflict requires --recovery-submission-id')
    recovery = {} if args.action.startswith('stock-') else dict(
        recovery_submission_id=args.recovery_submission_id, recover_preflight_conflict=args.recover_preflight_conflict,
        manual_recovery_reason=args.manual_recovery_reason, accept_delayed_effects=args.accept_delayed_effects)
    from commerce_ops.application.contracts import ExecutionContext, Role, Source, capabilities_for_role
    from commerce_ops.application.contracts.errors import CommerceOpsError
    from .channel_accounts import build_default_context
    from .bootstrap import resolve_config, open_runtime
    try:
        operator = build_default_context()
        operator.authorization.require_system_operator()
        ctx = ExecutionContext(actor=operator.actor(), source=Source.CLI,
            capabilities=capabilities_for_role(Role.ADMIN), idempotency_key=args.idempotency_key)
        runtime = open_runtime(resolve_config())
        if args.action.startswith('stock-'):
            from commerce_ops.application.channel.paris_stock_repair import ParisStockRepairService
            from commerce_ops.infrastructure.sqlite import SQLiteChannelStore
            from .paris_public_media import build_service as build_channel_media
            channel = build_channel_media(runtime)
            service = ParisStockRepairService(query=channel.query, live=channel.live,
                store=SQLiteChannelStore(runtime.database), write_gate=runtime.maintenance_gate)
        else:
            approvals = None
            if args.approved_foregrounds_file:
                from pathlib import Path
                path = Path(args.approved_foregrounds_file)
                if path.is_symlink() or not path.is_file():
                    parser.error('approved foreground evidence must be a regular file')
                approvals = json.loads(path.read_text(encoding='utf-8'))
            service = build_service(runtime, args.public_base_url, args.prepared_images_dir,
                                    profile=args.profile, approved_foregrounds=approvals)
        if args.action == 'prepare':
            result = service.prepare(ctx, publish_submission_id=args.publish_submission_id, plan_id=args.plan_id)
        elif args.action.endswith('confirm'):
            result = service.confirm(ctx, publish_submission_id=args.publish_submission_id,
                expected_fingerprint=args.expected_fingerprint, **recovery)
        else:
            result = service.preview(ctx, publish_submission_id=args.publish_submission_id, **recovery)
        print(json.dumps({'data': result}, ensure_ascii=False))
        return 0
    except CommerceOpsError as exc:
        print(json.dumps({'error': exc.to_public()}, ensure_ascii=False))
        return 1
    except Exception:
        print(json.dumps({'error': {'code': 'internal_error', 'message': 'Controlled Paris repair failed'}}))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
