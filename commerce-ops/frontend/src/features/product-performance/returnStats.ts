import type {Data} from "./model";

// One token per store/order, even if a return shipment covers several orders.
export function returnStats(rows:Data["rows"]){
  const eligible=rows.filter(r=>r.after_order);
  const covered=eligible.filter(r=>!r.after_unavailable);
  const count=(list:Data["rows"])=>new Set(list.map(r=>r.after_order)).size;
  const base=count(covered);
  const excluded=count(eligible)-base;
  const mlOnly=excluded>0&&base>0;
  const partial=eligible.some(r=>r.after_partial)||excluded>0;
  const returnPartial=partial||covered.some(r=>r.return_partial||r.returned==null);
  const after=count(covered.filter(r=>r.after||r.claim||r.refund||r.returned));
  const returned=count(covered.filter(r=>r.returned));
  const pieces=covered.reduce((sum,r)=>sum+(r.returned??0),0);
  const ml=covered.filter(r=>r.platform==="ml");
  const mlPartial=ml.some(r=>r.after_partial);
  const value=(n:number,gap=partial,total=base)=>!total||(!n&&gap)?"—":String(n)+(gap?"*":"");
  const ratio=(n:number,gap=partial)=>!base||(!n&&gap)?"—":(100*n/base).toFixed(2)+"%"+(gap?"*":"");
  return {base,excluded,mlOnly,partial,returnPartial,after:value(after),afterRate:ratio(after),
    rate:ratio(returned,returnPartial),returned:value(returned,returnPartial),quantity:value(pieces,returnPartial),
    claims:value(count(ml.filter(r=>r.claim)),mlPartial,ml.length),
    refunds:value(count(ml.filter(r=>r.refund)),mlPartial,ml.length),afterCount:after};
}
