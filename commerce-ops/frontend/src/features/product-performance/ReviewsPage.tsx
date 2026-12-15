import {useEffect,useState} from "react";
import {useParams} from "react-router-dom";
import {apiRequest} from "../../shared/api/client";
import "./reviews.css";


type Review={id:string;stars:number;date:string;title:string;content:string;catalog:boolean};
type Snapshot={reviews:Review[];total:number;missing:number;partial:number;oldest:string|null};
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
    async function collect(){
      setBusy(true);report("正在读取本地评价…");
      const {data}=await apiRequest<{data:Snapshot}>(url,{signal});
      if(signal.aborted)return;
      show(data.reviews.sort((a,b)=>Date.parse(b.date)-Date.parse(a.date)));
      report(!data.total?"未关联 ML 刊登":[
        "已同步 "+(data.total-data.missing)+" / "+data.total+" 条刊登",
        data.partial?data.partial+" 条数据不完整或更新失败":"",
        data.oldest?"最早快照 "+dateFormat.format(new Date(data.oldest)):"等待后台同步"
      ].filter(Boolean).join(" · "));
    }
    void collect().catch(()=>{if(!signal.aborted)report("读取失败，请刷新");})
      .finally(()=>{if(!signal.aborted)setBusy(false);});
    return ()=>controller.abort();
  },[product,reload]);
  const n=list.length;

  const levels=colors.map((color,i)=>{
    const star=5-i,count=list.filter(r=>r.stars===star).length;
    const start=n?list.filter(r=>r.stars>star).length/n*100:0;
    const end=start+(n?count/n*100:0);
    return {star,count,color,segment:color+" "+start+"% "+end+"%"};
  });
  const shown=list.filter(r=>!filter||r.stars===filter);
  return <section className="reviews">
    <header><h2>商品评价</h2><button disabled={busy} onClick={()=>refresh(reload+1)}>刷新</button></header>
    <p role="status">Mercado Libre · {status} · Paris 暂未接入</p>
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
