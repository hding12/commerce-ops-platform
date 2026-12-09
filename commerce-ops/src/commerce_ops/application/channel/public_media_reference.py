"""Explicit, plan-bound public media references; never Paris upload receipts."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import re
from urllib.parse import urlsplit
import ipaddress

from commerce_ops.application.contracts.errors import InvalidArgumentError, InvalidStateError


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()).hexdigest()


def media_binding(plan):
    return fingerprint({
        'plan_id': plan.plan_id, 'account': plan.channel_account_key,
        'product': plan.product_key, 'revision': plan.source_revision_id,
        'heroes': list(plan.hero_version_refs),
        'members': sorted((m.sale_key, m.internal_sku, m.variant_key) for m in plan.members),
    })


def validate_public_url(url):
    if not isinstance(url, str):
        raise InvalidArgumentError('invalid public image URL')
    parts = urlsplit(url)
    if (parts.scheme != 'https' or parts.netloc != 'http2.mlstatic.com'
            or parts.query or parts.fragment
            or not re.fullmatch(r'/D_[A-Za-z0-9_-]+\.(?:jpg|jpeg|png|webp)', parts.path)):
        raise InvalidArgumentError('only an exact source listing image URL is supported')
    return url


@dataclass(frozen=True, slots=True)
class ExistingPublicMediaReference:
    plan_id: str
    channel_account_key: str
    source_revision_id: str
    binding_hash: str
    media_id: str
    sha256: str
    public_url: str

    def __post_init__(self):
        from ._common import clean_identity_token
        for name in ('plan_id', 'channel_account_key', 'source_revision_id', 'media_id'):
            clean_identity_token(getattr(self, name), field=name)
        for name in ('binding_hash', 'sha256'):
            if not re.fullmatch('[a-f0-9]{64}', getattr(self, name)):
                raise InvalidArgumentError('invalid public reference fingerprint')
        validate_public_url(self.public_url)

    @property
    def source_kind(self):
        return 'existing_public_reference'

    @property
    def status(self):
        from .media_preparation import UploadStatus
        return UploadStatus.READY

    @property
    def external_picture_id(self):
        return self.public_url

    def require_binding(self, plan):
        if (plan.channel.value != 'paris' or self.plan_id != plan.plan_id
                or self.source_revision_id != plan.source_revision_id
                or self.binding_hash != media_binding(plan)):
            raise InvalidStateError('the public media reference belongs to another plan snapshot')


PUBLIC_PUBLISH_PATH = r'/public/channel-media/publish/[A-Za-z0-9][A-Za-z0-9._-]{0,199}/[0-9a-f]{64}\.(?:png|jpg|webp)'


def validate_media_origin(value):
    """Admin-configured HTTPS origin; no URL fetch or redirect is performed here."""
    try:
        parts = urlsplit(value)
        host = parts.hostname
        if (parts.scheme != 'https' or not host or parts.username or parts.password
                or parts.port not in (None, 443) or parts.path or parts.query or parts.fragment
                or not re.fullmatch(r'[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?', host)
                or '.' not in host or any(not label or len(label)>63 for label in host.split('.'))):
            raise ValueError()
        try:
            ipaddress.ip_address(host)
        except ValueError:
            return value
        raise ValueError()
    except (TypeError, ValueError):
        raise InvalidArgumentError('public media requires an HTTPS DNS origin') from None


def publish_media_url(origin, plan_id, sha256, image_format):
    validate_media_origin(origin)
    extension = 'jpg' if image_format in {'jpg', 'jpeg'} else image_format
    path = f'/public/channel-media/publish/{plan_id}/{sha256}.{extension}'
    if re.fullmatch(PUBLIC_PUBLISH_PATH, path) is None:
        raise InvalidArgumentError('invalid publish media identity or format')
    return origin + path


@dataclass(frozen=True, slots=True)
class PlanPublicMediaReference(ExistingPublicMediaReference):
    """A prospective frozen-payload grant, not an upload receipt."""
    delivery_sha256: str | None = None
    def __post_init__(self):
        from ._common import clean_identity_token
        for name in ('plan_id', 'channel_account_key', 'source_revision_id', 'media_id'):
            clean_identity_token(getattr(self, name), field=name)
        if not all(re.fullmatch('[a-f0-9]{64}', getattr(self, n)) for n in ('binding_hash', 'sha256')):
            raise InvalidArgumentError('invalid public reference fingerprint')
        parts = urlsplit(self.public_url)
        origin = f'{parts.scheme}://{parts.netloc}'
        extension = parts.path.rsplit('.', 1)[-1]
        if self.public_url != publish_media_url(origin, self.plan_id, self.delivery_sha256 or self.sha256, extension):
            raise InvalidArgumentError('invalid publish media URL')

    @property
    def source_kind(self):
        return 'plan_public_media'


class PlanPublicMediaReferences:
    def __init__(self, *, account_reader, selection_resolver, gallery_query, fallback, derivative_verifier=None):
        self._accounts, self._selection = account_reader, selection_resolver
        self._gallery, self._fallback = gallery_query, fallback
        self._verify_derivative = derivative_verifier

    def find(self, plan):
        from commerce_ops.application.contracts import Capability, ExecutionContext, Source
        if plan.channel.value != 'paris':
            return self._fallback.find(plan)
        account = self._accounts.account_for(plan.channel_account_key)
        origin = account.config_profile.get('public_media_origin') if account else None
        if not origin:
            return self._fallback.find(plan)
        if not account.enabled or account.channel.value != 'paris' or account.channel_account_key != plan.channel_account_key:
            raise InvalidStateError('public media account unavailable')
        validate_media_origin(origin)
        # Never reinterpret a historical confirmation made with another media transport.
        frozen = getattr(plan, 'frozen_payload', None)
        if frozen is not None and b'/public/channel-media/publish/' not in frozen.payload_bytes:
            return self._fallback.find(plan)
        selection = self._selection.resolve_media_selection(plan)
        ctx = ExecutionContext(actor='publish-media-reference', source=Source.CLI,
                               capabilities=frozenset({Capability.READ}))
        gallery = {a.sha256:a for a in self._gallery.list(plan.product_key, ctx)}
        # Selecting a ready Paris outpaint hero explicitly selects that rendition
        # profile for its accompanying detail images. Original revisions stay intact.
        heroes = [gallery.get(a.sha256) for a in selection.assets if getattr(getattr(a, 'role', None), 'value', None) == 'hero']
        prefixes = {profile: f'{profile}-' for profile in ('paris-outpaint-v1', 'paris-outpaint-v2', 'paris-background-v1', 'paris-background-v2')}
        selected_profiles = {profile for profile,prefix in prefixes.items()
                             if heroes and all(h and getattr(h, 'basename', '').startswith(prefix) for h in heroes)}
        use_derivatives = len(selected_profiles) == 1
        prefix = prefixes[next(iter(selected_profiles))] if use_derivatives else None
        refs = {}
        for asset in selection.assets:
            if asset.sha256 in refs:
                continue
            fact = gallery.get(asset.sha256)
            if fact is None:
                raise InvalidStateError('selected publish image is not in the product gallery')
            delivery = fact
            if use_derivatives:
                if getattr(fact, 'basename', '').startswith(prefix):
                    source_sha = fact.basename[len(prefix):-4]
                    source = gallery.get(source_sha)
                else:
                    source = fact
                    matches = [g for g in gallery.values() if getattr(g, 'basename', '') == prefix+asset.sha256+'.png']
                    delivery = matches[0] if len(matches)==1 else None
                if source is None or delivery is None or not callable(self._verify_derivative):
                    raise InvalidStateError('Paris outpaint selection requires every verified derivative')
                self._verify_derivative(self._gallery.read(plan.product_key, source.sha256, ctx).content,
                                        self._gallery.read(plan.product_key, delivery.sha256, ctx).content)
            refs[asset.sha256] = PlanPublicMediaReference(
                plan.plan_id, plan.channel_account_key, plan.source_revision_id, media_binding(plan),
                asset.media_id, asset.sha256, publish_media_url(origin, plan.plan_id, delivery.sha256, delivery.image_format),
                delivery_sha256=delivery.sha256)
        return refs
