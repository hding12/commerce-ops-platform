import { useEffect, useState } from "react";
import { fetchInventoryWorkspace, newInventoryRequestKey, postInventoryAction, type JsonRecord } from "./inventoryApi";
import { buildBatchItems, inventoryStorageKey, numberText, parseBatchDraft, runBatch, timeText, validateReason, type BatchDraft } from "./inventoryModel";
import "./productInventory.css";

type Sku = JsonRecord & { internal_sku: string; status?: string; cost_current?: JsonRecord | null; cost_history?: JsonRecord[] };
const object = (value: unknown): JsonRecord => value && typeof value === "object" && !Array.isArray(value) ? value as JsonRecord : {};
const actorIdentity = () => typeof document === "undefined" ? { actor: "", role: "" } : {
  actor: document.querySelector<HTMLMetaElement>('meta[name="app-actor"]')?.content || "",
  role: (document.querySelector<HTMLMetaElement>('meta[name="app-role"]')?.content || "").toLowerCase(),
};

/** Independent purchase-cost entry point. It intentionally never requests channel inventory. */
export function ProductCostPage({ productKey }: { productKey: string }) {
  const identity = actorIdentity();
  const [workspace, setWorkspace] = useState<JsonRecord | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [reason, setReason] = useState("");
  const [receipt, setReceipt] = useState("");
  const [current, setCurrent] = useState(true);
  const [values, setValues] = useState<Record<string, string>>({});
  const [selected, setSelected] = useState<string[]>([]);
  const [draft, setDraft] = useState<BatchDraft | null>(null);
  const [busy, setBusy] = useState(false);
  const [status, setStatus] = useState("");
  const skus = (Array.isArray(workspace?.skus) ? workspace!.skus : []) as Sku[];
  const storageKey = inventoryStorageKey(identity.actor, productKey, "batch");
  const canWrite = object(workspace?.capabilities).record_cost === true;
  const read = async (): Promise<boolean> => {
    setLoading(true); setError("");
    try { setWorkspace(await fetchInventoryWorkspace(productKey)); return true; }
    catch (cause) { setError(cause instanceof Error ? cause.message : "成本工作区载入失败。"); return false; }
    finally { setLoading(false); }
  };
  useEffect(() => {
    let cancelled = false;
    setWorkspace(null); setLoading(true); setError("");
    try {
      const parsed = parseBatchDraft(sessionStorage.getItem(storageKey), productKey, identity.actor);
      setDraft(parsed === null ? null : parsed.invalid || parsed.items.every((item) => item.body.action === "record_cost") ? parsed : { ...parsed, invalid: true });
      if (parsed && !parsed.invalid && parsed.items.some((item) => item.body.action !== "record_cost")) setError("恢复记录包含库存操作，已停止并保留原记录。");
    }
    catch { setDraft({ version: 1, productKey, actor: identity.actor, items: [], invalid: true }); setError("无法读取本地成本恢复记录；写操作已停止。"); }
    void fetchInventoryWorkspace(productKey).then((data) => { if (!cancelled) setWorkspace(data); })
      .catch((cause) => { if (!cancelled) setError(cause instanceof Error ? cause.message : "成本工作区载入失败。"); })
      .finally(() => { if (!cancelled) setLoading(false); });
    return () => { cancelled = true; };
  }, [productKey, storageKey]);
  const persist = (next: BatchDraft) => {
    if (next.productKey !== productKey || next.actor !== identity.actor) throw new Error("商品或操作人已变化，已停止写入。");
    sessionStorage.setItem(storageKey, JSON.stringify(next)); setDraft({ ...next });
  };
  const submit = async (next: BatchDraft) => {
    if (next.productKey !== productKey || next.actor !== identity.actor || !canWrite || identity.role === "viewer" || next.invalid || next.items.some((item) => item.body.action !== "record_cost")) { setError("当前商品、操作人或权限不匹配，已停止写入。"); return; }
    setBusy(true);
    try {
      const result = await runBatch(next, async (bodyText, key) => postInventoryAction(productKey, { body: JSON.parse(bodyText), key }), persist);
      setDraft({ ...result, refreshed: false });
      if (result.items.every((item) => item.status === "succeeded")) {
        sessionStorage.removeItem(storageKey); setDraft(null); setSelected([]); setStatus("成本已保存，正在刷新成本记录。"); await read();
      } else setStatus("批次已停止；成功行不会重发，未知结果须使用原请求恢复。");
    } catch (cause) { setError(cause instanceof Error ? cause.message : "成本操作未完成。"); }
    finally { setBusy(false); }
  };
  const prepare = () => {
    const reasonError = validateReason(reason); if (reasonError) { setError(reasonError); return; }
    const build = buildBatchItems({ skus: skus.filter((sku) => selected.includes(sku.internal_sku)), action: "record_cost", values, reason, makeKey: newInventoryRequestKey });
    if (!build.ok) { setError(build.message); return; }
    const items = build.items.map((item) => ({ ...item, body: { ...item.body, set_as_current: current, ...(receipt.trim() ? { receipt_reference: receipt.trim() } : {}) }, bodyText: "" }));
    const next = { version: 1 as const, productKey, actor: identity.actor, items: items.map((item) => ({ ...item, bodyText: JSON.stringify(item.body) })) };
    try { persist(next); setError(""); setStatus("预览已准备；确认后按顺序逐项保存。"); setDraft(next); }
    catch { setError("无法安全保存恢复记录，未发送请求。"); }
  };
  const writable = identity.actor && identity.role !== "viewer" && canWrite && !draft;
  return <main className="product-inventory-page" id="main" tabIndex={-1}>
    <header className="pi-identity"><div className="pi-identity-main"><h1>采购成本</h1><p className="pi-key">{productKey}</p><p className="pi-live" role="status">{loading ? "正在读取商品成本…" : error || status}</p></div><button className="pi-button" type="button" disabled={loading || busy} onClick={() => void read()}>刷新</button></header>
    {!identity.actor && <p className="pi-alert" role="alert">页面未提供可信操作人信息；所有写入已停止。</p>}
    {identity.role === "viewer" && <p className="pi-notice" role="note">只读查看：当前身份不能记录采购成本。</p>}
    {draft && <section className="pi-recovery" aria-label="成本批次恢复"><h2>待处理的本地成本批次</h2><p>{draft.invalid ? "恢复记录无法验证，写入已停止。" : `共 ${draft.items.length} 项；已成功行不会重发，未知结果会停止后续操作。`}</p>{!draft.invalid && <ol>{draft.items.map((item, index) => <li key={item.key}>{index + 1}. {item.body.internal_sku} · {numberText(item.body.amount)} CLP · {item.status}</li>)}</ol>}<button type="button" disabled={busy || draft.invalid || !canWrite || identity.role === "viewer" || draft.items.some((item) => item.status === "failed") || (draft.items.some((item) => item.status !== "pending") && !draft.refreshed)} onClick={() => void submit(draft)}>{draft.items.every((item) => item.status === "pending") ? "确认保存批次" : "用原请求恢复未完成项"}</button><button type="button" disabled={busy} onClick={() => void read().then((ok) => { if (ok) setDraft((old) => old ? { ...old, refreshed: true } : old); })}>刷新成本核对</button></section>}
    <section className="pi-panel pi-table-panel"><h2>SKU 成本</h2>{loading ? <p>正在读取商品资料…</p> : <div className="pi-table-scroll"><table><thead><tr><th>SKU / 规格</th><th>当前成本</th><th>成本历史</th><th>记录成本 CLP</th><th>选择</th></tr></thead><tbody>{skus.map((sku) => { const cost = object(sku.cost_current); return <tr key={sku.internal_sku}><th>{String(sku.variant_label || sku.internal_sku)}<small>{sku.internal_sku}</small></th><td>{Number.isInteger(cost.amount) ? `${numberText(cost.amount)} ${String(cost.currency || "CLP")}` : "—"}</td><td>{Array.isArray(sku.cost_history) ? sku.cost_history.map((entry, index) => <small key={index}>{numberText(object(entry).amount)} {String(object(entry).currency || "CLP")} · {timeText(object(entry).created_at)} {String(object(entry).reason || "")}</small>) : "—"}</td><td><input aria-label={`${sku.internal_sku} 采购成本`} inputMode="numeric" value={values[sku.internal_sku] || ""} disabled={!writable} onChange={(event) => setValues((old) => ({ ...old, [sku.internal_sku]: event.target.value }))} /></td><td><input aria-label={`选择 ${sku.internal_sku}`} type="checkbox" checked={selected.includes(sku.internal_sku)} disabled={!writable || sku.status === "archived"} onChange={(event) => setSelected((old) => event.target.checked ? [...old, sku.internal_sku] : old.filter((key) => key !== sku.internal_sku))} /></td></tr>; })}</tbody></table></div>}</section>
    <section className="pi-panel"><label>原因（必填）<textarea maxLength={500} value={reason} disabled={!writable} onChange={(event) => setReason(event.target.value)} /></label><label>收据/凭证引用<input maxLength={200} value={receipt} disabled={!writable} onChange={(event) => setReceipt(event.target.value)} /></label><label><input type="checkbox" checked={current} disabled={!writable} onChange={(event) => setCurrent(event.target.checked)} />设为当前采购成本</label>{error && <p role="alert" className="pi-alert">{error}</p>}<button className="pi-button" type="button" disabled={!writable || selected.length === 0 || busy} onClick={prepare}>预览成本保存</button></section>
  </main>;
}
