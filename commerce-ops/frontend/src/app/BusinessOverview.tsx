import {useEffect,useState} from "react";
import {Link} from "react-router-dom";
import {apiRequest} from "../shared/api/client";
import {schema,shift,days,summarize,fmt,partition,styleKey,colorName,type Data} from "../features/product-performance/model";
import {returnStats} from "../features/product-performance/returnStats";
import "./businessOverview.css";

type Reviews={reviews:{stars:number}[];partial:number;missing:number};
const future=<span className="bo-star" title="待接入" aria-label="待接入">*</span>;
export default function BusinessOverview({base}:{base:string}){
 const [period,setPeriod]=useState(30);
 const [attempt,retry]=useState(0);
 const [data,setData]=useState<Data|null>();
 const [ratings,setRatings]=useState<Reviews|null>();
 const end=new Intl.DateTimeFormat("sv-SE",{timeZone:"America/Santiago"}).format();
 const last=shift(end,-1),first=shift(end,-period);
 useEffect(()=>{
   const c=new AbortController(),signal=c.signal;
   apiRequest("/api/v1"+base+"/performance?date_from="+first+"&date_to="+last,{schema,signal})
    .then(r=>{if(!signal.aborted)setData(r.data)},()=>{if(!signal.aborted)setData(null)});
   return ()=>c.abort();
 },[base,first,last,attempt]);
 useEffect(()=>{
   const c=new AbortController(),signal=c.signal;
   apiRequest<{data:Reviews}>("/api/v1"+base+"/reviews",{signal})
    .then(r=>{if(!signal.aborted)setRatings(r.data)},()=>{if(!signal.aborted)setRatings(null)});
   return ()=>c.abort();
 },[base,attempt]);
 const dates=days(first,last);
 const stats=data?.listings.length?summarize(data,data.listings,dates):null;
 const returns=data&&stats?returnStats(data.rows):null;
 const empty=data===undefined?"…":"—";
 const units=dates.map(day=>data?.rows.reduce((n,r)=>n+(r.day===day?r.units:0),0)??0);
 const peak=Math.max(1,...units);
 const shops=data?[...partition(data.listings,l=>l.account)].map(([name,scope])=>({name,...summarize(data,scope,dates)})).sort((a,b)=>b.units-a.units):[];
 const styles=data?[...partition(data.rows,styleKey)].map(([key,rows])=>({key,name:colorName(rows[0]!),units:rows.reduce((n,r)=>n+r.units,0)})).filter(r=>r.units).sort((a,b)=>b.units-a.units):[];
 const score=ratings?.reviews.length?(ratings.reviews.reduce((n,r)=>n+r.stars,0)/ratings.reviews.length).toFixed(2)+" ★ · "+ratings.reviews.length+" 条":ratings===undefined?"…":"—";
 const share=(n:number)=>stats?.units?(100*n/stats.units).toFixed(1)+"%":"—";
 return <main id="main" tabIndex={-1} className="bo">
 <header><h1>商品概况</h1><div>{[7,30,90].map(n=><button key={n} aria-pressed={period===n} onClick={()=>{if(n!==period){setData(undefined);setPeriod(n)}}}>近{n}天</button>)}</div></header>
 <div className="bo-note">{first} 至 {last} · 智利时间 · CLP <span>* 待接入</span></div>
 {(data===null||ratings===null)&&<p role="alert">{data===null?"经营数据":""}{ratings===null?" 评价":""}读取失败 <button onClick={()=>retry(attempt+1)}>重试</button></p>}
 {data?.warnings.length?<details><summary>部分数据不完整 · 查看范围</summary>{data.warnings.map(w=><p key={w}>{w}</p>)}</details>:null}
 {data&&!stats&&<p>尚无可统计的刊登</p>}
 <section className="bo-kpi">{[
 ["销量",stats?fmt("units",stats.units)+" 件":empty,"performance"],
 ["销售额",stats?fmt("revenue",stats.revenue):empty,"performance"],
 ["ML 历史评价",score+(ratings?.missing||ratings?.partial?" · 部分":""),"reviews"],
 ["退货率",returns?returns.rate:empty,"performance"]
 ].map(([label,value,path])=><Link key={label} to={base+"/"+path}>{label}<strong>{value}</strong></Link>)}</section>
 <div className="bo-pair"><section><h2>每日销量 <Link to={base+"/performance"}>查看表现 →</Link></h2>
 <div className="bo-bars">{stats?units.map((n,i)=><i key={i} title={dates[i]+" · "+n+" 件"} style={{height:(n/peak*100)+"%"}}/>):empty}</div>
 <div className="bo-note">{first.slice(5)}<span>{stats?"单日最高 "+Math.max(...units)+" 件":empty}</span>{last.slice(5)}</div></section>
 <section><h2>店铺贡献<Link to={base+"/channels"}>店铺 →</Link></h2>
 {shops.length?shops.map(s=><div className="bo-line" key={s.name}><span>{s.name}</span><b>{s.units} 件</b><small>{share(s.units)}</small></div>):empty}
 </section></div>
 <section><h2>款式销量 · 前五 <Link to={base+"/performance"}>全部款式 →</Link></h2>
 {styles.length?styles.slice(0,5).map(s=><div className="bo-line" key={s.key}><span>{s.name}</span><b>{s.units} 件</b><small>{share(s.units)}</small></div>):stats?"本期无销量":empty}</section>
 <div className="bo-pair">{[
 ["销售与生命周期","performance",["累计销量","环比增长","首次上架","最近成交"]],
 ["库存健康","inventory",["在售款式","缺货款式","暂停刊登"]],
 ["售后质量","performance",[["退回件数",returns?.quantity??empty],"投诉订单","仅退款"]],
 ["ML 流量与广告","performance",[
 ["访问量",stats?fmt("visits",stats.visits):empty],["销售转化率",stats?fmt("conversion",stats.conversion):empty],["广告 CTR",stats?fmt("ctr",stats.ctr):empty],"ACOS","广告成交占比"]],
 ["盈利能力","cost",["单件利润","利润率","已结算利润"]],
 ["价格竞争力","performance",["价格变动","同类市场价格"]]
 ].map(entry=>{
 const [name,path,fields]=entry as [string,string,(string|string[])[]];
 return <section key={name}><h2>{name}<Link to={base+"/"+path}>{{inventory:"库存",cost:"采购成本",performance:"表现"}[path]} →</Link></h2>
 {fields.map(f=><div key={typeof f==="string"?f:f[0]} className="bo-line">{typeof f==="string"?f:f[0]}<b>{typeof f==="string"?future:f[1]}</b></div>)}</section>
 })}</div></main>
}
