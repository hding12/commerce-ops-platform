"""Synthetic official endpoint contracts; no real credentials/network."""
import copy
import json
from types import SimpleNamespace
from urllib.parse import urlparse, parse_qs

import pytest
from commerce_ops.infrastructure.published_content_gateway import MercadoPublishedContentGateway, ContentGatewayError


class Fake:
    def __init__(self, up=True):
        self.calls = []
        self.propagate = True
        self.write_status = 200
        self.partial = False
        self.family = {"family_id": 987, "user_id": 123, "family_name": "Old name", "domain_id": "MLC-CLOTHES", "attributes": []}
        self.items = {f"MLC{i}": {"id": f"MLC{i}", "site_id": "MLC", "seller_id": 123, "status": "active", "sold_quantity": 0,
            "category_id": "MLC111", "title": "Old name color", "family_name": "Old name", "pictures": [{"id": "P", "secure_url": "https://http2.mlstatic.com/p.jpg"}],
            "user_product_id": f"MLCU{i}", "tags": ["user_product_listing"] if up else [], "price": 3990, "available_quantity": 10} for i in (100, 101)}
        self.descriptions = {k: "Old description " + k for k in self.items}
    def request(self, method, url, *, headers, body_bytes, timeout_seconds):
        path, q = urlparse(url).path, parse_qs(urlparse(url).query)
        body = json.loads(body_bytes) if body_bytes else None
        self.calls.append((method, path, body))
        status = 200
        if method != "GET":
            if self.write_status != 200:
                return SimpleNamespace(status=self.write_status, body_bytes=b'{}')
            if path.startswith("/user-products-families/"):
                assert set(body) == {"family_name"}
                self.family["family_name"] = body["family_name"]
                if self.propagate:
                    for item in self.items.values():
                        if not item.get("user_product_id"):
                            continue
                        item["family_name"] = body["family_name"]
                        item["title"] = body["family_name"] + " color"
            elif path.endswith("/description"):
                assert set(body) == {"plain_text"}
                self.descriptions[path.split('/')[2]] = body['plain_text']
            else:
                assert set(body) == {"title"}
                self.items[path.split('/')[2]]['title'] = body['title']
            result = {}
        elif path == '/users/me': result = {"id": 123, "site_id": "MLC"}
        elif path == '/users/123/items/search':
            uid = q.get('user_product_id', [None])[0]
            ids = [k for k,v in self.items.items() if uid is None or v['user_product_id'] == uid]
            result = {'results': ids, 'paging': {'total': len(ids) + (1 if self.partial else 0)}, 'scroll_id': 'synthetic-scroll'}
        elif path.startswith('/categories/'): result = {'settings': {'max_title_length': 60}}
        elif path.startswith('/user-products/'):
            result = {'id': path.split('/')[-1], 'user_id': 123, 'site_id': 'MLC', 'family_id': 987}
        elif path == '/user-products-families/987/user-products': result = {'family_id': 987, 'user_products_ids': ['MLCU100', 'MLCU101']}
        elif path == '/user-products-families/987': result = self.family
        elif path.endswith('/description'):
            key = path.split('/')[2]
            if key not in self.descriptions: status, result = 404, {}
            else: result = {'plain_text': self.descriptions[key]}
        elif path.startswith('/items/'): result = self.items[path.split('/')[-1]]
        else: raise AssertionError(path)
        return SimpleNamespace(status=status, body_bytes=json.dumps(result).encode())


def setup(up=True):
    transport = Fake(up)
    account = SimpleNamespace(channel='mercado_libre', credential_ref='synthetic', config_profile={'seller_id':'123','site_id':'MLC'})
    gateway = MercadoPublishedContentGateway(SimpleNamespace(token_for=lambda _: 'synthetic-token'), transport)
    return gateway, account, transport


def row(live, field, value):
    return {'item_id': live['item_id'], 'field': field, 'after': value, 'fingerprint': live[field+'_fingerprint'],
            'title_scope_id': live['title_scope_id'], 'affected_item_ids': live['affected_item_ids']}


def test_family_scope_and_field_only_update_when_all_sale_conditions_have_no_sales():
    g,a,t = setup()
    first, second = g.read(a,'MLC100'),g.read(a,'MLC101')
    assert first['title_scope_id'] == 'family:987'
    assert first['title_fingerprint'] == second['title_fingerprint']
    assert first['title_editable'] and first['affected_item_ids'] == ['MLC100','MLC101']
    protected = [(i['price'], i['available_quantity'], i['pictures']) for i in t.items.values()]
    change = row(first,'title','New name')
    assert g.write(a,change)['status'] == 'accepted'
    assert g.verify(a,change)['matches']
    assert [c for c in t.calls if c[0] == 'PUT'] == [('PUT','/user-products-families/987',{'family_name':'New name'})]
    assert protected == [(i['price'],i['available_quantity'],i['pictures']) for i in t.items.values()]


@pytest.mark.parametrize('sales_state', [2, None, 'missing'])
def test_any_family_sale_condition_with_sales_or_unknown_blocks_title_but_not_description(sales_state):
    g,a,t = setup()
    if sales_state == 'missing':
        t.items['MLC101'].pop('sold_quantity')
    else:
        t.items['MLC101']['sold_quantity'] = sales_state
    live = g.read(a,'MLC100')
    assert not live['title_editable'] and live['description_editable']
    assert '任一销售条件已有销量或销量状态无法确认' in live['title_reason']
    assert g.write(a,row(live,'title','New name'))['status'] == 'rejected'
    assert not [c for c in t.calls if c[0] == 'PUT']
    assert g.write(a,row(live,'description','Changed'))['status'] == 'accepted'
    assert ('PUT','/items/MLC100/description',{'plain_text':'Changed'}) in t.calls


def test_description_independent_and_fingerprint_not_invalidated_by_title():
    g,a,t = setup()
    initial = g.read(a,'MLC100')
    title = row(initial,'title','Other name')
    description = row(initial,'description','Only item 100')
    g.write(a,title)
    assert g.write(a,description)['status'] == 'accepted'
    assert t.descriptions['MLC101'] == 'Old description MLC101'
    assert g.verify(a,description)['matches']


def test_traditional_sold_title_block_does_not_block_description():
    g,a,t = setup(False)
    t.items['MLC100']['sold_quantity'] = 1
    live = g.read(a,'MLC100')
    assert not live['title_editable'] and live['description_editable']
    assert '传统链接已有销量' in live['title_reason']
    assert g.write(a,row(live,'title','New'))['status'] == 'rejected'
    assert g.write(a,row(live,'description','Changed'))['status'] == 'accepted'


def test_family_async_propagation_not_misreported_success():
    g,a,t = setup()
    t.propagate = False
    change = row(g.read(a,'MLC100'),'title','Delayed')
    assert g.write(a,change)['status'] == 'accepted'
    assert not g.verify(a,change)['matches']


@pytest.mark.parametrize(('after', 'observed', 'matches'), [
    ('con', 'Con', True),
    ('Con 2', 'con 2', True),
    ('con', 'cón', False),
    ('con', 'con!', False),
    ('con', 'con ', False),
    ('con 2', 'Con 3', False),
    ('con flor', 'flor con', False),
    ('straße', 'STRASSE', False),
])
def test_user_product_title_verification_ignores_ascii_letter_case_only(after, observed, matches):
    g,a,t = setup()
    change = row(g.read(a,'MLC100'),'title',after)
    t.family['family_name'] = observed
    for item in t.items.values():
        item['family_name'] = observed
    assert g.verify(a,change)['matches'] is matches


def test_user_product_title_verification_requires_every_sibling_to_match():
    g,a,t = setup()
    change = row(g.read(a,'MLC100'),'title','con')
    t.family['family_name'] = 'Con'
    t.items['MLC100']['family_name'] = 'Con'
    t.items['MLC101']['family_name'] = 'Old name'
    assert not g.verify(a,change)['matches']


def test_user_product_title_verification_keeps_scope_and_member_guards():
    g,a,t = setup()
    change = row(g.read(a,'MLC100'),'title','con')
    t.family['family_name'] = 'Con'
    for item in t.items.values():
        item['family_name'] = 'Con'
    wrong_scope = {**change, 'title_scope_id': 'family:other'}
    wrong_members = {**change, 'affected_item_ids': ['MLC100']}
    assert not g.verify(a,wrong_scope)['matches']
    assert not g.verify(a,wrong_members)['matches']


def test_traditional_title_and_description_verification_remain_case_sensitive():
    g,a,t = setup(False)
    live = g.read(a,'MLC100')
    title_change = row(live,'title','new name')
    t.items['MLC100']['title'] = 'New name'
    assert not g.verify(a,title_change)['matches']
    description_change = row(live,'description','new description')
    t.descriptions['MLC100'] = 'New description'
    assert not g.verify(a,description_change)['matches']


def test_unknown_and_rejection_never_retry():
    for status,outcome in [(500,'unknown'), (408,'unknown'), (400,'rejected')]:
        g,a,t = setup()
        change = row(g.read(a,'MLC100'),'description','Changed')
        t.write_status = status
        assert g.write(a,change)['status'] == outcome
        assert len([c for c in t.calls if c[0] != 'GET']) == 1


def test_membership_incomplete_fail_closed_title():
    g,a,t = setup()
    t.partial = True
    live = g.read(a,'MLC100')
    assert not live['title_editable'] and live['description_editable']
    assert '无法完整确认 Family' in live['title_reason']


def test_missing_description_uses_post_existing_uses_put():
    g,a,t = setup(False)
    del t.descriptions['MLC100']
    assert g.write(a,row(g.read(a,'MLC100'),'description','First'))['status'] == 'accepted'
    assert ('POST','/items/MLC100/description',{'plain_text':'First'}) in t.calls


def test_catalog_parent_thumbnails_and_wrong_owner_hidden():
    g,a,t = setup()
    t.items['MLC101']['seller_id'] = 555
    result = g.catalog(a)
    assert result['rows'][0]['thumbnail'].startswith('https://')
    assert result['rows'][0]['family_id'] == 987
    assert result['rows'][1]['status'] == 'unavailable'
    with pytest.raises(ContentGatewayError): g.read(a,'MLC101')


def test_remote_changed_preflight_never_puts():
    g,a,t = setup()
    change = row(g.read(a,'MLC100'),'description','New')
    t.descriptions['MLC100'] = 'Someone else edited'
    assert g.write(a,change)['status'] == 'rejected'
    assert not [c for c in t.calls if c[0] != 'GET']


def test_batch_gets_reused_only_within_current_call():
    g,a,t = setup()
    g.read_many(a,['MLC100','MLC101'])
    assert sum(path == '/user-products-families/987' for _,path,_ in t.calls) == 1
    t.family['family_name'] = 'External change'
    assert g.read(a,'MLC100')['family_name'] == 'External change'
    assert sum(path == '/user-products-families/987' for _,path,_ in t.calls) == 2
