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

type Row = Rows[number];

function singleTarget(row: Row, rows: Rows, stores: Stores) {
  const shop = stores.find(s => s.key === row.store)?.name;
  if (shop && shop.length <= 7 && rows.every(r => r.sku === row.sku) &&
      rows.filter(r => r.store === row.store).length === 1) return shop;
  const size = row.sku.split("-").at(-1);
  if (size && /^(XS|S|M|L|XL|XXL|XXXL)$/.test(size) &&
      rows.every(r => r.store === row.store && /-(XS|S|M|L|XL|XXL|XXXL)$/.test(r.sku)) &&
      rows.filter(r => r.sku.endsWith("-" + size)).length === 1) return size + " 码";
  return "";
}

export function stockLabel(rows: Rows, stores: Stores) {
  const min = stockRank(rows);
  if (min === 0) {
    const out = rows.filter(r => r.state === "empty");
    if (out.length === rows.length) return "已缺货";
    const target = out.length === 1 ? singleTarget(out[0]!, rows, stores) : "";
    return target ? target + "缺货" : "部分缺货";
  }
  if (rows.some(r => r.state === "unknown")) return "待核实";
  if (min !== null && min <= LOW_STOCK_LIMIT) {
    if (rows.length === 1) return "仅剩 " + min + " 件";
    const lowest = rows.filter(r => r.state === "active" && r.quantity === min);
    const target = lowest.length === 1 ? singleTarget(lowest[0]!, rows, stores) : "";
    return (target ? target + "仅剩 " : "单款最低 ") + min + " 件";
  }
  if (rows.some(r => r.state === "blocked")) return "平台限制";
  if (rows.some(r => r.state === "review")) return "审核中";
  if (rows.some(r => r.state === "seller")) return rows.every(r => r.state === "seller") ? "卖家暂停" : "部分暂停";
  return "";
}

export const groups = {empty: "缺货", low: "低库存", unknown: "待核实", off: "其他状态", active: "在售"};
export function stockGroup(row: Row): keyof typeof groups {
  if (row.state === "empty" || row.state === "unknown") return row.state;
  if (row.state !== "active") return "off";
  if (row.quantity === null) return "unknown";
  return row.quantity <= LOW_STOCK_LIMIT ? "low" : "active";
}

export function sortedStock(rows: Rows) {
  const order = Object.keys(groups);
  return [...rows].sort((a, b) => order.indexOf(stockGroup(a)) - order.indexOf(stockGroup(b))
    || (a.quantity ?? Infinity) - (b.quantity ?? Infinity));
}

export function cardStockText(rows: Rows, stores: Stores) {
  if (rows.length === 1) {
    const row = rows[0]!;
    if (row.state !== "active" && row.state !== "empty") return labels[row.state];
    return row.quantity === null ? "待核实" : row.quantity + " 件";
  }
  if (rows.length === 2 && rows.every(r => r.state === "active" || r.state === "empty")) {
    const names = rows.map(r => singleTarget(r, rows, stores).replace(/ 码$/, ""));
    if (names.every(n => n && n.length <= 4) && names[0] !== names[1])
      return rows.map((r, i) => names[i] + " " + (r.quantity ?? "—")).join(" / ");
  }
  const min = stockRank(rows);
  if (min !== null && min > LOW_STOCK_LIMIT && rows.every(r => r.state === "active"))
    return rows.length + " 项 · 单款最低 " + min + " 件";
  return rows.length + " 项明细";
}

const chileTime = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "America/Santiago", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
});
export function observedTime(row: Row) {
  const date = Date.parse(row.observed ?? "");
  if (!Number.isFinite(date)) return "暂无核实时间";
  return (row.state === "unknown" ? "上次记录 " : "核实于 ") + chileTime.format(date);
}
