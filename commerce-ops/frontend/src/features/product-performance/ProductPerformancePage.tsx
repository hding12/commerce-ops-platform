import {useEffect,useState} from "react";
import {useParams,useSearchParams} from "react-router-dom";
import {apiRequest} from "../../shared/api/client";
import {colorName,days,fmt,itemKey,partition,ratio,schema,shift,shop,styleKey,summarize,titles,windowStart,type Data,type Listing,type Metric} from "./model";
import {VisitProgress} from "./VisitProgress";
import {Timeline} from "./Trend";
import {Insights} from "./Insights";
import {useInventoryHeroes} from "../channel-inventory/inventoryHeroes";
import {AfterSales} from "./AfterSales";
import {useLiveStatus} from "./saleStatus";
import {Status} from "./LiveStatus";
import "./performance.css";

const channel=(l:Listing)=>shop(l)+" · "+l.account;
const share=(n:number,d:number)=>d?(100*n/d).toFixed(1)+"%":"—";
const tabs=["转化趋势","款式对比","经营变化","售后"] as const;
const sales:Metric[]=["units","revenue","orders","pending","transit","delivered","cancelled"];
const adCols:Metric[]=["impressions","clicks","ctr","direct","adConversion","organic","spend"];
const mlCols:Metric[]=["units","revenue","orders","visits","conversion","ctr"];
const shopColors=["#2458c4","#078474","#c46b19","#8247ab","#b44067"];
function ShopShares({rows,data,active,total,choose}:{rows:Listing[];data:Data;active:string[];total:number|null;choose:(key:string)=>void}){
  const stores=partition(rows,l=>l.account).map(([key,list])=>({
    key,name:channel(list[0]!),stats:summarize(data,list,active),
  })).sort((a,b)=>(b.stats.revenue??-1)-(a.stats.revenue??-1)||a.key.localeCompare(b.key));
  const shares=stores.map(({key,name,stats},i)=>{
    const pct=ratio(stats.revenue,total);
    const color=shopColors[i]??`hsl(${i*137.5} 55% 40%)`;
    const offset=ratio(stores.slice(0,i).reduce((n,s)=>n+(s.stats.revenue??0),0),total)??0;
    const slice=`${color} ${offset}% ${offset+(pct??0)}%`;
    return {key,name,stats,pct,color,slice};
  });
  return <div className="pp-shops">
    {total!==null&&total>0?<div className="pp-pie" aria-hidden="true" style={{background:`conic-gradient(${shares.map(s=>s.slice).join(",")})`}}/>:
      <span className="pp-no-share">{total===null?"销售金额不完整":"本期暂无销售额"}</span>}
    <div className="pp-shop-list">
      {shares.map(({key,name,color,pct,stats})=><button key={key} onClick={()=>choose(key)}>
        <i style={{background:color}}/><span>{name}<small>{stats.units} 件 · {stats.orders} 单</small></span>
        <b>{pct===null?"—":pct.toFixed(1)+"%"}</b><strong>{fmt("revenue",stats.revenue)}</strong>
      </button>)}
    </div>
  </div>;
}

function Report({data,dates,productKey,page,setPage}:{data:Data;dates:string[];productKey:string;page:number;setPage:(n:number)=>void}){
  const [params]=useSearchParams();
  const [account,setAccount]=useState(()=>data.listings.find(l=>l.account===params.get("store"))?.account??"");
  const [family,setFamily]=useState("");
  const [sort,setSort]=useState<Metric>("units");
  const [asc,setAsc]=useState(false);
  const [ads,setAds]=useState(false);
  const [selected,select]=useState<string[]>([]);
  const [reload,refresh]=useState(0);
  const live=useLiveStatus(productKey,data.listings,reload);
  const [query,setQuery]=useState("");
  const [opened,expand]=useState("");
  const [common,align]=useState(false);
  const [exclude,omit]=useState(false);
  const [focus,drill]=useState("");
  const stores=partition(data.listings,l=>l.account);
  const available=data.listings.filter(l=>!account||l.account===account||account==="platform:"+l.platform);
  const families=partition(available,l=>l.family||"").filter(([k])=>k);
  const pool=available.filter(l=>!family||l.family===family);
  const joint=windowStart(pool,true);
  const active=common&&joint?dates.filter(d=>d>=joint):dates;
  const groups=partition(pool,styleKey).map(([key,list])=>({key,list,name:colorName(list[0]!),summary:summarize(data,list,active)}));
  const leader=groups.reduce<typeof groups[number]|undefined>((best,g)=>!best||best.summary.units<g.summary.units?g:best,undefined);
  const root=pool.filter(l=>!exclude||styleKey(l)!==leader?.key);
  const rows=root.filter(l=>page===1||!focus||focus===itemKey(l)||focus===styleKey(l)||focus==="selection"&&selected.includes(styleKey(l)));
  const all=summarize(data,pool,active);
  const images=useInventoryHeroes(productKey,0);
  function renderHero(list:Listing[]){
    const hash=list.map(l=>images?.get(JSON.stringify([l.account,l.item,l.variant_id]))).find(Boolean)
      ??list.map(l=>images?.get(JSON.stringify([l.sku,l.variant_id]))).find(Boolean)
      ??list.map(l=>images?.get(JSON.stringify([null,l.variant_id]))).find(Boolean);
    return hash&&<img loading="lazy" alt="" src={"/api/v1/products/"+encodeURIComponent(productKey)+"/gallery/"+encodeURIComponent(hash)+"?rendition=thumbnail"}/>;
  }
  const stats=summarize(data,rows,active);
  const baseUnits=exclude?all.units-(leader?.summary.units??0):all.units;
  const ml=rows.some(l=>l.platform==="ml"),hasML=pool.some(l=>l.platform==="ml");
  const cols=ads&&hasML?adCols:hasML?mlCols:sales;
  const filtered=groups.filter(g=>[g.name,...g.list.flatMap(l=>[l.sku,l.item])].some(s=>s.toLowerCase().includes(query.trim().toLowerCase())))
    .sort((a,b)=>{const x=a.summary[sort],y=b.summary[sort];return x===null?y===null?0:1:y===null?-1:(asc?1:-1)*(x-y);});
  const reset=()=>{select([]);expand("");setQuery("");setAds(false);setSort("units");setAsc(false);omit(false);drill("");align(false);};
  const changeStore=(key:string)=>{reset();setAccount(key);setFamily("");};
  const view=(key:string)=>{drill(key);setPage(0);window.scrollTo({top:0,behavior:"instant"});};
  const compared=[root.filter(l=>selected.includes(styleKey(l))),root.filter(l=>!selected.includes(styleKey(l)))];
  const top=leader&&(leader.summary.units>0||exclude)&&groups.length>1;
  const main:Metric[]=page===2&&ml?["contribution","price","empty","ticket"]:ml?["revenue","units","orders","ctr","conversion"]:["revenue","units","orders","ticket","cancelled"];
  if(!stores.length)return <p className="pp-message">当前没有可查看的关联刊登。</p>;
  return <>
    <div className="pp-scope">
      <select aria-label="筛选店铺" value={account} onChange={e=>changeStore(e.target.value)}><option value="">全部渠道</option>
        {(["ml","paris"] as const).map(p=>stores.filter(([,ls])=>ls[0]?.platform===p).length>1&&<option key={p} value={"platform:"+p}>{p==="ml"?"Mercado Libre":"Paris"} · 全部店铺</option>)}
        {stores.map(([k,v])=><option key={k} value={k}>{channel(v[0]!)}</option>)}
      </select>
      {families.length>0&&<select aria-label="商品族" value={family} onChange={e=>{reset();setFamily(e.target.value);}}>
        <option value="">全部商品族</option>{families.map(([k])=><option value={k} key={k}>商品族 {k}</option>)}</select>}
      <span>{new Set(rows.map(styleKey)).size} 款 · {new Set(rows.map(itemKey)).size} 条刊登</span>
      <label title={joint?"从 "+joint+" 开始，缺少渠道时间时采用本地关联日":"缺少刊登日期"}><input type="checkbox" checked={common} disabled={!joint} onChange={()=>{align(!common);omit(false);drill("");}}/>共同在售期</label>
      {top&&<label title={leader!.name}><input type="checkbox" checked={exclude} onChange={()=>{omit(!exclude);drill("");}}/>剔除销量第一款</label>}
      {page!==1&&focus&&<button className="pp-link" onClick={()=>drill("")}>{focus==="selection"?"已选款式":rows[0]&&(focus===itemKey(rows[0])?rows[0].item:colorName(rows[0]))} ×</button>}
      <span className="pp-period">{active[0]} — {active.at(-1)} · CLP</span>
    </div>
    {common&&pool.some(l=>!l.started)&&<p className="pp-warning">部分刊登没有渠道上架日期，共同起点采用本地关联日估算。</p>}
    {!!data.warnings.length&&<details className="pp-warning"><summary>部分数据不完整 · 查看范围</summary>{data.warnings.map(w=><div key={w}>{w}</div>)}</details>}
    {!active.length?<p role="status">所选日期不含共同在售时间，请调整范围。</p>:<>
    {page===3?<AfterSales renderHero={renderHero} data={data} scope={rows} days={active} expanded open={()=>setPage(3)}/>:<>
    <div className="pp-numbers">{main.map(k=><div key={k}><span>{k==="ctr"?"ML 广告点击率":k==="conversion"?(stats.trafficCount<stats.mlCount?"ML 样本销售转化率":"ML 销售转化率"):titles[k]}</span>
      <b>{fmt(k,stats[k])}</b></div>)}</div>
    <AfterSales renderHero={renderHero} data={data} scope={rows} days={active} expanded={false} open={()=>{if(page===1)drill("");setPage(3);window.scrollTo({top:0,behavior:"instant"});}}/>
    {ml&&page!==2&&<p className="pp-tip">ML 访问覆盖 {stats.trafficCount} / {stats.mlCount} 条刊登{stats.visits!==null&&stats.visits>0&&stats.mlOrders!==null?` · ${stats.mlOrders} 单 ÷ ${fmt("visits",stats.visits)} 次访问 = ${fmt("conversion",stats.conversion)}`:stats.visits===0?" · 无访问，无法计算转化率":stats.visits===null?" · 暂无完整访问记录或无法按规格拆分":" · 订单覆盖不完整"}{stats.trafficCount<stats.mlCount&&"。仅统计访问记录完整的刊登，销售总计保留全部成交。"}</p>}
    {rows.some(l=>l.platform==="paris")&&page!==2&&<p className="pp-tip">Paris 尚未接入访问量，仅展示成交和履约数据。</p>}
    {exclude&&<p className="pp-tip">已剔除 {leader?.name} · 销量 {all.units} → {stats.units} 件{ml&&" · ML 销售转化率 "+fmt("conversion",all.conversion)+" → "+fmt("conversion",stats.conversion)}</p>}
    {page===2&&!ml&&<p className="pp-tip">Paris 按订单核对成交和履约，当前没有曝光、点击和结算贡献数据。</p>}
    {page===2&&ml&&<p className="pp-tip">ML 已核算 {stats.settled} 笔单商品订单，仅含已释放且成本和流水完整的贡献。价格与零库存按 {stats.stocked} 个有库存快照的刊登日观察。</p>}
    {page!==1&&<Timeline key={account+family+focus+common+exclude+page+active[0]+active.length} data={data} rows={rows} dates={active} stats={stats} insights={page===2}/>}
    {page===2&&<Insights data={data} scope={rows} dates={active}/>}
    {page===0&&<section className="pp-breakdown"><div className="pp-section-title"><h2>店铺贡献</h2>{account&&<button className="pp-link" onClick={()=>changeStore("")}>全部渠道</button>}</div>
      <ShopShares rows={rows} data={data} active={active} total={stats.revenue} choose={changeStore}/></section>}
    {page!==2&&(!focus||page===1)&&<section className="pp-styles">
    <div className="pp-section-title"><h2>款式表现</h2><button className="pp-link" onClick={()=>refresh(n=>n+1)}>↻ 刷新状态</button>
      {hasML&&<div className="pp-seg">{["销售","广告"].map((name,i)=><button key={name} aria-pressed={ads===!!i} onClick={()=>{setAds(!!i);setSort(i?"clicks":"units");setAsc(false);}}>{name}</button>)}</div>}
      <input aria-label="搜索款式或刊登" type="search" placeholder="搜索款式、SKU 或刊登" value={query} onChange={e=>setQuery(e.target.value)}/>
    </div>
    {top&&!exclude&&!selected.length&&<div className="pp-tip"><b>{leader!.name}</b> 贡献了 {share(leader!.summary.units,all.units)} 的销量。 <button className="pp-link" onClick={()=>select([leader!.key])}>对比其余款式</button></div>}
    {!!selected.length&&<div className="pp-compare">
      <button className="pp-link" onClick={()=>select([])}>清除对比</button>
      {compared.map((ls,i)=>{const s=summarize(data,ls,active);return ls.length?<div key={i}><b>{i?"其余 ":"已选 "}{new Set(ls.map(styleKey)).size} 款</b>
        {(hasML?["units","conversion","ctr","adConversion"] as const:["units","revenue"] as const).map(k=><span key={k}>{k!=="units"&&k!=="revenue"?"ML ":""}{titles[k]} <b>{fmt(k,s[k])}</b></span>)}{!i&&<button className="pp-link" onClick={()=>view("selection")}>看趋势 ↗</button>}</div>:null;})}
    </div>}
    <div className="pp-scroll"><table><thead><tr><th>款式 / 颜色</th><th className="pp-sale-title">当前状态</th><th>销量占比</th>{cols.map(k=><th key={k} aria-sort={sort===k?asc?"ascending":"descending":"none"}>
      <button onClick={()=>{setAsc(sort===k&&!asc);setSort(k);}}>{["visits","conversion","ctr"].includes(k)?"ML ":""}{titles[k]}{sort===k?asc?" ↑":" ↓":""}</button></th>)}<th>趋势</th></tr></thead>
      {filtered.filter(g=>!exclude||g.key!==leader?.key).map(({key,list,name,summary})=>{
        return <tbody key={key}><tr><td><div className="pp-name">
          <input type="checkbox" aria-label={"对比 "+name} checked={selected.includes(key)} onChange={e=>{select(e.target.checked?[...selected,key]:selected.filter(x=>x!==key));drill("");}}/>
          <button aria-expanded={opened===key} onClick={()=>expand(opened===key?"":key)}>{renderHero(list)}{name}<span>{opened===key?"−":"＋"}</span></button></div></td>
          <td><Status live={live} list={list} expand={()=>expand(opened===key?"":key)}/></td>
          <td><div className="pp-share">{share(summary.units,baseUnits)}<i style={{width:share(summary.units,baseUnits)}}/></div></td>{cols.map(k=><td key={k}>{fmt(k,summary[k])}</td>)}<td><button className="pp-link" onClick={()=>view(key)}>查看 ↗</button></td></tr>
          {opened===key&&partition(list,itemKey).map(([id,members])=>{
            const sub=summarize(data,members,active);
            return <tr className="pp-item" key={id}><td><details><summary>{members[0]!.account} · {members[0]!.item}</summary>
              {members.map(l=><div key={l.sku}>{l.size} · {l.sku} · 售出 {summarize(data,[l],active).units} 件 <Status live={live} list={[l]}/></div>)}</details></td>
              <td><Status live={live} list={members}/></td><td>{share(sub.units,baseUnits)}</td>{cols.map(k=><td key={k}>{fmt(k,sub[k])}</td>)}<td><button className="pp-link" onClick={()=>view(id)}>查看 ↗</button></td></tr>;
          })}</tbody>;
      })}</table>{!filtered.length&&<p className="pp-message">没有匹配的款式</p>}</div>
    </section>}
    </>}
    <details className="pp-notes"><summary>统计口径与数据覆盖</summary>
      <p>销售按智利下单日，未扣退货、费用及成本。订单跨款式去重。共同在售期从最晚的上架日开始，不代表每天都有货。</p>
      {rows.some(l=>l.platform==="paris"&&!l.since)&&<p>Paris 未记录最早覆盖日期，历史销量按本地已同步的订单统计。</p>}
      <p>比率用百分点表示差值，例如从 2% 到 3.62% 上升 1.62 个百分点。数量和金额按上期计算增幅，上期为零时显示实际变化量。</p>
      {ml&&<><p>ML 销售转化率 = 与访问统计窗口一致的成交订单 ÷ 刊登访问次数。访问覆盖 {stats.coverage} / {stats.expected} 个刊登日。缺失或不能拆分时显示 —。</p>
        <p>广告数据覆盖 {stats.adCoverage} / {stats.expected} 个刊登日，仅统计已采集记录。点击率 = 点击 ÷ 曝光。直接成交率 = 广告直接成交笔数 ÷ 点击。间接成交来自其他商品，非广告成交不等同于自然点击。</p>
        <p>经营变化中的刊登均价、零库存仅代表取样时点，不推断断货时长。订单贡献为已核实净到账减历史成本，未分摊公共费用。</p></>}
    </details>
    </>}
  </>;
}

// Queue status may change while a multi-year report is loading.
function listingSnapshot(list:Listing[]){
  return JSON.stringify(list,(key,value)=>key.startsWith("visit_")?undefined:value);
}
async function load(product:string,from:string,to:string,insights:boolean,signal:AbortSignal){
  let result:Data|undefined;
  for(let start=from;start<=to;start=shift(start,366)){
    const end=shift(start,365)<to?shift(start,365):to;
    const url="/api/v1/products/"+encodeURIComponent(product)+"/performance?date_from="+start+"&date_to="+end+(insights?"&insights=true":"");
    const {data}=await apiRequest(url,{schema,signal});
    if(!result)result=data;
    else{
      if(listingSnapshot(result.listings)!==listingSnapshot(data.listings))throw Error("刊登范围发生变化，请刷新核对。");
      for(const r of data.rows)result.rows.push(r);
      for(const r of data.traffic)result.traffic.push(r);
      for(const r of data.ads)result.ads.push(r);
      for(const r of data.samples??[])(result.samples??=[]).push(r);
      result.warnings=[...new Set([...result.warnings,...data.warnings])];
    }
  }
  return result!;
}
export default function ProductPerformancePage(){
  const {productKey=""}=useParams();
  const today=new Intl.DateTimeFormat("sv-SE",{timeZone:"America/Santiago"}).format();
  const end=shift(today,-1);
  const [params]=useSearchParams();
  const [range,setRange]=useState<[string,string]>([shift(end,params.get("days")==="7"?-6:-29),end]);
  const [custom,setCustom]=useState(false);
  const [lifetime,setLifetime]=useState(false);
  const [retry,setRetry]=useState(0);
  const [page,setPage]=useState(params.get("tab")==="after"?3:0);
  const [from,to]=range;
  const [result,setResult]=useState<{id:string;range:[string,string];data?:Data;error?:string;insights:boolean}>();
  const id=JSON.stringify([productKey,from,to,retry]);
  const valid=!!from&&!!to&&from<=to&&to<=today&&from>="2000-01-01"&&(lifetime||Date.parse(to)-Date.parse(from)<366*86400000);
  const current=result?.id===id?result:undefined;
  const insights=page===2||!!current?.insights;
  useEffect(()=>{
    if(!valid)return;
    const ctl=new AbortController();
    load(productKey,from,to,insights,ctl.signal).then(data=>{if(!ctl.signal.aborted)setResult({id,data,insights,range:[from,to]});})
      .catch(e=>{if(!ctl.signal.aborted)setResult({id,range:[from,to],error:e.message||"读取失败",insights});});
    return ()=>ctl.abort();
  },[productKey,from,to,id,valid,insights]);
  const earliest=windowStart(current?.data?.listings??[],false);
  return <main id="main" className="pp" tabIndex={-1}>
    <div className="pp-head"><h1>商品表现</h1><nav>{tabs.map((s,i)=><button aria-pressed={page===i} key={s} onClick={()=>setPage(i)}>{s}</button>)}</nav>
      <div className="pp-seg">{[7,30,90].map(n=><button key={n} aria-pressed={!custom&&!lifetime&&from===shift(end,1-n)&&to===end} onClick={()=>{setLifetime(false);setCustom(false);setRange([shift(end,1-n),end]);}}>近{n}天</button>)}
      <button disabled={!earliest||earliest>end} aria-pressed={lifetime} onClick={()=>{if(earliest){setLifetime(true);setCustom(false);setRange([earliest,end]);}}}>上架以来</button>
      <button aria-pressed={custom} onClick={()=>{setLifetime(false);setCustom(!custom);}}>自定义</button></div>
      <button className="pp-refresh" aria-label="刷新本地数据" onClick={()=>setRetry(retry+1)}>↻</button>
    </div>
    {custom&&<div className="pp-dates"><input type="date" aria-label="开始日期" value={from} max={to} onChange={e=>setRange([e.target.value,to])}/> 至 <input type="date" aria-label="结束日期" value={to} max={today} onChange={e=>setRange([from,e.target.value])}/></div>}
    {lifetime&&current?.data?.listings.some(l=>!l.started)&&<p className="pp-warning">缺少渠道上架时间的刊登采用本地关联日期，早期记录可能不全。</p>}
    {valid&&result?.data&&<VisitProgress key={productKey} productKey={productKey} today={today} listings={result.data.listings} onRefresh={()=>setRetry(n=>n+1)}/>}
    {result?.data&&<div hidden={!valid||!current||page===2&&!result.insights}><Report key={productKey} data={result.data} dates={days(...result.range)} productKey={productKey} page={page} setPage={setPage}/></div>}
    {!valid?<p role="alert">请选择不超过 366 天的有效日期范围。</p>:!current?<p role="status">正在读取商品表现…</p>:current.error?<p role="alert">{current.error} <button onClick={()=>setRetry(retry+1)}>重试</button></p>:null}
    {page===2&&current&&!current.insights&&<p role="status">正在核对已结算订单与变更记录…</p>}
  </main>;
}
