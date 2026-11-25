"""Official item-image PUT (ML UP) and complete product PATCH (Paris). No retries."""
from __future__ import annotations

import copy
import re
import uuid
from datetime import datetime, timezone

from commerce_ops.application.channel.hero_shop_update import digest, blocked
from commerce_ops.application.channel.paris_content import ParisContentService, _patch
from commerce_ops.application.channel.public_media_reference import publish_media_url


class HeroShopGateway:
    def __init__(self, *, mercado, uploader, paris, gallery, image_probe=None):
        self.ml, self.uploader, self.paris, self.gallery = mercado, uploader, paris, gallery
        self.image_probe = image_probe or paris_image_matches

    def preview(self, ctx, account, targets, plan_id, product_key):
        groups, rows = {}, []
        if account.channel.value == 'paris':
            for target in targets:
                listing = target['listing']
                row = self._row([target], 'paris-description:' + listing.external_listing_id)
                try:
                    snapshot = self._paris_read(account, listing)
                    document, _ = _patch(snapshot, require_changes=False)
                    public = {}
                    for sha in set(target['images'].values()):
                        fact = next(a for a in self.gallery.list(product_key, ctx) if a.sha256 == sha)
                        public[sha] = publish_media_url(account.config_profile.get('public_media_origin'), plan_id, sha, fact.image_format)
                    for variant in document['variants']:
                        media = sorted(variant['medias'], key=lambda m: m['position'])
                        if not media or len({m['position'] for m in media}) != len(media) or media[0]['position'] != 1:
                            blocked('remote_images_incomplete')
                        image = public[target['images'][variant['skuSeller']]]
                        first = {**media[0], 'src': image}
                        # A former image name is optional metadata, not the new source identity.
                        first.pop('name', None)
                        variant['medias'] = [first, *media[1:]]
                    row.update(before=snapshot['product'], after=document, snapshot=snapshot,
                               fingerprint=digest(snapshot), public_images=public)
                except Exception:
                    row.update(status='BLOCKED', reason='无法完整核对 Paris 商品及图片。')
                rows.append(row)
            return rows
        headers, seller = self.ml._identity(account)
        for target in targets:
            listing = target['listing']
            row = self._row([target], 'media:' + listing.external_listing_id)
            try:
                item = self.ml._item(listing.external_listing_id, headers, seller)
                self._assert_ml(item, target)
                groups.setdefault(item['user_product_id'], []).append((target, item))
            except Exception:
                row.update(status='BLOCKED', reason='仅支持身份与 SKU 已核实的 ML User Product 刊登。')
                rows.append(row)
        for uid, group in groups.items():
            chosen = [t for t, _ in group]
            row = self._row(chosen, 'media-up:' + uid)
            try:
                ids = self._up_ids(headers, seller, uid)
                if set(ids) != {item['id'] for _, item in group}:
                    blocked('user_product_scope_incomplete')
                snapshots = {item['id']: self._ml_snapshot(item) for _, item in group}
                images = {sha for t in chosen for sha in t['images'].values()}
                ordered = {tuple(s['pictures']) for s in snapshots.values()}
                if len(images) != 1 or len(ordered) != 1:
                    blocked('user_product_images_conflict')
                row.update(user_product_id=uid, sha256=next(iter(images)), before=snapshots,
                           fingerprint=digest(snapshots), after={'sha256': next(iter(images))},
                           affected_item_ids=sorted(ids))
            except Exception:
                row.update(status='BLOCKED', reason='User Product 的完整关联或图片不一致，需先核对。')
            rows.append(row)
        return rows

    @staticmethod
    def _row(targets, identity):
        ids = {t['listing'].listing_key: t['listing'].external_listing_id for t in targets}
        return {'row_id': uuid.uuid4().hex, 'item_id': sorted(ids.values())[0], 'external_ids': ids,
                'listing_keys': sorted(ids), 'affected_item_ids': sorted(ids.values()),
                'local_fingerprints': {t['listing'].listing_key: t['local_fingerprint'] for t in targets},
                'field': 'hero', 'content_identity': identity, 'status': 'READY', 'reason': None}

    def _paris_read(self, account, listing):
        snapshot = self.paris.paris_content_update_read_public(account, listing)
        snapshot = {**snapshot, 'transport': 'public', 'public_contract': 'v2'}
        ParisContentService._assert_binding(listing, snapshot)
        return snapshot

    @staticmethod
    def _assert_ml(item, target):
        if ('user_product_listing' not in (item.get('tags') or []) or item.get('variations')
                or item.get('catalog_listing') is True or item.get('status') not in {'active', 'paused'}
                or not re.fullmatch(r'MLCU[0-9]+', str(item.get('user_product_id', '')))):
            blocked('traditional_listing_excluded')
        if len(target['images']) != 1:
            blocked('sku_mapping_incomplete')
        sku = item.get('seller_custom_field')
        attr_skus = {a.get('value_name') for a in item.get('attributes', []) if a.get('id') == 'SELLER_SKU'}
        if sku:
            attr_skus.add(sku)
        if attr_skus != set(target['images']):
            blocked('remote_sku_mismatch')

    def _up_ids(self, headers, seller, uid):
        ids, total, offset = [], None, 0
        while offset < 1000:
            page = self.ml._request('GET', f'/users/{seller}/items/search', headers,
                                    params={'user_product_id': uid, 'offset': str(offset), 'limit': '50'})
            paging, found = page.get('paging', {}), page.get('results')
            if (str(page.get('seller_id')) != seller or not isinstance(found, list)
                    or any(not isinstance(x, str) or not re.fullmatch(r'MLC[0-9]+', x) for x in found)
                    or type(paging.get('total')) is not int or paging['total'] < 1
                    or paging.get('offset') != offset or len(set(found)) != len(found)
                    or set(ids).intersection(found)):
                blocked('user_product_scope_incomplete')
            if total is not None and total != paging['total']:
                blocked('user_product_scope_changed')
            total = paging['total']; ids.extend(found)
            if len(ids) == total:
                return sorted(ids)
            if not found or len(ids) > total:
                break
            offset += len(found)
        blocked('user_product_scope_incomplete')

    @staticmethod
    def _ml_snapshot(item):
        pictures = item.get('pictures')
        if (not isinstance(pictures, list) or not pictures
                or any(not isinstance(p, dict) or not re.fullmatch(r'[A-Za-z0-9._-]{1,160}', str(p.get('id', ''))) for p in pictures)):
            blocked('remote_images_incomplete')
        keys = ('id', 'seller_id', 'site_id', 'user_product_id', 'family_name', 'title', 'attributes',
                'price', 'currency_id', 'available_quantity', 'status', 'condition', 'seller_custom_field', 'catalog_product_id')
        return {**{k: item.get(k) for k in keys}, 'pictures': [p['id'] for p in pictures]}

    def preflight(self, account, row, targets):
        if account.channel.value == 'paris':
            if digest(self._paris_read(account, targets[0]['listing'])) != row['fingerprint']:
                blocked('snapshot_stale')
            return
        headers, seller = self.ml._identity(account)
        if self._up_ids(headers, seller, row['user_product_id']) != row['affected_item_ids']:
            blocked('user_product_scope_changed')
        current = {}
        for target in targets:
            item = self.ml._item(target['listing'].external_listing_id, headers, seller)
            self._assert_ml(item, target)
            current[item['id']] = self._ml_snapshot(item)
        if digest(current) != row['fingerprint']:
            blocked('snapshot_stale')

    def prepare(self, ctx, account, row, product_key):
        if account.channel.value == 'paris':
            return {'document': row['after']}
        media = self.gallery.read(product_key, row['sha256'], ctx)
        if media.sha256 != row['sha256'] or digest_bytes(media.content) != row['sha256']:
            blocked('media_changed')
        mime = {'jpg': 'image/jpeg', 'jpeg': 'image/jpeg', 'png': 'image/png', 'webp': 'image/webp'}[media.image_format]
        try:
            picture = self.uploader.upload_picture(data=media.content, mime_type=mime, credential_ref=account.credential_ref)
        except Exception as exc:
            classify_rejection(exc)
            raise
        if not isinstance(picture, str) or not re.fullmatch(r'[A-Za-z0-9._-]{1,160}', picture):
            blocked('picture_receipt_invalid')
        old = row['before'][row['item_id']]['pictures']
        if picture in old[1:]:
            blocked('hero_already_in_details')
        return {'picture_id': picture, 'pictures': [picture, *old[1:]]}

    def write(self, account, row, targets):
        # Upload may take time: read full scope again immediately before the item write.
        self.preflight(account, row, targets)
        try:
            if account.channel.value == 'paris':
                return self.paris.description_update_write(account, targets[0]['listing'], row['after'], digest(row['before']))
            headers, _ = self.ml._identity(account)
            return self.ml._request('PUT', '/items/' + row['item_id'], headers,
                                    body={'pictures': [{'id': x} for x in row['prepared']['pictures']]})
        except Exception as exc:
            classify_rejection(exc)
            raise

    def verify(self, account, row, targets):
        if not row.get('prepared'):
            return {'matches': False}
        if account.channel.value == 'paris':
            listing = targets[0]['listing']
            current = self.paris.description_update_read(account, listing)
            snapshot = {**row['snapshot'], 'product': current}
            ParisContentService._assert_binding(listing, snapshot)
            observed, _ = _patch(snapshot, require_changes=False)
            expected = row['after']
            expected_variants = {v['skuSeller']: v for v in expected['variants']}
            for variant in observed['variants']:
                target = expected_variants.get(variant['skuSeller'])
                ordered = sorted(variant['medias'], key=lambda x: x['position'])
                if not target or not ordered or ordered[0]['position'] != 1:
                    return {'matches': False}
                first, desired = ordered[0], target['medias'][0]
                sha = next((sha for sha, url in row['public_images'].items() if url == desired['src']), None)
                if first['src'] != desired['src'] and (not sha or not self.image_probe(first['src'], sha)):
                    return {'matches': False}
                # Paris may mirror a source to its CDN and assign an image name.
                # Normalize only the proven replacement; the retained details stay exact.
                variant['medias'] = [copy.deepcopy(desired), *ordered[1:]]
            return {'matches': observed == expected, 'observed': {
                'fingerprint': digest(current), 'observed_at': datetime.now(timezone.utc).isoformat()}}
        headers, seller = self.ml._identity(account)
        ids = self._up_ids(headers, seller, row['user_product_id'])
        current = {i: self._ml_snapshot(self.ml._item(i, headers, seller)) for i in ids}
        expected = copy.deepcopy(row['before'])
        for item in expected.values():
            item['pictures'] = row['prepared']['pictures']
        return {'matches': current == expected, 'observed': {'fingerprint': digest(current),
                'observed_at': datetime.now(timezone.utc).isoformat(), 'affected_item_ids': ids}}


def digest_bytes(value):
    import hashlib
    return hashlib.sha256(value).hexdigest()


def paris_image_matches(url, sha256):
    """Bounded read of the official Paris CDN only; no redirects or arbitrary hosts."""
    import urllib.request
    from urllib.parse import urlsplit
    from commerce_ops.adapters.channel.public_media_probe import _NoRedirect
    try:
        parsed = urlsplit(url)
        if (parsed.scheme != 'https' or parsed.hostname != 'cl-cenco-pim-static.ecomm.cencosud.com'
                or parsed.username or parsed.password or parsed.port or parsed.fragment):
            return False
        request = urllib.request.Request(url, headers={'Accept-Encoding': 'identity'})
        with urllib.request.build_opener(_NoRedirect()).open(request, timeout=15) as response:
            if response.status != 200 or response.geturl() != url:
                return False
            content = response.read(20 * 1024 * 1024 + 1)
        return len(content) <= 20 * 1024 * 1024 and digest_bytes(content) == sha256
    except Exception:
        return False


def classify_rejection(exc):
    # Explicit validation/auth rejection only; 408/429 and ambiguous responses stay locked.
    from mercado_ops.adapters.v2.transport import HttpFailure
    from paris_ops.adapters.v2.errors import ParisChannelFailure
    from commerce_ops.infrastructure.published_content_gateway import ContentGatewayError
    status = None
    if isinstance(exc, (HttpFailure, ContentGatewayError)):
        status = exc.status
    elif isinstance(exc, ParisChannelFailure):
        status = exc.details.get('http_status')
    if type(status) is int and status in {400, 401, 403, 404, 405, 413, 415, 422}:
        blocked('hero_request_rejected')
