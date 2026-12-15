"""Persist deterministic Paris derivatives in Gallery/Hero before one-shot replacement."""
import hashlib
import json
from copy import deepcopy
from dataclasses import replace
from urllib.parse import urlsplit

from commerce_ops.application.audit import AuditEvent, AuditResult
from commerce_ops.application.contracts import Capability, ConflictError, InvalidStateError, NotFoundError
from commerce_ops.application.media.gallery_service import GalleryUploadCommand
from commerce_ops.application.media.hero_service import HeroMutationCommand, HeroMutationAction
from commerce_ops.application.product.hero import HeroVersionBinding
from .paris_review_repair import _require_admin_cli as _require_admin
from .paris_review_repair import _source_submission as _initial_source_submission
from .public_media_reference import fingerprint
from .payload import FrozenPayload, canonical_json_bytes
from .submissions import Submission, SubmissionOperation
from .jobs import Job
from .services import CHANNEL_WRITE_OPERATION, JOB_TYPE_UPDATE

SCHEMA = 'paris.derived_media_replace.v1'
PROFILE = 'paris-outpaint-v1'


def _source_submission(store, submission_id):
    return _initial_source_submission(store, submission_id, allow_completed_manual_retry=True)


def eligible_media_recovery(previous, *, preflight_conflict=False):
    """Narrow historical pre-PATCH failure exception; never infer from HTTP errors."""
    if not preflight_conflict:
        return previous.status.value == 'succeeded'
    attempts = previous.attempts
    return (previous.status.value == 'failed' and len(attempts) == 1
            and attempts[0].kind.value == 'send'
            and attempts[0].outcome.value == 'failed'
            and attempts[0].error is not None
            and attempts[0].error.code == 'derived_media_conflict')


def derived_basename(source_sha, profile=PROFILE):
    return f'{profile}-{source_sha}.png'


class ParisDerivedMediaService:
    def __init__(self, *, channel_media, store, media_services, renderer, public_base_url):
        self.channel, self.store, self.media, self.renderer = channel_media, store, media_services, renderer
        self.profile = getattr(renderer, "profile", PROFILE)
        if self.profile not in (PROFILE, "paris-outpaint-v2", "paris-background-v1", "paris-background-v2"):
            raise InvalidStateError("unsupported Paris derivative profile")
        parts = urlsplit(public_base_url)
        if (parts.scheme != 'https' or not parts.hostname or parts.username or parts.password
                or parts.port not in (None, 443) or parts.path not in ('', '/') or parts.query or parts.fragment):
            raise InvalidStateError('a trusted HTTPS delivery origin is required')
        self.origin = public_base_url.rstrip('/')

    def _plan(self, ctx, plan_id, *, preparing=False):
        _require_admin(ctx)
        plan = self.channel.query.get_plan(ctx, plan_id)
        account = self.store.get_account(plan.channel_account_key)
        if (account is None or not account.enabled or account.channel.value != 'paris'
                or plan.channel.value != 'paris' or plan.status.value not in ({'draft', 'confirmed'} if preparing else {'confirmed'})
                or len(plan.hero_version_refs) != 1
                or not plan.members or any(not m.internal_sku or type(m.units_per_sale) is not int or m.units_per_sale < 1
                       or getattr(m, "packaging_kind", "uniform") != "uniform" for m in plan.members)):
            raise InvalidStateError('a single-SKU confirmed Paris plan with one hero version is required')
        return plan

    def _hero_id(self, plan, assets=None):
        identity = [self.profile, plan.product_key, plan.hero_version_refs[0]]
        if self.profile in ('paris-background-v1', 'paris-outpaint-v2', 'paris-background-v2'):
            if assets is None:
                selected, _ = self.channel.media.reference_inputs(plan)
                assets = selected.assets
            identity.append(sorted(a.sha256 for a in assets))
        return 'paris-' + fingerprint(identity)[:32]

    def _assets_for_listing(self, plan, listing):
        if len(listing.members) != 1:
            raise InvalidStateError('replacement requires one exact SKU listing')
        sku = listing.members[0].internal_sku
        members = [m for m in plan.members if m.internal_sku == sku]
        if len(members) != 1:
            raise ConflictError('the listing SKU is not uniquely present in the frozen plan')
        selected, _ = self.channel.media.reference_inputs(plan)
        assets = sorted((a for a in selected.assets if a.internal_sku == sku),
                        key=lambda a:(a.role.value != 'hero', a.ordinal))
        if not 2 <= len(assets) <= 10:
            raise InvalidStateError('replacement requires two to ten images for the exact listing SKU')
        return members[0], assets

    def _media_group_for_member(self, plan, member, ctx):
        workspace = self.media.workspace_query.query(plan.product_key, ctx)
        variants = [variant for style in workspace.styles
                    if getattr(style.status, 'value', style.status) == 'active'
                    for variant in style.variants
                    if getattr(variant.status, 'value', variant.status) == 'active'
                    and getattr(variant, 'variant_key', None) == member.variant_key
                    and getattr(variant, 'internal_sku', None) == member.internal_sku]
        if not variants:
            return None  # Legacy immutable variant bindings remain independently verifiable.
        if len(variants) != 1:
            raise ConflictError('the selected listing variant is not unique in the current Product Revision')
        return getattr(variants[0], 'media_group_id', None)

    def _context(self, ctx, product, stage):
        return replace(ctx, idempotency_key='paris-derive-' + fingerprint([product, self.profile, stage]))

    def _derive(self, ctx, product, source_sha):
        content = self.media.gallery_query.read(product, source_sha, ctx)
        rendered = self.renderer.render(content.content)
        expected = hashlib.sha256(rendered).hexdigest()
        command = GalleryUploadCommand(context=self._context(ctx, product, source_sha),
            mutation_id='pdg-' + fingerprint([product, self.profile, source_sha]), product_key=product,
            basename=derived_basename(source_sha, self.profile), content=rendered)
        result = self.media.gallery_upload.upload(command)
        if result.sha256 != expected:
            raise ConflictError('the derivative encoding differs from the stored profile')
        return expected

    def prepare(self, ctx, *, publish_submission_id=None, plan_id=None):
        if (publish_submission_id is None) == (plan_id is None):
            raise InvalidStateError('prepare requires exactly one publish submission or plan id')
        if publish_submission_id is not None:
            source, _, listing, _ = _source_submission(self.store, publish_submission_id)
            plan = self._plan(ctx, source.plan_id, preparing=True)
            _, assets = self._assets_for_listing(plan, listing)
        else:
            if self.profile != PROFILE:
                raise InvalidStateError('this profile requires an explicit successful publish submission')
            plan = self._plan(ctx, plan_id, preparing=True)
            if len(plan.members) != 1:
                raise InvalidStateError('multi-SKU plans require an explicit successful publish submission')
            selected, _ = self.channel.media.reference_inputs(plan)
            assets = tuple(selected.assets)
        if Capability.PRODUCT_WRITE not in ctx.capabilities:
            from commerce_ops.application.contracts import PermissionDeniedError
            raise PermissionDeniedError('derivative preparation requires product write')
        self.channel.gate.require_write_allowed(ctx, 'media.hero.mutate')
        product = plan.product_key
        original = self.media.hero_query.get(product, plan.hero_version_refs[0], ctx)
        if original.status.value not in ('ready', 'archived'):
            raise InvalidStateError('the source hero must be immutable')
        selected_hashes = {asset.sha256 for asset in assets}
        gallery = {a.sha256: a for a in self.media.gallery_query.list(product, ctx)}
        bindings = {}
        for b in original.bindings:
            a = gallery.get(b.sha256)
            # Unselected non-square source bindings are preserved, not published
            # or asserted compliant. Only selected assets enter replacement rows.
            if b.sha256 not in selected_hashes:
                bindings[b.variant_id] = b.sha256
            else:
                bindings[b.variant_id] = self._derive(ctx, product, b.sha256)
        for asset in assets:
            self._derive(ctx, product, asset.sha256)
        hero_id = self._hero_id(plan, assets)
        def mutate(action, stage, **kw):
            return self.media.hero_mutation.execute(HeroMutationCommand(action=action,
                context=self._context(ctx, product, [hero_id, stage]), mutation_id='pdh-'+fingerprint([hero_id, stage]),
                product_key=product, hero_version_id=hero_id, **kw))
        try:
            hero = self.media.hero_query.get(product, hero_id, ctx)
        except NotFoundError:
            source_name = ''.join(c if c.isalnum() or c in '-_' else '-' for c in original.version_name)
            mutate(HeroMutationAction.CLONE_DRAFT, 'clone', source_version_id=original.hero_version_id,
                   version_name=('Paris换背景-商品像素保留-' if self.profile in ('paris-background-v1','paris-background-v2') else 'Paris扩图-原像素保留-')+source_name[:30])
            hero = self.media.hero_query.get(product, hero_id, ctx)
        if hero.status.value == 'draft':
            workspace = self.media.workspace_query.query(product, ctx)
            groups = {variant.variant_id: variant.media_group_id
                      for style in workspace.styles for variant in style.variants
                      if style.status == 'active' and variant.status == 'active'
                      and getattr(variant, "media_group_id", None) is not None}
            grouped = {}
            for variant, sha in bindings.items():
                grouped.setdefault(groups.get(variant), []).append((variant, sha))
            for group, members in grouped.items():
                hashes = {sha for _, sha in members}
                if group is not None and len(hashes) == 1:
                    sha = next(iter(hashes))
                    mutate(HeroMutationAction.SET_GROUP_BINDING, ['bind-group', group, sha],
                           media_group_id=group, group_sha256=sha)
                else:
                    for variant, sha in members:
                        mutate(HeroMutationAction.SET_BINDING, ['bind', variant, sha],
                               binding=HeroVersionBinding(variant_id=variant, sha256=sha))
            mutate(HeroMutationAction.PROMOTE, 'promote')
            hero = self.media.hero_query.get(product, hero_id, ctx)
        if hero.status.value != 'ready' or {b.variant_id:b.sha256 for b in hero.bindings} != bindings:
            raise ConflictError('the derived hero version no longer matches its source')
        return {'product_key':product, 'hero_version_id':hero_id, 'source_hero_version_id':original.hero_version_id,
                'profile':self.profile, 'bindings':len(bindings)}

    @staticmethod
    def _validate_package(plan, source, listing):
        member = next((m for m in plan.members if m.internal_sku == listing.members[0].internal_sku), None)
        if member is None:
            raise ConflictError('the listing SKU is not present in the frozen plan')
        if member.units_per_sale == 1:
            return
        from decimal import Decimal, InvalidOperation
        from .paris_packaging import PACK_COUNT
        try:
            original = json.loads(source.payload.payload_bytes)
            attrs = original['product']['attributes']
            counts = [a['value'] for a in attrs if a['id'] == PACK_COUNT]
            valid = (len(counts) == 1 and Decimal(counts[0]) == member.units_per_sale
                and len(original['variants']) == 1 and len(listing.members) == 1
                and member.seller_sku and member.seller_sku != member.internal_sku
                and original['variants'][0]['skuSeller'] == member.seller_sku
                and listing.members[0].effective_seller_sku == member.seller_sku
                and listing.members[0].internal_sku == member.internal_sku
                and original['variants'][0]['quantity'] == member.publish_quantity)
        except (KeyError, TypeError, ValueError, InvalidOperation):
            valid = False
        if not valid:
            raise ConflictError('the frozen Paris package identity or quantity changed')

    def preview(self, ctx, *, publish_submission_id, recovery_submission_id=None, recover_preflight_conflict=False, manual_recovery_reason=None, accept_delayed_effects=False):
        _require_admin(ctx)
        source, account, listing, _ = _source_submission(self.store, publish_submission_id)
        plan = self._plan(ctx, source.plan_id)
        if (plan.channel_account_key != source.channel_account_key
                or plan.source_revision_id != source.source_revision_id
                or plan.product_key != listing.product_key
                or listing.source_revision_id != source.source_revision_id):
            raise ConflictError('the original publish identity changed')
        self._validate_package(plan, source, listing)
        member, assets = self._assets_for_listing(plan, listing)
        hero_id = self._hero_id(plan, assets)
        hero = self.media.hero_query.get(plan.product_key, hero_id, ctx)
        if hero.status.value != 'ready':
            raise InvalidStateError('the Paris derivative hero must first be ready')
        source_hero = self.media.hero_query.get(plan.product_key, plan.hero_version_refs[0], ctx)
        # HeroVersionView intentionally exposes resolved variant bindings only.
        media_group_id = self._media_group_for_member(plan, member, ctx)
        gallery = self.media.gallery_query.list(plan.product_key, ctx)
        if manual_recovery_reason is not None and (not recovery_submission_id or recover_preflight_conflict):
            raise InvalidStateError('Manual recovery requires a source and cannot combine recovery modes')
        if accept_delayed_effects and manual_recovery_reason is None:
            raise InvalidStateError('Manual recovery requires a reason')
        if recover_preflight_conflict and not recovery_submission_id:
            raise InvalidStateError("preflight recovery requires an original submission")
        recovery = None
        if recovery_submission_id is not None:
            old = self.channel.query.get_submission(ctx, recovery_submission_id)
            if (old.payload.payload_schema_version != SCHEMA
                    or (manual_recovery_reason is None and not eligible_media_recovery(old, preflight_conflict=recover_preflight_conflict))
                    or old.resubmits_submission_id != source.submission_id
                    or old.channel_account_key != source.channel_account_key or old.listing_key != source.listing_key):
                raise ConflictError('recovery requires the original accepted derived-media attempt')
            old_envelope = json.loads(old.payload.payload_bytes)
            if old_envelope.get('recovery') and manual_recovery_reason is None:
                raise ConflictError('a derived-media recovery cannot be recovered again')
            recovery = {'submission_id': old.submission_id, 'payload_sha256': old.payload.payload_sha256}
            if self.profile == 'paris-background-v1':
                if old_envelope.get('profile') != PROFILE or old.status.value != 'succeeded' or manual_recovery_reason is not None or recover_preflight_conflict:
                    raise ConflictError('background revision requires one successful original outpaint')
                recovery['kind'] = 'background_revision'
            if recover_preflight_conflict:
                recovery['kind'] = 'preflight_conflict'
            if manual_recovery_reason is not None:
                from .paris_media_manual_recovery import manual_recovery_reference
                recovery = manual_recovery_reference(old, reason=manual_recovery_reason,
                    accept_delayed_effects=accept_delayed_effects)
        identity = [source.submission_id, self.profile, hero_id]
        if recovery is not None:
            identity.append(recovery)
        sid = 'dmr-' + fingerprint(identity)[:24]
        rows=[]
        for position, asset in enumerate(assets, 1):
            matches=[g for g in gallery if g.basename==derived_basename(asset.sha256, self.profile)]
            if len(matches)!=1:
                raise InvalidStateError('the source image has no unique stored derivative')
            derived=matches[0]
            if (derived.image_format!='png' or derived.width < 1000 or derived.height < 1400
                    or derived.sha256==asset.sha256 or asset.internal_sku!=listing.members[0].internal_sku):
                raise InvalidStateError('invalid stored derivative facts')
            dimensions = self.renderer.verify(
                self.media.gallery_query.read(plan.product_key, asset.sha256, ctx).content,
                self.media.gallery_query.read(plan.product_key, derived.sha256, ctx).content)
            if dimensions != (derived.width, derived.height):
                raise ConflictError('stored outpaint dimensions changed')
            if asset.role.value=='hero':
                # reference_inputs resolves the source Revision's variant_key to
                # its immutable variant_id. Hero bindings use that ID, not the key.
                source_ids = {b.variant_id for b in source_hero.bindings if b.sha256 == asset.sha256}
                derived_bindings = {b.variant_id: b.sha256 for b in hero.bindings}
                if not source_ids or any(derived_bindings.get(v) != derived.sha256 for v in source_ids):
                    raise ConflictError('the hero binding differs from the selected derivative')
            rows.append({'source_sha256':asset.sha256,'sha256':derived.sha256,
                'internal_sku':asset.internal_sku,'role':asset.role.value,'position':position,
                'width':derived.width,'height':derived.height,
                'public_url':f'{self.origin}/public/channel-media/{sid}/{derived.sha256}.png'})
            if asset.role.value == 'hero' and media_group_id is not None:
                rows[-1]['source_media_group_id'] = media_group_id
            crop = self.renderer.crop_evidence(asset.sha256) if hasattr(self.renderer, 'crop_evidence') else None
            if crop is not None:
                rows[-1]['source_crop'] = crop
            if self.profile in ('paris-background-v1','paris-background-v2'):
                evidence = self.renderer.foreground_evidence(asset.sha256)
                if (self.profile == 'paris-background-v2' or asset.role.value == 'hero') and evidence is None:
                    raise InvalidStateError('background profile requires explicit pixel protection for selected media')
                if evidence is not None:
                    rows[-1]['foreground_preservation'] = evidence
        live=self.channel.live.query(account,listing)
        if not live.is_current or live.snapshot.values.get('paris.product.approval')!='rejected':
            raise InvalidStateError('only a currently rejected listing can be repaired')
        snapshot=self.channel.live.public_media_repair_snapshot(account,listing)
        document=deepcopy(snapshot['document'])
        document['variants'][0]['medias']=[{'position':r['position'],'src':r['public_url'],'name':r['sha256']+'.png'} for r in rows]
        envelope={'profile':self.profile,'product_key':plan.product_key,'hero_version_id':hero_id,
            'source_hero_version_id':plan.hero_version_refs[0], 'source_revision_id':plan.source_revision_id,
            'publish_submission_id':source.submission_id,'external_listing_id':listing.external_listing_id,
            'submission_id':sid,'delivery_origin':self.origin,'rows':rows,
            'expected_remote_fingerprint':snapshot['fingerprint'], 'base_document':snapshot['document'],'document':document}
        if recovery is not None:
            def protected(items):
                if recovery.get('kind') == 'background_revision':
                    return [{k:r[k] for k in ('source_sha256','internal_sku','role','position')} for r in items]
                return [{k:v for k,v in r.items() if k != 'public_url'} for r in items]
            if protected(rows) != protected(old_envelope.get('rows', [])):
                raise ConflictError('recovery must reuse exactly the original stored images')
            envelope['recovery'] = recovery
        return {'fingerprint':fingerprint(envelope),'envelope':envelope}

    def confirm(self, ctx, *, publish_submission_id, expected_fingerprint, recovery_submission_id=None, recover_preflight_conflict=False, manual_recovery_reason=None, accept_delayed_effects=False):
        _require_admin(ctx)
        if not ctx.idempotency_key:
            raise InvalidStateError('an idempotency key is required')
        self.channel.gate.require_write_allowed(ctx, CHANNEL_WRITE_OPERATION)
        source,account,listing,_=_source_submission(self.store,publish_submission_id)
        for old in self.store.list_submissions_for_listing(account.channel_account_key,listing.listing_key):
            if old.payload.payload_schema_version==SCHEMA:
                if old.submission_id == recovery_submission_id:
                    continue
                frozen=json.loads(old.payload.payload_bytes)
                if manual_recovery_reason is not None and (frozen.get('recovery') or {}).get('kind') != 'manual_attested':
                    continue
                if (old.created_by!=ctx.actor or old.idempotency_key!=ctx.idempotency_key
                        or frozen.get('preview_fingerprint')!=expected_fingerprint):
                    raise ConflictError('this listing already has a derivative replacement claim')
                return {'submission_id':old.submission_id,'replayed':True}
        preview=self.preview(ctx,publish_submission_id=publish_submission_id,
                             recovery_submission_id=recovery_submission_id,
                             recover_preflight_conflict=recover_preflight_conflict,
                             manual_recovery_reason=manual_recovery_reason, accept_delayed_effects=accept_delayed_effects)
        if preview['fingerprint']!=expected_fingerprint:
            raise ConflictError('the remote product or derived images changed after preview')
        envelope={**preview['envelope'],'preview_fingerprint':expected_fingerprint}
        now=self.channel.clock();sid=envelope['submission_id']
        payload=FrozenPayload(canonical_json_bytes(envelope),SCHEMA,frozen_at=now)
        submission=Submission(submission_id=sid,channel=source.channel,channel_account_key=source.channel_account_key,
            operation=SubmissionOperation.UPDATE,listing_key=source.listing_key,payload=payload,
            created_by=ctx.actor,created_at=now,plan_id=source.plan_id,source_revision_id=source.source_revision_id,
            idempotency_key=ctx.idempotency_key,resubmits_submission_id=source.submission_id).queue(at=now)
        job=Job(job_id=sid+'.job.1',job_type=JOB_TYPE_UPDATE,submission_id=sid,created_by=ctx.actor,created_at=now)
        event=AuditEvent.from_context(ctx,event_id='audit-'+sid,action='channel.paris_derived_media.replace',
            object_type='channel.listing',object_id=listing.listing_key,result=AuditResult.SUCCESS,occurred_at=now,
            reason='Use stored Paris portrait derivatives on the original listing',
            change_summary={'submission_id':sid,'hero_version_id':envelope['hero_version_id'],
                            'preview_fingerprint':expected_fingerprint,'payload_sha256':payload.payload_sha256,
                            'recovery':envelope.get('recovery')})
        self.store.create_paris_derived_media_step(submission,job,event,ctx,self.channel.gate)
        return {'submission_id':sid,'replayed':False}
