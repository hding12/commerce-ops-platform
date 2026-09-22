"""商品工作台渠道链接与状态模块的定向合同测试。"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from commerce_ops.application.channel.services import ChannelQueryService
from commerce_ops.application.contracts import Capability, Role
from commerce_ops.web.api.channel import _execute_product_listings

from test_channel_services import (
    FakeChannelStore,
    confirm_scenario,
    ctx_for,
    ctx_with_capabilities,
    make_account,
    make_member,
)


ROOT = Path(__file__).resolve().parents[1] / "src/commerce_ops/web"


def test_product_query_filters_by_product_and_returns_no_cross_product_rows() -> None:
    store = FakeChannelStore().seed(make_account())
    result, _ = confirm_scenario(store, ctx_for(Role.VIEWER), plan_id="plan-product")
    query = ChannelQueryService(store=store)

    rows = query.list_listings_for_product(ctx_for(Role.VIEWER), "prod-1")

    assert [row.listing_key for row in rows] == [result.submissions[0].listing_key]
    assert query.list_listings_for_product(ctx_for(Role.VIEWER), "other-product") == ()


def test_product_query_requires_read_and_does_not_query_channel() -> None:
    store = FakeChannelStore().seed(make_account())
    query = ChannelQueryService(store=store)

    with pytest.raises(Exception) as exc:
        query.list_listings_for_product(ctx_with_capabilities(Capability.CHANNEL_SYNC), "prod-1")
    assert getattr(exc.value, "details", {}).get("reason") == "read_required"


def test_channel_panel_contract_uses_safe_endpoint_and_text_only_rendering() -> None:
    html = (ROOT / "templates/product_detail.html").read_text()
    script = (ROOT / "static/js/product_channels.js").read_text()
    css = (ROOT / "static/css/product_channels.css").read_text()

    assert "#detail-channels" in html
    assert "/api/v1/channel/products/" in script
    assert "textContent" in script
    assert "innerHTML" not in script
    assert "javascript:" not in script.lower()
    assert "data:" not in script.lower()
    assert "noopener" in script
    assert "@media" in css


def test_channel_api_projection_has_only_associated_accounts() -> None:
    """投影合同：账户摘要不得包含凭证引用或无关账号。"""
    source = (ROOT / "api/channel.py").read_text()
    assert "PRODUCT_LISTINGS_PATH" in source
    assert "credential_ref" not in source[source.find("def _execute_product_listings"):]


def test_product_api_returns_only_associated_accounts_and_local_rows() -> None:
    store = FakeChannelStore().seed(make_account())
    store.seed(make_account(key="other-account"))
    confirm_scenario(store, ctx_for(Role.VIEWER), plan_id="plan-product")
    response = _execute_product_listings(
        ChannelQueryService(store=store),
        product_key="prod-1",
        ctx=ctx_with_capabilities(Capability.READ),
    )
    body = json.loads(response.body)
    assert [item["channel_account_key"] for item in body["data"]["accounts"]] == ["ml-main-01"]
    assert all(item["product_key"] == "prod-1" for item in body["data"]["listings"])


def test_product_channels_node_behavior_contract(tmp_path: Path) -> None:
    """执行真实 product_channels.js：选中渠道隔离、旧响应忽略、失败保留历史。"""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    source = (ROOT / "static/js/product_channels.js").read_text()
    (tmp_path / "product_channels.mjs").write_text(source)
    driver = r'''
import assert from "node:assert/strict";

class N {
  constructor(tag="div", attrs={}) { this.tagName=tag.toUpperCase(); this.attrs={...attrs}; this.children=[]; this.parentNode=null; this.listeners={}; this._text=""; this.dataset={}; for (const [k,v] of Object.entries(attrs)) if (k.startsWith("data-")) this.dataset[k.slice(5).replace(/-([a-z])/g,(_,c)=>c.toUpperCase())]=v; }
  append(...nodes) { for (const node of nodes) { if (node == null) continue; if (typeof node === "string") { this._text += node; continue; } node.parentNode=this; this.children.push(node); } }
  replaceChildren(...nodes) { this.children=[]; this._text=""; this.append(...nodes); }
  set textContent(value) { this._text=String(value); this.children=[]; }
  get textContent() { return this._text + this.children.map((node)=>node.textContent).join(""); }
  set className(value) { this.attrs.class=String(value); }
  setAttribute(k,v) { this.attrs[k]=String(v); }
  getAttribute(k) { return this.attrs[k] ?? null; }
  addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); }
  dispatch(type, event={}) { for (const fn of this.listeners[type] || []) fn(event); }
  matches(selector) { const match=/^\[([^=\]]+)(?:=["']?([^\]"']+)["']?)?\]$/.exec(selector); if (!match) return false; const actual=match[1] === "data-channel" ? this.dataset.channel : this.attrs[match[1]]; return actual !== undefined && (match[2] === undefined || actual===match[2]); }
  descendants() { return this.children.flatMap((child)=>[child,...child.descendants()]); }
  querySelector(selector) { return this.descendants().find((node)=>node.matches(selector)) || null; }
  querySelectorAll(selector) { return this.descendants().filter((node)=>node.matches(selector)); }
  focus() { this.focused=true; }
}
const root=new N("section", {"data-product-channels":""});
const detail=new N("div", {"data-product-detail":"", "data-product-key":"prod-1"});
const tabs=new N("div", {"data-channel-tabs":""}); const status=new N("div", {"data-channel-status":""});
const results=new N("div", {"data-channel-results":""});
root.append(tabs,status,results);
let observer;
globalThis.document={
  querySelector: (selector)=>selector === "[data-product-channels]" ? root : detail,
  createElement: (tag)=>new N(tag), createTextNode: (value)=>new N("text", {value:String(value)}),
};
Object.defineProperty(N.prototype,"textContent",{get(){return this._text + (this.attrs.value || "") + this.children.map((node)=>node.textContent).join("");},set(value){this._text=String(value);this.children=[];}});
globalThis.CSS={escape:(value)=>value}; globalThis.IntersectionObserver=class { constructor(fn){this.fn=fn;observer=this;} observe(){} };
globalThis.window={location:{hash:""},addEventListener(){}};
const ml={listing_key:"ml-1",channel:"mercado_libre",channel_account_key:"ml",product_key:"prod-1",external_listing_id:"EXT-ML",lifecycle_status:"active",listing_mode:"one_listing_per_sku",members:[]};
const paris={...ml,listing_key:"paris-1",channel:"paris",channel_account_key:"paris",external_listing_id:"EXT-PARIS"};
let listingCalls=[]; let failNext=false; let malformedNext=false; let firstMlResolve;
const firstMlResponse=new Promise((resolve)=>{ firstMlResolve=resolve; });
let firstMlPending=true;
globalThis.fetch=async (url, options={})=>{
  listingCalls.push(url);
  if (url.includes("/products/")) return {ok:true,json:async()=>({data:{product_key:"prod-1",listings:[ml,paris],accounts:[{channel_account_key:"ml",channel:"mercado_libre",display_name:"ML",status:"enabled"},{channel_account_key:"paris",channel:"paris",display_name:"Paris",status:"enabled"}]}})};
  if (failNext) { failNext=false; throw new Error("network"); }
  if (url.includes("ml-1") && firstMlPending) { firstMlPending=false; return firstMlResponse; }
  const row=url.includes("paris-1")?paris:ml;
  if (malformedNext) { malformedNext=false; return {ok:true,json:async()=>({data:{listing:row,query:{query_status:"succeeded",snapshot:null}}})}; }
  return {ok:true,json:async()=>({data:{listing:row,query:{query_status:"succeeded",queried_at:"2026-01-01T00:00:00Z",snapshot_is_stale:false,snapshot:{observed_at:"2026-01-01T00:00:00Z",values:{channel_status:"active",available_quantity:2}}}}})};
};
await import("./product_channels.mjs"); observer.fn([{isIntersecting:true}]); await new Promise((r)=>setTimeout(r,10));
assert.equal(listingCalls.filter((u)=>u.includes("/listings/")).length,1); assert.ok(listingCalls.at(-1).includes("ml-1"));
tabs.querySelector('[data-channel="paris"]').dispatch("click"); await new Promise((r)=>setTimeout(r,10));
assert.equal(listingCalls.filter((u)=>u.includes("/listings/")).length,2); assert.ok(listingCalls.at(-1).includes("paris-1"));
assert.match(results.textContent,/EXT-PARIS/); assert.doesNotMatch(results.textContent,/EXT-ML/);
firstMlResolve({ok:true,json:async()=>({data:{listing:ml,query:{query_status:"succeeded",queried_at:"2026-01-01T00:00:00Z",snapshot_is_stale:false,snapshot:{observed_at:"2026-01-01T00:00:00Z",values:{channel_status:"active",available_quantity:99}}}}})});
await new Promise((r)=>setTimeout(r,10));
assert.match(results.textContent,/EXT-PARIS/); assert.doesNotMatch(results.textContent,/EXT-ML/);
tabs.querySelector('[data-channel="mercado_libre"]').dispatch("click"); await new Promise((r)=>setTimeout(r,10));
failNext=true; observer.fn([{isIntersecting:false}]); observer.fn([{isIntersecting:true}]); await new Promise((r)=>setTimeout(r,10));
assert.match(results.textContent,/历史快照/);
malformedNext=true; tabs.querySelector('[data-channel="mercado_libre"]').dispatch("click"); await new Promise((r)=>setTimeout(r,10));
assert.match(results.textContent,/历史快照/);
console.log("product channels behavior ok");
'''
    (tmp_path / "driver.mjs").write_text(driver)
    result = subprocess.run([node, str(tmp_path / "driver.mjs")], capture_output=True, text=True)
    assert result.returncode == 0, f"Node 行为合同失败：\n{result.stdout}\n{result.stderr}"
    assert "product channels behavior ok" in result.stdout
