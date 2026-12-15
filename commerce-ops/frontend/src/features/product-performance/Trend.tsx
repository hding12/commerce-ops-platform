import {useMemo,useState,type KeyboardEvent} from "react";
import {change,dailySeries,fmt,rate,titles,type Data,type Stats,type Listing,type Metric} from "./model";

const short=(d:string)=>d.slice(5).replace("-","/");
const pos=(i:number,length:number)=>100*(i+.5)/length;
const pretty=(k:Metric)=>titles[k];
function value(row:Stats|null|undefined,k:Metric) {
  if(!row||row.missingDay&&["units","revenue","orders","ticket","cancelled"].includes(k))return null;
  return row[k];
}
function Plot({values,index,line}:{values:(number|null)[];index:number;line:boolean}){
  const valid=values.filter((n):n is number=>n!==null);
  if(!valid.length)return <span className="pp-blank">缺少有效数据</span>;
  const hi=Math.max(0,...valid),lo=Math.min(0,...valid);
  const y=(v:number)=>44-38*(v-lo)/(hi-lo||1);
  const x=(i:number)=>pos(i,values.length)*10;
  const curve=values.map((v,i)=>v===null?"":(values[i-1]==null?"M":"L")+x(i)+" "+y(v)).join(" ");
  const current=values[index];
  return <>
    <svg viewBox="0 0 1000 50" preserveAspectRatio="none" aria-hidden="true">
      <path d={"M0 "+y(0)+" H1000"} stroke="#dce4ed" strokeWidth="1" vectorEffect="non-scaling-stroke"/>
      {line?<path d={curve} fill="none" stroke="currentColor" strokeWidth="2.1" strokeLinejoin="round" strokeLinecap="round" vectorEffect="non-scaling-stroke"/>:
      values.map((n,i)=>n===null?null:<rect key={i} x={x(i)-Math.min(25,318/values.length)} width={Math.min(50,636/values.length)} y={Math.min(y(n),y(0))} height={Math.max(1,Math.abs(y(n)-y(0)))} fill="currentColor" rx={1.8} opacity={index===i?1:.56}/>)}
    </svg>
    {line&&values.map((v,i)=>v!==null&&(values.length<16||values[i-1]==null&&values[i+1]==null)?<i key={i} className="pp-dot" style={{left:pos(i,values.length)+"%",top:y(v)*2+"%"}}/>:null)}
    {values.map((v,i)=>v===null?<i className="pp-hole" key={i} style={{left:100*i/values.length+"%",width:100/values.length+"%"}}/>:null)}
    <i className="pp-cursor" style={{left:pos(index,values.length)+"%"}}/>
    {line&&current!=null&&<i className="pp-dot current" style={{left:pos(index,values.length)+"%",top:y(current)*2+"%"}}/>}
  </>;
}
export function Delta({metric,now,before}:{metric:Metric;now:number|null;before:number|null}){
  const {direction,label}=change(metric,now,before);
  const trend=metric==="empty"||metric==="cancelled"?-direction:direction;
  return <span className={"pp-delta "+(trend>0?"up":trend<0?"down":"")} title={rate(metric)?"两期比率直接相减，单位为百分点":before===0?"上期为零，显示实际变化量":"相对上期的变化幅度"}>{label}</span>;
}

function readout(now:Stats|null|undefined,prev:Stats|null|undefined,ml:boolean,insights:boolean){
  if(!now||!prev||now.missingDay||prev.missingDay)return null;
  const diff=(k:Metric,unit:string)=>{
    const n=now[k],p=prev[k];
    if(n===null||p===null)return null;
    if(n===p)return titles[k]+"持平";
    return titles[k]+(n>p?"增加":"减少")+fmt(k,Math.abs(n-p))+unit;
  };
  const pairs:[Metric,string][]=insights?[["units"," 件"],["ticket",""]]:
    ml&&now.adCoverage>0&&now.adCoverage===prev.adCoverage&&now.direct!==null&&prev.direct!==null?
    [["impressions"," 次"],["clicks"," 次"],["direct"," 笔"]]:
    ml&&now.visits!==null&&prev.visits!==null?[["visits"," 次"],["mlOrders"," 单"]]:[["orders"," 单"],["revenue",""]];
  return pairs.map(([k,u])=>diff(k,u)).filter(Boolean).join("，");
}

type Lane = {label:string;keys:Metric[];tone:string};
export function Timeline({data,rows,dates,stats,insights}:{data:Data;rows:Listing[];dates:string[];stats:Stats;insights:boolean}){
  const [pinned,pin]=useState<number|null>(null);
  const [hover,aim]=useState<number|null>(null);
  const [rolling,roll]=useState(1);
  const [weekday,setWeekday]=useState(false);
  const [details,more]=useState(false);
  const ml=rows.some(l=>l.platform==="ml");
  const index=Math.min(dates.length-1,hover??pinned??dates.length-1);
  const width=dates.length>=rolling?rolling:1;
  const series=useMemo(()=>dailySeries(data,rows,dates,width),[data,rows,dates,width]);
  const compareWeek=weekday&&dates.length>=(width+7);
  const prior=index-(compareWeek?7:1);
  const summary=readout(series[index],series[prior],ml,insights);
  const lanes:Lane[]=[];
  if(ml&&!insights){
    lanes.push({label:"ML 广告",tone:"blue",keys:["impressions","clicks","ctr","direct","adConversion"]});
    if(details)lanes.push({label:"广告归因",tone:"violet",keys:["indirect","organic","spend","cpc"]});
    lanes.push({label:stats.trafficCount<stats.mlCount?"ML 样本":"ML 全流量",tone:"green",keys:["visits","mlOrders","conversion"]});
  }
  if(insights&&ml)lanes.push({label:"ML 经营",tone:"blue",keys:["price","empty","contribution"]});
  if(ml&&rows.some(l=>l.platform==="paris"))lanes.push({label:"Paris 销售",tone:"violet",keys:["parisUnits","parisRevenue","parisOrders"]});
  lanes.push({label:new Set(rows.map(r=>r.platform)).size>1?"全部渠道":ml?"ML 销售":"Paris 销售",tone:"orange",keys:["units","revenue","orders","ticket","cancelled"]});
  const ticks=Array.from(new Set(Array.from({length:Math.min(7,dates.length)},(_,i)=>Math.round(i*(dates.length-1)/6))));
  if(dates.length<7)ticks.splice(0,ticks.length,...dates.map((_,i)=>i));
  const setDay=(i:number)=>{aim(null);pin(Math.max(0,Math.min(i,dates.length-1)));};
  const keyboard=(e:KeyboardEvent)=>{
    if(!["ArrowLeft","ArrowRight","Home","End","Escape"].includes(e.key))return;
    e.preventDefault();
    if(e.key==="Escape"){aim(null);pin(null);}
    else setDay(e.key==="Home"?0:e.key==="End"?dates.length-1:index+(e.key==="ArrowRight"?1:-1));
  };
  if(!ml)lanes.push({label:"履约进度",tone:"green",keys:["pending","transit","delivered"]});
  return <section className="pp-trends" aria-label="同步逐日趋势">
    <div className="pp-section-title">
      <h2>{insights?"经营变化":"每日转化趋势"}</h2>
      {ml&&!insights&&<button className="pp-link" aria-expanded={details} onClick={()=>more(!details)}>{details?"收起归因与花费":"展开归因与花费"} {details?"−":"+"}</button>}
      <div className="pp-seg">{[1,3,7].map(n=><button key={n} disabled={dates.length<n} aria-pressed={width===n} onClick={()=>roll(n)}>{n===1?"逐日":`滚动 ${n} 天`}</button>)}</div>
    </div>
    <div className="pp-readout"><strong>{width>1&&index>=width-1?short(dates[index-width+1]!)+" – ":""}{short(dates[index]!)}</strong><span>{summary||"当前日期缺少可比较的数据"}</span>
      <select aria-label="比较基准" value={compareWeek?"week":"day"} onChange={e=>setWeekday(e.target.value==="week")}>
        <option value="day">{width>1?"较前一窗口":"较前日"}</option>
        <option disabled={dates.length<(width+7)} value="week">{width>1?"较上周同期":"较上周同日"}</option>
      </select>
    </div>
    <div className="pp-grid pp-axis">
      <span>指标</span><span>所选期间</span>
      <div className="pp-ticks">{ticks.map(i=><span key={i} style={{left:pos(i,dates.length)+"%"}}>{short(dates[i]!)}</span>)}</div>
      <div className="pp-date"><button aria-label="前一天" disabled={!index} onClick={()=>setDay(index-1)}>‹</button>
      <button title="回到最后一天" onClick={()=>setDay(dates.length-1)}>{short(dates[index]!)}</button>
      <button aria-label="后一天" disabled={index===dates.length-1} onClick={()=>setDay(index+1)}>›</button></div>
      <span>{prior>=0?"较 "+short(dates[prior]!):"变化"}</span>
    </div>
    <div className="pp-plots" onPointerLeave={()=>aim(null)} onKeyDown={keyboard} role="slider" tabIndex={0}
      aria-label="查看日期，方向键切换" aria-valuemin={1} aria-valuemax={dates.length} aria-valuenow={index+1} aria-valuetext={dates[index]}>
      {lanes.map(l=><div key={l.label} className={"pp-lane "+l.tone}>
        {l.keys.map((k,i)=>{
          const now=value(series[index],k),before=value(series[prior],k);
          const line=rate(k)||k==="price"||k==="ticket"||k==="cpc"||k==="contribution";
          const pick=(el:HTMLElement,x:number)=>{const box=el.getBoundingClientRect();return Math.max(0,Math.min(dates.length-1,Math.floor((x-box.left)*dates.length/box.width)));};
          return <div className="pp-grid pp-track" key={k}>
            <div className="pp-label">{i===0&&<strong>{l.label}</strong>}<span>{pretty(k)}</span></div>
            <b>{fmt(k,stats[k])}</b>
            <div className="pp-graph" onPointerMove={e=>aim(pick(e.currentTarget,e.clientX))} onClick={e=>setDay(pick(e.currentTarget,e.clientX))}>
              <Plot values={series.map(s=>value(s,k))} line={line} index={index}/>
            </div>
            <b>{fmt(k,now)}</b><Delta metric={k} now={now} before={before}/>
          </div>;
        })}
      </div>)}
    </div>
    <div className="pp-foot"><span>{width>1?`右侧为截至所选日的连续 ${width} 天`:"移动查看同一天，点击固定日期"}{ml?" · 比率显示百分点变化，数量和金额显示相对增幅":" · 履约按下单日和当前状态统计"}</span>
      {ml&&!insights&&<span>ML 广告归因窗口 14 天，近期成交仍会变化</span>}</div>
  </section>;
}
