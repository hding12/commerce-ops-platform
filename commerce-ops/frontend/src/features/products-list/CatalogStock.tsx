import { useRef } from "react";
import { labels, stockLabel, stockRank, type Rows, type Stores } from "./catalogStockModel";

export function CatalogStock({rows,stores}:{rows:Rows;stores:Stores}){
  const dialog=useRef<HTMLDialogElement>(null);
  const label=stockLabel(rows,stores);
  const rank=stockRank(rows);
  const tone=rank===0?"empty":label.endsWith("件")?"few":"other";
  const open=()=>dialog.current?.showModal();
  const text=rows.length===1?(rows[0]!.quantity===null?"—":rows[0]!.quantity+" 件"):
    rows.length===2?rows.map(r=>{
      const shop=stores.find(s=>s.key===r.store)?.name;
      const size=r.sku.split("-").at(-1);
      const tag=rows.every(t=>t.store===r.store)?(size&&/^(XS|S|M|L|XL|XXL|XXXL)$/.test(size)?size:""):
        shop&&shop.length<=3?shop:"";
      return tag+" "+(r.quantity??"—");
    }).join(" / "):
    rows.length+" 项"+(rank===null?"":" · 最少 "+rank+" 件");
  return <>
    {label&&<button type="button" className={"pl-stock-badge "+tone} onClick={open}>{label} ›</button>}
    <button type="button" className="pl-stock-line" onClick={open}>ML 库存 <strong>{text} ›</strong></button>
    <dialog className="pl-publication-dialog pl-stock-dialog" ref={dialog} aria-label="MLC 渠道库存">
      <div className="pl-dialog-head"><strong>MLC 渠道库存</strong><button onClick={()=>dialog.current?.close()}>关闭</button></div>
      {rows.map((r,i)=><section key={i}>
        <div><b>{stores.find(s=>s.key===r.store)?.name} · {r.sku}</b><strong>{r.quantity===null?"—":r.quantity+" 件"}</strong></div>
        <div>{r.item}{r.variation&&" / "+r.variation}<span>{labels[r.state]}</span></div>
        <small>{r.observed?"上次观测 "+new Date(r.observed).toLocaleString("zh-CN"):"尚无可靠快照"}</small>
      </section>)}
    </dialog>
  </>;
}
