import type {Data} from "./model";

export function returnStats(rows:Data["rows"]){
  let sold=0, known=0, returned=0, refunded=false, partial=false;
  for(const row of rows){
    sold+=row.units;
    returned+=row.returned??0;
    if(!row.units && row.returned) refunded=true;
    if(row.return_partial || (row.units && row.returned==null)) partial=true;
    else known+=row.units;
  }
  const rate=refunded?"—":!sold?"无销量":partial?"待补齐":(100*returned/sold).toFixed(2)+"%";
  const quantity=partial?(returned?"已确认 "+returned:"—"):!sold&&!returned?"—":String(returned);
  return {sold,known,returned,rate,quantity,refunded,partial};
}
