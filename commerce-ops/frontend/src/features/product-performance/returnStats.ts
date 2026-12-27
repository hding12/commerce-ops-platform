import type {Data} from "./model";

// One token per store/order, even if a return shipment covers several orders.
export function returnStats(rows:Data["rows"]){
  const eligible=rows.filter(r=>r.after_order);
  const covered=eligible.filter(r=>!r.after_unavailable);
  const count=(list:Data["rows"])=>new Set(list.map(r=>r.after_order)).size;
  const base=count(covered);
  const excluded=count(eligible)-base;
  const mlOnly=excluded>0&&base>0&&covered.every(r=>r.platform==="ml");
  const partial=eligible.some(r=>r.after_partial)||excluded>0;
  const returnPartial=partial||covered.some(r=>r.return_partial||r.returned==null);
  const after=count(covered.filter(r=>r.after||r.claim||r.refund||r.returned));
  // Count each order once at its furthest evidenced stage, even across multiple lines.
  const stages=new Map<string,number>();
  let uncertain=false;
  for(const row of covered){
    const id=row.after_order!;
    let stage=row.returned?3:0;
    for(const event of row.after_events??[]){
      uncertain ||= event.partial;
      for(const status of event.logistics){
        if(["shipped","in_transit"].includes(status)) stage=Math.max(stage,2);
        else if(["requested","label_generated","pending","in_process","opened","cancelled","canceled"].includes(status))
          stage=Math.max(stage,1);
        else if(!row.returned) uncertain=true;
      }
    }
    stages.set(id,Math.max(stages.get(id)??0,stage));
  }
  const reached=(n:number)=>[...stages.values()].filter(stage=>stage>=n).length;
  const requested=reached(1), shipped=reached(2), returned=reached(3);
  const stagePartial=partial||uncertain||covered.some(r=>r.platform==="ml"&&(r.return_partial||r.returned==null));
  // An order link only establishes a request.
  const shippingPartial=stagePartial||returnPartial||covered.some(r=>r.platform==="paris"&&stages.get(r.after_order!)===1);
  const pieces=covered.reduce((sum,r)=>sum+(r.returned??0),0);
  const ml=covered.filter(r=>r.platform==="ml");
  const mlPartial=ml.some(r=>r.after_partial);
  const value=(n:number,gap=partial,total=base)=>!total||(!n&&gap)?"—":String(n)+(gap?"*":"");
  const ratio=(n:number,gap=partial)=>!base||(!n&&gap)?"—":(100*n/base).toFixed(2)+"%"+(gap?"*":"");
  return {base,excluded,mlOnly,partial,returnPartial:shippingPartial,
    requested:value(requested,stagePartial),requestRate:ratio(requested,stagePartial),
    shipped:value(shipped,shippingPartial),shippingRate:ratio(shipped,shippingPartial),
    after:value(after),afterRate:ratio(after),
    rate:ratio(returned,returnPartial),returned:value(returned,returnPartial),quantity:value(pieces,returnPartial),
    claims:value(count(ml.filter(r=>r.claim)),mlPartial,ml.length),
    refunds:value(count(ml.filter(r=>r.refund)),mlPartial,ml.length),afterCount:after};
}
