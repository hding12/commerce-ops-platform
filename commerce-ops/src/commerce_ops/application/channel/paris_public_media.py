"""Admin-only reuse of exact already-published ML media for a Paris draft."""
from __future__ import annotations

from datetime import timedelta
from dataclasses import replace
import re
from commerce_ops.application.audit import AuditEvent, AuditResult
from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.dto import utc_now
from commerce_ops.application.contracts.errors import InvalidStateError, PermissionDeniedError, ConflictError, InvalidArgumentError
from .media_preparation import UploadStatus
from .media_preparation_service import _plan_fingerprint
from .public_media_reference import fingerprint, media_binding, validate_public_url

OPERATION = 'channel.paris_public_media.confirm'


def select_compatible_picture(document, picture_id):
    """Choose an official JPEG/PNG derivative of the same immutable ML picture."""
    if not isinstance(document, dict) or document.get('id') != picture_id:
        raise InvalidStateError('the official picture identity does not match')
    variants = document.get('variations')
    if not isinstance(variants, list) or not 1 <= len(variants) <= 100:
        raise InvalidStateError('official picture variations are unavailable')
    candidates = []
    for row in variants:
        if not isinstance(row, dict):
            continue
        size = re.fullmatch(r'([1-9][0-9]{0,4})x([1-9][0-9]{0,4})', str(row.get('size', '')))
        url = row.get('secure_url')
        if not size or not isinstance(url, str) or not url.lower().endswith(('.jpg', '.jpeg', '.png')):
            continue
        validate_public_url(url)
        # The official derivative must name the same picture, not an arbitrary CDN asset.
        if f'_{picture_id}-' not in url:
            raise InvalidStateError('the derivative URL does not match the picture identity')
        width, height = map(int, size.groups())
        if min(width, height) < 500:
            continue
        candidates.append((width * height, url, row['size']))
    if not candidates:
        raise InvalidStateError('no compatible official JPG/PNG image is available')
    _, url, size = max(candidates)
    return {'public_url': url, 'size': size}


def _require_admin(ctx):
    if (not isinstance(ctx, ExecutionContext) or ctx.source is not Source.CLI
            or not ctx.has_capability(Capability.ADMIN)
            or not ctx.has_capability(Capability.CHANNEL_PUBLISH)):
        raise PermissionDeniedError('public media reuse requires an Admin CLI context')


class ParisPublicMediaService:
    def __init__(self, *, query, media, live_queries, references, probe, write_gate, clock=utc_now, public_references=None):
        self.query, self.media, self.live = query, media, live_queries
        self.references, self.probe, self.gate, self.clock = references, probe, write_gate, clock
        self.public_references = public_references or references

    def preview(self, ctx, *, target_plan_id, source_plan_id):
        return self._preview(ctx, target_plan_id=target_plan_id, source_plan_id=source_plan_id)

    def _preview(self, ctx, *, target_plan_id, source_plan_id, repair=False, repair_sku=None):
        _require_admin(ctx)
        target = self.query.get_plan(ctx, target_plan_id)
        source = self.query.get_plan(ctx, source_plan_id)
        if (target.channel.value != 'paris' or target.status.value != ('confirmed' if repair else 'draft') or target.stale
                or source.channel.value != 'mercado_libre' or source.status.value != 'confirmed'
                or source.product_key != target.product_key
                or any(m.units_per_sale != 1 or not m.internal_sku for m in (*target.members, *source.members))):
            raise InvalidStateError('a current Paris draft and a same-product published ML plan are required')
        target_account = self.query.get_account(ctx, target.channel_account_key)
        source_account = self.query.get_account(ctx, source.channel_account_key)
        if (not target_account.enabled or not source_account.enabled
                or target_account.channel != target.channel or source_account.channel != source.channel):
            raise InvalidStateError('both channel accounts must be enabled')
        selected, target_records = self.media.reference_inputs(target)
        if repair and repair_sku:
            selected = replace(selected, assets=tuple(a for a in selected.assets if a.internal_sku == repair_sku))
        if not selected.assets or len({a.sha256 for a in selected.assets}) > 30:
            raise InvalidStateError('the public reference set is empty or exceeds the bounded limit')
        source_selection, source_records = self.media.reference_inputs(source)
        listings = [listing for listing in self.query.list_listings_for_product(ctx, target.product_key)
                    if listing.channel_account_key == source.channel_account_key
                    and listing.created_from_plan_id == source.plan_id and listing.external_listing_id]
        by_sku = {}
        for listing in listings:
            for member in listing.members:
                if member.product_key == target.product_key and member.internal_sku:
                    by_sku.setdefault(member.internal_sku, []).append(listing)
        queried = {}
        rows = []
        for asset in selected.assets:
            if any(row['sha256'] == asset.sha256 for row in rows):
                continue
            actual = target_records[asset.sha256]
            if actual is not None and actual.status in (UploadStatus.PENDING, UploadStatus.UNKNOWN):
                raise InvalidStateError('pending or unknown uploads cannot be replaced by public references')
            if actual is not None and actual.media_id != asset.media_id:
                raise InvalidStateError('the target media identity changed')
            if not any(a.sha256 == asset.sha256 and a.media_id == asset.media_id
                       and a.internal_sku == asset.internal_sku for a in source_selection.assets):
                raise InvalidStateError('the source plan does not contain this exact SKU media')
            uploaded = source_records.get(asset.sha256)
            if uploaded is None or uploaded.status is not UploadStatus.READY or uploaded.media_id != asset.media_id:
                raise InvalidStateError('the source image has no successful upload evidence')
            candidates = by_sku.get(asset.internal_sku, [])
            if len(candidates) != 1:
                raise InvalidStateError('a unique published source listing is required for every SKU')
            listing = candidates[0]
            if listing.listing_key not in queried:
                submissions = self.query.list_submissions_for_listing(ctx, source.channel_account_key, listing.listing_key)
                if not any(s.plan_id == source.plan_id and s.status.value == 'succeeded' for s in submissions):
                    raise InvalidStateError('the source listing has no successful submission')
                current = self.live.query(source_account, listing)
                if not current.is_current:
                    raise InvalidStateError('a live source listing snapshot is required')
                queried[listing.listing_key] = current.snapshot.values
            values = queried[listing.listing_key]
            picture_id = uploaded.external_picture_id
            if picture_id not in str(values.get('picture_ids', '')).split(','):
                raise InvalidStateError('the source picture is no longer attached to the listing')
            listing_url = validate_public_url(values.get(f'picture.{picture_id}.url'))
            derivative = select_compatible_picture(
                self.live.public_picture_variants(source_account, listing, picture_id), picture_id)
            url = derivative['public_url']
            self.probe(url)
            rows.append({
                'media_id': asset.media_id, 'sha256': asset.sha256, 'public_url': url,
                'source_listing_url': listing_url, 'source_derivative_size': derivative['size'],
                'source_picture_id': picture_id, 'source_upload': uploaded.to_public(),
                'source_listing_key': listing.listing_key,
                'source_external_listing_id': listing.external_listing_id,
                'internal_sku': asset.internal_sku,
                'target_upload': actual.to_public() if actual else None,
            })
        if not rows or len(rows) > 30:
            raise InvalidStateError('the public reference set is empty or exceeds the bounded limit')
        document = {
            'source_kind': 'existing_public_reference', 'target_plan_id': target.plan_id,
            'target_account_key': target.channel_account_key,
            'source_revision_id': target.source_revision_id,
            'product_key': target.product_key, 'target_plan_fingerprint': _plan_fingerprint(target),
            'binding_hash': media_binding(target),
            'previous_reference_id': self.references.latest_id(target), 'source_plan_id': source.plan_id,
            'source_account_key': source.channel_account_key,
            'source_plan_fingerprint': _plan_fingerprint(source), 'rows': rows,
        }
        return {'fingerprint': fingerprint(document), 'evidence': document}

    def confirm(self, ctx, *, target_plan_id, source_plan_id, expected_fingerprint):
        _require_admin(ctx)
        if not ctx.idempotency_key or not isinstance(expected_fingerprint, str) or len(expected_fingerprint) != 64:
            raise InvalidArgumentError('an idempotency key and preview fingerprint are required')
        self.gate.require_write_allowed(ctx, OPERATION)
        replay = self.references.replay(ctx.actor, ctx.idempotency_key, target_plan_id, expected_fingerprint, source_plan_id)
        if replay is not None:
            return {'reference_id': replay, 'replayed': True}
        preview = self.preview(ctx, target_plan_id=target_plan_id, source_plan_id=source_plan_id)
        if preview['fingerprint'] != expected_fingerprint:
            raise ConflictError('the plan, media or live source changed after preview')
        now = self.clock()
        reference_id = 'public-media-' + fingerprint([ctx.actor, ctx.idempotency_key, target_plan_id])
        event = AuditEvent.from_context(
            ctx, event_id='audit-' + reference_id, action=OPERATION,
            object_type='channel.plan', object_id=target_plan_id, result=AuditResult.SUCCESS,
            occurred_at=now, reason='Explicit reuse of verified already-published media',
            change_summary={'source_kind': 'existing_public_reference', 'reference_id': reference_id,
                            'source_plan_id': source_plan_id, 'preview_fingerprint': expected_fingerprint,
                            'image_count': len(preview['evidence']['rows'])},
        )
        created = self.references.save(
            ctx=ctx, reference_id=reference_id, preview=preview, event=event,
            expires_at=now + timedelta(hours=1), write_gate=self.gate,
        )
        return {'reference_id': reference_id, 'replayed': not created,
                'image_count': len(preview['evidence']['rows'])}
