"""Single public PATCH of an existing single-SKU listing's exact source image set."""
import hashlib
import json
import re
from copy import deepcopy
from urllib.parse import urlsplit


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                    separators=(',', ':')).encode()).hexdigest()


def snapshot(adapter, account, listing):
    current = adapter.description_update_read(account, listing)
    variants = current.get('variants')
    if len(listing.members) != 1 or not isinstance(variants, list) or len(variants) != 1:
        raise ValueError('public media repair requires one exact remote variant')
    medias = variants[0].get('medias', [])
    if not isinstance(medias, list):
        raise ValueError('invalid remote images')
    family_id = (current.get('family') or {}).get('id')
    if not isinstance(family_id, str) or not family_id:
        raise ValueError('missing current family identity')
    schemas = {scope: adapter._get_attribute_items(family_id, variant=(scope == 'variant'))
               for scope in ('product', 'variant')}
    document = full_context(current, schemas)
    from .parse import _parse_rejection_reasons
    rejection_codes = sorted({row.get('code') for row in _parse_rejection_reasons(current.get('rejectionReasons'))
                              + _parse_rejection_reasons(variants[0].get('rejectionReasons'))
                              if isinstance(row.get('code'), str)})
    return {'external_listing_id': listing.external_listing_id,
            'fingerprint': digest({'product': current, 'schemas': schemas}),
            'media_count': len(medias), 'document': document,
            'approval': current.get('statusApproval'), 'rejection_codes': rejection_codes}


def full_context(current, schemas):
    """Map every current writable product/variant fact required by the official PATCH."""
    def text(value):
        if not isinstance(value, str) or not value:
            raise ValueError('incomplete current product context')
        return value
    def attributes(rows, scope):
        if not isinstance(rows, list):
            raise ValueError('missing current attributes')
        definitions = {r['attribute_id']: r for r in schemas[scope]}
        seen = set(); result = []
        for row in rows:
            aid = text(row.get('id')); value = text(row.get('value'))
            if aid in seen or aid not in definitions:
                raise ValueError('ambiguous current attribute')
            seen.add(aid)
            definition = definitions[aid]
            if str(definition.get('value_type', '')).casefold() == 'list':
                value = text(row.get('optionId'))
                if value not in (definition.get('domain') or []):
                    raise ValueError('current option identity is unresolved')
            elif row.get('optionId'):
                raise ValueError('unexpected option identity for a text attribute')
            result.append({'id': aid, 'value': value})
        return result
    product = {'name': text(current.get('name')), 'sellerSku': text(current.get('sellerSku')),
        'familyId': text((current.get('family') or {}).get('id')),
        'category': text((current.get('category') or {}).get('id')),
        'attributes': attributes(current.get('attributes'), 'product')}
    variants = []
    for row in current['variants']:
        status = {'enabled': 'ENABLED', 'disabled': 'DISABLED'}.get(str(row.get('status', '')).casefold())
        if status is None or not isinstance(row.get('medias'), list):
            raise ValueError('unsupported current variant context')
        medias = []
        for media in row['medias']:
            position = media.get('position')
            if type(position) is not int or position < 1:
                raise ValueError('invalid current media position')
            medias.append({'position': position, 'src': text(media.get('src'))})
        variants.append({'skuSeller': text(row.get('skuSeller')), 'status': status,
                         'attributes': attributes(row.get('attributes'), 'variant'), 'medias': medias})
    return {'product': product, 'variants': variants}


def validate(envelope, listing):
    doc = envelope.get('document', {})
    rows = envelope.get('evidence', {}).get('rows', [])
    if (envelope.get('external_listing_id') != listing.external_listing_id
            or len(listing.members) != 1 or set(doc) != {'product', 'variants'}
            or not isinstance(rows, list) or not 2 <= len(rows) <= 10
            or not isinstance(doc['variants'], list) or len(doc['variants']) != 1
            or not re.fullmatch(r'[0-9a-f]{64}', str(envelope.get('expected_remote_fingerprint', '')))):
        raise ValueError('invalid public media repair binding')
    variant = doc['variants'][0]
    sku = getattr(listing.members[0], 'effective_seller_sku', None) or listing.members[0].seller_sku or listing.members[0].internal_sku
    if set(variant) != {'skuSeller', 'status', 'attributes', 'medias'} or variant['skuSeller'] != sku:
        raise ValueError('image repair cannot change other fields')
    expected = []
    for position, row in enumerate(rows, 1):
        url = row['public_url']; parts = urlsplit(url)
        picture_id = row['source_picture_id']
        if (parts.scheme != 'https' or parts.netloc != 'http2.mlstatic.com'
                or parts.query or parts.fragment
                or not re.fullmatch(r'/D_[A-Za-z0-9_-]+\.(?:jpg|jpeg|png)', parts.path)
                or f'_{picture_id}-' not in parts.path
                or row['internal_sku'] != listing.members[0].internal_sku):
            raise ValueError('invalid official compatible image source')
        expected.append({'position': position, 'src': url, 'name': parts.path.rsplit('/', 1)[-1]})
    if variant['medias'] != expected:
        raise ValueError('repair media differs from frozen provenance')
    before = deepcopy(envelope.get('base_document'))
    if not isinstance(before, dict) or len(before.get('variants', [])) != 1:
        raise ValueError('missing full current context')
    before['variants'][0]['medias'] = expected
    if before != doc:
        raise ValueError('image repair changed another product or variant fact')
    return doc


def update(adapter, account, listing, envelope):
    from .adapter import _raise_channel
    from .contracts import ChannelFailureKind, ListingUpdateResult
    try:
        doc = validate(envelope, listing)
        before = snapshot(adapter, account, listing)
        if (before['fingerprint'] != envelope['expected_remote_fingerprint']
                or before['document'] != envelope['base_document']):
            raise ValueError('the remote product changed after repair confirmation')
    except (ValueError, KeyError, TypeError):
        raise _raise_channel(kind=ChannelFailureKind.LISTING,
            message='Public media repair binding or remote state changed', code='media_repair_conflict') from None
    external_id = listing.external_listing_id
    result = adapter._call(lambda: adapter._public().update_product(external_id, doc),
        method='PATCH', path=f'/v2/products/{external_id}',
        request_headers={'content-type': 'application/json'},
        request_body=json.dumps(doc, ensure_ascii=False, separators=(',', ':')).encode())
    if result.status_code >= 500:
        from .errors import ParisTransportError
        raise ParisTransportError('response_lost')
    adapter._channel_failure(result, member_skus=adapter._member_skus(listing), not_found_allowed=False)
    # Acceptance is not image verification; readback is separate and never sends a second PATCH.
    return ListingUpdateResult(external_listing_id=external_id, platform_status='media_pending')
