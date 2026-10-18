from __future__ import annotations

from pathlib import Path


def test_ads_analytics_template_exposes_read_only_controls_and_separate_exports() -> None:
    root = Path(__file__).parents[1] / "src" / "commerce_ops" / "web"
    template = (root / "templates" / "ads.html").read_text(encoding="utf-8")
    script = (root / "static" / "js" / "ads.js").read_text(encoding="utf-8")

    assert 'data-ads-analytics-root' in template
    assert 'data-account' in template and 'data-range' in template
    assert 'data-revision-banner' in template and 'data-view-diff' in template
    assert 'data-legacy-json' in template and 'data-analytics-json' in template
    assert '/api/ads/analytics?' in script
    assert '/api/ads/analytics/refresh' in script
    assert '/api/ads/analytics/export?' in script
    assert 'X-CSRF-Token' in script
    assert 'scenario-select' not in template and 'DEMO-' not in script


def test_ads_analytics_client_pins_versions_and_does_not_substitute_units_for_conversions() -> None:
    root = Path(__file__).parents[1] / "src" / "commerce_ops" / "web" / "static" / "js"
    script = (root / "ads.js").read_text(encoding="utf-8")

    assert 'params.set("version", String(state.version))' in script
    assert 'state.version=state.latestVersion' in script
    assert 'sums.cvr=conversions.every' in script
    assert 'sums.cvr=sums.units' not in script
    assert 'AbortController' in script
    assert 'setTimeout(() => void loadAnalytics({keepOld:true}), 5000)' in script


def test_ads_analytics_runtime_helpers_execute_in_node() -> None:
    import json
    import subprocess

    script_path = Path(__file__).parents[1] / "src" / "commerce_ops" / "web" / "static" / "js" / "ads.js"
    node_program = f"""
import assert from 'node:assert/strict';
import {{ pathToFileURL }} from 'node:url';
const element = () => ({{ querySelector: () => element(), querySelectorAll: () => [], addEventListener() {{}}, classList: {{add(){{}}, remove(){{}}, toggle(){{}}}} }});
const drawer = element(), info = element();
const root = {{ querySelector: (selector) => selector.includes('data-drawer') || selector.includes('data-info-dialog') || selector.includes('data-info-title') || selector.includes('data-info-content') ? null : element(), querySelectorAll: () => [], addEventListener() {{}} }};
globalThis.document = {{ querySelector: (selector) => selector === '[data-ads-analytics-root]' ? root : selector === '[data-drawer]' ? drawer : selector === '[data-info-dialog]' ? info : element() }};
globalThis.localStorage = {{ getItem: () => JSON.stringify({{search:'tote',sort:'revenue',ascending:true,pageSize:50,page:3,compare:true,columnPreset:'traffic'}}), setItem() {{}} }};
globalThis.location = {{ href:'http://localhost/ads?account_key=acct&date_from=2026-10-01&date_to=2026-10-14&scope_key=campaign-1&version=104&metrics=spend%2Croas', search:'?account_key=acct&date_from=2026-10-01&date_to=2026-10-14&scope_key=campaign-1&version=104&metrics=spend%2Croas' }};
const calls = [];
globalThis.history = {{ replaceState(_s,_t,url){{calls.push('replace');location.href=String(url);location.search=new URL(url).search;}}, pushState(_s,_t,url){{calls.push('push');location.href=String(url);location.search=new URL(url).search;}} }};
globalThis.__ADS_ANALYTICS_TEST_HOOKS__ = {{}};
await import(pathToFileURL({json.dumps(str(script_path))}));
const api = globalThis.__ADS_ANALYTICS_TEST_HOOKS__;
assert.equal(api.elements.drawer, drawer);
assert.equal(api.elements.info, info);
assert(Object.values(api.elements).every((item) => item !== null));
assert.equal(api.objectName({{level:'store',name:'Store'}}), '店铺广告表现');
assert.equal(api.objectName({{level:'store',name:'Tienda Norte'}}), 'Tienda Norte');
const saved = api.parseUrl();
assert.equal(saved.accountKey, 'acct');
assert.equal(saved.scopeKey, 'campaign-1');
assert.equal(saved.version, '104');
assert.equal(saved.search, 'tote');
assert.equal(saved.sort, 'revenue');
assert.equal(saved.pageSize, 50);
assert.equal(saved.page, 3);
assert.equal(api.isFreshLoad(saved), false);
assert.equal(api.isFreshLoad({{version:null}}), true);
const first = api.splitNdjson('{{"type":"progress"}}\\n{{"type":"com');
assert.deepEqual(first.lines, ['{{"type":"progress"}}']);
const second = api.splitNdjson(first.remainder + 'plete"}}\\n');
assert.deepEqual(second.lines, ['{{"type":"complete"}}']);
assert.equal(second.remainder, '');
const aggregate = api.aggregateDaily([{{metrics:{{impressions:100,clicks:null,units:0,revenue:0,spend:0,conversions:null}}}}]);
assert.equal(aggregate.ctr, null);
assert.equal(aggregate.roas, null);
assert.equal(aggregate.cvr, null);
assert.equal(api.periodIsComplete([{{metrics:{{spend:10}}}}], 'spend'), true);
assert.equal(api.periodIsComplete([{{metrics:null}}], 'spend'), false);
const history = [1,2,3,4,5,6,7].map((spend) => ({{metrics:{{spend}}}}));
assert.equal(api.smoothAt(history, 2, 'spend', 3), 2);
assert.equal(api.smoothAt(history, 6, 'spend', 3), 6);
assert.equal(api.smoothAt([history[0],{{metrics:null}},history[2]], 2, 'spend', 3), null);
assert.equal(api.smoothAt([{{metrics:{{cvr:4,clicks:2}}}}], 0, 'cvr', 1), 4);
assert.equal(api.smoothAt([{{metrics:{{cvr:4,clicks:2}}}},{{metrics:{{cvr:6,clicks:3}}}},{{metrics:{{cvr:5,clicks:4}}}}], 2, 'cvr', 3), null);
assert.equal(api.weightedMetric([{{metrics:{{share:10}}}},{{metrics:{{share:null}}}}], 'share'), null);
assert.equal(api.weightedMetric([{{metrics:{{share:10}}}},{{metrics:{{share:20}}}}], 'share'), 15);
const row = (name, spend) => ({{name,metrics:{{spend}}}});
assert.deepEqual([row('missing',null),row('five',5),row('two',2)].sort((a,b)=>api.compareMetricRows(a,b,'spend',true)).map((r)=>r.name), ['two','five','missing']);
assert.deepEqual([row('missing',null),row('five',5),row('two',2)].sort((a,b)=>api.compareMetricRows(a,b,'spend',false)).map((r)=>r.name), ['five','two','missing']);
assert.deepEqual([row('zeta',5),row('alpha',5)].sort((a,b)=>api.compareMetricRows(a,b,'spend',false)).map((r)=>r.name), ['alpha','zeta']);
api.state.scope={{level:'group',id:'group-2'}}; api.state.breadcrumbs=[{{level:'store',id:'acct'}},{{level:'campaign',id:'campaign-9'}}];
assert.equal(api.campaignIdForScope(), 'campaign-9');
api.state.accountKey='acct'; api.state.scopeKey='group-2'; api.state.version='105'; api.state.dateFrom='2026-10-01'; api.state.dateTo='2026-10-14';
assert.equal(api.legacyExportParams('groups').get('campaign_id'), 'campaign-9');
api.state.breadcrumbs=[]; api.state.scope={{level:'store',id:'acct'}};
assert.equal(api.legacyExportParams('groups'), null);
api.writeUrl({{push:true}});
assert.equal(calls.at(-1), 'push');
assert.equal(new URL(location.href).searchParams.get('version'), '105');
"""
    result = subprocess.run(
        ["node", "--input-type=module", "--eval", node_program],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


def test_ads_analytics_element_selectors_match_template_including_external_dialogs() -> None:
    from html.parser import HTMLParser
    import re

    root = Path(__file__).parents[1] / "src" / "commerce_ops" / "web"
    template = (root / "templates" / "ads.html").read_text(encoding="utf-8")
    script = (root / "static" / "js" / "ads.js").read_text(encoding="utf-8")
    styles = (root / "static" / "css" / "ads.css").read_text(encoding="utf-8")
    selector_block = script.split("const elementSelectors = {", 1)[1].split("};", 1)[0]
    selectors = set(re.findall(r'"\[data-([a-z0-9-]+)\]"', selector_block))

    class DataAttributes(HTMLParser):
        def __init__(self) -> None:
            super().__init__()
            self.values: set[str] = set()

        def handle_starttag(self, _tag: str, attrs: list[tuple[str, str | None]]) -> None:
            self.values.update(name[5:] for name, _value in attrs if name.startswith("data-"))

    parser = DataAttributes()
    parser.feed(template)
    assert selectors <= parser.values
    assert {"drawer", "drawer-content", "info-dialog", "info-title", "info-content"} <= parser.values
    assert "[data-ads-analytics-root] [hidden]" in styles
