"""Serve only images explicitly frozen by an authorized Paris publish confirmation."""
from datetime import datetime, timezone
import hashlib
import json

from commerce_ops.application.channel.accounts import Channel
from commerce_ops.application.channel.public_media_reference import publish_media_url
from commerce_ops.application.contracts import Capability, ExecutionContext, NotFoundError, Source
from .gallery_service import MediaContent


class PublicPublishMediaService:
    def __init__(self, store, gallery_query, clock=None):
        self._store, self._gallery = store, gallery_query
        self.hero_updates = None
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def read(self, plan_id, sha256, extension):
        if plan_id.startswith('hmu-') and self.hero_updates is not None:
            return self.hero_updates.public_media(plan_id, sha256, extension)
        try:
            plan = self._store.get_plan(plan_id)
            if (plan is None or plan.plan_id != plan_id or plan.channel is not Channel.PARIS
                    or plan.status.value not in {'confirmed', 'partially_canceled'}):
                raise ValueError()
            account = self._store.get_account(plan.channel_account_key)
            if (account is None or not account.enabled or account.channel is not Channel.PARIS
                    or account.channel_account_key != plan.channel_account_key):
                raise ValueError()
            url = publish_media_url(account.config_profile.get('public_media_origin'), plan_id, sha256, extension)
            now = self._clock()
            authorized = False
            for sub in self._store.list_submissions_for_plan(plan_id):
                if (sub.plan_id != plan_id or sub.source_revision_id != plan.source_revision_id
                        or sub.channel_account_key != plan.channel_account_key or sub.channel is not Channel.PARIS
                        or sub.operation.value != 'publish' or sub.canceled_at is not None
                        or sub.status.value not in {'queued', 'sending', 'succeeded', 'unknown', 'reconciling', 'needs_review'}
                        or sub.created_at.tzinfo is None or not 0 <= (now-sub.created_at).total_seconds() <= 30*86400
                        or sub.payload.payload_schema_version != 'paris.publish.v2'):
                    continue
                doc = json.loads(sub.payload.payload_bytes)
                if any(m.get('src') == url for v in doc.get('variants', []) for m in v.get('medias', [])):
                    authorized = True
                    break
            if not authorized:
                raise ValueError()
            ctx = ExecutionContext(actor='public-publish-media', source=Source.WEB,
                                   capabilities=frozenset({Capability.READ}))
            fact = next((a for a in self._gallery.list(plan.product_key, ctx) if a.sha256 == sha256), None)
            if fact is None or publish_media_url(account.config_profile['public_media_origin'], plan_id, sha256, fact.image_format) != url:
                raise ValueError()
            media = self._gallery.read(plan.product_key, sha256, ctx)
            if (not isinstance(media, MediaContent) or media.sha256 != sha256
                    or media.image_format != fact.image_format or hashlib.sha256(media.content).hexdigest() != sha256):
                raise ValueError()
            return media
        except Exception:
            raise NotFoundError('publish media not found') from None
