import type {Data} from "./model";
export function returnStats(rows:Data["rows"]){
  let sold=0,known=0,returned=0;
  for(const row of rows){
    sold+=row.units;
    if(row.returned==null||!row.units)continue;
    known+=row.units;
    returned+=row.returned;
  }
  const rate=!sold?"无销量":known!==sold?"待补齐":(100*returned/sold).toFixed(2)+"%";
  const quantity=!sold?"—":known===0?"待同步":known===sold?String(returned):"已确认 "+returned;
  return {sold,known,returned,rate,quantity};
}
