import {useState} from "react";
import {z} from "zod";
import {secureMutationKey} from "../../shared/api/secureMutationKey";
import {apiRequest} from "../../shared/api/client";
import {itemKey,type Listing} from "./model";

const response=z.object({data:z.object({queued:z.number().int().nonnegative()})});
const failures:Record<string,string>={
  auth:"渠道授权异常",rate_limit:"渠道限流",not_found:"渠道未找到刊登",
  window:"访问统计窗口未通过核对",upstream:"未取得有效响应",
};
const localTime=(iso:string)=>new Date(iso).toLocaleString("zh-CN",{
  timeZone:"America/Santiago",month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit",hour12:false,
});

export function VisitProgress({listings,productKey,today,onRefresh}:{
  listings:Listing[];productKey:string;today:string;onRefresh:()=>void;
}){
  const [busy,setBusy]=useState(false);
  const [message,setMessage]=useState("");
  const items=[...new Map(listings.filter(l=>l.platform==="ml").map(l=>[itemKey(l),l])).values()];
  if(!items.length)return null;
  const ready=items.filter(l=>l.visit_until===today).length;
  const queued=items.filter(l=>l.visit_queued).length;
  const last=items.flatMap(l=>l.visit_success?[l.visit_success]:[]).sort().at(-1);
  const failed=items.filter(l=>l.visit_failure);
  const admin=document.querySelector<HTMLMetaElement>('meta[name="app-role"]')?.content.toUpperCase()==="ADMIN";
  async function enqueue(){
    setBusy(true);
    setMessage("");
    try{
      const {data}=await apiRequest("/api/v1/products/"+encodeURIComponent(productKey)+"/performance/visits",{method:"POST",body:{},idempotencyKey:secureMutationKey(),schema:response});
      setMessage(data.queued?`已加入 ${data.queued} 条，后台采集中。刷新查看进度。`:"暂无新增任务，已更新或已排队。");
      onRefresh();
    }catch{
      setMessage("未确认补采结果，请刷新查看队列。");
    }finally{setBusy(false);}
  }
  return <section className="pp-visit-progress" aria-label="本商品 ML 访问采集">
    <strong>ML 访问已同步至昨日 {ready}/{items.length}</strong>
    <progress aria-label="已同步刊登" value={ready} max={items.length}/>
    {last&&<span>最近成功 {localTime(last)}（智利）</span>}
    {queued>0&&<span>已排队 {queued} 条</span>}
    {admin&&ready+queued<items.length&&<button className="pp-link" disabled={busy} onClick={enqueue}>{busy?"排队中…":"补采本商品"}</button>}
    {failed.length>0&&<details><summary>{failed.length} 条采集异常</summary>
      {failed.map(l=><div key={itemKey(l)}>{l.account} · {l.item} · {failures[l.visit_failure!]??"尚未核实"} {l.visit_retry&&" · "+localTime(l.visit_retry)+" 后重试"}</div>)}
    </details>}
    <span role="status">{message}</span>
  </section>;
}
