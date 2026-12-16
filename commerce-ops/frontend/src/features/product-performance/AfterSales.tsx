import type {ReactNode} from "react";
import {colorName,partition,skuKey,styleKey,type Data,type Listing} from "./model";
import {returnStats} from "./returnStats";
import "./performance.css";

type Props={renderHero?:(list:Listing[])=>ReactNode;data:Data;scope:Listing[];days:string[];expanded:boolean;open?:()=>void};
export function AfterSales({data,scope,days,expanded,open,renderHero}:Props){
  const keys=new Set(scope.map(skuKey)), dates=new Set(days);
  const sales=data.rows.filter(r=>keys.has(skuKey(r))&&dates.has(r.day)&&r.after_order);
  const all=returnStats(sales);
  const label=all.mlOnly?"ML ":"";
  if(!expanded)return <button className="pp-after-link" onClick={open}>
    <strong>{label}售后</strong><span>{all.after==="—"?(sales.length?"记录待补齐":"暂无可统计订单"):
      all.after+" 单 · 售后率 "+all.afterRate}</span><b>查看售后 ›</b></button>;
  const shops=partition(scope,l=>l.account);
  const groups=new Map(partition(scope,styleKey));
  const styles=partition(sales,styleKey).sort((a,b)=>returnStats(b[1]).afterCount-returnStats(a[1]).afterCount);
  function line(key:string,name:ReactNode,rows:Data["rows"]){
    const s=returnStats(rows);
    return <tr key={key}><td>{name}</td><td>{s.base||(s.excluded?"未同步":0)}</td>
      <td>{s.after}</td><td>{s.afterRate}</td><td>{s.returned}</td><td>{s.rate}</td>
      <td>{s.quantity}</td><td>{s.claims}</td><td>{s.refunds}</td></tr>;
  }
  const head=(name:string)=><thead><tr><th>{name}</th><th>统计订单</th><th>售后单</th><th>售后率</th>
    <th>退货单</th><th>退货率</th><th>退回件数</th><th>ML 投诉单</th><th>ML 退款单</th></tr></thead>;
  return <section className="pp-after">
    <h2>{label}售后概况</h2>
    <div className="pp-after-total">
      <div>统计订单<b>{all.base||(all.excluded?"—":0)}</b></div>
      <div>售后单 / 售后率<b>{all.after} / {all.afterRate}</b></div>
      <div>退货单 / 退货率<b>{all.returned} / {all.rate}</b></div>
    </div>
    {all.returnPartial&&<p>{all.excluded>0&&("Paris 有 "+all.excluded+" 单缺少退货数据，未计入汇总。")}* 仅计已记录数据，— 表示无法核实。</p>}
    <div className="pp-scroll"><table>{head("店铺")}<tbody>
      {shops.map(([key,ls])=>line(key,(ls[0]!.platform==="ml"?"ML":"Paris")+" · "+key,sales.filter(r=>r.account===key)))}
    </tbody></table></div>
    <p>按下单日统计。ML 统计投诉、退款和退回，Paris 统计退货申请和到仓。同一订单多次售后只算一次。退货只计 ML 已签收或 Paris 已到仓的订单。两项比率都除以统计订单数，含退款后关闭的订单，排除无售后的取消单。</p>
    {!!styles.length&&<><h2>按款式查看</h2><div className="pp-scroll"><table>{head("款式 / 颜色")}<tbody>
      {styles.map(([key,ls])=>line(key,<span className="pp-after-style">{renderHero?.(groups.get(key)??[])}{colorName(ls[0]!)}</span>,ls))}
    </tbody></table></div></>}
  </section>;
}
