import { useEffect, useRef, useState } from "react";
import { fetchInventoryWorkspace, newInventoryRequestKey, postInventoryAction, type JsonRecord } from "./inventoryApi";
import { buildBatchItems, inventoryStorageKey, numberText, parseBatchDraft, runBatch, timeText, validateReason, type BatchDraft } from "./inventoryModel";
import "./productCost.css";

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
  const [missingOnly, setMissingOnly] = useState(false);
  const [expanded, setExpanded] = useState<string[]>([]);
  const [common, setCommon] = useState("");
  const [previewing, setPreviewing] = useState(false);
  const [reason, setReason] = useState("");
  const [receipt, setReceipt] = useState("");
  const [current, setCurrent] = useState(true);
  const [values, setValues] = useState<Record<string, string>>({});
  const [selected, setSelected] = useState<string[]>([]);
  const [draft, setDraft] = useState<BatchDraft | null>(null);
  const feedback = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (error || previewing) feedback.current?.scrollIntoView?.({block:"nearest"});
  }, [error, previewing]);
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
    setBusy(true); setPreviewing(false); setError(""); setStatus("");
    try {
      const result = await runBatch(next, async (bodyText, key) => postInventoryAction(productKey, { body: JSON.parse(bodyText), key }), persist);
      setDraft({ ...result, refreshed: false });
      if (result.items.every((item) => item.status === "succeeded")) {
        sessionStorage.removeItem(storageKey); setDraft(null); setSelected([]); setValues({}); setReason(""); setReceipt(""); setCurrent(true); setCommon("");
        setStatus("采购成本已保存"); await read();
      } else setStatus("批次已停止；成功行不会重发，未知结果须使用原请求恢复。");
    } catch (cause) { setError(cause instanceof Error ? cause.message : "成本操作未完成。"); }
    finally { setBusy(false); }
  };
  const prepare = () => {
    const reasonError = validateReason(reason); if (reasonError) { setError(reasonError); return; }
    const build = buildBatchItems({ skus: skus.filter((sku) => selected.includes(sku.internal_sku)), action: "record_cost", values, reason, makeKey: newInventoryRequestKey });
    if (!build.ok) { setError(build.message.replace("数量", "采购单价")); return; }
    const items = build.items.map((item) => ({ ...item, body: { ...item.body, set_as_current: current, ...(receipt.trim() ? { receipt_reference: receipt.trim() } : {}) }, bodyText: "" }));
    const next = { version: 1 as const, productKey, actor: identity.actor, items: items.map((item) => ({ ...item, bodyText: JSON.stringify(item.body) })) };
    try { persist(next); setError(""); setPreviewing(true); setStatus(""); setDraft(next); }
    catch { setError("无法安全保存恢复记录，未发送请求。"); }
  };
  const writable = !!identity.actor && identity.role !== "viewer" && canWrite && !draft && !busy && !loading;
  const missing = skus.filter(s => s.status !== "archived" && !Number.isInteger(s.cost_current?.amount));
  const rows = missingOnly ? missing : skus;
  const keys = rows.filter(s => s.status !== "archived").map(s => s.internal_sku);
  const allChecked = keys.length > 0 && keys.every(k => selected.includes(k));
  const prices = skus.filter(s => s.status !== "archived").map(s => s.cost_current?.amount)
    .filter((v): v is number => typeof v === "number" && Number.isInteger(v));
  const low = Math.min(...prices), high = Math.max(...prices);
  const toggle = (key: string) => {
    setSelected(old => old.includes(key) ? old.filter(k => k !== key) : [...old, key]);
    setStatus(""); setError("");
  };
  const fresh = draft?.items.every(item => item.status === "pending");
  return <main className="purchase-cost" id="main" tabIndex={-1}>
    <header>
      <h1>采购成本</h1>
      <button disabled={loading || busy} onClick={() => void read()}>刷新</button>
    </header>
    <div ref={feedback} className="cost-feedback">
    {error && <p className="cost-alert" role="alert">{error}</p>}
    {!identity.actor && <p role="alert">无法确认操作人，暂时只读。</p>}
    {workspace && (!canWrite || identity.role === "viewer") && <p>当前账号仅可查看成本。</p>}
    {loading ? <p role="status">正在读取采购成本…</p> : status && <p role="status">{status}</p>}
    {draft && <section className="cost-review" aria-label="成本批次恢复">
      <h2>{draft.invalid ? "无法验证本地记录，已停止写入" : fresh ? "确认采购成本" : "核对未完成的成本记录"}</h2>
      {!draft.invalid && <>
        <p>{draft.items[0]?.body.reason} · {draft.items[0]?.body.set_as_current ? "设为当前成本" : "仅记入历史"} {draft.items[0]?.body.receipt_reference}</p>
        <ol>{draft.items.map(item => <li key={item.body.internal_sku}>
          <span>{String(skus.find(s=>s.internal_sku===item.body.internal_sku)?.variant_label || "")} <small>{item.body.internal_sku}</small></span>
          <b>{numberText(item.body.amount)} CLP</b>
          {!fresh && <span>{({pending:"待保存",succeeded:"已保存",unknown:"结果未知",failed:"保存失败"})[item.status]} {item.message}</span>}
        </li>)}</ol>
        {previewing && <button onClick={()=>{
          sessionStorage.removeItem(storageKey); setDraft(null); setPreviewing(false);
        }}>返回修改</button>}
        {!previewing && <button disabled={busy || loading} onClick={() => void read().then(ok => {
          if (ok) setDraft(old => old ? { ...old, refreshed: true } : old);
        })}>刷新成本核对</button>}
        <button className="cost-primary" disabled={busy || loading || !canWrite || !identity.actor || identity.role === "viewer" ||
          draft.items.some(i=>i.status==="failed") || (!fresh && !draft.refreshed)}
          onClick={()=>void submit(draft)}>{busy ? "保存中…" : fresh ? "确认保存批次" : "用原请求恢复未完成项"}</button>
      </>}
    </section>}
    </div>
    {workspace && !loading && (skus.length === 0 ? <p>暂无商品规格</p> : <>
      <div className="cost-bar">
        <div><button aria-pressed={!missingOnly} onClick={()=>setMissingOnly(false)}>全部 {skus.length}</button>
          <button aria-pressed={missingOnly} onClick={()=>setMissingOnly(true)}>未录入 {missing.length}</button></div>
        {!!prices.length && <span>当前单价 <strong>{numberText(low)}{low!==high && " – "+numberText(high)}</strong> CLP</span>}
      </div>
      {writable && selected.length>0 && <section className="cost-entry">
        <div><strong>已选 {selected.length} 个规格</strong>
          {selected.length>1 && <><input aria-label="统一单价" placeholder="统一单价 CLP" inputMode="numeric" value={common} onChange={e=>setCommon(e.target.value)}/>
            <button disabled={!common.trim()} onClick={()=>setValues(old=>({...old,...Object.fromEntries(selected.map(k=>[k,common]))}))}>应用到所选</button></>}
          <button onClick={()=>{setSelected([]); setError("");}}>取消选择</button></div>
        <div><label>原因（必填）<input maxLength={500} value={reason} onChange={e=>setReason(e.target.value)}/></label>
          <label><input type="checkbox" checked={current} onChange={e=>setCurrent(e.target.checked)}/>设为当前采购成本</label>
          <button className="cost-primary" onClick={prepare}>预览成本保存</button></div>
        <details><summary>收据 / 凭证{receipt && " · 已填写"}</summary><input aria-label="收据/凭证引用" maxLength={200} value={receipt} onChange={e=>setReceipt(e.target.value)}/></details>
      </section>}
      {rows.length===0 ? <p>所有在用规格均已录入采购成本。</p> : <div className="cost-sheet">
        <div className="cost-line cost-header">
          <div>{writable && <input type="checkbox" aria-label="选择当前全部规格" checked={allChecked} disabled={!keys.length}
            ref={el=>{if(el)el.indeterminate=!allChecked && keys.some(k=>selected.includes(k));}}
            onChange={()=>setSelected(old=>allChecked?old.filter(k=>!keys.includes(k)):[...new Set([...old,...keys])])}/>}款式与规格</div>
          <span>当前单价 · CLP</span>{writable && <span>{selected.length?"新单价":"操作"}</span>}
        </div>
        {rows.map(s=>{
          const key=s.internal_sku, cost=s.cost_current, editing=writable && selected.includes(key);
          const label=String(s.variant_label || key);
          return <article key={key} className={editing?"cost-selected":""}>
            <div className="cost-line">
              <div>{writable && <input type="checkbox" aria-label={"选择 "+key} disabled={s.status==="archived"} checked={editing} onChange={()=>toggle(key)}/>}
                <button className="cost-spec" aria-expanded={expanded.includes(key)} onClick={()=>setExpanded(old=>old.includes(key)?old.filter(k=>k!==key):[...old,key])}>
                  {typeof s.thumbnail_sha256==="string" && <img loading="lazy" alt="" src={`/api/v1/products/${encodeURIComponent(productKey)}/gallery/${encodeURIComponent(s.thumbnail_sha256)}?rendition=thumbnail`}/>}
                  {label}
                </button>
              </div>
              {Number.isInteger(cost?.amount) ? <strong>{numberText(cost?.amount)}{cost?.currency && cost.currency!=="CLP" ? " "+String(cost.currency) : ""}</strong> : <span className="cost-missing">未录入</span>}
              {s.status==="archived" ? <small>已归档</small> : editing ? <input id={"purchase-"+key} inputMode="numeric" placeholder="新单价" aria-label={key+" 采购成本"} value={values[key]??""} onChange={e=>setValues(old=>({...old,[key]:e.target.value}))}/> :
                writable && <button onClick={()=>{toggle(key); requestAnimationFrame(()=>{
                  const field=document.getElementById("purchase-"+key);
                  field?.focus({preventScroll:true});
                  if(field && field.getBoundingClientRect().bottom>window.innerHeight) field.scrollIntoView({block:"center"});
                });}}>{cost?"修改":"录入"}</button>}
            </div>
            {expanded.includes(key) && <div className="cost-history">
              <p>SKU　{key}</p>
              {cost && <p>当前成本录于 {timeText(cost.created_at)} {String(cost.receipt_reference||"")}</p>}
              {s.cost_history?.length ? s.cost_history.map((h,i)=><div key={i}>
                <time>{timeText(h.created_at)}</time><b>{numberText(h.amount)} {String(h.currency||"CLP")}</b>
                <span>{String(h.reason||"")}</span><small>{String(h.created_by||"")} {String(h.receipt_reference||"")} {h.set_as_current===false?"仅记入历史":""}</small>
              </div>) : <p>暂无历史记录</p>}
            </div>}
          </article>;
        })}
      </div>}
    </>)}
  </main>;
}
