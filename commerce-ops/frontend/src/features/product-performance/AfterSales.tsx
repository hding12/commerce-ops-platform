import type {ReactNode} from "react";
import {colorName,partition,skuKey,styleKey,type Data,type Listing} from "./model";

import {returnStats} from "./returnStats";
export function AfterSales({data,scope,days,expanded,open,renderHero}:{renderHero:(list:Listing[])=>ReactNode;data:Data;scope:Listing[];days:string[];expanded:boolean;open:()=>void}){
  const keys=new Set(scope.map(skuKey)), dates=new Set(days);
  const sales=data.rows.filter(r=>keys.has(skuKey(r))&&dates.has(r.day)&&r.units>0);
  const all=returnStats(sales);
  if(!expanded)return <button className="pp-after-link" onClick={open}>
    <strong>售后</strong><span>{!all.sold?"所选期间无销量":all.known===all.sold?
      '退回 '+all.returned+' 件 · 退货率 '+all.rate:
      '已核实 '+all.known+' / '+all.sold+' 件，暂无法计算整体退货率'}</span><b>查看各店退货 ›</b></button>;
  const shops=partition(scope,l=>l.account);
  const groups=new Map(partition(scope,styleKey));
  const styles=partition(sales,styleKey).sort((a,b)=>returnStats(b[1]).returned-returnStats(a[1]).returned);
  function line(key:string,label:ReactNode,rows:Data["rows"]){
    const s=returnStats(rows);
    return <tr key={key}><td>{label}</td><td>{s.sold}</td><td>{s.quantity}</td>
      <td>{s.sold===s.known?s.rate:"暂不可算"}</td>
      <td>{!s.sold?"—":s.sold===s.known?"已核实":s.known?(s.sold-s.known)+" 件待核实":"退货数据不可用"}</td></tr>;
  }
  const head=(label:string)=><thead><tr><th>{label}</th><th>售出件数</th><th>已退回件数</th><th>退货率</th><th>数据状态</th></tr></thead>;
  return <section className="pp-after">
    <h2>售后 · 退货情况</h2>
    <div className="pp-after-total">
      <div>售出件数<b>{all.sold}</b></div>
      <div>已退回件数<b>{all.quantity}</b></div>
      <div>整体退货率<b>{all.known===all.sold?all.rate:"暂不可算"}</b></div>
    </div>
    {all.known<all.sold&&<p>还有 {all.sold-all.known} 件未核实退货情况。各店已核实的结果见下表。</p>}
    <div className="pp-scroll"><table>{head("店铺")}<tbody>
      {shops.map(([key,ls])=>line(key,(ls[0]!.platform==="ml"?"ML":"Paris")+" · "+key,sales.filter(r=>r.account===key)))}
    </tbody></table></div>
    <p>按下单日统计。退货率 = 已退回件数 ÷ 售出件数。ML 以卖家签收为准，Paris 以商品到仓为准。仅退款不计退货。</p>
    {!!styles.length&&<><h2>按款式查看</h2><div className="pp-scroll"><table>{head("款式 / 颜色")}<tbody>
      {styles.map(([key,ls])=>line(key,<span className="pp-after-style">{renderHero(groups.get(key)??[])}{colorName(ls[0]!)}</span>,ls))}
    </tbody></table></div></>}
  </section>;
}
