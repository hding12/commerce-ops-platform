import {it,expect} from "vitest";
import {stockLabel,stockRank,stockSchema} from "./catalogStockModel";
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
  expect(stockLabel([row("active",8),row("active",5)],[])).toBe("最少 5 件");
  expect(stockLabel([row("active",6)],[])).toBe("");
});
