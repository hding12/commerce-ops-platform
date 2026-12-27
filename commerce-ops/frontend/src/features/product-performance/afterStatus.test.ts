import {describe,it,expect} from "vitest";
import {saleStatus} from "./saleStatus";
import {returnStats} from "./returnStats";
import type {Data} from "./model";

describe("商品表现",()=>{
  it("counts overlapping cases and multiple items once per order, including closed refunds",()=>{
    const rows=[
      {platform:"ml",after_order:"a",claim:true,refund:true,units:0,returned:2},
      {platform:"ml",after_order:"a",claim:true,refund:true,units:0,returned:1},
      {platform:"ml",after_order:"b",refund:true,returned:0},
      {platform:"ml",after_order:"c",returned:0},
      {platform:"ml",units:0,cancelled:1}
    ] as Data["rows"];
    expect(returnStats(rows)).toMatchObject({base:3,after:"2",claims:"1",refunds:"2",afterRate:"66.67%",returned:"1",quantity:"3",rate:"33.33%"});
    expect(returnStats([]).rate).toBe("—");
  });
  it("does not dilute observed rates with absent stores or turn missing returns into zero",()=>{
    const rows=[
      {platform:"ml",after_order:"a",claim:true,returned:1},
      {platform:"ml",after_order:"b",returned:0},
      {platform:"paris",after_order:"c",after_unavailable:true,after_partial:true}
    ] as Data["rows"];
    expect(returnStats(rows)).toMatchObject({base:2,mlOnly:true,excluded:1,after:"1*",afterRate:"50.00%*",rate:"50.00%*"});
    expect(returnStats(rows.slice(2))).toMatchObject({after:"—",rate:"—",returned:"—"});
    expect(returnStats([{...rows[1]!,return_partial:true}])).toMatchObject({rate:"—",afterRate:"0.00%"});
  });
  it("uses explicit pause evidence before quantity",()=>{
    const paused={listing_status:"paused",quantity:0};
    expect(saleStatus({...paused,pause_reason:"paused_by_seller"},false)).toBe("手动暂停");
    expect(saleStatus({...paused,pause_reason:"out_of_stock"},false)).toBe("已售罄");
    expect(saleStatus(paused,false)).toBe("已暂停");
    expect(saleStatus(paused,true)).toBe("已停用");
  });
  it("distinguishes unavailable, rejected and disabled from sold out",()=>{
    const row={listing_status:"active",quantity:0};
    expect(saleStatus(row,true)).toBe("已售罄");
    expect(saleStatus({...row,quantity:5},true)).toBe("在售");
    expect(saleStatus({...row,quantity:null},true)).toBe("待核实");
    expect(saleStatus({...row,variant_status:"DISABLED"},true)).toBe("已停用");
    expect(saleStatus({...row,approval_status:"rejected"},true)).toBe("审核未通过");
    expect(saleStatus({...row,read_reason:"read_failed"},true)).toBe("读取失败");
  });
});

import {afterDetails} from "./AfterDetails";
it("separates cancellation, complaint and return shipment and deduplicates orders",()=>{
  const row={account:"a",sku:"bag",platform:"ml",day:"2026-01-01",after:true,after_order:"1",refund:true,cancelled:1};
  const b={...row,after_order:"2",claim:true,after_events:[{reason:"PDD9963",partial:false,logistics:["shipped"]}]};
  const result=afterDetails([row,row,b,{...b,after_order:"3",returned:1},
    {...b,after_order:"4",after_events:[{partial:true,logistics:[]}]},
    {...b,after_order:"5",after_unavailable:true}] as Data["rows"]);
  expect(result.map(x=>x.category)).toEqual(["取消退款","已寄出","已退回","待核对"]);
  expect(result[1]).toMatchObject({progress:"已寄出",reason:"颜色、尺码或型号不符"});
});

it("separates buyer cancellation from the aftersales denominator and shows its source",()=>{
 const cancel={incident:"buyer",incident_order:"1",platform:"ml",cancelled:1,refund:true,day:"2026-01-01",sku:"s",cancel_detail:{group:"buyer",requested_by:"buyer",code:"buyer_cancel_express"}};
 const rows=[cancel,cancel,{platform:"ml",after_order:"2",after:false,returned:0}] as Data["rows"];
 expect(returnStats(rows)).toMatchObject({base:1,after:"0"});
 expect(afterDetails(rows)).toMatchObject([{bucket:"buyer",reason:"买家主动取消",detail:cancel.cancel_detail}]);
});

it("uses a shared denominator and counts each confirmed milestone only once",()=>{
  const rows=Array.from({length:329},(_,i)=>({after_order:String(i),after:i<5,platform:"ml",
    returned:i===0?1:0,after_events:i<5?[{partial:i===4,logistics:[["delivered"],["shipped"],["label_generated"],["requested"],[]][i]}]:[]}));
  const sample=[...rows,{...rows[1],after_events:[{partial:false,logistics:["label_generated"]}]}] as Data["rows"];
  expect(returnStats(sample)).toMatchObject({base:329,afterRate:"1.52%",requested:"4*",requestRate:"1.22%*",
    shipped:"2*",shippingRate:"0.61%*",returned:"1",rate:"0.30%"});
});
it("counts an application without inferring physical shipment",()=>{
  const row={after_order:"a",after:true,returned:0,platform:"ml",after_events:[{partial:false,logistics:["label_generated"]}]};
  expect(returnStats([row] as Data["rows"])).toMatchObject({requested:"1",shippingRate:"0.00%",returned:"0"});
  expect(returnStats([{...row,platform:"paris"}] as Data["rows"])).toMatchObject({requested:"1",shippingRate:"—"});
});

it("counts Paris requests by order without inferring handover or warehouse arrival",()=>{
  const line={platform:"paris",after_order:"a",after:true,return_partial:true,
    after_events:[{partial:false,logistics:["requested"]}]};
  const rows=[line,line,{platform:"paris",after_order:"b",return_partial:true}] as Data["rows"];
  expect(returnStats(rows)).toMatchObject({base:2,after:"1",requested:"1",requestRate:"50.00%",
    shipped:"—",returned:"—",quantity:"—"});
  expect(returnStats(rows.slice(2))).toMatchObject({requested:"0",shipped:"—",returned:"—"});
});
