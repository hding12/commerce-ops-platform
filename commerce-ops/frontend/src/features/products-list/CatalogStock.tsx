import { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { apiRequest } from "../../shared/api/client";
import { LOW_STOCK_LIMIT } from "../channel-inventory/channelInventoryModel";
import { apiPath, workspaceEnvelopeSchema, type Workspace } from "../product-structure-manage/productStructureManageDomain";
import type { Product } from "./productsListDomain";
import {
  cardStockText, groups, labels, observedTime, sortedStock, stockGroup, stockLabel,
  type Rows, type Stores,
} from "./catalogStockModel";
import "./catalogStock.css";

type Props = { rows: Rows; stores: Stores; product: Product; imageUrl: string };
type Scope = "all" | keyof typeof groups;

function specifications(data: Workspace) {
  const names = new Map<string, string>();
  for (const style of data.styles) {
    for (const variant of style.variants) {
      const sku = variant.internal_sku;
      if (!sku) continue;
      const { color, size } = variant.dimensions;
      const parts = [data.styles.length > 1 ? style.name : "", color, size && size !== "OS" ? size : ""];
      const name = [...new Set(parts.filter(Boolean))].join(" · ") || variant.name || style.name;
      names.set(sku, names.has(sku) ? "" : name);
    }
  }
  return names;
}

function statusText(row: Rows[number], rows: Rows) {
  if (stockGroup(row) === "low") return "在售 · 低库存";
  if (row.state === "empty") {
    if (row.variation && rows.some(r => r.store === row.store && r.item === row.item && r.state === "active"))
      return "刊登在售 · 该规格缺货";
    return row.variation ? "该规格缺货" : "缺货停售";
  }
  return labels[row.state];
}

function StockDetails({ rows, stores, product, imageUrl, close, specs }: Props & {
  close: () => void; specs?: Map<string, string>;
}) {
  const [scope, setScope] = useState<Scope>("all");
  const [failed, setFailed] = useState(false);
  const list = useRef<HTMLDivElement>(null);
  const filters = (["empty", "low", "unknown", "off"] as const)
    .map(key => ({ key, count: rows.filter(r => stockGroup(r) === key).length }))
    .filter(f => f.count > 0 && f.count < rows.length);
  const selected = filters.some(f => f.key === scope) ? scope : "all";
  const visible = sortedStock(rows).filter(row => selected === "all" || stockGroup(row) === selected);
  const offStates = new Set(rows.filter(r => stockGroup(r) === "off").map(r => labels[r.state]));
  const offTitle = offStates.size === 1 ? [...offStates][0] : groups.off;
  const showLow = rows.some(r => stockGroup(r) === "low");
  return <>
    <div className="cs-heading">
      <strong>MLC 渠道库存</strong>
      <button type="button" onClick={close} aria-label="关闭库存明细">×</button>
    </div>
    <div className="cs-product">
      {imageUrl && !failed && <img src={imageUrl} alt="" onError={() => setFailed(true)}/>}
      <div><b>{product.name}</b><small>{product.product_key}</small></div>
    </div>
    {filters.length > 0 && <div className="cs-filters" role="group" aria-label="筛选库存状态">
      {[{ key: "all" as const, count: rows.length }, ...filters].map(({ key, count }) =>
        <button key={key} type="button" aria-pressed={selected === key}
          onClick={() => { setScope(key); if (list.current) list.current.scrollTop = 0; }}>
          {key === "all" ? "全部" : key === "off" ? offTitle : groups[key]} {count}
        </button>)}
    </div>}
    <div className="cs-list" ref={list} role="list" aria-label="各店铺库存" tabIndex={0}>
      {visible.map(row => {
        const group = stockGroup(row);
        const name = specs?.get(row.sku);
        const store = stores.find(s => s.key === row.store)?.name || row.store;
        const quantity = row.quantity === null || group === "unknown" ? "—" : row.quantity;
        return <div role="listitem" key={JSON.stringify([row.store, row.item, row.variation, row.sku])} className="cs-row" data-status={group}>
          <div className="cs-data">
            <b>{name || row.sku || row.item}</b>
            <div>{store}</div>
            <details>
              <summary>{name && row.sku ? "SKU " + row.sku + " · " : ""}刊登编号</summary>
              <small>刊登 {row.item}{row.variation && " · 变体 " + row.variation}</small>
            </details>
          </div>
          <div className="cs-count">
            {group === "off" && quantity !== "—" && <span>记录值 </span>}
            <strong>{quantity}</strong>{quantity !== "—" && " 件"}
          </div>
          <div className="cs-state"><span>{statusText(row, rows)}</span><small>{observedTime(row)}</small></div>
          {group === "unknown" && <small className="cs-note">当前可售量无法确认，未计入缺货。</small>}
        </div>;
      })}
    </div>
    <div className="cs-foot">
      <span>{showLow ? "低库存为在售 1–" + LOW_STOCK_LIMIT + " 件" : "按店铺、刊登和规格分别展示"}</span>
      <span>智利时间 · 自动同步</span>
    </div>
  </>;
}

export function CatalogStock(props: Props) {
  const { rows, stores, product } = props;
  const dialog = useRef<HTMLDialogElement>(null);
  const [open, setOpen] = useState(false);
  const [match, setMatch] = useState<{ id: string; specs: Map<string, string> }>();
  const id = JSON.stringify([product.product_key, product.revision_id]);
  const specs = match?.id === id ? match.specs : undefined;
  const label = stockLabel(rows, stores);
  const tone = rows.some(r => r.state === "empty") ? "empty" : label.endsWith("件") ? "few" : "other";

  useEffect(() => {
    if (!open || specs) return;
    const controller = new AbortController();
    const { signal } = controller;
    void apiRequest(apiPath(product.product_key, "media-workspace"), { signal, schema: workspaceEnvelopeSchema })
      .then(({ data }) => {
        if (!signal.aborted && data.product_key === product.product_key && data.revision_id === product.revision_id)
          setMatch({ id, specs: specifications(data) });
      }).catch(() => { /* 资料不可用时保留原 SKU，重新打开时再试。 */ });
    return () => controller.abort();
  }, [open, id, specs, product.product_key, product.revision_id]);

  useEffect(() => {
    if (open) dialog.current?.showModal();
  }, [open]);

  const show = () => setOpen(true);
  return <>
    {label && <button type="button" className={"pl-stock-badge " + tone} onClick={show}>{label} ›</button>}
    <button type="button" className="pl-stock-line" onClick={show}>ML 库存 <strong>{cardStockText(rows, stores)} ›</strong></button>
    {open && createPortal(<dialog ref={dialog} className="pl-stock-dialog" data-long={rows.length > 3} aria-label="MLC 渠道库存"
      onClose={() => setOpen(false)}>
      <StockDetails {...props} specs={specs} close={() => dialog.current?.close()}/>
    </dialog>, document.body)}
  </>;
}
