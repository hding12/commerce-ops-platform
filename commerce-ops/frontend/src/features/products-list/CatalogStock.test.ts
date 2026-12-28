import {it,expect} from "vitest";
import {cardStockText,observedTime,sortedStock,stockGroup,stockLabel,stockRank,stockSchema} from "./catalogStockModel";
const row=(state:string,quantity:number|null,store="a",sku="SKU-M")=>stockSchema.element.parse({
  state,quantity,sku,store,variation:"",item:"MLC1",observed:null,
});
it("keeps pause and unknown zero outside the alarm",()=>{
  for(const state of ["unknown","seller","review","blocked"])expect(stockRank([row(state,0)])).toBeNull();
  expect(stockRank([row("seller",0),row("active",7)])).toBe(7);
});
it("shows only the affected size or store",()=>{
  const empty=row("empty",0);
  expect(stockLabel([empty,row("active",16,"a","SKU-L")],[])).toBe("M 码缺货");
  expect(stockLabel([empty,row("active",9,"b")],[{key:"a",name:"A 店"}])).toBe("A 店缺货");
  expect(stockRank([row("active",9),empty])).toBe(0);
});
it("uses the smallest live count without adding quantities",()=>{
  expect(stockLabel([row("active",8),row("active",5)],[])).toBe("单款最低 5 件");
  expect(stockLabel([row("active",6)],[])).toBe("");
});
it("identifies the affected size or shop and handles ties",()=>{
  const m=row("active",2), l=row("active",16,"a","SKU-L");
  expect(stockLabel([m,l],[])).toBe("M 码仅剩 2 件");
  expect(stockLabel([m,row("active",8,"b")],[{key:"a",name:"A 店"}])).toBe("A 店仅剩 2 件");
  expect(stockLabel([m,{...l,quantity:2}],[])).toBe("单款最低 2 件");
  expect(cardStockText([m,l],[])).toBe("M 2 / L 16");
  expect(cardStockText([m,l,row("seller",0)],[])).toBe("3 项明细");
  expect(cardStockText([row("unknown",0)],[])).toBe("待核实");
});
it("orders exceptions ahead of active rows without counting paused zero as missing",()=>{
  const rows=[row("active",6),row("seller",0),row("active",5),row("unknown",null),row("empty",0)];
  expect(sortedStock(rows).map(stockGroup)).toEqual(["empty","low","unknown","off","active"]);
  expect(rows[0]?.quantity).toBe(6);
  expect(observedTime({...rows[0]!,observed:"2026-12-28T02:00:00Z"})).toContain("12/27 23:00");
});
it("retains a useful quantity for larger assortments without summing across shops",()=>{
  expect(cardStockText([row("active",15),row("active",6,"b"),row("active",12,"c")],[]))
    .toBe("3 项 · 单款最低 6 件");
});
