import {useEffect,useState} from "react";
import {useParams} from "react-router-dom";
import {apiRequest} from "../../shared/api/client";
import "./reviews.css";


type Review={id:string;stars:number;date:string;title:string;content:string;catalog:boolean};
type Rating={levels:number[];count:number;stars:number};
type Snapshot={rating?:Rating|null;reviews:Review[];total:number;missing:number;partial:number;oldest:string|null};
const colors=["#12665b","#53a495","#e3b656","#dc8142","#bb4845"];
const dateFormat=new Intl.DateTimeFormat("sv-SE",{timeZone:"America/Santiago"});
export default function ReviewsPage(){
  const {productKey=""}=useParams();
  return <Reviews key={productKey} product={productKey}/>;
}

function Reviews({product}:{product:string}){
  const [rating,setRating]=useState<Rating|null>(null);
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
      setRating(data.rating??null);
      show(data.reviews.sort((a,b)=>Date.parse(b.date)-Date.parse(a.date)));
      report(!data.total?"未关联 ML 刊登":[
        "已同步 "+(data.total-data.missing)+" / "+data.total+" 条刊登",
        data.partial&&!data.rating?"仅按可见明细统计，评分汇总不完整":"",
        data.oldest?"最早快照 "+dateFormat.format(new Date(data.oldest)):"等待后台同步"
      ].filter(Boolean).join(" · "));
    }
    void collect().catch(()=>{if(!signal.aborted)report("读取失败，请刷新");})
      .finally(()=>{if(!signal.aborted)setBusy(false);});
    return ()=>controller.abort();
  },[product,reload]);
  const n=rating?.count??list.length;
  const counts=rating?.levels??[1,2,3,4,5].map(star=>list.filter(r=>r.stars===star).length);
  const average=rating?.stars??(list.reduce((s,r)=>s+r.stars,0)/n);

  const levels=colors.map((color,i)=>{
    const star=5-i,count=counts[star-1]??0;
    const start=n?counts.slice(star).reduce((sum,value)=>sum+value,0)/n*100:0;
    const end=start+(n?count/n*100:0);
    return {star,count,color,segment:color+" "+start+"% "+end+"%"};
  });
  const shown=list.filter(r=>!filter||r.stars===filter);
  return <section className="reviews">
    <header><h2>商品评价</h2><button disabled={busy} onClick={()=>refresh(reload+1)}>刷新</button></header>
    <p role="status">Mercado Libre · {status} · Paris 暂未接入</p>
    <div className="rv-summary">
      <div className="rv-ring" style={{background:n?"conic-gradient("+levels.map(l=>l.segment).join(",")+")":"#edf1f1"}}>
        <div><strong>{n?average.toFixed(2):"—"}</strong>{rating?"官方评分":"明细均分"} · {n} 条</div>
      </div>
      <div>{levels.map(({star,color,count})=><button key={star} aria-pressed={filter===star}
        onClick={()=>choose(filter===star?0:star)}><i style={{background:color}}/>{star} 星 <b>{count} 条</b>
        <span>{n?(100*count/n).toFixed(1)+"%":"—"}</span></button>)}</div>
    </div>
    <header><h3>{filter?filter+" 星明细":"评价明细"} · {shown.length}</h3>{filter>0&&<button onClick={()=>choose(0)}>查看全部</button>}</header>
    {rating && n>list.length&&<p>ML 共计 {n} 条评分，可查看 {list.length} 条明细。</p>}
    {!shown.length&&!busy&&<p>{filter&&counts[filter-1]?"该星级有评分，暂无可查看的明细":"当前范围暂无评价明细"}</p>}
    {shown.map(r=><article key={r.id}><time dateTime={r.date}>{dateFormat.format(new Date(r.date))}</time>
      <span aria-label={r.stars+" 星"}>{"★".repeat(r.stars)}{"☆".repeat(5-r.stars)}</span>
      <div>{r.catalog&&<small>目录共享评价</small>}<b>{r.title}</b>{r.content||(!r.title&&"仅评分")}</div></article>)}
  </section>;
}
