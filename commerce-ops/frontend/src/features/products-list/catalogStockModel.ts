import { z } from "zod";
import { LOW_STOCK_LIMIT } from "../channel-inventory/channelInventoryModel";

export const labels={empty:"已缺货",active:"在售",unknown:"待核实",seller:"卖家暂停",blocked:"平台限制",review:"审核中"};
export const stockSchema=z.array(z.object({
  store:z.string(), item:z.string(), sku:z.string(), variation:z.string(),
  quantity:z.number().int().nonnegative().nullable(), observed:z.string().nullable(),
  state:z.enum(["empty","active","unknown","seller","blocked","review"])
}));
export type Rows=z.infer<typeof stockSchema>;
export type Stores={key:string;name:string}[];
export function stockRank(rows:Rows=[]){
  if(rows.some(r=>r.state==="empty"))return 0;
  const active=rows.flatMap(r=>r.state==="active"&&r.quantity!==null?[r.quantity]:[]);
  return active.length?Math.min(...active):null;
}
export function stockLabel(rows:Rows,stores:Stores){
  const min=stockRank(rows);
  if(min===0){
    const out=rows.filter(r=>r.state==="empty");
    if(out.length===rows.length)return "已缺货";
    if(out.length===1){
      const one=out[0]!;
      const shop=stores.find(s=>s.key===one.store)?.name;
      if(shop&&shop.length<=7&&rows.every(r=>r.sku===one.sku)&&rows.filter(r=>r.store===one.store).length===1)return shop+"缺货";
      const size=one.sku.split("-").at(-1);
      if(size&&/^(XS|S|M|L|XL|XXL|XXXL)$/.test(size)&&rows.every(r=>r.store===one.store)&&rows.filter(r=>r.sku.endsWith("-"+size)).length===1)return size+" 码缺货";
    }
    return "部分缺货";
  }
  if(rows.some(r=>r.state==="unknown"))return "待核实";
  if(min!==null&&min<=LOW_STOCK_LIMIT)return (rows.length===1?"剩 ":"最少 ")+min+" 件";
  if(rows.some(r=>r.state==="blocked"))return "平台限制";
  if(rows.some(r=>r.state==="review"))return "审核中";
  if(rows.some(r=>r.state==="seller"))return rows.every(r=>r.state==="seller")?"卖家暂停":"部分暂停";
  return "";
}
