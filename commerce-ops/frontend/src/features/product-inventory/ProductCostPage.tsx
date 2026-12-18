import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { apiRequest } from "../../shared/api/client";
import { workspaceEnvelopeSchema, type Workspace } from "../product-structure-manage/productStructureManageDomain";
import { fetchInventoryWorkspace, newInventoryRequestKey, postInventoryAction, type JsonRecord } from "./inventoryApi";
import { buildBatchItems, inventoryStorageKey, numberText, parseBatchDraft, parseInventoryInteger, runBatch, timeText, validateReason, type BatchDraft } from "./inventoryModel";
import "./productCost.css";

type Sku = JsonRecord & { internal_sku: string; status?: string; cost_current?: JsonRecord | null; cost_history?: JsonRecord[] };
type Group = { id: string; name: string; members: Sku[]; sizes: string[] };
type Editor = { title: string; rows: Sku[] };
const label = (s: Sku) => String(s.variant_label || s.internal_sku);
const amount = (s: Sku) => Number.isInteger(s.cost_current?.amount) ? Number(s.cost_current?.amount) : null;
const price = (s: Sku) => amount(s) === null ? "未录入" : numberText(amount(s));
const actorIdentity = () => typeof document==="undefined" ? {actor:"",role:""} : ({
  actor: document.querySelector<HTMLMetaElement>('meta[name="app-actor"]')?.content || "",
  role: document.querySelector<HTMLMetaElement>('meta[name="app-role"]')?.content.toLowerCase() || "",
});

// Only join two views of the same revision. No parsing the display name to infer SKU membership.
function groupPrices(rows: Sku[], structure?: Workspace) {
  const dimensions = new Map<string, { id:string; name:string; size:string }>();
  const ambiguous = new Set<string>();
  for (const style of structure?.styles ?? []) {
    for (const v of style.variants) {
      const sku = v.internal_sku;
      if (!sku) continue;
      if (dimensions.has(sku)) ambiguous.add(sku);
      const color = v.dimensions.color || "";
      const size = v.dimensions.size || "";
      const display = (value:string) => value.replaceAll("_"," ").trim();
      const parts = [display(style.name), display(color)].filter(Boolean);
      const name = parts.filter((part,i)=>!i || part.toLowerCase() !== parts[0]!.toLowerCase()).join(" · ");
      dimensions.set(sku,{id: JSON.stringify([style.style_id,color]), name,
        size: size === "one_size" ? "均码" : display(size).toUpperCase()});
    }
  }
  const groups = new Map<string,Group>();
  for (const s of rows) {
    const d = dimensions.get(s.internal_sku);
    const grouped = d?.name && d.size && !ambiguous.has(s.internal_sku);
    const id = grouped ? JSON.stringify([d.id,s.status]) : "sku:"+s.internal_sku;
    const group:Group = groups.get(id) ?? {id,name: grouped ? d.name : label(s),members:[],sizes:[]};
    group.members.push(s);
    if (grouped) group.sizes.push(d.size);
    groups.set(id,group);
  }
  return Array.from(groups.values());
}

function History({sku}:{sku:Sku}) {
  const entries = [...(sku.cost_history ?? [])].sort((a,b)=>String(b.created_at).localeCompare(String(a.created_at)));
  return <div className="pcost-history">
    <small>SKU {sku.internal_sku}</small>
    {entries.map((entry,i)=><div className="pcost-record" key={i}>
      <time>{timeText(entry.created_at)}</time>
      <strong>{numberText(entry.amount)} {String(entry.currency || "CLP")}</strong>
      <span>{String(entry.reason || "")}</span>
      <small>{String(entry.created_by || "")}
        {entry.receipt_reference ? " · 凭证 "+String(entry.receipt_reference) : ""}
        {entry.set_as_current === false && " · 仅记入历史"}</small>
    </div>)}
    {!entries.length && <p>暂无历史记录</p>}
  </div>;
}

function PriceRow({group, productKey, edit}: {group: Group; productKey: string; edit?: (editor:Editor)=>void}) {
  const [expanded,setExpanded] = useState(false);
  const first = group.members[0]!;
  const hash = group.members.find(s=>typeof s.thumbnail_sha256==="string")?.thumbnail_sha256;
  const bands = new Map<string, {rows:Sku[]; sizes:string[]}>();
  group.members.forEach((s,i)=>{
    const id=JSON.stringify([amount(s),s.cost_current?.currency]);
    const band=bands.get(id) ?? {rows:[] as Sku[],sizes:[] as string[]};
    band.rows.push(s);
    if(group.sizes[i])band.sizes.push(group.sizes[i]!);
    bands.set(id,band);
  });
  return <article className="pcost-item">
    <div className="pcost-line">
      <button className="pcost-product" aria-expanded={expanded} title="查看 SKU 与成本记录" onClick={()=>setExpanded(!expanded)}>
        <span className="pcost-arrow" aria-hidden="true"/>
        {typeof hash==="string" && <img key={hash} loading="lazy" alt="" onError={e=>{e.currentTarget.hidden=true;}}
          src={`/api/v1/products/${encodeURIComponent(productKey)}/gallery/${encodeURIComponent(hash)}?rendition=thumbnail`}/>}
        <span>{group.name}</span>
      </button>
      <div className="pcost-bands">
        {Array.from(bands,([key,{rows,sizes}])=>{
          const current=rows[0]!;
          const missing=amount(current)===null;
          const action=missing?"录入":"修改";
          const scope=[group.name,sizes.join(" / ")].filter(Boolean).join(" · ");
          return <div className="pcost-band" key={key}>
            <div className="pcost-sizes">{sizes.map((size,i)=>{
              const s=rows[i]!;
              return edit ? <button key={s.internal_sku} aria-label={"仅"+action+" "+label(s)}
                title={"只"+action+" "+size+" 的采购成本"} onClick={()=>edit({title:label(s),rows:[s]})}>{size}</button> :
                <span key={s.internal_sku}>{size}</span>;
            })}</div>
            <span className={missing?"pcost-blank":"pcost-price"}>{price(current)}</span>
            {edit && <button className="pcost-link" aria-label={action+" "+scope}
              onClick={()=>edit({title:scope,rows})}>{action}</button>}
          </div>;
        })}
      </div>
    </div>
    {expanded && (group.members.length>1 ? <div className="pcost-members">
      {group.members.map((s,i)=><div className="pcost-member" key={s.internal_sku}>
        <details>
          <summary>{group.sizes[i]} <small>{s.internal_sku}</small> <span>成本记录</span></summary>
          <History sku={s}/>
        </details>
        <b>{price(s)}</b>
        {edit && <button className="pcost-link" onClick={()=>edit({title:label(s),rows:[s]})}>
          {amount(s)===null?"只录":"只改"} {group.sizes[i]}</button>}
      </div>)}
    </div> : <History sku={first}/>)}
  </article>;
}
function CostDialog({title,children,onClose,busy}:{
  title:string; children:ReactNode; onClose:()=>void; busy:boolean;
}) {
  const ref=useRef<HTMLDialogElement>(null);
  useEffect(()=>{
    const el=ref.current!;
    if(el.showModal) el.showModal(); else el.setAttribute("open","");
    return ()=>el.close?.();
  },[]);
  useEffect(()=>{
    const el=ref.current!;
    el.scrollTop=0;
    (el.querySelector<HTMLElement>("form:not([hidden]) [data-focus]") ?? el.querySelector("h2"))?.focus({preventScroll:true});
  },[title]);
  return <dialog ref={ref} className="pcost-dialog" aria-labelledby="pcost-title"
    onCancel={e=>{e.preventDefault();if(!busy)onClose();}}>
    <header><h2 id="pcost-title" tabIndex={-1}>{title}</h2>
      <button className="pcost-close" aria-label="关闭" disabled={busy} onClick={onClose}>×</button>
    </header>
    {children}
  </dialog>;
}

function CostEditor({editor, onPreview, onCancel, hidden}:{
  editor:Editor; onPreview:(items:BatchDraft["items"])=>void; onCancel:()=>void; hidden:boolean;
}) {
  const {rows}=editor;
  const [selection,select]=useState(()=>rows.map(s=>s.internal_sku));
  const [common,setCommon]=useState("");
  const [separate,setSeparate]=useState(false);
  const [values,setValues]=useState<Record<string,string>>({});
  const [reason,setReason]=useState("");
  const [custom,setCustom]=useState(false);
  const [receipt,setReceipt]=useState("");
  const [historyOnly,setHistoryOnly]=useState(false);
  const [error,setError]=useState("");
  const [showScope,setShowScope]=useState(false);
  const chosen=rows.filter(s=>selection.includes(s.internal_sku));
  const multi=rows.length>1;
  const valueFor=(sku:string)=>separate ? values[sku] ?? common : common;
  const prepare=()=>{
    const reasonError=validateReason(reason);
    for(const s of chosen){
      const parsed=parseInventoryInteger(valueFor(s.internal_sku),1);
      if(parsed.ok)continue;
      setError((separate ? label(s)+" · " : "")+parsed.message.replace("数量","采购单价").replace("非负整数","大于 0 的整数单价"));
      document.getElementById(separate ? "price-"+s.internal_sku : "pcost-amount")?.focus();
      return;
    }
    if(reasonError){setError(reasonError);document.getElementById(custom?"pcost-reason":"pcost-reason-options")?.focus();return;}
    const build=buildBatchItems({skus:chosen,action:"record_cost",reason,makeKey:newInventoryRequestKey,
      values:Object.fromEntries(chosen.map(s=>[s.internal_sku,valueFor(s.internal_sku)]))});
    if(!build.ok){setError(build.message);return;}
    setError("");
    onPreview(build.items.map(item=>{
      const body={...item.body,set_as_current:!historyOnly,...(receipt.trim()?{receipt_reference:receipt.trim()}:{})};
      return {...item,body,bodyText:JSON.stringify(body)};
    }));
  };
  return <form hidden={hidden} onSubmit={e=>{e.preventDefault();prepare();}} onChange={()=>setError("")}>
    <div className="pcost-body">
      <div className="pcost-scope">
        <strong>{editor.title}</strong>
        {multi ? <button className="pcost-link" type="button" aria-expanded={showScope} onClick={()=>setShowScope(!showScope)}>
          已选 {chosen.length} / {rows.length} 个规格 {showScope?"⌃":"⌄"}</button> :
          <span>当前 {price(rows[0]!)}{amount(rows[0]!)!==null && " CLP"}</span>}
      </div>
      {multi && showScope && <div className="pcost-picker">
        <label><input type="checkbox" checked={chosen.length===rows.length}
          ref={el=>{if(el)el.indeterminate=chosen.length>0 && chosen.length<rows.length;}}
          onChange={e=>select(e.target.checked?rows.map(s=>s.internal_sku):[])}/>全选</label>
        {rows.map(s=><label key={s.internal_sku}><input type="checkbox" checked={selection.includes(s.internal_sku)}
          onChange={e=>select(e.target.checked?[...selection,s.internal_sku]:selection.filter(k=>k!==s.internal_sku))}/>
          <span>{label(s)} <small>{s.internal_sku}</small></span><b>{price(s)}</b></label>)}
      </div>}
      <div className="pcost-field-title"><strong>{multi&&!separate ? "统一采购单价" : "采购单价"}</strong>
        {multi && <button className="pcost-link" type="button" onClick={()=>{setError("");setShowScope(false);setSeparate(!separate);}}>
          {separate?"统一填写":"分别填写"}</button>}</div>
      {separate ? <div className="pcost-individual">{chosen.map(s=><label key={s.internal_sku}>
        <span>{label(s)}<small>当前 {price(s)}</small></span>
        <input id={"price-"+s.internal_sku} aria-label={s.internal_sku+" 采购成本"} inputMode="numeric"
          placeholder="CLP" value={valueFor(s.internal_sku)} onChange={e=>setValues({...values,[s.internal_sku]:e.target.value})}/>
      </label>)}</div> : <label className="pcost-amount"><input data-focus id="pcost-amount" inputMode="numeric" aria-label="采购单价"
        placeholder="输入金额" autoComplete="off" value={common} onChange={e=>setCommon(e.target.value)}/><span>CLP / 件</span></label>}
      <fieldset className="pcost-presets" id="pcost-reason-options" tabIndex={-1}>
        <legend>原因</legend>
        <div>{["首次录入","采购价变动","修正录入","其他"].map(r=><button type="button" aria-pressed={r==="其他"?custom:!custom && reason===r}
          key={r} onClick={()=>{if(custom && r==="其他")return;setCustom(r==="其他");setReason(r==="其他"?"":r);setError("");}}>{r}</button>)}</div>
        {custom && <input autoFocus aria-label="原因" id="pcost-reason" maxLength={500} placeholder="填写原因" value={reason} onChange={e=>setReason(e.target.value)}/>}
      </fieldset>
      <details className="pcost-options">
        <summary>更多选项{receipt.trim() && " · 已填凭证"}{historyOnly && " · 仅记入历史"}</summary>
        <label>凭证编号<input value={receipt} maxLength={200} onChange={e=>setReceipt(e.target.value)}/></label>
        <label><input type="checkbox" checked={historyOnly} onChange={e=>setHistoryOnly(e.target.checked)}/>仅记入历史，不改当前单价</label>
      </details>
    </div>
    {error && <p role="alert">{error}</p>}
    <footer><button type="button" onClick={onCancel}>取消</button><button className="pcost-primary" disabled={!chosen.length}>核对变更</button></footer>
  </form>;
}

function loadDraft(storageKey:string, productKey:string, actor:string):BatchDraft|null {
  try {
    const parsed=parseBatchDraft(sessionStorage.getItem(storageKey), productKey, actor);
    if(!parsed || (!parsed.invalid && parsed.items.every(i=>i.body.action==="record_cost"))) return parsed;
  } catch { /* Without recovery storage, keep the page read-only. */ }
  return {version:1, productKey, actor, items:[], invalid:true};
}

function Review({draft,skus,busy}:{draft:BatchDraft;skus:Sku[];busy:boolean}) {
  const first=draft.items[0]!.body;
  const completed=draft.items.filter(i=>i.status==="succeeded").length;
  const bySku=new Map(skus.map(s=>[s.internal_sku,s]));
  const history=first.set_as_current===false;
  return <div className="pcost-body">
    <div className="pcost-scope">
      <strong>{busy ? "已保存 "+completed+" / "+draft.items.length : "共 "+draft.items.length+" 个规格"}</strong>
      <span>{history?"仅记入历史，不改当前单价":"更新当前单价"} · CLP / 件</span>
    </div>
    <div className="pcost-changes">
      {draft.items.map(({body,key,status,message})=>{
        const s=bySku.get(body.internal_sku);
        return <div className="pcost-change" key={key}>
          <span>{s?label(s):body.internal_sku}{s && <small>{s.internal_sku}</small>}</span>
          {!history && <span className="pcost-old">{s?price(s):"—"}</span>}
          {!history && <span aria-label="调整为">→</span>}
          <strong>{numberText(body.amount)}</strong>
          {status!=="pending" && <small>{({succeeded:"已保存",unknown:busy?"正在保存":"结果未知",failed:"保存失败"})[status]}</small>}
          {message && status!=="succeeded" && <small className="pcost-problem">{message}</small>}
        </div>;
      })}
    </div>
    <div className="pcost-note">原因 {first.reason}{first.receipt_reference && <div>凭证 {first.receipt_reference}</div>}</div>
  </div>;
}

export function ProductCostPage({productKey}:{productKey:string}) {
  const {actor,role}=actorIdentity();
  return <PurchaseCost key={JSON.stringify([productKey,actor,role])} productKey={productKey} actor={actor} role={role}/>;
}

function PurchaseCost({productKey,actor,role}:{productKey:string;actor:string;role:string}) {
  const storageKey=inventoryStorageKey(actor,productKey,"batch");
  const [workspace,setWorkspace]=useState<JsonRecord>();
  const [structure,setStructure]=useState<Workspace>();
  const [loading,setLoading]=useState(true);
  const [error,setError]=useState("");
  const [status,setStatus]=useState("");
  const [query,setQuery]=useState("");
  const [onlyMissing,setOnlyMissing]=useState(false);
  const [editor,setEditor]=useState<Editor|null>(null);
  const [draft,setDraft]=useState(()=>loadDraft(storageKey,productKey,actor));
  const [minimized,setMinimized]=useState(false);
  const [busy,setBusy]=useState(false);
  const [saveError,setSaveError]=useState("");
  const controller=useRef<AbortController|null>(null);
  const mounted=useRef(false);
  const load=useCallback((reconcile=false)=>{
    controller.current?.abort();
    const request=new AbortController();
    controller.current=request;
    const {signal}=request;
    void apiRequest("/api/v1/products/"+encodeURIComponent(productKey)+"/media-workspace",{signal,schema:workspaceEnvelopeSchema})
      .then(r=>{if(!signal.aborted)setStructure(r.data);})
      .catch(()=>{if(!signal.aborted)setStructure(undefined);});
    return fetchInventoryWorkspace(productKey,{signal}).then(data=>{
      if(signal.aborted)return;
      if(data.product_key!==productKey || !Array.isArray(data.skus))throw new Error("商品成本信息不完整，请重新读取。");
      setWorkspace(data);
      if(reconcile)setDraft(prev=>prev && {...prev,refreshed:true});
    }).catch(cause=>{
      if(!signal.aborted)setError(cause instanceof Error?cause.message:"读取采购成本失败。");
    }).finally(()=>{if(!signal.aborted)setLoading(false);});
  },[productKey]);
  const read=(reconcile=false)=>{
    setLoading(true); setError("");
    setDraft(prev=>prev && {...prev,refreshed:false});
    return load(reconcile);
  };
  useEffect(()=>{
    mounted.current=true;
    void load();
    return ()=>{mounted.current=false; controller.current?.abort();};
  },[load]);

  const rows=(workspace?.skus ?? []) as Sku[];
  const active=rows.filter(s=>s.status==="active");
  const archived=rows.filter(s=>s.status!=="active");
  const missing=active.filter(s=>amount(s)===null);
  const prices=active.map(amount).filter((n):n is number=>n!==null);
  const low=Math.min(...prices), high=Math.max(...prices);
  const version=structure?.product_key===productKey && structure.revision_id===workspace?.revision_id?structure:undefined;
  const search=query.trim().toLowerCase();
  const matches=(s:Sku)=>!search || [label(s),label(s).replaceAll("_"," "),s.internal_sku].some(t=>t.toLowerCase().includes(search));
  const visible=(onlyMissing?missing:active).filter(matches);
  const groups=groupPrices(visible,version);
  const canWrite=!!actor && role!=="viewer" && (workspace?.capabilities as JsonRecord)?.record_cost===true;
  const editable=canWrite && !loading && !busy && !draft && !error;
  const open=!!editor || (!!draft && !draft.invalid && !minimized);
  const edit=(target:Editor)=>{setStatus("");setSaveError("");setEditor(target);setMinimized(false);};
  const editMany=(items:Sku[],title:string)=>edit({rows:items,title:items.length===1?label(items[0]!):title});
  const persist=(next:BatchDraft)=>{
    if(next.productKey!==productKey || next.actor!==actor)throw new Error("商品或操作人已变化，已停止写入。");
    sessionStorage.setItem(storageKey,JSON.stringify(next));
    setDraft({...next});
  };
  const preview=(items:BatchDraft["items"])=>{
    if(!editable || !items.length)return;
    setDraft({version:1,productKey,actor,items});
    setSaveError("");
  };
  const close=(back=false)=>{
    if(busy)return;
    if(editor && draft)setDraft(null);
    setSaveError("");
    if(!back){setEditor(null);setMinimized(true);}
  };
  const validTargets=draft?.items.every(i=>i.status==="succeeded" || active.some(s=>s.internal_sku===i.body.internal_sku));
  const canSave=draft && !draft.invalid && !busy && !loading && !error && canWrite && validTargets &&
    !draft.items.some(i=>i.status==="failed") && (editor || draft.refreshed);
  const submit=async ()=>{
    if(!draft || !canSave || draft.items.some(i=>i.body.action!=="record_cost"))return;
    const identity=actorIdentity();
    if(identity.actor!==actor || identity.role!==role){
      setSaveError("操作人或权限已变化，请刷新页面后核对。");
      return;
    }
    // Preview stays local to the form. Only confirmed requests enter the recovery queue.
    try {persist(draft);}
    catch {setSaveError("无法保存本次请求，未提交更改。");return;}
    setBusy(true);setEditor(null);setSaveError("");
    try {
      const result=await runBatch({...draft,refreshed:false},async(bodyText,key)=>
        postInventoryAction(productKey,{body:JSON.parse(bodyText),key}),persist,()=>mounted.current);
      if(result.items.every(i=>i.status==="succeeded")){
        sessionStorage.removeItem(storageKey);
        if(!mounted.current)return;
        setDraft(null);
        setStatus(result.items[0]!.body.set_as_current===false
          ?"已记录 "+result.items.length+" 个规格的历史成本，当前单价未变"
          :"已保存 "+result.items.length+" 个规格的采购成本");
        await read();
      }
    } catch(cause){setSaveError(cause instanceof Error?cause.message:"未完成保存，请刷新后核对。");}
    finally {setBusy(false);}
  };
  return <main className="purchase-cost" id="main" tabIndex={-1}>
    <header className="pcost-top">
      <h1>采购成本</h1>
      <button className="pcost-refresh" disabled={busy||loading} aria-label="刷新成本" title="刷新成本"
        onClick={()=>{setStatus("");void read();}}>
        <svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
          <path d="M21 4v6h-6M3 20v-6h6M4 9a8.5 8.5 0 0 1 16-1l1 2M20 15a8.5 8.5 0 0 1-16 1l-1-2"/>
        </svg>
      </button>
      {canWrite && (!draft || open) && <button className="pcost-primary" disabled={!editable || !visible.length}
        onClick={()=>editMany(visible,search||onlyMissing?"筛选结果":"全部规格")}>
        {search||onlyMissing?"设置筛选项（"+visible.length+"）":"批量设置"}</button>}
      {draft && !draft.invalid && !open && <button className="pcost-primary" onClick={()=>setMinimized(false)}>继续核对</button>}
    </header>
    {draft?.invalid && <p role="alert">无法验证本地恢复记录，已保留原记录并暂停写入。</p>}
    {!open && error && <p role="alert">{error} <button onClick={()=>void read()}>重试</button></p>}
    {workspace && !canWrite && <p>当前账号仅可查看采购成本。</p>}
    {loading && !workspace && <p role="status">正在读取采购成本…</p>}
    {status && <p className="pcost-saved" role="status">{status}</p>}
    {workspace && <>
      <section className="pcost-overview" aria-label="当前采购单价">
        <div><strong>{prices.length?numberText(low)+(low===high?"":" – "+numberText(high)):"未录入"}</strong>
          {!!prices.length && <span>CLP / 件</span>}</div>
        <div className="pcost-coverage">
          <span>已录入 <b>{prices.length} / {active.length}</b> 个规格</span>
          <progress aria-label="成本录入进度" max={active.length||1} value={prices.length}/>
        </div>
        {canWrite && (!draft || open) && !search && missing.length>0 && <button className="pcost-fill" disabled={!editable}
          onClick={()=>editMany(missing,"所有未录入的规格")}>补齐 {missing.length} 项</button>}
      </section>
      {active.length>0 && <div className="pcost-filter">
        <div role="group" aria-label="录入状态">
          <button aria-pressed={!onlyMissing} onClick={()=>setOnlyMissing(false)}>全部</button>
          <button aria-pressed={onlyMissing} onClick={()=>setOnlyMissing(true)}>未录入 {missing.length}</button>
        </div>
        <label>
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true"><circle cx="10" cy="10" r="6.5"/><path d="m15 15 6 6"/></svg>
          <input type="search" aria-label="搜索款色、尺码或 SKU" placeholder="搜索款色、尺码或 SKU" value={query} onChange={e=>setQuery(e.target.value)}/>
        </label>
      </div>}
      {groups.length>0 ? <section className="pcost-list" aria-label="采购单价明细">
        <div className="pcost-line pcost-head"><span>款式 / 颜色</span><span>尺码</span><span>单价（CLP）</span></div>
        {groups.map(group=><PriceRow key={group.id} group={group} productKey={productKey} edit={editable || (open && canWrite)?edit:undefined}/>)}
      </section> : <p className="pcost-empty">{!active.length?"暂无可录入的规格":onlyMissing&&!missing.length?"所有规格已录入成本":"没有匹配的规格"}
        {(onlyMissing||search) && <button className="pcost-link" onClick={()=>{setQuery("");setOnlyMissing(false);}}>查看全部</button>}</p>}
      {archived.length>0 && <details className="pcost-archive">
        <summary>已归档规格（{archived.length}）</summary>
        {groupPrices(archived,version).map(group=><PriceRow key={group.id} group={group} productKey={productKey}/>)}
      </details>}
    </>}
    {open && <CostDialog title={draft ? busy?"正在保存采购成本":editor?"确认采购成本":"核对未完成的成本记录":
      editor!.rows.every(s=>amount(s)===null)?"录入采购成本":"修改采购成本"} busy={busy} onClose={()=>close()}>
      {editor && <CostEditor editor={editor} hidden={!!draft} onPreview={preview} onCancel={()=>close()}/>}
      {draft && <>
        <Review draft={draft} skus={rows} busy={busy}/>
        {error && <p role="alert">{error}</p>}
        {!busy && !editor && !loading && !error && <p className="pcost-recover">
          {!canWrite?"当前账号不可修改成本。":!validTargets?"商品规格已变化，已停止写入。":
          draft.items.some(i=>i.status==="failed")?"保存失败，已保留原始记录。":
          draft.refreshed?"已刷新当前成本。恢复时沿用原请求，跳过已保存的规格。":"请先刷新成本，核对已保存的规格。"}
        </p>}
        <footer>
          {editor?<button onClick={()=>close(true)}>返回修改</button>:
            <button disabled={loading||busy} onClick={()=>void read(true)}>刷新成本核对</button>}
          {!busy && !editor && !draft.invalid && draft.refreshed && !error && !loading &&
            draft.items.some(i=>i.status==="failed") && !draft.items.some(i=>i.status==="unknown") &&
            <button onClick={()=>{
              sessionStorage.removeItem(storageKey);setDraft(null);setMinimized(true);setSaveError("");
            }}>结束本次录入，保留已保存项</button>}
          <button className="pcost-primary" disabled={!canSave} onClick={()=>void submit()}>
            {busy?"保存中…":editor?"确认保存":"恢复未完成项"}</button>
        </footer>
      </>}
      {saveError && <p role="alert">{saveError}</p>}
    </CostDialog>}
  </main>;
}
