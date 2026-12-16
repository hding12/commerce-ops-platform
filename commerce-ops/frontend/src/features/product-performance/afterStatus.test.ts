import {describe,it,expect} from "vitest";
import {saleStatus} from "./saleStatus";
import {returnStats} from "./returnStats";
import type {Data} from "./model";

describe("商品表现",()=>{
  it("keeps incomplete returns out of the total rate",()=>{
    const rows=[{units:297,returned:3},{units:152,returned:null}] as Data["rows"];
    expect(returnStats(rows)).toMatchObject({sold:449,known:297,quantity:"已确认 3",rate:"待补齐"});
    expect(returnStats(rows.slice(0,1)).rate).toBe("1.01%");
    expect(returnStats([]).rate).toBe("无销量");
    expect(returnStats(rows.slice(1)).quantity).toBe("—");
  });
  it("tracks refunded returns separately from net sales",()=>{
    const rows=[{units:0,returned:2},{units:3,returned:0}] as Data["rows"];
    expect(returnStats(rows)).toMatchObject({sold:3,returned:2,quantity:"2",rate:"—",refunded:true});
    expect(returnStats([{units:0,returned:1,return_partial:true}] as Data["rows"]))
      .toMatchObject({partial:true,quantity:"已确认 1",rate:"—"});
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
