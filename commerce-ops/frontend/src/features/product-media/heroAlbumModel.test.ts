import { expect, it } from "vitest";
import { colorMediaGroups, type MediaStyle, type HeroVersion } from "./productMediaDomain";
import { heroAlbum, matchesStyle, styleShopRecords } from "./heroAlbumModel";
import type { ChannelListing, ProductChannelIndex } from "../product-channels/productChannelsDomain";

const variants = Array.from({length:5}, (_,i)=>({
  variant_id:"v"+i, variant_key:"K"+i, internal_sku:"SKU"+i, media_group_id:"group-"+(i<2?0:i),
  dimensions:{color:["azul","azul","verde","rojo","rosa"][i]!,size:i===1?"L":"M"},
  detail_media:[], status:"active",
}));
const style:MediaStyle = {style_id:"s1",style_key:"test",name:"Floral",status:"active",variants};
const groups = colorMediaGroups(variants.map(variant=>({style,variant})));
function edition(id:string, day:number, hashes:string[], status="ready"): HeroVersion {
  const updated_at="2026-11-0"+day+"T00:00:00Z";
  return {hero_version_id:id,version_name:id,status,product_key:"product",created_at:updated_at,updated_at,
    bindings:hashes.flatMap((sha256,i)=>sha256?[{variant_id:"v"+i,sha256}]:[])};
}
it("keeps the first ready batch when a later edition adds colours, changes a photo or shares art between colours",()=>{
  const first=edition("one",1,["a","a"]);
  const second=edition("two",2,["a","a","a"]);
  const latest=edition("three",3,["b","b","a","c"]);
  const album=heroAlbum(groups,[latest,first,edition("archive",4,["x","x","x","x","x"],"archived"),second,edition("draft",5,["y","y","y","y","y"],"draft")]);
  expect(album.rows).toHaveLength(4);
  expect(album.batches).toEqual([first,second,latest]);
  expect(album.rows.map(r=>r.photos[0]?.version.hero_version_id)).toEqual(["one","two","three",undefined]);
  expect(album.rows[0]?.photos.at(-1)?.hashes).toEqual(["b"]);
  expect(album.summaries.get("three")?.counts).toEqual([["新增",1],["换图",1],["沿用",1]]);
  expect(album.rows[3]?.photos).toEqual([]);
  expect(matchesStyle(album.rows[0]!,"AZUL sku1")).toBe(true);
  expect(matchesStyle(album.rows[1]!,"SKU1")).toBe(false);
});
it("keeps per-size differences when part of a legacy group is missing or changed",()=>{
  const album=heroAlbum(groups,[edition("one",1,["a"]),edition("two",2,["a","b"]),edition("three",3,["a"])]);
  expect(album.rows[0]?.photos.map(p=>p.change)).toEqual(["新增","补配","部分缺图"]);
  expect(album.rows[0]?.photos[1]?.hashes).toEqual(["a","b"]);
});
it("compares the exact image across different editions without counting a listing twice or claiming current usage",()=>{
  const {rows} = heroAlbum(groups,[edition("one",1,["a","a"]),edition("two",2,["a","a","c"]),edition("three",3,["b","b","c"])]);
  const row = rows[0]!;
  const member={member_key:"m",internal_sku:"SKU1",variant_key:"K1",external_variant_id:null};
  const account={channel_account_key:"A",display_name:"Sample",channel:"paris",status:"active"};
  const listing:ChannelListing={
    product_key:"product",channel_account_key:"A",channel:"paris",listing_key:"L",external_listing_id:"T",lifecycle_status:"active",
    members:[member,{...member,member_key:"m2",internal_sku:"SKU0",variant_key:"K0"}],frozen_hero_version_refs:["one"],
  };
  const index:ProductChannelIndex={product_key:"product",accounts:[account],visible_accounts:[account],listings:[
    listing,{...listing,listing_key:"stopped",lifecycle_status:"stopped"},
    {...listing,listing_key:"other",effective_members:[{...member,target_product_key:"other"}]},
    {...listing,listing_key:"mismatch",members:[{...member,variant_key:"K9"}]},
    {...listing,listing_key:"second",frozen_hero_version_refs:["two"]},
  ]};
  const labels=(i:number)=>styleShopRecords(row,row.photos[i],index)[0]!.records.map(r=>r.label);
  expect(labels(1)).toEqual(["发布时同图","发布时同图"]);
  expect(labels(2)).toEqual(["发布时不同图","发布时不同图"]);
  const verified={listing_key:"L",account_key:"A",hero_version_id:"three",status:"SUCCEEDED" as const,plan_id:"p",verified_at:"2026-11-03T13:00:00Z",confirmed_at:"2026-11-03T10:00:00Z"};
  index.hero_updates=[verified];
  expect(labels(2)).toEqual(["核验时同图","发布时不同图"]);
  index.hero_updates.push({...verified,hero_version_id:"one",status:"UNKNOWN",verified_at:null,confirmed_at:"2026-11-04T04:00:00Z"});
  expect(labels(2)[0]).toBe("无法确认");
  index.listings=[{...listing,listing_key:"mixed",members:[member,{...member,internal_sku:"SKU2",variant_key:"K2"}]}];
  expect(labels(1)).toEqual(["无法确认"]);
});
