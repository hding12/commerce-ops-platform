"""One-shot repair of the same images on an already-created public-reference listing."""
import json
from copy import deepcopy
from commerce_ops.application.audit import AuditEvent, AuditResult
from commerce_ops.application.contracts.errors import ConflictError, InvalidStateError
from .paris_public_media import _require_admin
from .paris_review_repair import _source_submission
from .public_media_reference import fingerprint
from .payload import FrozenPayload, canonical_json_bytes
from .submissions import Submission, SubmissionOperation
from .jobs import Job
from .services import CHANNEL_WRITE_OPERATION, JOB_TYPE_UPDATE

SCHEMA = 'paris.public_media_repair.v1'
RECOVERY_SCHEMA = 'paris.public_media_recovery.v1'
VALIDATION_RECOVERY_SCHEMA = 'paris.public_media_validation_recovery.v1'
STATUS_VALIDATION_MESSAGE = 'variants.0.status must be one of the following values: ENABLED, DISABLED, DELETED, LOCKED'


def recovery_schema_for(prior):
    schema = prior.payload.payload_schema_version if prior else None
    if schema == SCHEMA:
        return RECOVERY_SCHEMA
    if schema == RECOVERY_SCHEMA:
        return VALIDATION_RECOVERY_SCHEMA
    raise InvalidStateError('no further media recovery is supported')


def validate_recovery_source(prior):
    schema = recovery_schema_for(prior)
    if (prior.status.value not in ('failed', 'unknown', 'needs_review')
            or len([a for a in prior.attempts if a.kind.value == 'send']) != 1
            or (not prior.to_public()['recovery']['can_reconcile'] and prior.status.value != 'needs_review')):
        raise InvalidStateError('recovery requires the original unresolved media attempt')
    if schema == VALIDATION_RECOVERY_SCHEMA:
        attempt = prior.attempts[-1]
        error = attempt.error
        document = json.loads(prior.payload.payload_bytes).get('document', {})
        variants = document.get('variants', [])
        if (prior.status.value != 'failed' or len(prior.attempts) != 1 or error is None
                or error.code != 'http_400' or error.details.get('http_status') != 400
                or error.details.get('validation_message') != STATUS_VALIDATION_MESSAGE
                or len(variants) != 1 or variants[0].get('status') not in ('Enabled', 'Disabled')):
            raise InvalidStateError('only the documented mixed-case status validation failure can be recovered')
    return schema


class ParisPublicMediaRepairService:
    def __init__(self, *, media_service, store):
        self.media, self.store = media_service, store

    def preview(self, ctx, *, publish_submission_id, source_plan_id):
        _require_admin(ctx)
        source, account, listing, _ = _source_submission(self.store, publish_submission_id)
        plan = self.store.get_plan(source.plan_id)
        if len(listing.members) != 1:
            raise InvalidStateError('repair requires a single-SKU public-reference publish')
        sku = listing.members[0].seller_sku or listing.members[0].internal_sku
        prior = self.media.public_references.find(plan)
        if not prior:
            prior = self.media.references.find(plan)
        # A confirmed Paris plan can contain several SKUs; bind the repair to
        # the original image set for this listing's SKU only.
        plan_selection, _ = self.media.media.reference_inputs(plan)
        sku_hashes = {asset.sha256 for asset in plan_selection.assets if asset.internal_sku == sku}
        prior = {sha: reference for sha, reference in prior.items() if sha in sku_hashes}
        if not prior:
            raise InvalidStateError('the published plan has no frozen images for this SKU')
        selected = self.media._preview(ctx, target_plan_id=source.plan_id,
                                       source_plan_id=source_plan_id, repair=True, repair_sku=sku)
        rows = selected['evidence']['rows']
        if {r['sha256'] for r in rows} != set(prior) or not 2 <= len(rows) <= 10:
            raise InvalidStateError('repair must preserve the exact original image set')
        for row in rows:
            if prior[row['sha256']].media_id != row['media_id']:
                raise InvalidStateError('original image identity changed')
        snapshot = self.media.live.public_media_repair_snapshot(account, listing)
        if snapshot.get('external_listing_id') != listing.external_listing_id:
            raise InvalidStateError('remote repair identity mismatch')
        missing_images = snapshot.get('media_count', 100) < len(rows)
        explicit_image_rejection = (snapshot.get('approval') == 'rejected'
                                    and snapshot.get('rejection_codes') == ['IM0'])
        if not missing_images and not explicit_image_rejection:
            raise InvalidStateError('the existing listing does not need missing-image repair')
        document = deepcopy(snapshot.get('document'))
        if (not isinstance(document, dict) or not isinstance(document.get('product'), dict)
                or len(document.get('variants', [])) != 1
                or document['variants'][0].get('skuSeller') != sku):
            raise InvalidStateError('a complete current product and variant context is required')
        document['variants'][0]['medias'] = [
            {'position': i, 'src': row['public_url'], 'name': row['public_url'].rsplit('/', 1)[-1]}
            for i, row in enumerate(rows, 1)]
        envelope = {'document': document, 'external_listing_id': listing.external_listing_id,
                    'base_document': snapshot['document'],
                    'expected_remote_fingerprint': snapshot['fingerprint'],
                    'publish_submission_id': source.submission_id, 'source_plan_id': source_plan_id,
                    'evidence': selected['evidence']}
        envelope['evidence']['original_media'] = [
            {'sha256': sha, 'media_id': ref.media_id, 'public_url': ref.public_url,
             'internal_sku': sku}
            for sha, ref in sorted(prior.items())]
        return {'fingerprint': fingerprint(envelope), 'envelope': envelope}

    def recovery_preview(self, ctx, *, publish_submission_id, source_plan_id, previous_submission_id):
        _require_admin(ctx)
        prior = self.store.get_submission(previous_submission_id)
        schema = validate_recovery_source(prior)
        if prior.resubmits_submission_id != publish_submission_id:
            raise InvalidStateError('the recovery publish binding changed')
        if any(j.status.value in ('pending', 'running') for j in self.store.list_jobs_for_submission(prior.submission_id)):
            raise InvalidStateError('the previous attempt still has an active job')
        preview = self.preview(ctx, publish_submission_id=publish_submission_id, source_plan_id=source_plan_id)
        doc = preview['envelope']
        doc['recovery'] = {'schema': schema, 'previous_submission_id': prior.submission_id,
                           'previous_payload_sha256': prior.payload.payload_sha256,
                           'previous_state_fingerprint': fingerprint(prior.to_public())}
        return {'fingerprint': fingerprint(doc), 'envelope': doc}

    def confirm(self, ctx, *, publish_submission_id, source_plan_id, expected_fingerprint,
                previous_submission_id=None, accept_uncertain_outcome=False, approval_reason=None):
        _require_admin(ctx)
        recovery = previous_submission_id is not None
        if recovery and (accept_uncertain_outcome is not True or not isinstance(approval_reason, str) or not approval_reason.strip()):
            raise InvalidStateError('recovery requires explicit uncertainty acceptance and approval reason')
        schema = recovery_schema_for(self.store.get_submission(previous_submission_id)) if recovery else SCHEMA
        if not ctx.idempotency_key:
            raise InvalidStateError('an idempotency key is required')
        source, account, listing, _ = _source_submission(self.store, publish_submission_id)
        for prior in self.store.list_submissions_for_listing(account.channel_account_key, listing.listing_key):
            if prior.payload.payload_schema_version != schema:
                continue
            previous = json.loads(prior.payload.payload_bytes)
            if (prior.idempotency_key != ctx.idempotency_key or prior.created_by != ctx.actor
                    or previous.get('preview_fingerprint') != expected_fingerprint
                    or previous.get('source_plan_id') != source_plan_id
                    or (recovery and (previous.get('recovery', {}).get('previous_submission_id') != previous_submission_id
                                     or previous.get('recovery', {}).get('approval_reason') != approval_reason.strip()))):
                raise ConflictError('this listing already has a claimed media repair')
            return {'submission_id': prior.submission_id, 'replayed': True}
        self.media.gate.require_write_allowed(ctx, CHANNEL_WRITE_OPERATION)
        preview = (self.recovery_preview(ctx, publish_submission_id=publish_submission_id, source_plan_id=source_plan_id,
                                        previous_submission_id=previous_submission_id) if recovery else
                   self.preview(ctx, publish_submission_id=publish_submission_id, source_plan_id=source_plan_id))
        if preview['fingerprint'] != expected_fingerprint:
            raise ConflictError('the image source or remote listing changed after preview')
        envelope = {**preview['envelope'], 'preview_fingerprint': expected_fingerprint}
        if recovery:
            envelope['recovery'] = {**envelope['recovery'], 'accept_uncertain_outcome': True,
                                    'approval_reason': approval_reason.strip()}
        now = self.media.clock()
        frozen = FrozenPayload(canonical_json_bytes(envelope), schema, frozen_at=now)
        sid = 'pmr-' + fingerprint([source.submission_id, expected_fingerprint])[:24]
        submission = Submission(submission_id=sid, channel=source.channel,
            channel_account_key=source.channel_account_key, operation=SubmissionOperation.UPDATE,
            listing_key=source.listing_key, payload=frozen, created_by=ctx.actor, created_at=now,
            plan_id=source.plan_id, source_revision_id=source.source_revision_id,
            idempotency_key=ctx.idempotency_key, resubmits_submission_id=source.submission_id).queue(at=now)
        job = Job(job_id=sid+'.job.1', job_type=JOB_TYPE_UPDATE, submission_id=sid,
                  created_by=ctx.actor, created_at=now)
        event = AuditEvent.from_context(ctx, event_id='audit-'+sid,
            action='channel.paris_public_media.recovery' if recovery else 'channel.paris_public_media.repair', object_type='channel.listing',
            object_id=source.listing_key, result=AuditResult.SUCCESS, occurred_at=now,
            reason=approval_reason.strip() if recovery else 'Repair the same original images using verified official compatible derivatives',
            change_summary={'submission_id': sid, 'publish_submission_id': source.submission_id,
                            'preview_fingerprint': expected_fingerprint, 'payload_sha256': frozen.payload_sha256})
        method = self.store.create_paris_public_media_recovery_step if recovery else self.store.create_paris_public_media_repair_step
        method(submission, job, event, ctx, self.media.gate)
        return {'submission_id': sid, 'replayed': False}
