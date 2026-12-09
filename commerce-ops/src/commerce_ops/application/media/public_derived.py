"""Narrow public read path for explicitly frozen Paris derived media only."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from typing import Any

from commerce_ops.application.contracts import Capability, ExecutionContext, NotFoundError, Source
from commerce_ops.application.channel.accounts import Channel
from commerce_ops.application.media.gallery_service import MediaContent

_SCHEMA = "paris.derived_media_replace.v1"
_PROFILE = "paris-outpaint-v1"
_SHA = re.compile(r"^[0-9a-f]{64}$")
_SID = re.compile(r"^dmr-[0-9a-f]{24}$")


def _not_found() -> NotFoundError:
    return NotFoundError("derived media not found")


class PublicDerivedMediaService:
    __slots__ = ("_store", "_gallery", "_hero", "_clock")

    def __init__(self, store: Any, gallery_query: Any, hero_query: Any, clock=None) -> None:
        self._store, self._gallery, self._hero = store, gallery_query, hero_query
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def read(self, submission_id: str, sha256: str) -> MediaContent:
        if not isinstance(submission_id, str) or not _SID.fullmatch(submission_id):
            raise _not_found()
        if not isinstance(sha256, str) or not _SHA.fullmatch(sha256):
            raise _not_found()
        try:
            sub = self._store.get_submission(submission_id)
            if (sub is None or sub.submission_id != submission_id or sub.canceled_at is not None
                    or sub.status.value not in {"queued", "sending", "succeeded", "unknown", "failed", "reconciling", "needs_review"}
                    or sub.channel is not Channel.PARIS):
                raise _not_found()
            created = sub.created_at
            now = self._clock()
            if (created.tzinfo is None or now.tzinfo is None or created > now
                    or (now - created).total_seconds() > 30 * 86400):
                raise _not_found()
            if sub.operation.value != "update" or not sub.resubmits_submission_id:
                raise _not_found()
            source = self._store.get_submission(sub.resubmits_submission_id)
            if (source is None or source.status.value != "succeeded"
                    or source.operation.value != "publish" or source.channel is not Channel.PARIS
                    or source.channel_account_key != sub.channel_account_key
                    or source.listing_key != sub.listing_key):
                raise _not_found()
            env = json.loads(sub.payload.payload_bytes)
            if (sub.payload.payload_schema_version != _SCHEMA
                    or not isinstance(env, dict) or env.get("submission_id") != submission_id
                    or env.get("publish_submission_id") != source.submission_id
                    or env.get("profile") not in (_PROFILE, "paris-outpaint-v2", "paris-background-v1", "paris-background-v2") or not isinstance(env.get("product_key"), str) or not env.get("product_key")
                    or env.get("external_listing_id") is None
                    or env.get("hero_version_id") is None):
                raise _not_found()
            rows = env.get("rows")
            if not isinstance(rows, list) or not any(
                isinstance(row, dict) and row.get("sha256") == sha256
                and row.get("source_sha256") != sha256
                and isinstance(row.get("source_sha256"), str)
                and _SHA.fullmatch(row["source_sha256"])
                and isinstance(row.get("internal_sku"), str)
                and isinstance(row.get("position"), int) and not isinstance(row.get("position"), bool)
                for row in rows
            ):
                raise _not_found()
            plan = self._store.get_plan(sub.plan_id)
            listing = self._store.get_listing(sub.channel_account_key, sub.listing_key)
            if (plan is None or listing is None or plan.product_key != env["product_key"]
                    or listing.external_listing_id != env["external_listing_id"]
                    or listing.product_key != env["product_key"]
                    or plan.channel is not Channel.PARIS or listing.channel is not Channel.PARIS
                    or plan.channel_account_key != sub.channel_account_key
                    or listing.channel_account_key != sub.channel_account_key
                    or listing.created_from_plan_id != plan.plan_id
                    or listing.source_revision_id != plan.source_revision_id
                    or plan.source_revision_id != sub.source_revision_id
                    or env.get("source_revision_id") != plan.source_revision_id
                    or env.get("source_hero_version_id") not in plan.hero_version_refs
                    or source.plan_id != plan.plan_id or source.source_revision_id != plan.source_revision_id
                    or source.listing_key != listing.listing_key):
                raise _not_found()
            account = self._store.get_account(sub.channel_account_key)
            if (account is None or account.channel_account_key != sub.channel_account_key
                    or account.channel is not Channel.PARIS or not account.enabled):
                raise _not_found()
            ctx = ExecutionContext(actor="public-derived-media", source=Source.WEB,
                                   capabilities=frozenset({Capability.READ}))
            hero = self._hero.get(plan.product_key, env["hero_version_id"], ctx)
            if hero.product_key != plan.product_key or hero.status.value != "ready":
                raise _not_found()
            asset = next((a for a in self._gallery.list(plan.product_key, ctx) if a.sha256 == sha256), None)
            frozen = next(r for r in rows if r.get('sha256') == sha256)
            if (asset is None or asset.image_format != 'png' or asset.width < 1000
                    or asset.height != (asset.width*7+4)//5
                    or (asset.width,asset.height) != (frozen.get('width'),frozen.get('height'))):
                raise _not_found()
            media = self._gallery.read(plan.product_key, sha256, ctx)
            if (not isinstance(media, MediaContent) or media.sha256 != sha256
                    or hashlib.sha256(media.content).hexdigest() != sha256
                    or media.image_format != "png"):
                raise _not_found()
            return media
        except NotFoundError:
            raise
        except Exception:
            raise _not_found() from None
