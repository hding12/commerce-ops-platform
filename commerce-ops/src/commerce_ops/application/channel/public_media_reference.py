"""Explicit, plan-bound public media references; never Paris upload receipts."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import re
from urllib.parse import urlsplit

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
