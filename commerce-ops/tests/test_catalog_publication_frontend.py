"""商品卡片发布 UI 的异步行为合同（Node fake DOM）。"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest


WEB = Path(__file__).resolve().parents[1] / "src/commerce_ops/web"


def test_catalog_summary_is_local_only_until_a_channel_is_opened(tmp_path: Path) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    (tmp_path / "catalog_publication.mjs").write_text(
        (WEB / "static/js/catalog_publication.js").read_text(), encoding="utf-8",
    )
    driver = r'''
import assert from "node:assert/strict";

class N {
  constructor(tag="div", attrs={}) {
    this.tagName=tag.toUpperCase(); this.attrs={...attrs}; this.children=[]; this.listeners={}; this.dataset={};
    for (const [key,value] of Object.entries(attrs)) if (key.startsWith("data-")) this.dataset[key.slice(5).replace(/-([a-z])/g,(_,c)=>c.toUpperCase())]=value;
    this._text=""; this.open=false;
  }
  append(...nodes) { for (const node of nodes) { if (node == null) continue; node.parentNode=this; this.children.push(node); } }
  replaceChildren(...nodes) { this.children=[]; this.append(...nodes); }
  set textContent(value) { this._text=String(value); this.children=[]; }
  get textContent() { return this._text+this.children.map((node)=>node.textContent).join(""); }
  setAttribute(key,value) { this.attrs[key]=String(value); }
  addEventListener(type,fn) { (this.listeners[type] ||= []).push(fn); }
  dispatch(type,event={}) { for (const fn of this.listeners[type] || []) fn(event); }
  focus() { this.focused=true; }
  showModal() { this.open=true; }
  close() { this.open=false; this.dispatch("close"); }
  querySelector(selector) { return this.parts?.[selector] || null; }
  click() { this.dispatch("click"); }
}
const statusNode=new N(); const channels=new N();
const card=new N("section",{"data-catalog-publication":"","data-product-key":"prod-1"});
card.parts={"[data-publication-status]":statusNode,"[data-publication-channels]":channels}; card.dataset.productKey="prod-1";
const dialog=new N("dialog",{"data-publication-dialog":""});
const tabs=new N(); const dialogStatus=new N(); const results=new N(); const title=new N(); const close=new N("button"); const detailLink=new N("a");
dialog.parts={"[data-publication-tabs]":tabs,"[data-publication-dialog-status]":dialogStatus,"[data-publication-dialog-results]":results,"[data-publication-dialog-title]":title,"[data-publication-close]":close,"[data-publication-detail-link]":detailLink};
globalThis.document={querySelectorAll:(selector)=>selector==="[data-catalog-publication]"?[card]:[],querySelector:(selector)=>selector==="[data-publication-dialog]"?dialog:null,createElement:(tag)=>new N(tag)};
const calls=[];
const longAccountName="<img src=x>"+"Tienda".repeat(48);
globalThis.fetch=async (url,options={})=>{
  calls.push({url,options});
  if (url==="/api/v1/channel/catalog-publications") return {ok:true,json:async()=>({data:{products:{"prod-1":{state:"published",pending_count:0,channels:[{channel:"mercado_libre",accounts:[{channel_account_key:"ml-a",display_name:longAccountName}]}]}}}})};
  if (url==="/api/v1/channel/products/prod-1/listings") return {ok:true,json:async()=>({data:{product_key:"prod-1",accounts:[{channel_account_key:"ml-a",display_name:longAccountName,status:"enabled"}],listings:[{listing_key:"local-1",channel:"mercado_libre",channel_account_key:"ml-a",product_key:"prod-1",external_listing_id:"EXT-1",lifecycle_status:"active"}]}})};
  if (url.includes("/listings/ml-a/local-1")) return {ok:true,json:async()=>({data:{listing:{listing_key:"local-1",channel:"mercado_libre",channel_account_key:"ml-a",product_key:"prod-1",external_listing_id:"EXT-1"},query:{query_status:"succeeded",queried_at:"2026-10-05T00:00:00Z",snapshot:{observed_at:"2026-10-05T00:00:00Z",values:{channel_status:"active",permalink:"https://www.mercadolibre.cl/item/EXT-1"}}}}})};
  throw new Error(`unexpected fetch ${url}`);
};
const tick=()=>new Promise((resolve)=>setTimeout(resolve,0));
await import("./catalog_publication.mjs"); await tick(); await tick();
assert.equal(calls.length,1,"page load only reads the local summary API");
assert.equal(statusNode.textContent,"已发布");
assert.equal(channels.children.length,1);
assert.ok(channels.textContent.endsWith("Tienda".repeat(48)),"long account names remain present for wrapping");
assert.equal(channels.querySelector?.("img"),null,"untrusted account labels are text, never markup");
channels.children[0].click(); await tick(); await tick(); await tick();
assert.equal(dialog.open,true,"channel detail opens a native dialog");
assert.equal(close.focused,true,"focus moves into the dialog");
assert.equal(calls.length,3,"product association and live listing are fetched only after opening a channel");
assert.match(dialogStatus.textContent,/已完成/);
assert.match(results.textContent,/实时读取成功/);
assert.match(results.textContent,/渠道状态：在线/);
assert.equal(detailLink.href,"/products/prod-1/channels");
close.click(); assert.equal(dialog.open,false); assert.equal(channels.children[0].focused,true,"close returns focus to the trigger");
'''
    driver_path = tmp_path / "driver.mjs"
    driver_path.write_text(driver, encoding="utf-8")
    completed = subprocess.run(
        [node, str(driver_path)], capture_output=True, text=True, timeout=10, check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
