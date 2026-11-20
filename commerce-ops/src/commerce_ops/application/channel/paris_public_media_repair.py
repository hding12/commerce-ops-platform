"""One-shot repair of the same images on an already-created public-reference listing."""
import json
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


class ParisPublicMediaRepairService:
    def __init__(self, *, media_service, store):
        self.media, self.store = media_service, store

    def preview(self, ctx, *, publish_submission_id, source_plan_id):
        _require_admin(ctx)
        source, account, listing, _ = _source_submission(self.store, publish_submission_id)
        plan = self.store.get_plan(source.plan_id)
        prior = self.media.references.find(plan)
        if not prior or len(listing.members) != 1:
            raise InvalidStateError('repair requires a single-SKU public-reference publish')
        selected = self.media._preview(ctx, target_plan_id=source.plan_id,
                                       source_plan_id=source_plan_id, repair=True)
        rows = selected['evidence']['rows']
        if {r['sha256'] for r in rows} != set(prior) or not 2 <= len(rows) <= 10:
            raise InvalidStateError('repair must preserve the exact original image set')
        for row in rows:
            if prior[row['sha256']].media_id != row['media_id']:
                raise InvalidStateError('original image identity changed')
        snapshot = self.media.live.public_media_repair_snapshot(account, listing)
        if snapshot.get('external_listing_id') != listing.external_listing_id:
            raise InvalidStateError('remote repair identity mismatch')
        if snapshot.get('media_count', 100) >= len(rows):
            raise InvalidStateError('the existing listing does not need missing-image repair')
        sku = listing.members[0].seller_sku or listing.members[0].internal_sku
        document = {'variants': [{'skuSeller': sku, 'medias': [
            {'position': i, 'src': row['public_url'], 'name': row['public_url'].rsplit('/', 1)[-1]}
            for i, row in enumerate(rows, 1)]}]}
        envelope = {'document': document, 'external_listing_id': listing.external_listing_id,
                    'expected_remote_fingerprint': snapshot['fingerprint'],
                    'publish_submission_id': source.submission_id, 'source_plan_id': source_plan_id,
                    'evidence': selected['evidence']}
        return {'fingerprint': fingerprint(envelope), 'envelope': envelope}

    def confirm(self, ctx, *, publish_submission_id, source_plan_id, expected_fingerprint):
        _require_admin(ctx)
        if not ctx.idempotency_key:
            raise InvalidStateError('an idempotency key is required')
        source, account, listing, _ = _source_submission(self.store, publish_submission_id)
        for prior in self.store.list_submissions_for_listing(account.channel_account_key, listing.listing_key):
            if prior.payload.payload_schema_version != SCHEMA:
                continue
            previous = json.loads(prior.payload.payload_bytes)
            if (prior.idempotency_key != ctx.idempotency_key or prior.created_by != ctx.actor
                    or previous.get('preview_fingerprint') != expected_fingerprint
                    or previous.get('source_plan_id') != source_plan_id):
                raise ConflictError('this listing already has a claimed media repair')
            return {'submission_id': prior.submission_id, 'replayed': True}
        self.media.gate.require_write_allowed(ctx, CHANNEL_WRITE_OPERATION)
        preview = self.preview(ctx, publish_submission_id=publish_submission_id, source_plan_id=source_plan_id)
        if preview['fingerprint'] != expected_fingerprint:
            raise ConflictError('the image source or remote listing changed after preview')
        envelope = {**preview['envelope'], 'preview_fingerprint': expected_fingerprint}
        now = self.media.clock()
        frozen = FrozenPayload(canonical_json_bytes(envelope), SCHEMA, frozen_at=now)
        sid = 'pmr-' + fingerprint([source.submission_id, expected_fingerprint])[:24]
        submission = Submission(submission_id=sid, channel=source.channel,
            channel_account_key=source.channel_account_key, operation=SubmissionOperation.UPDATE,
            listing_key=source.listing_key, payload=frozen, created_by=ctx.actor, created_at=now,
            plan_id=source.plan_id, source_revision_id=source.source_revision_id,
            idempotency_key=ctx.idempotency_key, resubmits_submission_id=source.submission_id).queue(at=now)
        job = Job(job_id=sid+'.job.1', job_type=JOB_TYPE_UPDATE, submission_id=sid,
                  created_by=ctx.actor, created_at=now)
        event = AuditEvent.from_context(ctx, event_id='audit-'+sid,
            action='channel.paris_public_media.repair', object_type='channel.listing',
            object_id=source.listing_key, result=AuditResult.SUCCESS, occurred_at=now,
            reason='Repair the same original images using verified official compatible derivatives',
            change_summary={'submission_id': sid, 'publish_submission_id': source.submission_id,
                            'preview_fingerprint': expected_fingerprint, 'payload_sha256': frozen.payload_sha256})
        self.store.create_paris_public_media_repair_step(submission, job, event, ctx, self.media.gate)
        return {'submission_id': sid, 'replayed': False}
