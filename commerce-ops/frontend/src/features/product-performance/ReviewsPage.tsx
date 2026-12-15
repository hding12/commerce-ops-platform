import {useEffect,useState} from "react";
import {useParams} from "react-router-dom";
import {apiRequest} from "../../shared/api/client";
import "./reviews.css";

type Target={account:string;item:string};
type Review={id:string;stars:number;date:string;title:string;content:string;catalog:boolean};
type Page={reviews:Review[];next_offset:number|null;incomplete:boolean;catalog:boolean};
const colors=["#12665b","#53a495","#e3b656","#dc8142","#bb4845"];
const dateFormat=new Intl.DateTimeFormat("sv-SE",{timeZone:"America/Santiago"});
export default function ReviewsPage(){
  const {productKey=""}=useParams();
  return <Reviews key={productKey} product={productKey}/>;
}

function Reviews({product}:{product:string}){
  const [list,show]=useState<Review[]>([]);
  const [status,report]=useState("正在读取刊登…");
  const [filter,choose]=useState(0);
  const [reload,refresh]=useState(0);
  const [busy,setBusy]=useState(true);
  useEffect(()=>{
    const controller=new AbortController(),signal=controller.signal;
    const url="/api/v1/products/"+encodeURIComponent(product)+"/reviews";
    const found=new Map<string,Review>();
    async function collect(){
      setBusy(true);show([]);report("正在读取刊登…");
      const {data:{targets}}=await apiRequest<{data:{targets:Target[]}}>(url,{signal});
      let done=0,partial=0;
      const queue=[...targets];
      async function worker(){
        while(queue.length&&!signal.aborted){
          const target=queue.shift()!;
          let offset:number|null=0,missing=false;
          try{
            while(offset!==null&&!signal.aborted){
              const params=new URLSearchParams({...target,offset:String(offset)});
              const page:Page=(await apiRequest<{data:Page}>(url+"?"+params,{signal})).data;
              if(signal.aborted)return;
              for(const r of page.reviews)found.set(r.id,{...r,catalog:page.catalog});
              missing ||= page.incomplete;
              if(page.next_offset!==null&&page.next_offset<=offset)throw Error();
              offset=page.next_offset;
              show([...found.values()].sort((a,b)=>Date.parse(b.date)-Date.parse(a.date)));
            }
          }catch{missing=true;}
          if(signal.aborted)return;
          if(missing)partial++;
          report("已核对 "+(++done)+" / "+targets.length+" 条刊登");
        }
      }
      await Promise.all([worker(),worker()]);
      if(!signal.aborted)report(!targets.length?"未关联 ML 刊登":partial?partial+" 条刊登未能完整读取，仅统计已获取的公开评价":"已核对 "+done+" 条刊登");
    }
    void collect().catch(()=>{if(!signal.aborted)report("读取失败，请重新采集");})
      .finally(()=>{if(!signal.aborted)setBusy(false);});
    return ()=>controller.abort();
  },[product,reload]);
  const n=list.length;
  let end=0;
  const levels=colors.map((color,i)=>{
    const star=5-i,count=list.filter(r=>r.stars===star).length;
    const start=end;
    end+=n?count/n*100:0;
    return {star,count,color,segment:color+" "+start+"% "+end+"%"};
  });
  const shown=list.filter(r=>!filter||r.stars===filter);
  return <section className="reviews">
    <header><h2>商品评价</h2><button disabled={busy} onClick={()=>refresh(reload+1)}>重新采集</button></header>
    <p role="status">Mercado Libre · {status}　 Paris 暂未接入</p>
    <div className="rv-summary">
      <div className="rv-ring" style={{background:n?"conic-gradient("+levels.map(l=>l.segment).join(",")+")":"#edf1f1"}}>
        <div><strong>{n?(list.reduce((s,r)=>s+r.stars,0)/n).toFixed(2):"—"}</strong>平均星级</div>
      </div>
      <div>{levels.map(({star,color,count})=><button key={star} aria-pressed={filter===star}
        onClick={()=>choose(filter===star?0:star)}><i style={{background:color}}/>{star} 星 <b>{count} 条</b>
        <span>{n?(100*count/n).toFixed(1)+"%":"—"}</span></button>)}</div>
    </div>
    <header><h3>{filter?filter+" 星":"全部评价"} · {shown.length}</h3>{filter>0&&<button onClick={()=>choose(0)}>查看全部</button>}</header>
    {!shown.length&&!busy&&<p>当前范围未读取到评价</p>}
    {shown.map(r=><article key={r.id}><time dateTime={r.date}>{dateFormat.format(new Date(r.date))}</time>
      <span aria-label={r.stars+" 星"}>{"★".repeat(r.stars)}{"☆".repeat(5-r.stars)}</span>
      <div>{r.catalog&&<small>目录共享评价</small>}<b>{r.title}</b>{r.content||(!r.title&&"仅评分")}</div></article>)}
  </section>;
}
