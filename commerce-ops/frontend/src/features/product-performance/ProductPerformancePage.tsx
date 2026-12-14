import { useEffect, useState } from "react";
import { useParams } from "react-router-dom";
import { apiRequest } from "../../shared/api/client";
import { colorName, days, fmt, partition, ratio, schema, shift, shop, styleKey, summarize, titles, type Data, type Listing, type Metric } from "./model";
import "./performance.css";

const metrics:Metric[]=["revenue","units","orders","visits","conversion"];
const adMetrics:Metric[]=["impressions","clicks","ctr","spend","cpc","direct","indirect","organic"];
const platformName=(l:Listing)=>shop(l)+" · "+l.account;
function Trend({dates,values,metric}:{dates:string[];values:(number|null)[];metric:Metric}){
  const [hover,setHover]=useState<number>();
  const max=Math.max(1,...values.map(n=>n??0));
  const peak=values.indexOf(max);
  const index=hover??(peak>=0?peak:dates.length-1);
  const short=(d:string)=>d.slice(5).replace("-","/");
  return <section className="pp-trend">
    <header><strong>每日{titles[metric]}</strong><span>{hover===undefined&&peak>=0?"峰值 · ":""}{short(dates[index]!)} {fmt(metric,values[index]??null)}</span></header>
    {values.every(v=>v===null)?<p>所选日期没有完整的指标数据</p>:<>
      <div className="pp-bars" onMouseLeave={()=>setHover(undefined)}>{values.map((n,i)=>
        <button key={dates[i]} aria-label={dates[i]+" "+fmt(metric,n)} onFocus={()=>setHover(i)} onBlur={()=>setHover(undefined)} onMouseEnter={()=>setHover(i)} onClick={()=>setHover(i)}>
          <i className={n===null?"gap":i===index?"highlight":""} style={{height:n===null?4:Math.max(1,100*n/max)+"%"}}/>
        </button>)}</div>
      <div className="pp-axis">{dates.filter((_,i)=>i%Math.max(1,Math.ceil((dates.length-1)/4))===0||i===dates.length-1).map(d=><span key={d}>{short(d)}</span>)}</div>
    </>}
  </section>;
}

function Report({data,dates,productKey}:{data:Data;dates:string[];productKey:string}){
  const [account,setAccount]=useState("");
  const [family,setFamily]=useState("");
  const [metric,setMetric]=useState<Metric>("revenue");
  const [sort,setSort]=useState<Metric>("units");
  const [asc,setAsc]=useState(false);
  const [ads,setAds]=useState(false);
  const [selected,select]=useState<string[]>([]);
  const [query,setQuery]=useState("");
  const [opened,expand]=useState("");
  const stores=partition(data.listings,l=>l.account);
  const available=data.listings.filter(l=>!account||l.account===account||account==="platform:"+l.platform);
  const families=partition(available,l=>l.family||"").filter(([k])=>k);
  const rows=available.filter(l=>!family||l.family===family);
  const stats=summarize(data,rows,dates);
  const hasML=rows.some(l=>l.platform==="ml");
  const main=hasML?metrics:metrics.slice(0,3);
  const focus=hasML?metric:main.includes(metric)?metric:"revenue";
  const cols:Metric[]=ads&&hasML?["impressions","clicks","ctr","spend","direct","organic"]:hasML?["units","revenue","orders","visits","conversion"]:["units","revenue","orders"];
  const groups=partition(rows,styleKey).map(([key,list])=>({key,list,name:colorName(list[0]!),summary:summarize(data,list,dates)}));
  const leader=groups.reduce<typeof groups[number]|undefined>((best,g)=>!best||best.summary.units<g.summary.units?g:best,undefined);
  const filtered=groups.filter(g=>[g.name,...g.list.flatMap(l=>[l.sku,l.item])].some(s=>s.toLowerCase().includes(query.trim().toLowerCase())))
    .sort((a,b)=>{const x=a.summary[sort],y=b.summary[sort];return x===null?y===null?0:1:y===null?-1:(asc?1:-1)*(x-y);});
  const reset=()=>{select([]);expand("");setQuery("");setAds(false);setSort("units");setAsc(false);setMetric("revenue");};
  const changeStore=(key:string)=>{reset();setAccount(key);setFamily("");};
  const compare=(chosen:boolean)=>summarize(data,rows.filter(l=>selected.includes(styleKey(l))===chosen),dates);
  if(!stores.length)return <p className="pp-message">当前没有可查看的关联刊登。</p>;
  return <>
    <div className="pp-controls">
      <select aria-label="筛选店铺" value={account} onChange={e=>changeStore(e.target.value)}><option value="">全部渠道</option>
        {(["ml","paris"] as const).map(p=>stores.filter(([,ls])=>ls[0]?.platform===p).length>1&&<option key={p} value={"platform:"+p}>{p==="ml"?"Mercado Libre":"Paris"} · 全部店铺</option>)}
        {stores.map(([k,v])=><option key={k} value={k}>{platformName(v[0]!)}</option>)}</select>
      {account&&!account.startsWith("platform:")&&families.length>0&&<select aria-label="商品族" value={family} onChange={e=>{reset();setFamily(e.target.value);}}>
        <option value="">全部商品族</option>{families.map(([k])=><option value={k} key={k}>商品族 {k}</option>)}</select>}
      <small>{groups.length} 个款色 · {dates[0]} 至 {dates.at(-1)} · CLP</small>
    </div>
    {data.warnings.length>0&&<details className="pp-warning"><summary>部分数据不完整 · 查看范围</summary>{data.warnings.map(w=><div key={w}>{w}</div>)}</details>}
    <div className="pp-surface">
      <div className="pp-kpis">{main.map(k=><button key={k} aria-pressed={focus===k} onClick={()=>setMetric(k)}>
        <span>{k==="visits"||k==="conversion"?"ML ":""}{titles[k]}</span><b>{fmt(k,stats[k])}</b>
      </button>)}</div>
      <div className="pp-plot">
        <Trend key={focus+account+family} dates={dates} values={dates.map(d=>summarize(data,rows,[d])[focus])} metric={focus}/>
        <section className="pp-shops"><header><strong>各店销售额</strong>{account&&<button onClick={()=>changeStore("")}>全部渠道</button>}</header>
          {stores.map(([key,list])=>({key,list,s:summarize(data,list,dates)})).sort((a,b)=>(b.s.revenue??0)-(a.s.revenue??0)).map(({key,list,s},_,arr)=>{
            const sum=arr.every(x=>x.s.revenue!==null)?arr.reduce((a,x)=>a+(x.s.revenue??0),0):null;
            const share=ratio(s.revenue,sum);
            return <button key={key} className="pp-store" aria-pressed={key===account} onClick={()=>changeStore(key===account?"":key)}>
              <span>{platformName(list[0]!)}</span><b>{fmt("revenue",s.revenue)}</b>
              <i><em style={{width:(share??0)+"%"}}/></i><small>{share===null?"—":share.toFixed(1)+"%"}</small>
            </button>;
          })}
        </section>
      </div>
      {hasML&&<div className="pp-ad"><strong>ML 广告</strong>{adMetrics.slice(0,4).map(k=><button key={k} aria-pressed={focus===k} onClick={()=>setMetric(k)}>{k==="spend"?"花费":titles[k].replace("广告","")} <b>{fmt(k,stats[k])}</b></button>)}
        <details><summary>成交归因</summary><div>{adMetrics.slice(4).map(k=><span key={k}>{titles[k]} <b>{fmt(k,stats[k])}</b></span>)}</div></details>
      </div>}
    </div>
    <div className="pp-tablehead"><h2>款式表现</h2>
      {hasML&&<div>{["销售","广告"].map((name,i)=><button key={name} aria-pressed={ads===!!i} onClick={()=>{setAds(!!i);setSort(i?"clicks":"units");setAsc(false);}}>{name}</button>)}</div>}
      <input aria-label="搜索款式或刊登" type="search" placeholder="款式、SKU 或刊登编号" value={query} onChange={e=>setQuery(e.target.value)}/>
    </div>
    {leader&&stats.units>0&&groups.length>1&&!selected.length&&<div className="pp-tip"><b>{leader.name}</b> 贡献了 {ratio(leader.summary.units,stats.units)!.toFixed(1)}% 的销量。
      <button onClick={()=>select([leader.key])}>对比其余款式</button></div>}
    {!!selected.length&&<div className="pp-compare">
      <button onClick={()=>select([])}>清除对比</button>
      {[true,false].map(flag=>{const s=compare(flag);return <div key={String(flag)}><b>{flag?"已选 "+selected.length+" 款":"其余 "+(groups.length-selected.length)+" 款"}</b>
        {(hasML?["units","conversion","ctr"] as const:["units","revenue"] as const).map(k=><span key={k}>{k==="conversion"?"ML ":""}{titles[k]} <b>{fmt(k,s[k])}</b></span>)}</div>;})}
    </div>}
    <div className="pp-scroll"><table><thead><tr><th>款式 / 颜色</th>{cols.map(k=><th key={k} aria-sort={sort===k?asc?"ascending":"descending":"none"}>
      <button onClick={()=>{setAsc(sort===k&&!asc);setSort(k);}}>{["visits","conversion"].includes(k)?"ML ":""}{titles[k]}{sort===k?asc?" ↑":" ↓":""}</button></th>)}</tr></thead>
      {filtered.map(({key,list,name,summary})=>{
        const hash=list.find(l=>l.image)?.image;
        return <tbody key={key}><tr><td><div className="pp-name">
          <input type="checkbox" aria-label={"对比 "+name} checked={selected.includes(key)} onChange={e=>select(e.target.checked?[...selected,key]:selected.filter(x=>x!==key))}/>
          <button aria-expanded={opened===key} onClick={()=>expand(opened===key?"":key)}>{hash&&<img loading="lazy" alt="" src={"/api/v1/products/"+encodeURIComponent(productKey)+"/gallery/"+encodeURIComponent(hash)+"?rendition=thumbnail"}/>}{name}<span>{opened===key?"−":"＋"}</span></button></div></td>
          {cols.map(k=><td key={k}>{fmt(k,summary[k])}</td>)}</tr>
          {opened===key&&partition(list,l=>JSON.stringify([l.account,l.item])).map(([id,members])=>{
            const sub=summarize(data,members,dates);
            return <tr className="pp-item" key={id}><td><details><summary>{members[0]!.account} · {members[0]!.item}</summary>
              {members.map(l=><div key={l.sku}>{l.size} · {l.sku} · {summarize(data,[l],dates).units} 件</div>)}</details></td>
              {cols.map(k=><td key={k}>{fmt(k,sub[k])}</td>)}</tr>;
          })}</tbody>;
      })}</table>{!filtered.length&&<p className="pp-message">没有匹配的款式</p>}</div>
    <details className="pp-notes"><summary>统计口径与数据覆盖</summary>
      <p>按下单日统计商品成交额，未扣除退货、平台费用和采购成本。同一订单买多款商品时，汇总订单数去重。</p>
      {hasML&&<><p>ML 销售转化率 = ML 成交订单 ÷ 刊登访问次数。访问覆盖 {stats.coverage} / {stats.expected} 个刊登日。缺失或不能拆分时显示 —。</p>
        <p>广告点击率 = 广告点击 ÷ 广告曝光。广告归因仅统计已取得的广告记录，间接成交可来自其他商品。非广告成交不能用于推算自然点击量。</p></>}
    </details>
  </>;
}

export default function ProductPerformancePage(){
  const {productKey=""}=useParams();
  const today=new Intl.DateTimeFormat("sv-SE",{timeZone:"America/Santiago"}).format();
  const end=shift(today,-1);
  const [range,setRange]=useState([shift(end,-29),end] as const);
  const [custom,setCustom]=useState(false);
  const [retry,setRetry]=useState(0);
  const [from,to]=range;
  const url="/api/v1/products/"+encodeURIComponent(productKey)+"/performance?date_from="+from+"&date_to="+to;
  const [result,setResult]=useState<{id:string;data?:Data;error?:string}>();
  const id=url+"#"+retry;
  const valid=from&&to&&from<=to&&to<=today&&Date.parse(to)-Date.parse(from)<366*86400000;
  useEffect(()=>{
    if(!valid)return;
    const ctl=new AbortController();
    apiRequest(url,{schema,signal:ctl.signal}).then(({data})=>{if(!ctl.signal.aborted)setResult({id,data});})
      .catch(e=>{if(!ctl.signal.aborted)setResult({id,error:e.message||"读取失败"});});
    return ()=>ctl.abort();
  },[url,id,valid]);
  return <main id="main" className="pp" tabIndex={-1}>
    <div className="pp-head"><h1>商品表现</h1><div>{[7,30,90].map(n=><button key={n} aria-pressed={!custom&&from===shift(end,1-n)} onClick={()=>{setCustom(false);setRange([shift(end,1-n),end]);}}>近{n}天</button>)}
      <button aria-pressed={custom} onClick={()=>setCustom(!custom)}>自定义</button></div></div>
    {custom&&<div className="pp-dates"><input type="date" aria-label="开始日期" value={from} max={to} onChange={e=>setRange([e.target.value,to])}/> 至 <input type="date" aria-label="结束日期" value={to} max={today} onChange={e=>setRange([from,e.target.value])}/></div>}
    {!valid?<p role="alert">请选择不超过 366 天的有效日期范围。</p>:result?.id!==id?<p role="status">正在读取商品表现…</p>:result.data?<Report key={id} data={result.data} dates={days(from,to)} productKey={productKey}/>:<p role="alert">{result.error} <button onClick={()=>setRetry(retry+1)}>重试</button></p>}
  </main>;
}
