import {fmt,itemKey,partition,shift,summarize,titles,type Data,type Listing,type Metric} from "./model";
import {Delta} from "./Trend";
const short=(d:string)=>d.slice(5).replace("-","/");

export function Insights({data,scope,dates}:{data:Data;scope:Listing[];dates:string[]}){
  const keys=new Map(scope.map(l=>[itemKey(l),l]));
  const samples=(data.samples??[]).filter(r=>keys.has(itemKey(r))&&dates.includes(r.day));
  const changes:{day:string;account:string;item:string;label:string;detail:string}[]=[];
  for(const r of data.updates??[]){
    if(keys.has(itemKey(r))&&dates.includes(r.day))changes.push({...r,label:"主图已更新",detail:r.version});
  }
  for(const [,list] of partition(samples,itemKey)){
    list.sort((a,b)=>a.day.localeCompare(b.day));
    list.forEach((r,i)=>{
      const prev=list[i-1];
      if(!prev||shift(prev.day,1)!==r.day)return;
      if(r.price!==prev.price&&r.price!==null&&prev.price!==null)changes.push({...r,label:"价格变化",detail:fmt("price",prev.price)+" → "+fmt("price",r.price)});
      if(r.stock!==null&&prev.stock!==null&&((r.stock===0)!==(prev.stock===0)))changes.push({...r,label:r.stock===0?"库存归零":"恢复有货",detail:prev.stock+" → "+r.stock});
    });
  }
  changes.sort((a,b)=>b.day.localeCompare(a.day));
  return <section className="pp-events">
    <h2>变更前后 7 天</h2>
    <p>仅比较同一刊登，剔除变更当天。同期价格、库存、流量也会影响结果。</p>
    {!changes.length&&<p>所选期间没有已核验的主图变更，或没有连续的价格、库存变化记录。</p>}
    {changes.map((r,index)=>{
      const key=itemKey(r),members=data.listings.filter(l=>itemKey(l)===key);
      const before=dates.filter(d=>d>=shift(r.day,-7)&&d<r.day);
      const after=dates.filter(d=>d<=shift(r.day,7)&&d>r.day);
      const metrics:Metric[]=members[0]!.platform==="ml"?["ctr","adConversion","conversion","units","revenue"]:["units","revenue"];
      const complete=before.length===7&&after.length===7&&members.every(l=>!l.since||l.since<=before[0]!);
      const prior=summarize(data,members,before),next=summarize(data,members,after);
      return <details key={index}><summary>{short(r.day)} · {r.label} · {r.account} / {r.item} <span>{r.detail}</span></summary>
        {complete?<div className="pp-scroll"><table><thead><tr><th>指标</th><th>变更前</th><th>变更后</th><th>变化</th></tr></thead><tbody>
          {metrics.map(k=><tr key={k}><td>{titles[k]}</td><td>{fmt(k,prior[k])}</td><td>{fmt(k,next[k])}</td><td><Delta metric={k} now={next[k]} before={prior[k]}/></td></tr>)}
        </tbody></table></div>:<p>变更前后各需 7 个完整日期，请扩大范围或稍后再看。</p>}</details>;
    })}
  </section>;
}
