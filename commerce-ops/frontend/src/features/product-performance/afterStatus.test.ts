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
