"""商品工作台渠道链接与状态模块的定向合同测试。"""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from commerce_ops.application.channel.services import ChannelQueryService
from commerce_ops.application.channel.plans import ListingMode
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

    assert "nav_channels_url" in html
    assert "IntersectionObserver" not in script
    assert "/api/v1/channel/products/" in script
    assert "textContent" in script
    assert "innerHTML" not in script
    assert "javascript:" not in script.lower()
    assert "data:" not in script.lower()
    assert "noopener" in script
    assert "@media" in css


def test_channel_picture_ui_contract_is_compact_variant_scoped_and_remote_only() -> None:
    script = (ROOT / "static/js/product_channels.js").read_text()
    css = (ROOT / "static/css/product_channels.css").read_text()

    assert 'variation.${member.external_variant_id}.' in script
    assert "picture_ids" in script and "pictures_count" in script
    assert "mlstatic.com" in script
    assert "referrerPolicy" in script
    assert "product-channel-gallery" in script
    assert "product-channel-member" in css
    assert "product-channel-gallery" in css


def test_channel_api_projection_has_only_associated_accounts() -> None:
    """投影合同：关联账号字段不扩散，完整可见列表不含凭证引用。"""
    source = (ROOT / "api/channel.py").read_text()
    assert "PRODUCT_LISTINGS_PATH" in source
    assert "credential_ref" not in source[source.find("def _execute_product_listings"):]


def test_product_api_keeps_associated_accounts_and_projects_visible_account_directory() -> None:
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
    assert {item["channel_account_key"] for item in body["data"]["visible_accounts"]} == {
        "ml-main-01", "other-account",
    }
    assert all("credential_ref" not in item for item in body["data"]["visible_accounts"])
    assert all(item["product_key"] == "prod-1" for item in body["data"]["listings"])
    listing = body["data"]["listings"][0]
    assert listing["frozen_hero_version_refs"] == ["hero-v1"]
    assert len(listing["frozen_plan_members"]) == len(listing["members"])
    assert listing["frozen_plan_members"][0]["internal_sku"] == listing["members"][0]["internal_sku"]


def test_product_api_projects_packaging_identity_from_confirmed_frozen_plan() -> None:
    store = FakeChannelStore().seed(make_account())
    result, _ = confirm_scenario(store, ctx_for(Role.VIEWER), plan_id="plan-product-packaging")
    # Simulate a confirmed plan created from a historical packaging version. The
    # product response must use this immutable plan snapshot, never today's config.
    members = tuple(replace(member, units_per_sale=3) for member in result.plan.members)
    store._plans[result.plan.plan_id] = replace(
        result.plan, members=members, packaging_id="pkg-three-pack", packaging_version=4,
    )

    response = _execute_product_listings(
        ChannelQueryService(store=store),
        product_key="prod-1",
        ctx=ctx_with_capabilities(Capability.READ),
    )
    listing = json.loads(response.body)["data"]["listings"][0]
    assert listing["frozen_packaging"] == {
        "packaging_id": "pkg-three-pack",
        "packaging_version": 4,
        "kind": "uniform",
    }


def test_product_api_omits_packaging_identity_without_frozen_plan_evidence() -> None:
    store = FakeChannelStore().seed(make_account())
    result, _ = confirm_scenario(store, ctx_for(Role.VIEWER), plan_id="plan-product-unpackaged")
    store._plans.pop(result.plan.plan_id)

    response = _execute_product_listings(
        ChannelQueryService(store=store),
        product_key="prod-1",
        ctx=ctx_with_capabilities(Capability.READ),
    )
    listing = json.loads(response.body)["data"]["listings"][0]
    assert "frozen_packaging" not in listing


def test_product_api_projects_each_listing_member_from_confirmed_multi_member_plan() -> None:
    """one_listing_per_sku stores one member per Listing but shares a frozen multi-member Plan."""
    store = FakeChannelStore().seed(make_account())
    plan_members = (make_member("SKU-A"), make_member("SKU-B"))
    result, _ = confirm_scenario(
        store,
        ctx_for(Role.VIEWER),
        plan_id="plan-product-multi-sku",
        mode=ListingMode.ONE_LISTING_PER_SKU,
        members=plan_members,
    )
    # A later partial cancellation changes plan status but retains the confirmed
    # immutable payload/member evidence for already-created Listings.
    store.save_plan(result.plan.cancel(reason="synthetic partial cancellation", by="publisher", at=result.plan.updated_at, partial=True))

    response = _execute_product_listings(
        ChannelQueryService(store=store),
        product_key="prod-1",
        ctx=ctx_with_capabilities(Capability.READ),
    )
    listings = json.loads(response.body)["data"]["listings"]
    assert len(listings) == 2
    assert [row["members"][0]["internal_sku"] for row in listings] == ["SKU-A", "SKU-B"]
    assert [row["frozen_plan_members"][0]["internal_sku"] for row in listings] == ["SKU-A", "SKU-B"]


@pytest.mark.parametrize("brand_reason", [
    "The seller is not authorized to sell this brand.",
    "No tenías acreditación para vender esta marca.",
])
def test_product_channels_node_behavior_contract(tmp_path: Path, brand_reason: str) -> None:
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
  setAttribute(k,v) { this.attrs[k]=String(v); if (k.startsWith("data-")) this.dataset[k.slice(5).replace(/-([a-z])/g,(_,c)=>c.toUpperCase())]=String(v); }
  getAttribute(k) { return this.attrs[k] ?? null; }
  remove() { if (this.parentNode) this.parentNode.children=this.parentNode.children.filter((child)=>child!==this); }
  replaceWith(node) { if (!this.parentNode) return; const siblings=this.parentNode.children; const index=siblings.indexOf(this); if (index>=0) { node.parentNode=this.parentNode; siblings.splice(index,1,node); } }
  showModal() { this.open=true; }
  close() { this.open=false; }
  addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); }
  dispatch(type, event={}) { for (const fn of this.listeners[type] || []) fn(event); }
  matches(selector) { if (selector.startsWith(".")) return (this.attrs.class || "").split(/\s+/).includes(selector.slice(1)); if (/^[a-z]+$/i.test(selector)) return this.tagName === selector.toUpperCase(); const match=/^\[([^=\]]+)(?:=["']?([^\]"']+)["']?)?\]$/.exec(selector); if (!match) return false; const actual=match[1] === "data-channel" ? this.dataset.channel : this.attrs[match[1]]; return actual !== undefined && (match[2] === undefined || actual===match[2]); }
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
globalThis.CSS={escape:(value)=>value}; globalThis.IntersectionObserver=class { constructor(){throw new Error("scroll observer must not be used");} };
const windowListeners={}; globalThis.window={location:{hash:""},addEventListener(type,fn){(windowListeners[type] ||= []).push(fn);}};
const ml={listing_key:"ml-1",channel:"mercado_libre",channel_account_key:"ml",product_key:"prod-1",external_listing_id:"EXT-ML",lifecycle_status:"active",listing_mode:"one_listing_with_variations",members:[{internal_sku:"SKU-A",variant_key:"rojo",external_variant_id:"VAR-A",seller_sku:"SELLER-A"},{internal_sku:"SKU-B",variant_key:"azul",external_variant_id:"VAR-B",seller_sku:"SELLER-B"}],frozen_plan_members:[{internal_sku:"SKU-A",variant_key:"rojo",units_per_sale:1,price_clp:14990,publish_quantity:2},{internal_sku:"SKU-B",variant_key:"azul",units_per_sale:1,price_clp:16990,publish_quantity:2}]};
const uniform={...ml,listing_key:"ml-uniform",external_listing_id:"EXT-UNIFORM",listing_mode:"one_listing_per_sku",members:[{member_key:"uniform-1",internal_sku:"SKU-C",variant_key:"verde",seller_sku:"SELLER-C"}],frozen_plan_members:[{internal_sku:"SKU-C",variant_key:"verde",units_per_sale:3,price_clp:29990,publish_quantity:5}]};
const deleted={...ml,listing_key:"ml-deleted",external_listing_id:"EXT-DELETED",lifecycle_status:"external_deleted",members:[{member_key:"single-old",internal_sku:"SKU-D",variant_key:"negro",seller_sku:"SELLER-D"}],frozen_plan_members:[{internal_sku:"SKU-D",variant_key:"negro",units_per_sale:1,price_clp:12990,publish_quantity:2}]};
const paris={...ml,listing_key:"paris-1",channel:"paris",channel_account_key:"paris",external_listing_id:"EXT-PARIS",members:[{member_key:"bundle-1",internal_sku:null,variant_key:null,sale_identity:"id-v7",seller_sku:"id-v7",packaging_kind:"fixed_bundle",packaging_name:"Kit mixto",components:[{internal_sku:"SKU-A",quantity:2},{internal_sku:"SKU-B",quantity:1}]}],frozen_plan_members:[{internal_sku:null,variant_key:null,sale_identity:"id-v7",packaging_kind:"fixed_bundle",packaging_name:"Kit mixto",components:[{internal_sku:"SKU-A",quantity:2},{internal_sku:"SKU-B",quantity:1}],units_per_sale:3,price_clp:19990,publish_quantity:4}]};
const parisValues={
  "paris.product.external_id":"EXT-PARIS", "paris.product.name":"Chal sintético", "paris.product.seller_sku":"DEMO-PARENT-SELLER-SKU",
  "paris.product.approval":"rejected", "paris.product.status":"DISABLED", "paris.product.image_count":1,
  "paris.product.image.0.url":"https://cl-cenco-pim-static.ecomm.cencosud.com/prd-cl/product-medias/parent.jpg",
  "paris.product.rejection_count":0, "paris.channel.count":2, "paris.channel.0.name":"Marketplace", "paris.channel.1.name":"Marketplace_Easy",
  "paris.variant.count":2, "paris.variant.0.name":"Rojo talla única", "paris.variant.0.official_sku":"DEMO-OFFICIAL-SKU-1",
  "paris.variant.0.seller_sku":"DEMO-SELLER-ROJO-OS", "paris.variant.0.color":"Rojo", "paris.variant.0.size":"Talla Única",
  "paris.variant.0.status":"DISABLED", "paris.variant.0.approval":"rejected", "paris.variant.0.image_count":1,
  "paris.variant.0.image.0.url":"https://cl-cenco-pim-static.ecomm.cencosud.com/prd-cl/product-medias/variant.jpg",
  "paris.variant.0.rejection_count":1, "paris.variant.0.rejection.0.code":"AMR_medias_MIN_2",
  "paris.variant.0.rejection.0.message":"Se requieren al menos 2 medias", "paris.variant.1.name":"Azul talla única",
  "paris.variant.1.official_sku":"DEMO-OFFICIAL-SKU-2", "paris.variant.1.seller_sku":"DEMO-SELLER-AZUL-OS",
  "paris.variant.1.color":"Azul", "paris.variant.1.status":"ENABLED", "paris.variant.1.approval":"approved",
  "paris.variant.1.image_count":1, "paris.variant.1.image.0.url":"https://attacker.example/variant.jpg", "paris.variant.1.rejection_count":0,
  stock_query_status:"unavailable", stock_query_error_code:"http_403"
};
const allListings=[ml,uniform,deleted,paris];
let listingCalls=[]; let requestOptions=[]; let failNext=false; let malformedNext=false; let delayedMlResolve;
let delayMlResponse=false;
globalThis.fetch=async (url, options={})=>{
  listingCalls.push(url);
  requestOptions.push(options);
  if (url.includes("/products/")) return {ok:true,json:async()=>({data:{product_key:"prod-1",listings:allListings,accounts:[{channel_account_key:"ml",channel:"mercado_libre",display_name:"ML",status:"enabled"},{channel_account_key:"paris",channel:"paris",display_name:"Paris",status:"enabled"}]}})};
  if (failNext) { failNext=false; throw new Error("network"); }
  if (url.includes("ml-1") && delayMlResponse) { delayMlResponse=false; return new Promise((resolve)=>{ delayedMlResolve=resolve; }); }
  const row=allListings.find((item)=>url.includes(item.listing_key)) || ml;
  if (malformedNext) { malformedNext=false; return {ok:true,json:async()=>({data:{listing:row,query:{query_status:"succeeded",snapshot:null}}})}; }
  return {ok:true,json:async()=>({data:{listing:row,query:{query_status:"succeeded",queried_at:"2026-01-01T00:00:00Z",snapshot_is_stale:false,snapshot:{observed_at:"2026-01-01T00:00:00Z",values:row.channel==="mercado_libre"?{channel_status:"under_review",sub_status:"forbidden",available_quantity:2,price:15990,currency_id:"CLP",sold_quantity:3,"moderation.query_status":"succeeded","moderation.observed_at":"2026-10-08T02:14:00Z","moderation.is_stale":0,"moderation.count":2,"moderation.0.code":"BRAND_NOT_AUTHORIZED","moderation.0.reason":"The seller is not authorized to sell this brand.","moderation.0.remedy":"Submit authorization.","moderation.0.evidence_count":1,"moderation.0.evidence.0.section":"brand","moderation.0.evidence.0.text":"<img src=x onerror=alert(1)>","moderation.1.code":"WRONG_CATEGORY","moderation.1.reason":"The item is in the wrong category.","moderation.1.evidence_count":1,"moderation.1.evidence.0.section":"category_id","moderation.1.evidence.0.text":"category differs",picture_ids:"PIC-GENERIC",pictures_count:1,"picture.PIC-GENERIC.url":"https://http2.mlstatic.com/D_NQ_NP_123-A.webp","variation.VAR-A.picture_ids":"PIC-A1,PIC-A2","variation.VAR-A.pictures_count":2,"picture.PIC-A1.url":"https://http2.mlstatic.com/D_NQ_NP_456-A.webp","picture.PIC-A2.url":"https://mlstatic.com/D_NQ_NP_789-A.webp","variation.VAR-A.price":14990,"variation.VAR-A.currency_id":"CLP","variation.VAR-A.available_quantity":0,"variation.VAR-A.sold_quantity":1,"variation.VAR-B.picture_ids":"PIC-B1","variation.VAR-B.pictures_count":1,"picture.PIC-B1.url":"https://img.mlstatic.com.evil.example/D_NQ_NP_654-B.webp","variation.VAR-B.price":16990,"variation.VAR-B.currency_id":"CLP","variation.VAR-B.available_quantity":4,"variation.VAR-B.sold_quantity":2}: parisValues}}}})};
};
await import("./product_channels.mjs"); await new Promise((r)=>setTimeout(r,10));
assert.equal(listingCalls.filter((u)=>u.includes("/listings/")).length,3); assert.ok(listingCalls.some((url)=>url.includes("ml-1")));
assert.ok(requestOptions.every((options)=>options.cache === "no-store"));
assert.match(results.textContent,/SKU-A/); assert.match(results.textContent,/SKU-B/);
assert.match(results.textContent,/单件销售/);
assert.match(results.textContent,/同款多件装 · Pack de 3 unidades/);
assert.match(results.textContent,/已删除/);
tabs.querySelector('[data-channel="mercado_libre"]').dispatch("click"); await new Promise((r)=>setTimeout(r,10));
assert.equal(listingCalls.filter((u)=>u.includes("/listings/")).length,3);
assert.match(results.textContent,/14990/); assert.match(results.textContent,/16990/);
assert.match(results.textContent,/平台已停用/); assert.match(results.textContent,/品牌销售未获授权/);
assert.match(results.textContent,/类目不匹配/); assert.match(results.textContent,/2026-10-08 02:14:00Z/);
const moderation=results.querySelector(".product-channel-moderation");
assert.ok(moderation.querySelector("details")); moderation.querySelector("details").dispatch("toggle");
assert.match(moderation.textContent,/<img src=x onerror=alert\(1\)>/);
assert.equal(moderation.querySelector("img"),null);
assert.equal(results.querySelectorAll('[data-picture-scope="listing"]').length,3);
assert.equal(results.querySelectorAll('[data-picture-scope="variant"]').length,2);
const pictureButtons=results.querySelectorAll('[data-picture-scope="variant"]');
assert.match(pictureButtons[0].textContent,/2/); assert.match(pictureButtons[1].textContent,/1/);
pictureButtons[0].dispatch("click");
let gallery=results.querySelector(".product-channel-gallery");
assert.ok(gallery); assert.match(gallery.textContent,/PIC-A1/); assert.match(gallery.textContent,/PIC-A2/); assert.doesNotMatch(gallery.textContent,/PIC-B1/);
const galleryClose=gallery.querySelector("[data-gallery-close]"); galleryClose.dispatch("click");
assert.equal(results.querySelector(".product-channel-gallery"),null); assert.equal(pictureButtons[0].focused,true);
const sharedButton=results.querySelector('[data-picture-scope="listing"]'); sharedButton.dispatch("click");
gallery=results.querySelector(".product-channel-gallery"); assert.match(gallery.textContent,/PIC-GENERIC/); assert.doesNotMatch(gallery.textContent,/PIC-A1|PIC-B1/);
gallery.querySelector("[data-gallery-close]").dispatch("click");
pictureButtons[1].dispatch("click"); gallery=results.querySelector(".product-channel-gallery");
assert.match(gallery.textContent,/PIC-B1/); assert.doesNotMatch(gallery.textContent,/PIC-A1/);
assert.equal(gallery.querySelectorAll("img").length,0); assert.match(gallery.textContent,/图片地址未返回/);
gallery.dispatch("keydown",{key:"Escape",preventDefault(){this.prevented=true;}});
assert.equal(results.querySelector(".product-channel-gallery"),null); assert.equal(pictureButtons[1].focused,true);
tabs.querySelector('[data-channel="paris"]').dispatch("click"); await new Promise((r)=>setTimeout(r,10));
assert.match(results.textContent,/固定组合 · Pack de 3 unidades/);
assert.match(results.textContent,/Kit mixto/); assert.match(results.textContent,/2 × SKU-A/);
assert.match(results.textContent,/冻结售价19990 CLP \/ 套/);
assert.match(results.textContent,/冻结套数4/); assert.match(results.textContent,/冻结实际占用12/);
delayMlResponse=true; tabs.querySelector('[data-channel="mercado_libre"]').dispatch("click"); await new Promise((r)=>setTimeout(r,10));
tabs.querySelector('[data-channel="paris"]').dispatch("click"); await new Promise((r)=>setTimeout(r,10));
assert.equal(listingCalls.filter((u)=>u.includes("/listings/")).length,8); assert.ok(listingCalls.at(-1).includes("paris-1"));
assert.match(results.textContent,/EXT-PARIS/); assert.doesNotMatch(results.textContent,/EXT-ML/);
assert.match(results.textContent,/Chal sintético/); assert.match(results.textContent,/固定组合 · Pack de 3 unidades/);
assert.match(results.textContent,/审核未通过/); assert.match(results.textContent,/未启用/);
assert.match(results.textContent,/父商品未返回单独拒绝原因，请查看下方变体/); assert.match(results.textContent,/AMR_medias_MIN_2 · Se requieren al menos 2 medias/);
assert.match(results.textContent,/DEMO-OFFICIAL-SKU-1/); assert.match(results.textContent,/DEMO-SELLER-ROJO-OS/);
assert.match(results.textContent,/颜色 Rojo · 尺码 Talla Única/); assert.match(results.textContent,/库存 查询受限 · 未知/);
assert.doesNotMatch(results.textContent,/库存 0 件/); assert.doesNotMatch(results.textContent,/官方未返回拒绝原因/);
assert.doesNotMatch(results.textContent,/快照未返回 Family ID|审核查询失败/);
assert.equal(results.querySelectorAll('.product-channel-paris-picture').filter((button)=>button.querySelector('img')).length,2);
const parisGalleryButton=results.querySelector('.product-channel-paris-picture'); parisGalleryButton.dispatch('click');
const parisGallery=results.querySelector('.product-channel-gallery'); assert.ok(parisGallery); const parisGalleryImages=parisGallery.querySelectorAll("img"); assert.equal(parisGalleryImages.length,1); assert.equal(parisGalleryImages[0].src,"https://cl-cenco-pim-static.ecomm.cencosud.com/prd-cl/product-medias/parent.jpg");

delayedMlResolve({ok:true,json:async()=>({data:{listing:ml,query:{query_status:"succeeded",queried_at:"2026-01-01T00:00:00Z",snapshot_is_stale:false,snapshot:{observed_at:"2026-01-01T00:00:00Z",values:{channel_status:"active",available_quantity:99}}}}})});
await new Promise((r)=>setTimeout(r,10));
assert.match(results.textContent,/EXT-PARIS/); assert.doesNotMatch(results.textContent,/EXT-ML/);
tabs.querySelector('[data-channel="paris"]').dispatch("click"); await new Promise((r)=>setTimeout(r,10));
failNext=true; tabs.querySelector('[data-channel="mercado_libre"]').dispatch("click"); await new Promise((r)=>setTimeout(r,10));
assert.match(results.textContent,/历史快照/);
tabs.querySelector('[data-channel="paris"]').dispatch("click"); await new Promise((r)=>setTimeout(r,10));
malformedNext=true; tabs.querySelector('[data-channel="mercado_libre"]').dispatch("click"); await new Promise((r)=>setTimeout(r,10));
assert.match(results.textContent,/历史快照/);
const beforeBfcache=listingCalls.filter((u)=>u.includes("/listings/")).length;
for (const fn of windowListeners.pageshow || []) fn({persisted:false}); await new Promise((r)=>setTimeout(r,10));
assert.equal(listingCalls.filter((u)=>u.includes("/listings/")).length,beforeBfcache);
for (const fn of windowListeners.pagehide || []) fn({});
for (const fn of windowListeners.pageshow || []) fn({persisted:true}); await new Promise((r)=>setTimeout(r,10));
assert.ok(listingCalls.filter((u)=>u.includes("/listings/")).length>beforeBfcache);
console.log("product channels behavior ok");
'''
    driver = driver.replace("The seller is not authorized to sell this brand.", brand_reason)
    (tmp_path / "driver.mjs").write_text(driver)
    result = subprocess.run([node, str(tmp_path / "driver.mjs")], capture_output=True, text=True)
    assert result.returncode == 0, f"Node 行为合同失败：\n{result.stdout}\n{result.stderr}"
    assert "product channels behavior ok" in result.stdout


def test_product_channel_listing_disclosure_and_not_found_moderation(tmp_path: Path) -> None:
    """历史链接分组、逐链接折叠和审核 not_found 文案保持状态准确。"""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    (tmp_path / "product_channels.mjs").write_text((ROOT / "static/js/product_channels.js").read_text())
    driver = r'''
import assert from "node:assert/strict";
class N {
  constructor(tag="div", attrs={}) { this.tagName=tag.toUpperCase(); this.attrs={...attrs}; this.children=[]; this.parentNode=null; this.listeners={}; this._text=""; this.dataset={}; this.open=false; for (const [k,v] of Object.entries(attrs)) if(k.startsWith("data-")) this.dataset[k.slice(5).replace(/-([a-z])/g,(_,c)=>c.toUpperCase())]=v; }
  append(...nodes) { for(const node of nodes) { if(node==null) continue; node.parentNode=this; this.children.push(node); } }
  replaceChildren(...nodes) { this.children=[]; this._text=""; this.append(...nodes); }
  set textContent(value) { this._text=String(value); this.children=[]; }
  get textContent() { return this._text+this.children.map(node=>node.textContent).join(""); }
  set className(value) { this.attrs.class=String(value); }
  get className() { return this.attrs.class; }
  setAttribute(k,v) { this.attrs[k]=String(v); if(k.startsWith("data-")) this.dataset[k.slice(5).replace(/-([a-z])/g,(_,c)=>c.toUpperCase())]=String(v); }
  addEventListener(type,fn) { (this.listeners[type] ||= []).push(fn); }
  dispatch(type,event={}) { for(const fn of this.listeners[type]||[]) fn(event); }
  matches(selector) { if(selector.startsWith(".")) return (this.attrs.class||"").split(/\s+/).includes(selector.slice(1)); if(/^[a-z]+$/i.test(selector)) return this.tagName===selector.toUpperCase(); const m=/^\[([^=\]]+)(?:=["']?([^\]"']+)["']?)?\]$/.exec(selector); return Boolean(m && this.attrs[m[1]]!==undefined && (m[2]===undefined || this.attrs[m[1]]===m[2])); }
  descendants() { return this.children.flatMap(child=>[child,...child.descendants()]); }
  querySelector(selector) { return this.descendants().find(node=>node.matches(selector))||null; }
  querySelectorAll(selector) { return this.descendants().filter(node=>node.matches(selector)); }
}
const root=new N("section",{"data-product-channels":""}), detail=new N("div",{"data-product-detail":"","data-product-key":"p"});
const tabs=new N("div",{"data-channel-tabs":""}), status=new N("div",{"data-channel-status":""}), results=new N("div",{"data-channel-results":""}); root.append(tabs,status,results);
globalThis.document={querySelector:s=>s==="[data-product-channels]"?root:detail,createElement:t=>new N(t),createTextNode:v=>{const n=new N("text");n._text=String(v);return n;}};
globalThis.CSS={escape:v=>v}; globalThis.window={location:{hash:""},listeners:{},addEventListener(t,f){(this.listeners[t] ||= []).push(f);}};
const rows=[
 {listing_key:"local-deleted",external_listing_id:"EXT-OLD-LOCAL",lifecycle_status:"external_deleted",family_id:"FAM-MIX"},
 {listing_key:"remote-deleted",external_listing_id:"EXT-OLD-REMOTE",lifecycle_status:"active",family_id:"FAM-OLD"},
 {listing_key:"online",external_listing_id:"EXT-ONLINE",lifecycle_status:"active",family_id:"FAM-MIX"},
 {listing_key:"paused",external_listing_id:"EXT-PAUSED",lifecycle_status:"active",family_id:"FAM-PAUSED"},
 {listing_key:"independent",external_listing_id:"EXT-INDEPENDENT",lifecycle_status:"active",family_id:"FAM-ACTIVE"},
 {listing_key:"unlinked",external_listing_id:undefined,lifecycle_status:"active"},
 {listing_key:"no-family",external_listing_id:"EXT-NO-FAMILY",lifecycle_status:"active"},
 {listing_key:"second-account",external_listing_id:"EXT-SECOND",lifecycle_status:"active",family_id:"FAM-MIX",channel_account_key:"acct-2"},
].map(row=>({channel:"mercado_libre",channel_account_key:"acct",product_key:"p",members:[{internal_sku:`SKU-${row.listing_key}`}],...row}));
let calls=0;
globalThis.fetch=async url=>{calls++;if(url.includes("/products/"))return{ok:true,json:async()=>({data:{product_key:"p",listings:rows,accounts:[{channel_account_key:"acct",channel:"mercado_libre",display_name:"演示店",status:"enabled"},{channel_account_key:"acct-2",channel:"mercado_libre",display_name:"第二演示店",status:"enabled"}]}})};const row=rows.find(item=>url.includes(item.listing_key));let values={channel_status:row.listing_key==="paused"?"paused":"active",price:15990,currency_id:"CLP",available_quantity:2};if(row.family_id) values.family_id=row.family_id;if(row.listing_key==="no-family") values.user_product_id="FAM-MIX";if(row.listing_key==="remote-deleted") values.sub_status="deleted";if(["online","paused"].includes(row.listing_key)) Object.assign(values,{"moderation.query_status":"failed","moderation.error_code":"not_found","moderation.count":0,"moderation.queried_at":"2026-10-09T02:00:00Z"});const query=row.listing_key==="local-deleted"?{query_status:"failed",queried_at:"2026-10-09T02:02:00Z",snapshot_is_stale:true,snapshot:{observed_at:"2026-10-08T02:00:00Z",values}}:{query_status:"succeeded",queried_at:"2026-10-09T02:01:00Z",snapshot_is_stale:false,snapshot:{observed_at:"2026-10-09T02:01:00Z",values}};return{ok:true,json:async()=>({data:{listing:row,query}})}};
await import("./product_channels.mjs"); await new Promise(r=>setTimeout(r,5));
const history=results.querySelector(".product-channel-account-history");
assert.ok(history,"deleted links must be grouped in a disclosure"); assert.equal(history.open,false); assert.match(history.querySelector("summary").textContent,/已删除商品 \/ Family 1 组/); assert.match(history.querySelector("summary").textContent,/1 条链接/);
assert.equal(history.querySelectorAll(".product-channel-listing").length,1);
const familyGroups=results.querySelectorAll(".product-channel-family"); assert.equal(familyGroups.length,5,"same Family ID must group only within its account, including deleted history"); assert.ok(familyGroups.every(group=>group.open===false));
const mixedFamily=familyGroups.find(group=>group.attrs["data-family-id"]==="FAM-MIX" && group.textContent.includes("EXT-ONLINE")); assert.ok(mixedFamily); assert.match(mixedFamily.querySelector("summary").textContent,/Family ID/); assert.match(mixedFamily.querySelector("summary").textContent,/商品组 · 当前 1 条链接/); assert.match(mixedFamily.querySelector("summary").textContent,/已删除 1/); assert.match(mixedFamily.querySelector("summary").textContent,/含历史归组/); assert.ok(mixedFamily.querySelector("summary").querySelector(".is-active")); assert.ok(mixedFamily.querySelector("summary").querySelector(".is-deleted")); assert.equal(mixedFamily.querySelectorAll(".product-channel-history").length,1);
const oldFamily=history.querySelector(".product-channel-family"); assert.ok(oldFamily); assert.match(oldFamily.querySelector("summary").textContent,/FAM-OLD/); assert.match(oldFamily.querySelector("summary").textContent,/已删除 Family 组/); assert.ok(oldFamily.querySelector("summary").querySelector(".is-deleted"));
const cards=results.querySelectorAll(".product-channel-listing"); assert.ok(cards.every(card=>card.open===false));
const online=cards.find(card=>card.textContent.includes("EXT-ONLINE")); assert.ok(online); assert.match(online.querySelector("summary").textContent,/SKU-online/); assert.match(online.querySelector("summary").textContent,/在线/);
const moderation=online.querySelector(".product-channel-moderation"); assert.match(moderation.textContent,/当前链接在线/); assert.match(moderation.textContent,/平台未提供可查询的审核原因记录/); assert.match(moderation.textContent,/审核信息查询时间/); assert.doesNotMatch(moderation.textContent,/审核原因查询失败|通过审核/); assert.doesNotMatch(moderation.className,/failure/);
assert.match(online.querySelector(".product-channel-facts").textContent,/not_found/);
const paused=cards.find(card=>card.textContent.includes("EXT-PAUSED")); assert.ok(paused); assert.match(paused.querySelector("summary").textContent,/暂停/); assert.doesNotMatch(paused.querySelector(".product-channel-moderation").textContent,/当前链接在线/); assert.doesNotMatch(history.textContent,/EXT-PAUSED/);
const unlinked=cards.find(card=>card.textContent.includes("unlinked")); assert.ok(unlinked); assert.match(unlinked.querySelector("summary").textContent,/尚未发布\/未关联外部 ID/); assert.doesNotMatch(unlinked.querySelector("summary").textContent,/本地已发布|渠道状态未知/);
assert.equal(familyGroups.filter(group=>group.attrs["data-family-id"]==="FAM-MIX").length,2,"equal family IDs in separate accounts stay separate"); assert.ok(familyGroups.every(group=>!group.textContent.includes("EXT-NO-FAMILY")),"listings without family_id must remain ungrouped"); assert.match(cards.find(card=>card.textContent.includes("EXT-NO-FAMILY")).querySelector("summary").textContent,/快照未返回 Family ID/);
const beforeToggle=calls; online.open=true; online.dispatch("toggle"); mixedFamily.open=true; mixedFamily.dispatch("toggle"); history.open=true; history.dispatch("toggle"); assert.equal(calls,beforeToggle,"disclosures must not trigger queries");
for(const fn of window.listeners.pageshow||[]) await fn({persisted:true}); await new Promise(r=>setTimeout(r,5));
const after=results.querySelectorAll(".product-channel-listing").find(card=>card.textContent.includes("EXT-ONLINE"));
assert.equal(after.open,true,"listing disclosure should retain state in this session"); assert.equal(results.querySelector(".product-channel-account-history").open,true,"history group should retain state in this session"); assert.equal(results.querySelectorAll(".product-channel-family").find(group=>group.attrs["data-family-id"]==="FAM-MIX" && group.textContent.includes("EXT-ONLINE")).open,true,"family disclosure should retain state in this session");
console.log("product channel disclosure behavior ok");
'''
    (tmp_path / "driver.mjs").write_text(driver)
    result = subprocess.run([node, str(tmp_path / "driver.mjs")], capture_output=True, text=True)
    assert result.returncode == 0, f"Node disclosure contract failed:\n{result.stdout}\n{result.stderr}"
    assert "product channel disclosure behavior ok" in result.stdout


def test_product_api_keeps_origin_identity_and_adds_effective_packaging():
    store = FakeChannelStore().seed(make_account())
    result, _ = confirm_scenario(store, ctx_for(Role.VIEWER), plan_id="plan-migrated")
    query = ChannelQueryService(store=store)
    original = query.list_listings_for_product(ctx_for(Role.VIEWER), "prod-1")[0]
    bindings = [{
        "channel_account_key": original.channel_account_key, "listing_key": original.listing_key,
        "member_key": member.member_key, "origin_product_key": original.product_key,
        "source_internal_sku": member.internal_sku, "source_variant_key": member.variant_key,
        "target_product_key": "merged-target", "target_internal_sku": "NEW-" + member.internal_sku,
        "target_variant_key": member.variant_key, "target_units_per_sale": 5,
        "target_packaging_id": "pack-five", "target_packaging_version": 1,
    } for member in original.members]

    class BoundQuery:
        def __getattr__(self, name):
            return getattr(query, name)
        def list_listings_for_product(self, context, product):
            return (original,)
        def effective_listing_bindings(self, context, product):
            return bindings

    response = _execute_product_listings(BoundQuery(), product_key="merged-target", ctx=ctx_for(Role.VIEWER))
    row = json.loads(response.body)["data"]["listings"][0]
    assert row["product_key"] == original.product_key
    assert row["members"][0]["internal_sku"] == original.members[0].internal_sku
    assert row["frozen_plan_members"][0]["units_per_sale"] == 1
    assert row["effective_members"][0]["units_per_sale"] == 5
    assert row["effective_members"][0]["internal_sku"].startswith("NEW-")
    bindings[0]["source_internal_sku"] = "wrong-origin"
    with pytest.raises(Exception) as exc:
        _execute_product_listings(BoundQuery(), product_key="merged-target", ctx=ctx_for(Role.VIEWER))
    assert getattr(exc.value, "code", None) is not None


def test_missing_plan_does_not_invent_hero_usage() -> None:
    store = FakeChannelStore().seed(make_account())
    confirm_scenario(store, ctx_for(Role.VIEWER), plan_id="missing-hero-plan")
    store._plans.clear()
    response = _execute_product_listings(ChannelQueryService(store=store), product_key="prod-1", ctx=ctx_with_capabilities(Capability.READ))
    rows = json.loads(response.body)["data"]["listings"]
    assert rows and all("frozen_hero_version_refs" not in row for row in rows)


def test_hero_usage_projection_requires_read_and_retains_identity_validation() -> None:
    from commerce_ops.application.contracts import PermissionDeniedError, InvalidStateError
    store = FakeChannelStore().seed(make_account())
    confirm_scenario(store, ctx_for(Role.VIEWER), plan_id="hero-evidence")
    query = ChannelQueryService(store=store)
    with pytest.raises(PermissionDeniedError):
        _execute_product_listings(query, product_key="prod-1", ctx=ctx_with_capabilities())
    original = store._plans["hero-evidence"]
    store._plans["hero-evidence"] = replace(original, source_revision_id="different-revision")
    with pytest.raises(InvalidStateError):
        _execute_product_listings(query, product_key="prod-1", ctx=ctx_with_capabilities(Capability.READ))


def test_product_projection_uses_scoped_port_without_account_scan():
    class Scoped(FakeChannelStore):
        def list_listings_for_account_product(self, account, product):
            assert product == "prod-1"
            return ()
        def list_listings_for_account(self, account):
            raise AssertionError("unbounded account scan")
    store = Scoped().seed(make_account())
    assert ChannelQueryService(store=store).list_listings_for_product(ctx_for(Role.VIEWER), "prod-1") == ()
