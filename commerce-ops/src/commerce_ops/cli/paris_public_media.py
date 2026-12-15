"""Explicit Admin preview/confirm; no channel write and no machine scope expansion."""
from __future__ import annotations
import argparse
import json


def build_service(runtime):
    from commerce_ops.application.ai import AiCapability, ProfileSnapshot, ProviderKind
    from commerce_ops.application.channel.paris_public_media import ParisPublicMediaService
    from commerce_ops.adapters.channel.public_media_probe import verify_public_image
    from commerce_ops.infrastructure.sqlite.public_media_reference_repository import SQLitePublicMediaReferenceRepository
    from .channel_composition import build_channel_api_services
    profile = ProfileSnapshot(
        profile_key='unused_media_reference', task_type='channel_category_assistance',
        provider_kind=ProviderKind.OPENAI_COMPATIBLE, base_url='https://invalid.example/v1',
        model='unused', prompt_version='1', schema_version='1',
        capabilities=frozenset({AiCapability.TEXT, AiCapability.VISION}), parameters={}, credential_ref='unused',
    )
    services = build_channel_api_services(runtime, ai_profile=profile)
    references = SQLitePublicMediaReferenceRepository(runtime.database)
    return ParisPublicMediaService(query=services.query, media=services.media_preparation,
        live_queries=services.live_queries, references=references,
        public_references=services.media_preparation.public_references,
        probe=verify_public_image, write_gate=runtime.maintenance_gate)


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['preview', 'confirm', 'repair-preview', 'repair-confirm', 'recovery-preview', 'recovery-confirm'])
    parser.add_argument('--target-plan-id')
    parser.add_argument('--publish-submission-id')
    parser.add_argument('--previous-submission-id')
    parser.add_argument('--accept-uncertain-outcome', action='store_true')
    parser.add_argument('--approval-reason')
    parser.add_argument('--source-plan-id', required=True)
    parser.add_argument('--expected-fingerprint')
    parser.add_argument('--idempotency-key')
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args(argv)
    if args.action.endswith('confirm') and not (args.apply and args.idempotency_key and args.expected_fingerprint):
        parser.error('confirm requires --apply, --expected-fingerprint and --idempotency-key')
    if args.action.startswith(('repair-', 'recovery-')) and not args.publish_submission_id:
        parser.error('repair requires --publish-submission-id')
    if args.action.startswith('recovery-') and not args.previous_submission_id:
        parser.error('recovery requires --previous-submission-id')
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
        service = build_service(runtime)
        if args.action.startswith(('repair-', 'recovery-')):
            from commerce_ops.application.channel.paris_public_media_repair import ParisPublicMediaRepairService
            from commerce_ops.infrastructure.sqlite import SQLiteChannelStore
            repair = ParisPublicMediaRepairService(media_service=service, store=SQLiteChannelStore(runtime.database))
            kw = dict(publish_submission_id=args.publish_submission_id, source_plan_id=args.source_plan_id)
            if args.action.startswith('recovery-'):
                kw['previous_submission_id'] = args.previous_submission_id
                result = repair.recovery_preview(ctx, **kw) if args.action == 'recovery-preview' else repair.confirm(
                    ctx, expected_fingerprint=args.expected_fingerprint, accept_uncertain_outcome=args.accept_uncertain_outcome,
                    approval_reason=args.approval_reason, **kw)
            else:
                result = repair.preview(ctx, **kw) if args.action == 'repair-preview' else repair.confirm(
                    ctx, expected_fingerprint=args.expected_fingerprint, **kw)
            print(json.dumps({'data': result}, ensure_ascii=False))
            return 0
        kw = dict(target_plan_id=args.target_plan_id, source_plan_id=args.source_plan_id)
        if args.action == 'preview':
            result = service.preview(ctx, **kw)
        else:
            result = service.confirm(ctx, expected_fingerprint=args.expected_fingerprint, **kw)
        print(json.dumps({'data': result}, ensure_ascii=False))
        return 0
    except CommerceOpsError as exc:
        print(json.dumps({'error': exc.to_public()}, ensure_ascii=False))
        return 1
    except Exception:
        print(json.dumps({'error': {'code': 'internal_error', 'message': 'Public media reference operation failed'}}))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
