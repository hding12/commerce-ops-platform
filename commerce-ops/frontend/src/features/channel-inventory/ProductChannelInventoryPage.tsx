import { PauseInfo } from "./PauseInfo";
import { useInventoryHeroes } from "./inventoryHeroes";
import { useCallback, useEffect, useMemo, useRef, useState, type CSSProperties } from "react";
import { Link } from "react-router-dom";
import { apiRequest } from "../../shared/api/client";
import {
  type PausedAction, fetchChannelAccounts, fetchChannelCatalog, fetchChannelPlans, readChannelInventory,
  previewChannelInventory, confirmChannelPlan, fetchChannelPlan, reconcileChannelPlan,
  newChannelInventoryKey, ChannelInventoryError,
} from "./channelInventoryApi";
import { makeReadTargets, supportsChannelInventory, targetKey, safeImageUrl } from "./channelInventoryModel";
import type { CatalogRow, ChannelAccount, JsonRecord } from "./channelInventoryModel";
import { workspaceEnvelopeSchema } from "../product-structure-manage/productStructureManageDomain";
import "./productChannelInventory.css";

type Cell = { row: CatalogRow; live: JsonRecord; quantity: number | null; canWrite: boolean; draft: string; status?: string; error?: string };
type Intent = { version: 1; actor: string; accountKey: string; kind: "preview" | "confirm" | "reconcile"; key: string; body: JsonRecord; planId?: string; expectedVersion?: number };
type Pending = Intent | { invalid: true; accountKey: string };
const obj = (v: unknown): JsonRecord => v && typeof v === "object" && !Array.isArray(v) ? v as JsonRecord : {};
const arr = (v: unknown): JsonRecord[] => Array.isArray(v) ? v.filter(x => x && typeof x === "object" && !Array.isArray(x)) as JsonRecord[] : [];
const meta = (name: string) => document.querySelector<HTMLMetaElement>(`meta[name="${name}"]`)?.content || "";
const intentKey = (actor: string, account: string, kind: string) => `commerce-ops:channel-inventory:${encodeURIComponent(actor)}:${encodeURIComponent(account)}:${kind}`;
const cellKey = (account: string, row: CatalogRow) => `${account}:${targetKey(row.external_listing_id, row.external_member_id)}`;
const kinds = ["confirm", "reconcile", "preview"] as const;
const sameIds = (a: unknown, b: unknown) => Array.isArray(a) && Array.isArray(b) && JSON.stringify([...a].sort()) === JSON.stringify([...b].sort());
const uncertain = (plan: JsonRecord) => ["RUNNING", "UNKNOWN"].includes(String(plan.status)) || arr(plan.rows).some(r => ["SENDING", "UNKNOWN"].includes(String(r.status)));
function clearPlanIntents(actor: string, account: string, planId: string) {
  for (const kind of kinds) {
    const raw = sessionStorage.getItem(intentKey(actor, account, kind));
    if (raw && obj(JSON.parse(raw)).planId === planId) sessionStorage.removeItem(intentKey(actor, account, kind));
  }
}
function readPending(actor: string, account: string): Pending | null {
  try {
    for (const kind of kinds) {
      const raw = sessionStorage.getItem(intentKey(actor, account, kind));
      if (!raw) continue;
      const value = obj(JSON.parse(raw));
      if (value.version !== 1 || value.actor !== actor || value.accountKey !== account || value.kind !== kind || typeof value.key !== "string" || !value.key || !value.body || Array.isArray(value.body) || typeof value.body !== "object") throw new Error();
      if (kind !== "preview" && (typeof value.planId !== "string" || !value.planId)) throw new Error();
      return value as Intent;
    }
    return null;
  } catch { return { invalid: true, accountKey: account }; }
}
function soldOut(cell: Cell) {
  if (cell.row.isParis) return cell.live.listing_status === "active" && cell.quantity === 0 && cell.canWrite;
  return cell.live.listing_status === "paused" && cell.live.pause_reason === "out_of_stock";
}
function sellerPaused(cell: Cell) {
  return cell.live.listing_status === "paused" && cell.live.pause_reason === "paused_by_seller";
}
function manualShortage(cell: Cell) {
  return sellerPaused(cell) && cell.quantity === 0;
}
function isPauseNotice(message?: string) {
  return message === "已暂停" || message === "已停用";
}
function inactive(cell: Cell) {
  if (soldOut(cell)) return false;
  return ["paused", "closed", "deleted", "inactive", "disabled"].includes(String(cell.live.listing_status).toLowerCase());
}

function StockLinks({cell}:{cell:Cell}) {
  const ids = Array.isArray(cell.live.affected_item_ids) ? cell.live.affected_item_ids.map(String) : [];
  if (ids.length < 2 || cell.live.group_verified !== true) return null;
  const closed = new Set(Array.isArray(cell.live.closed_item_ids) ? cell.live.closed_item_ids.map(String) : []);
  const shared = ids.filter(id => !closed.has(id));
  return <details className="pci-shared">
    <summary>{shared.length > 1 ? shared.length+" 条刊登同步改库存" : "已关闭的关联刊登"}</summary>
    {shared.length > 1 && <span>{shared.join("、")} 使用同一份库存，数量不累加。</span>}
    {ids.filter(id=>closed.has(id)).map(id=><span key={id}>{id} 已关闭，不会重新上架。</span>)}
  </details>;
}

function unavailableReason(live: JsonRecord, paris: boolean): string {
  const approval = String(live.approval_status || "");
  if (approval === "rejected") return `审核未通过：${String(live.rejection_reason || "平台未提供拒审原因")}`;
  if (approval === "pending") return "待审核，暂不可修改库存";
  const status = String(live.listing_status || "").toLowerCase();
  if (["closed", "deleted"].includes(status)) return "刊登已关闭，无法修改库存";
  if (live.http_status === 429) return "渠道限流，请稍后重试";
  if (live.pause_reason === "paused_by_seller") return "手动暂停 · 只读";
  if (live.pause_reason === "out_of_stock") return "暂不可补货";
  if (status === "paused") return paris ? "已停用" : "已暂停";
  if (paris && live.variant_status === "DISABLED") return "变体已停用";
  if (["disabled", "inactive"].includes(status)) return "刊登已停用，当前不支持修改库存";
  if (String(live.variant_status || "").toUpperCase() === "LOCKED") return "渠道已锁定此变体，暂不可修改库存";
  if (live.quantity === null || live.quantity === undefined) return "库存读取失败，请刷新重试";
  if (live.group_verified === false) return "渠道关联尚未核实，暂不可修改库存";
  return "渠道状态尚未确认，暂不可修改库存";
}
function cellFrom(row: CatalogRow, live: JsonRecord, error?: string): Cell {
  const q = typeof live.quantity === "number" && Number.isSafeInteger(live.quantity) && live.quantity >= 0 ? live.quantity : null;
  const paris = row.isParis === true;
  const restricted = paris && (live.listing_status !== "active" ||
    ["pending", "rejected"].includes(String(live.approval_status)) ||
    ["LOCKED", "DISABLED"].includes(String(live.variant_status).toUpperCase()));
  const canWrite = !restricted && q !== null && (live.pause_reason === "paused_by_seller"
    ? live.can_manage_paused === true && live.listing_status === "paused"
    : live.can_write === true) && typeof live.stock_identity === "string" && !!live.stock_identity && typeof live.fingerprint === "string" && !!live.fingerprint && ["active", "paused"].includes(String(live.listing_status)) && live.group_verified === true;
  return { row, live, quantity: q, draft: q === null ? "" : String(q), canWrite, error: error || (canWrite ? undefined : unavailableReason(live, paris)) };
}

// Display hints only. Never persist a fingerprint, write capability or draft.
const recent = new Map<string, { quantity:number; until:number }>();
let recentEpoch = 0;
export function forgetInventoryHints() {
  recentEpoch++;
  recent.clear();
}

function thumbnail(product:string, variant:JsonRecord, images?:Map<string,string>) {
  const sha=images?.get(JSON.stringify([variant.internal_sku,variant.variant_id])) ?? images?.get(JSON.stringify([null,variant.variant_id]));
  return typeof sha==="string" && /^[a-f0-9]{64}$/i.test(sha)
    ? `/api/v1/products/${encodeURIComponent(product)}/gallery/${sha}?rendition=thumbnail` : "";
}

// The DOM reflects filters, collapsed colours and scroll position. Before the first
// paint (or in a background tab) use style/colour order from the product itself.
function displayOrder(grid:HTMLElement|null, fallback:Map<string,number>) {
  const rank=new Map<string,number>();
  if(!grid)return fallback;
  const box=grid.getBoundingClientRect();
  const top=Math.max(0,box.top+54), bottom=Math.min(window.innerHeight,box.bottom);
  grid.querySelectorAll<HTMLElement>(".pci-lines:not([hidden]) .pci-row[data-sku]").forEach((row,index)=>{
    const rect=row.getBoundingClientRect();
    const distance=Math.max(0,top-rect.bottom,rect.top-bottom);
    rank.set(row.dataset.sku!,distance*10000+index);
  });
  return rank.size?rank:fallback;
}

function readSpecs(key:string, signal?:AbortSignal) {
  return apiRequest(`/api/v1/products/${encodeURIComponent(key)}/media-workspace`,{signal,schema:workspaceEnvelopeSchema});
}
// Single-use navigation preload. Never reuse a stock response or a different user's data.
let warm: {key:string;actor:string;request:ReturnType<typeof readSpecs>}|undefined;
export function prepareInventory(key:string) {
  const actor=meta("app-actor");
  if(!actor || (warm?.key===key && warm.actor===actor))return;
  const request=readSpecs(key);
  warm={key,actor,request};
  const clear=()=>{if(warm?.request===request)warm=undefined;};
  void request.catch(clear);
  window.setTimeout(clear,3000);
}
function openSpecs(key:string,actor:string,signal:AbortSignal,initial:boolean) {
  if(initial && warm?.key===key && warm.actor===actor){
    const request=warm.request;
    warm=undefined;
    return request;
  }
  return readSpecs(key,signal);
}

export function ProductChannelInventoryPage({ productKey }: { productKey: string }) {
  const grid = useRef<HTMLElement>(null);
  const actor = meta("app-actor");
  const writable = !!actor && ["publisher", "admin"].includes(meta("app-role").toLowerCase());
  const [accounts, setAccounts] = useState<ChannelAccount[]>([]);
  const [structure, setStructure] = useState<JsonRecord[]>([]);
  const [cells, setCells] = useState<Record<string, Cell>>({});
  const [accountErrors, setAccountErrors] = useState<Record<string, string>>({});
  const [pending, setPending] = useState<Record<string, Pending>>({});
  const [busyAccounts, setBusyAccounts] = useState<string[]>([]);
  const busy = useRef(new Set<string>());
  const [loading, setLoading] = useState(true);
  const [catalogs, setCatalogs] = useState<Record<string, string>>({});
  const drafts = useRef<Record<string, string>>({});
  const [message, setMessage] = useState("");
  const [updatedAt, setUpdatedAt] = useState("");
  const [reload, setReload] = useState(0);
  const [folded, setFolded] = useState(new Set<string>());
  const [showIds, setShowIds] = useState(false);
  const [query, search] = useState("");
  const [sizes, setSizes] = useState<string[]>([]);
  const stopBatch = useRef(false);
  const [filter, view] = useState("全部");
  const [selection, select] = useState<string[]>([]);
  const [store, setStore] = useState("");
  const [amount, setAmount] = useState("");
  const [batch, setBatch] = useState("");
  const [photo, zoom] = useState("");
  const [records, history] = useState<string[] | null>(null);
  const images=useInventoryHeroes(productKey,reload);
  const [scope, setScope] = useState<{account:string; ids?:string[]} | null>(null);
  const generation = useRef(0);
  const demand = useRef(new Set<() => void>());
  const waiting = useRef(new Map<string, Set<string>>());
  const needAll = useRef(false);
  useEffect(() => {
    needAll.current = filter === "缺货" || filter === "异常" || selection.length > 0;
    let frame = 0;
    const wake = () => {
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(() => demand.current.forEach(run => run()));
    };
    wake();
    window.addEventListener("scroll",wake,true);
    window.addEventListener("resize",wake);
    return () => {
      cancelAnimationFrame(frame);
      window.removeEventListener("scroll",wake,true);
      window.removeEventListener("resize",wake);
    };
  }, [query,sizes,folded,filter,selection]);
  const refreshPending = useCallback((account: string) => {
    const value = readPending(actor, account);
    setPending(old => { const next = { ...old }; if (value) next[account] = value; else delete next[account]; return next; });
  }, [actor]);
  useEffect(() => {
    const id = ++generation.current;
    const remaining = scope ? waiting.current : new Map<string, Set<string>>();
    waiting.current = new Map();
    const requested = (key:string) => !scope || scope.account===key || !!remaining.get(key)?.size;
    const include = (key:string,item:string) => !scope ||
      (scope.account===key && (!scope.ids || scope.ids.includes(item))) || !!remaining.get(key)?.has(item);
    let inFlight=0, ready=false;
    const controller = new AbortController();
    let stopped = false;
    setLoading(true); setMessage(""); select([]);
    const affected = (c:Cell) => !scope || (c.row.channel_account_key === scope.account && (!scope.ids || scope.ids.includes(String(c.row.external_listing_id))));
    setCells(old => Object.fromEntries(Object.entries(old).map(([k,c]) => [k, affected(c) ? {...c,canWrite:false,status:undefined,error:"正在刷新"} : c])));
    setAccountErrors(old=>{ if(!scope)return {}; const copy={...old}; delete copy[scope.account]; return copy; }); setUpdatedAt("");
    void (async () => {
      try {
        const fallback=new Map<string,number>();
        const catalogs = new Map<string, Promise<Awaited<ReturnType<typeof fetchChannelCatalog>>>>();
        const epoch = recentEpoch;
        const [rawAccounts, workspace] = await Promise.all([
          fetchChannelAccounts(controller.signal).then(rows=>{
            if (stopped) return rows;
            const supported = rows.filter(a=>supportsChannelInventory(a.channel));
            setAccounts(supported);
            for (const account of supported) {
              const key = account.channel_account_key;
              if (!requested(key)) continue;
              const request = fetchChannelCatalog(key, controller.signal, productKey);
              // Specs may still be loading. Surface errors per account once both are ready.
              void request.catch(() => undefined);
              catalogs.set(key, request);
            }
            return rows;
          }),
          openSpecs(productKey,actor,controller.signal,reload===0).then(result=>{
            if(stopped || result.data.product_key!==productKey)return result;
            setStructure(result.data.styles as unknown as JsonRecord[]);
            for(const style of arr(result.data.styles)){
              if(style.status!=="active")continue;
              const colors=new Map<string,JsonRecord[]>();
              for(const v of arr(style.variants)){
                if(v.status!=="active")continue;
                const color=String(obj(v.dimensions).color||"默认颜色");
                if(!colors.has(color))colors.set(color,[]);
                colors.get(color)!.push(v);
              }
              for(const group of colors.values()){
                for(const v of group)fallback.set(String(v.internal_sku),fallback.size);
              }
            }
            return result;
          }),
        ]);
        if (stopped) return;
        if (workspace.data.product_key !== productKey) throw new Error("商品身份不匹配，已停止读取。");
        const available = rawAccounts.filter(a => supportsChannelInventory(a.channel));
        setAccounts(available); setStructure(workspace.data.styles as unknown as JsonRecord[]);
        const nextPending: Record<string, Pending> = {};
        available.forEach(a => { const item = readPending(actor, a.channel_account_key); if (item) nextPending[a.channel_account_key] = item; });
        setPending(nextPending);
        const errors: Record<string, string> = {};
        const publishCells = (patch: Record<string, Cell>) => {
          if (stopped || id !== generation.current) return;
          for (const [key, cell] of Object.entries(patch)) {
            if (cell.canWrite) {
              const lock = stockKey(cell);
              try {
                if (sessionStorage.getItem(lock)) storedLocks.current.add(lock);
                else storedLocks.current.delete(lock);
              } catch { storedLocks.current.add(lock); }
            }
            const draft = drafts.current[JSON.stringify([productKey, key])];
            if (draft !== undefined && cell.canWrite) cell.draft = draft;
          }
          setCells(old => {
            const merged = { ...old };
            for (const [key, cell] of Object.entries(patch)) {
              // A related ML listing may arrive after a verified shared-stock update.
              const saved = !!cell.live.stock_identity && Object.values(old).find(other =>
                other.status === "✓ 已更新" && other.row.channel_account_key === cell.row.channel_account_key &&
                other.live.stock_identity === cell.live.stock_identity);
              merged[key] = saved && cell.canWrite ? { ...cell, quantity: saved.quantity, draft: String(saved.quantity) } : cell;
            }
            return merged;
          });
        };
        await Promise.all(available.filter(a=>requested(a.channel_account_key)).map(async account => {
          const key = account.channel_account_key;
          try {
            const catalog = await catalogs.get(key)!;
            if (obj(catalog.account).channel_account_key !== key) throw new Error("店铺目录身份不匹配");
            // Catalog is local. Only this product's exact links may reach channel reads.
            const rows = arr(catalog.rows).filter(r => typeof r.external_listing_id === "string" && r.external_listing_id.trim() && r.product_key === productKey) as CatalogRow[];
            const allTargets = makeReadTargets(rows);
            const targets = allTargets.filter(t=>include(key,t.item_id));
            const placeholders: Record<string, Cell> = {};
            const hintKey = (row:CatalogRow) => JSON.stringify([actor, meta("app-role"), productKey,
              workspace.data.revision_id, key, cellKey(key,row), row.internal_sku, row.units_per_sale, row.packaging_name]);
            const allowHints = actor && workspace.data.revision_id && !nextPending[key];
            rows.filter(row=>include(key,String(row.external_listing_id))).forEach(row => {
              const hint = allowHints ? recent.get(hintKey(row)) : undefined;
              const prior = hint && hint.until > Date.now() ? hint.quantity : null;
              placeholders[cellKey(key,row)] = cellFrom({ ...row, channel_account_key:key },
                {quantity:prior, checkedAt:prior!==null && hint ? hint.until-120000 : undefined}, prior === null ? "正在读取" : "正在刷新");
            });
            if (stopped) return;
            setCells(old=>{
              const merged={...old};
              for(const [k,c] of Object.entries(old)) if(affected(c)&&c.row.channel_account_key===key&&!placeholders[k]) delete merged[k];
              for(const [k,c] of Object.entries(placeholders)) if(!merged[k]) merged[k]=c;
              return merged;
            });
            if (stopped) return;
            const original = nextPending[key];
            if (original && !("invalid" in original) && original.planId) {
              // A GET can retire a completed intent. Never replay a confirm or an unknown write.
              void fetchChannelPlan(key, original.planId, controller.signal).then(plan => {
                if (stopped || id !== generation.current || busy.current.has(key)) return;
                const current = readPending(actor, key);
                if (!current || "invalid" in current || current.key !== original.key || current.planId !== original.planId) return;
                if (plan.account_key !== key || plan.plan_id !== original.planId || !Array.isArray(plan.rows) ||
                    !plan.rows.length || !plan.rows.every(r => r && allTargets.some(t => targetKey(t.item_id, t.variation_id) === targetKey(r.item_id, r.variation_id)))) return;
                if (!["SUCCEEDED", "FAILED", "PARTIAL"].includes(String(plan.status)) || uncertain(plan)) return;
                clearPlanIntents(actor, key, original.planId!);
                refreshPending(key);
                if (plan.status !== "SUCCEEDED") setMessage(account.display_name + "：上次库存调整未全部成功，请查看最新库存。");
              }).catch(() => { /* keep the original request for manual verification */ });
            }
            setCatalogs(old => ({ ...old, [key]: productKey }));
            const paris = /^(paris|cencosud)$/i.test(String(account.channel));
            const skuByTarget=new Map(rows.map(row=>[targetKey(row.external_listing_id,row.external_member_id),String(row.internal_sku)]));
            const skuOf = (t: typeof targets[number]) => skuByTarget.get(targetKey(t.item_id,t.variation_id));
            const prioritize=(start:number)=>{
              const rank=displayOrder(grid.current,fallback);
              const score=(t:typeof targets[number])=>{
                if (scope?.account===key && scope.ids?.includes(t.item_id)) return -1;
                const sku=skuOf(t)||"";
                return rank.get(sku)??(1e12+(fallback.get(sku)??fallback.size));
              };
              const waiting=targets.slice(start).sort((a,b)=>score(a)-score(b));
              if(paris){
                const parent=new Map<string,number>();
                for(const t of waiting)if(!parent.has(t.item_id))parent.set(t.item_id,parent.size);
                waiting.sort((a,b)=>parent.get(a.item_id)!-parent.get(b.item_id)!);
              }
              targets.splice(start,waiting.length,...waiting);
              // A forced reload, filters that depend on stock, and pending saves need complete coverage.
              if ((!scope && reload>0) || needAll.current || nextPending[key] || fallback.size<=8) return true;
              if (scope?.account===key && (!scope.ids || scope.ids.includes(targets[start]!.item_id))) return true;
              if (rank===fallback || !grid.current?.getBoundingClientRect().height) return true;
              return score(targets[start]!) <= window.innerHeight*10000+9999;
            };
            // A slow batch should not stall the rest of a large grid.
            const lanes = paris ? (new Set(targets.map(t=>t.item_id)).size >= 5 ? 3 : 2)
              : fallback.size > 8 ? 2 : 1;
            let cursor = 0, running = 0;
            const deferred = new Set<string>();
            waiting.current.set(key,deferred);
            const worker = async () => {
              while (cursor < targets.length && !stopped) {
                if (cursor>0 && !grid.current && fallback.size>8) {
                  await new Promise<void>(resolve=>requestAnimationFrame(()=>resolve()));
                  if (stopped || cursor>=targets.length) break;
                }
                if (!prioritize(cursor)) break;
                const offset = cursor;
                // Keep the sizes of a Paris listing together and share its parent read.
                cursor += offset===0 && fallback.size>3 ? 3 : !paris && lanes===2 ? 6 : 8;
                if (paris) {
                  cursor = offset + 1;
                  while (cursor < targets.length && cursor - offset < 8 && targets[cursor]!.item_id === targets[offset]!.item_id) cursor++;
                } else if (cursor < targets.length) {
                  // SKU only guides scheduling. The gateway verifies actual shared stock.
                  const nextSku = skuOf(targets[cursor]!);
                  let boundary = cursor;
                  while (nextSku && boundary > offset && skuOf(targets[boundary - 1]!) === nextSku) boundary--;
                  // An oversized group must still make progress within the batch limit.
                  if (boundary > offset) cursor = boundary;
                }
                const chunk = targets.slice(offset, cursor);
                inFlight++;
                if (ready) setLoading(true);
                const next: Record<string, Cell> = {};
                try {
                  const response = await readChannelInventory(key, chunk, newChannelInventoryKey(), controller.signal);
                  for (const target of chunk) {
                    const matching = rows.filter(r => targetKey(r.external_listing_id, r.external_member_id) === targetKey(target.item_id, target.variation_id));
                    const live = arr(response.rows).filter(r => targetKey(r.item_id, r.variation_id) === targetKey(target.item_id, target.variation_id));
                    if (matching.length !== 1) continue;
                    const row = matching[0]!;
                    next[cellKey(key, row)] = live.length === 1
                      ? cellFrom({ ...row, channel_account_key: key, isParis: paris }, live[0]!)
                      : cellFrom({ ...row, channel_account_key: key }, {}, "渠道未返回该库存项；数量未知，可刷新重试");
                  }
                  if (!stopped && allowHints && epoch === recentEpoch) {
                    for (const cell of Object.values(next)) {
                      const identity = hintKey(cell.row);
                      recent.delete(identity);
                      if (cell.canWrite && cell.quantity !== null)
                        recent.set(identity, {quantity:cell.quantity, until:Date.now()+120000});
                    }
                    while (recent.size > 600) recent.delete(recent.keys().next().value!);
                  }
                  publishCells(next);
                } catch (error) {
                  const blocked = error instanceof ChannelInventoryError && [401, 403].includes(error.status || 0);
                  const message = error instanceof ChannelInventoryError && error.status === 500
                    ? (["storage_failure","storage_unavailable"].includes(error.reason || "") ? "库存存储暂不可用" : "服务读取失败")
                    : error instanceof Error ? error.message : "渠道库存读取失败";
                  for (const target of blocked ? [...chunk, ...targets.slice(cursor)] : chunk) {
                    const row = rows.find(r => targetKey(r.external_listing_id, r.external_member_id) === targetKey(target.item_id, target.variation_id));
                    if (row) next[cellKey(key, row)] = cellFrom({ ...row, channel_account_key: key }, {}, message);
                  }
                  publishCells(next);
                  if (blocked) { forgetInventoryHints(); cursor = targets.length; }
                } finally {
                  inFlight--;
                  if (ready && !stopped && inFlight===0) {
                    setLoading(false);
                    setUpdatedAt(new Date().toLocaleTimeString("zh-CN", {hour12:false}));
                  }
                }
              }
            };
            const run = async () => {
              if (stopped || running>=lanes || cursor>=targets.length) return;
              running++;
              try { await worker(); }
              finally {
                running--;
                deferred.clear();
                for (const target of targets.slice(cursor)) deferred.add(target.item_id);
                if (cursor>=targets.length) demand.current.delete(wake);
              }
            };
            const wake = () => { for(let i=0;i<lanes;i++) void run(); };
            demand.current.add(wake);
            await Promise.all(Array.from({length:lanes},run));
          } catch (e) { errors[key] = e instanceof Error ? e.message : "店铺目录读取失败"; }
        }));
        if (stopped || id !== generation.current) return;
        setAccountErrors(old=>({...old,...errors}));
        setUpdatedAt(new Date().toLocaleTimeString("zh-CN", { hour12: false }));
      } catch (e) { if (!stopped) setMessage(e instanceof Error ? e.message : "库存读取失败，请重试。"); }
      finally { ready=true; if (!stopped) setLoading(inFlight>0); }
    })();
    return () => { stopped = true; demand.current.clear(); generation.current++; controller.abort(); };
  }, [actor, productKey, reload, refreshPending, scope]);

  // Poll only the existing plan. Never repeat a preview, confirm or channel write.
  useEffect(()=>{
    const controller=new AbortController();
    const timers:number[]=[];
    for(const intent of Object.values(pending)){
      if("invalid" in intent || !intent.planId || intent.kind==="preview" || !catalogs[intent.accountKey])continue;
      const account=intent.accountKey, planId=intent.planId;
      const check=async(attempt:number)=>{
        if(controller.signal.aborted)return;
        try{
          const plan=await fetchChannelPlan(account,planId,controller.signal);
          const current=readPending(actor,account);
          if(controller.signal.aborted||!current||"invalid" in current||current.key!==intent.key||current.planId!==planId)return;
          if(plan.account_key!==account||plan.plan_id!==planId||!Array.isArray(plan.rows)||!plan.rows.length||
            !plan.rows.every(row=>row&&Object.values(cells).some(c=>c.row.channel_account_key===account&&targetKey(c.row.external_listing_id,c.row.external_member_id)===targetKey(row.item_id,row.variation_id))))return;
          if(!busy.current.size&&!loading&&!batch&&!uncertain(plan)&&["SUCCEEDED","PARTIAL","FAILED"].includes(plan.status)){
            clearPlanIntents(actor,account,planId);
            refreshPending(account);
            setScope({account,ids:plan.rows.map(row=>String(row.item_id))});
            setReload(n=>n+1);
            return;
          }
        }catch{ /* keep pending on a failed read */ }
        if(attempt<2&&!controller.signal.aborted)timers.push(window.setTimeout(()=>void check(attempt+1),5000));
      };
      if(!loading&&!batch)timers.push(window.setTimeout(()=>void check(0),2500));
    }
    return ()=>{controller.abort();timers.forEach(t=>window.clearTimeout(t));};
  },[pending,catalogs,actor,cells,loading,batch,refreshPending]);

  const bySku = useMemo(() => {
    const result = new Map<string, JsonRecord>();
    for (const style of structure) for (const v of arr(style.variants)) if (typeof v.internal_sku === "string") result.set(v.internal_sku, { ...v, ...obj(v.dimensions), style });
    return result;
  }, [structure]);
  const currentScope = (account: string, row: JsonRecord) => catalogs[account] === productKey && Object.values(cells).some(c => c.row.channel_account_key === account && targetKey(c.row.external_listing_id, c.row.external_member_id) === targetKey(row.item_id, row.variation_id));
  const persist = (intent: Intent) => sessionStorage.setItem(intentKey(actor, intent.accountKey, intent.kind), JSON.stringify(intent));
  const discardPreview = (item: Intent) => {
    const current=readPending(actor,item.accountKey);
    if(current && !("invalid" in current) && current.kind==="preview" && current.key===item.key && current.body.reason==="商品详情库存调整"){
      sessionStorage.removeItem(intentKey(actor,item.accountKey,"preview"));
      refreshPending(item.accountKey);
    }
  };
  const change = (key: string, draft: string) => { drafts.current[JSON.stringify([productKey, key])] = draft; setCells(old => ({ ...old, [key]: { ...old[key]!, draft, error: undefined, status: undefined } })); };
  const stockKey = (c:Cell) => "stock-save:" + JSON.stringify([actor,productKey,c.row.channel_account_key,c.live.stock_identity]);
  const storedLocks = useRef(new Set<string>());
  const [unresolved, setUnresolved] = useState<string[]>([]);
  const save = async (key: string, requested?:number, resume?:Intent, manual=false, activate=false) => {
    const cell = cells[key]; const account = String(cell?.row.channel_account_key || "");
    const info = bySku.get(String(cell?.row.internal_sku));
    if (!cell || !writable || !cell.canWrite || cell.quantity === null || !info || info.status !== "active" || obj(info.style).status !== "active" || accountErrors[account] || pending[account] || busy.current.has(stockKey(cell)) || busy.current.has(account) || catalogs[account] !== productKey) return;
    const quantity = requested ?? (/^\d+$/.test(cell.draft) ? Number(cell.draft) : NaN);
    if (!Number.isSafeInteger(quantity) || quantity < 0 || quantity > 2147483647) { setCells(old => ({ ...old, [key]: { ...old[key]!, error: "请输入有效的非负整数" } })); return; }
    const action: PausedAction | undefined = resume ? resume.body.paused_action as PausedAction | undefined
      : activate ? "resume" : sellerPaused(cell) ? "keep_paused" : undefined;
    if (!resume && activate && (!sellerPaused(cell) || quantity !== cell.quantity || quantity < 1)) return;
    if (!resume && action === "keep_paused" && quantity === 0) {
      setCells(old=>({...old,[key]:{...cell,error:"请填写正数，避免改变手动暂停状态"}}));
      return;
    }
    if (!resume && !activate && quantity === cell.quantity) return;
    const id = generation.current;
    const lock = stockKey(cell);
    if (!resume && storedLocks.current.has(lock)) return;
    const target = { item_id: String(cell.row.external_listing_id), variation_id: cell.row.external_member_id == null ? null : String(cell.row.external_member_id), quantity, expected_quantity: cell.quantity };
    let confirming = !!resume;
    busy.current.add(lock); setBusyAccounts([...busy.current]);
    const progress = (status:string) => setCells(old => ({ ...old, [key]: {
      ...old[key]!, status, error: undefined, draft: String(quantity),
    } }));
    progress(resume ? "同步中…" : "保存中…");
    try {
      let done: JsonRecord;
      let planId: string;
      if (resume) {
        planId = resume.planId!;
        done = await fetchChannelPlan(account,planId);
      } else {
        if (sessionStorage.getItem(lock)) throw new Error("正在核对原请求");
        const history = await fetchChannelPlans(account);
        if (id !== generation.current) return;
        if (history.some(plan => uncertain(plan) && (!Array.isArray(plan.rows) || !plan.rows.length || plan.rows.some(r=>!r?.stock_identity || r.stock_identity === cell.live.stock_identity)))) throw new Error("此店铺有库存请求待核对，请先核对原结果。");
        const body = { targets: [target], ...(action ? {paused_action:action} : {}),
          reason: activate ? "恢复销售，不改库存" : action ? "只改库存，保持手动暂停" : "商品详情库存调整" };
        const previewIntent: Intent = { version: 1, actor, accountKey: account, kind: "preview", key: newChannelInventoryKey(), body };
        sessionStorage.setItem(lock + ":preview", JSON.stringify(previewIntent));
        const plan = await previewChannelInventory(account, body, previewIntent.key);
        if (id !== generation.current) return;
        const savedIntent = JSON.parse(sessionStorage.getItem(lock + ":preview") || "null");
        if (!savedIntent || "invalid" in savedIntent || savedIntent.kind!=="preview" || savedIntent.key!==previewIntent.key) throw new Error("预览记录已变化，未提交。");
        if (plan.account_key !== account || typeof plan.plan_id !== "string" || !plan.plan_id || plan.status !== "PREVIEW" || !Number.isInteger(plan.version) || arr(plan.rows).length !== 1) throw new Error("预览结果身份不匹配，未提交修改。");
        planId = plan.plan_id;
        const row = arr(plan.rows)[0]!;
        if (targetKey(row.item_id, row.variation_id) !== targetKey(target.item_id, target.variation_id) || row.target_quantity !== quantity || row.stock_identity !== cell.live.stock_identity || !sameIds(row.affected_item_ids, cell.live.affected_item_ids) || !sameIds(row.closed_item_ids, cell.live.closed_item_ids)) throw new Error("渠道关联范围已变化，未提交修改，请刷新核对。");
        if (row.paused_action !== action || row.status !== "READY" || row.before_quantity !== cell.quantity) {
          throw new Error("渠道库存已变化，请刷新后重新保存。");
        }
        const intent: Intent = { version: 1, actor, accountKey: account, kind: "confirm", key: newChannelInventoryKey(), body: { expected_version: plan.version }, expectedVersion: Number(plan.version), planId: plan.plan_id };
        intent.body = { ...intent.body, target, paused_action: action };
        sessionStorage.setItem(lock, JSON.stringify(intent));
        storedLocks.current.add(lock);
        confirming = true;
        forgetInventoryHints();
        try { done = await confirmChannelPlan(account, planId, Number(plan.version), intent.key, true, action); }
        catch (error) {
          if (error instanceof ChannelInventoryError && [401,403].includes(error.status || 0)) {
            sessionStorage.removeItem(lock);
            storedLocks.current.delete(lock);
            confirming = false;
            throw error;
          }
          done = await fetchChannelPlan(account, planId);
        }
      }
      if (id !== generation.current) return;
      const matches = (result:JsonRecord) => {
        const rows = arr(result.rows), row = rows[0];
        return result.account_key === account && result.plan_id === planId && rows.length === 1 && row &&
          targetKey(row.item_id,row.variation_id) === targetKey(target.item_id,target.variation_id) &&
          row.paused_action === action && row.target_quantity === quantity && row.stock_identity === cell.live.stock_identity &&
          sameIds(row.affected_item_ids,cell.live.affected_item_ids) && sameIds(row.closed_item_ids,cell.live.closed_item_ids);
      };
      if (manual && matches(done) && uncertain(done)) {
        done = await reconcileChannelPlan(account,planId,newChannelInventoryKey());
        if (id !== generation.current) return;
      }
      if (!manual && (uncertain(done) || done.status === "PREVIEW")) {
        progress("同步中…");
        const deadline = Date.now()+120000;
        for (let attempt=0; Date.now()<deadline; attempt++) {
          await new Promise(resolve=>window.setTimeout(resolve,Math.min(5000,1000+attempt*500)));
          if (id !== generation.current) return;
          try { done = await fetchChannelPlan(account,planId); } catch { continue; }
          if (id !== generation.current) return;
          if (!uncertain(done) && done.status !== "PREVIEW") break;
        }
      }
      if (!matches(done)) throw new Error("原请求与当前库存不一致");
      const finished = arr(done.rows)[0]!;
      if (["FAILED","PARTIAL"].includes(String(done.status)) && ["BLOCKED","FAILED","STALE"].includes(String(finished.status))) {
        sessionStorage.removeItem(lock); storedLocks.current.delete(lock);
        confirming = false;
        delete drafts.current[JSON.stringify([productKey,key])];
        setCells(old=>({...old,[key]:{...old[key]!,draft:String(cell.quantity),status:undefined,error:String(finished.reason||"保存失败，请刷新后重试")}}));
        return false;
      }
      if (done.status !== "SUCCEEDED" || !["SUCCEEDED","UNCHANGED"].includes(String(finished.status))) throw new Error("尚未确认");
      // A current confirm includes the exact remote observation. On revisit it may be stale.
      let live = resume ? undefined : finished.observed as JsonRecord|undefined;
      if (!live) {
        const result = await readChannelInventory(account, [{ item_id: target.item_id, variation_id: target.variation_id }]);
        live = arr(result.rows).find(r => targetKey(r.item_id, r.variation_id) === targetKey(target.item_id, target.variation_id));
      }
      if (id !== generation.current) return;
      if (!live || targetKey(live.item_id,live.variation_id)!==targetKey(target.item_id,target.variation_id) ||
          (!resume && live.quantity !== quantity) || typeof live.quantity!=="number" || live.stock_identity !== cell.live.stock_identity ||
          live.group_verified !== true || !sameIds(live.affected_item_ids, cell.live.affected_item_ids) ||
          !sameIds(live.closed_item_ids, cell.live.closed_item_ids)) throw new Error("未能核实库存");
      sessionStorage.removeItem(lock); storedLocks.current.delete(lock);
      forgetInventoryHints();
      setUnresolved(old=>old.filter(k=>k!==lock));
      delete drafts.current[JSON.stringify([productKey, key])];

      setCells(old => {
        const next = { ...old };
        for (const [k, item] of Object.entries(next)) if (item.row.channel_account_key === account && item.live.stock_identity === cell.live.stock_identity) next[k] = { ...cellFrom(item.row, live!), status: live!.quantity!==quantity ? "库存已变化" :
          action==="resume" && live!.listing_status==="active" ? "已恢复销售" :
          action==="keep_paused" && live!.pause_reason==="paused_by_seller" ? "库存已更新，仍暂停" : "✓ 已更新" };
        return next;
      });
      setUpdatedAt(new Date().toLocaleTimeString("zh-CN", { hour12: false }));
      return true;
    } catch (e) {
      if (id === generation.current) {
        if (confirming) setUnresolved(old=>old.includes(lock) ? old : [...old,lock]);
        setCells(old => ({ ...old, [key]: { ...old[key]!, status: undefined,
          error: confirming ? "暂未确认" : e instanceof Error ? e.message : "保存失败" } }));
      }
    } finally {
      if (id === generation.current) { try { sessionStorage.removeItem(lock + ":preview"); } catch { /* storage unavailable */ } }
      busy.current.delete(lock);
      setBusyAccounts([...busy.current]);
    }
  };
  const retryCheck = (key:string, cell:Cell) => {
    try {
      const intent:Intent = JSON.parse(sessionStorage.getItem(stockKey(cell)) || "null");
      const target = obj(intent.body.target);
      if (intent.actor!==actor || intent.accountKey!==cell.row.channel_account_key ||
          !intent.planId || intent.kind!=="confirm" || typeof target.quantity!=="number") throw new Error();
      void save(key,target.quantity,intent,true);
    } catch { setMessage("无法识别原请求，请到渠道库存查看记录。"); }
  };
  // Resume only a plan lookup. Never reconstruct or replay a confirmation.
  useEffect(()=>{
    for (const [key,cell] of Object.entries(cells)) {
      if (!cell.canWrite || !writable || !storedLocks.current.has(stockKey(cell)) || catalogs[String(cell.row.channel_account_key)]!==productKey) continue;
      const lock=stockKey(cell);
      if (busy.current.has(lock) || unresolved.includes(lock)) continue;
      try {
        const raw=sessionStorage.getItem(lock);
        if (!raw) continue;
        const intent:Intent=JSON.parse(raw);
        const t=obj(intent.body.target);
        if (intent.actor!==actor || intent.accountKey!==cell.row.channel_account_key || !intent.planId || intent.kind!=="confirm" ||
            typeof t.quantity!=="number") throw new Error();
        if (targetKey(t.item_id,t.variation_id)===targetKey(cell.row.external_listing_id,cell.row.external_member_id))
          void save(key,t.quantity,intent);
      } catch { setUnresolved(old=>[...old,lock]); }
    }
  },[cells,catalogs,actor,productKey,unresolved,writable]);
  const checkPending = async (item: Pending) => {
    if ("invalid" in item || !item.planId || busy.current.has(item.accountKey)) return;
    const id = generation.current; busy.current.add(item.accountKey); setBusyAccounts([...busy.current]);
    try {
      let plan: JsonRecord = await fetchChannelPlan(item.accountKey, item.planId);
      if (id !== generation.current) return;
      if (plan.account_key !== item.accountKey || plan.plan_id !== item.planId || !arr(plan.rows).length || !arr(plan.rows).every(row => currentScope(item.accountKey, row))) throw new Error("原请求不完全属于当前商品，请到渠道库存核对。");
      if (uncertain(plan) && writable) {
        const intent: Intent = { version: 1, actor, accountKey: item.accountKey, kind: "reconcile", key: newChannelInventoryKey(), body: {}, planId: item.planId };
        persist(intent);
        plan = await reconcileChannelPlan(item.accountKey, item.planId, intent.key);
      }
      if (id !== generation.current) return;
      if (plan.account_key !== item.accountKey || plan.plan_id !== item.planId || !arr(plan.rows).length || !arr(plan.rows).every(row => currentScope(item.accountKey, row))) throw new Error("原请求返回范围不匹配，记录保留。");
      if (uncertain(plan) || plan.status === "PREVIEW") throw new Error("结果仍待核对，原请求已保留，不会重发。");
      if (!["SUCCEEDED", "FAILED", "PARTIAL"].includes(String(plan.status))) throw new Error("计划状态未知，记录保留。");
      clearPlanIntents(actor, item.accountKey, item.planId);
      refreshPending(item.accountKey); setScope({account:item.accountKey}); setReload(n => n + 1);
    } catch (e) { if (id === generation.current) setMessage(e instanceof Error ? e.message : "核对失败，请稍后重试。"); }
    finally { busy.current.delete(item.accountKey); if (id === generation.current) { setBusyAccounts([...busy.current]); refreshPending(item.accountKey); } }
  };

  type SkuRow = { info: JsonRecord; entries: Map<string, Array<{ key: string; cell: Cell }>> };
  const skuRows = new Map<string, SkuRow>();
  for (const [sku, info] of bySku) if (info.status === "active" && obj(info.style).status === "active") skuRows.set(sku, { info, entries: new Map() });
  for (const [key, cell] of Object.entries(cells)) {
    const sku = String(cell.row.internal_sku || cell.row.row_key);
    const entry: SkuRow = skuRows.get(sku) || { info: bySku.get(sku) || { style: { style_id: "unmapped", name: "关联待核对" }, color: "未匹配规格", size: sku }, entries: new Map() };
    const account = String(cell.row.channel_account_key);
    const prior = entry.entries.get(account) || [];
    const identical = prior.findIndex(p => p.cell.canWrite && cell.canWrite && p.cell.live.stock_identity === cell.live.stock_identity && p.cell.quantity === cell.quantity && sameIds(p.cell.live.affected_item_ids, cell.live.affected_item_ids) && sameIds(p.cell.live.closed_item_ids, cell.live.closed_item_ids));
    if (identical < 0) prior.push({ key, cell });
    else if (inactive(prior[identical]!.cell) && !inactive(cell)) prior[identical] = {key,cell};
    entry.entries.set(account, prior); skuRows.set(sku, entry);
  }
  const refresh = (account?:string,ids?:string[]) => {
    setScope(account ? {account,ids} : null); setReload(n=>n+1);
  };
  const blocked = loading || !!batch || busyAccounts.length>0;
  const unread = Object.values(cells).filter(c=>c.error?.startsWith("正在")).length;
  const failedReads = Object.values(cells).filter(c=>c.quantity===null && c.error && !c.error.startsWith("正在")).length;
  const showHistory = async () => {
    history(["正在读取…"]);
    const id=generation.current;
    const groups=await Promise.all(accounts.map(async a=>{
      const key=a.channel_account_key;
      try {
        const list=await fetchChannelPlans(key);
        return list.flatMap(plan=>arr(plan.rows).filter(r=>currentScope(key,r)).map(r=>
          [a.display_name, String(plan.confirmed_at||plan.created_at||"").replace("T"," ").slice(0,19),plan.confirmed_by || plan.created_by,r.item_id,r.variation_id,r.paused_action==="resume"?"恢复销售":r.paused_action==="keep_paused"?"只改库存":"", String(r.before_quantity??"—")+" → "+String(r.target_quantity??"—"),
            ({SUCCEEDED:"已更新",UNKNOWN:"待核对",READY:"未执行",BLOCKED:"已阻止",STALE:"库存变化",FAILED:"失败",UNCHANGED:"未变化",SENDING:"执行中"} as Record<string,string>)[String(r.status)] || r.status].filter(Boolean).join(" · ")));
      } catch { return [a.display_name+" 记录读取失败"]; }
    }));
    if(id===generation.current)history(old=>old===null?null:groups.flat());
  };
  const itemsFor=(r:SkuRow)=>[...r.entries.values()].flat().map(x=>x.cell);
  const match=(r:SkuRow,f:string)=> {
    const list=itemsFor(r);
    if(f==="缺货")return list.some(c=>soldOut(c)||manualShortage(c)||(!inactive(c)&&c.quantity===0&&c.canWrite));
    if(f==="异常")return Object.keys(accountErrors).length>0||list.some(c=>c.error&&!isPauseNotice(c.error)&&!c.error.startsWith("正在"));
    if(f==="已修改")return list.some(c=>c.canWrite&&c.draft!==String(c.quantity));
    return true;
  };
  const all=[...skuRows.values()];
  const visible=all.filter(r=>match(r,filter)&&(!sizes.length||sizes.includes(String(r.info.size||"均码")))&&[r.info.color,r.info.internal_sku,obj(r.info.style).name,r.info.size].join(" ").toLowerCase().includes(query.trim().toLowerCase()));
  const toggle=(rows:SkuRow[])=>{
    const ids=rows.map(r=>String(r.info.internal_sku)).filter(s=>bySku.has(s));
    select(old=>ids.every(s=>old.includes(s))?old.filter(s=>!ids.includes(s)):[...new Set([...old,...ids])]);
  };
  const chosen=visible.filter(r=>selection.includes(String(r.info.internal_sku)));
  const candidates=chosen.flatMap(r=>[...r.entries.entries()].filter(([a])=>!store||a===store).flatMap(([,entries])=>entries));
  const jobs=candidates.filter(({cell:c})=>c.live.listing_status==="active"&&c.canWrite&&!accountErrors[String(c.row.channel_account_key)]&&bySku.has(String(c.row.internal_sku))&&!pending[String(c.row.channel_account_key)]&&!storedLocks.current.has(stockKey(c))&&c.quantity!==Number(amount)&&c.draft===String(c.quantity));
  const unique=new Set(jobs.map(({cell:c})=>JSON.stringify([c.row.channel_account_key,c.live.stock_identity])));
  const runBatch=async()=>{
    if(blocked||!jobs.length||jobs.length!==unique.size)return;
    const id=generation.current;
    let ok=0,done=0;
    stopBatch.current=false; setBatch("正在更新…");
    const stopped=new Set<string>();
    for(const job of jobs){
      if(stopBatch.current)break;
      if(id!==generation.current)return;
      const account=String(job.cell.row.channel_account_key);
      if(!stopped.has(account)){
        if(await save(job.key,Number(amount)))ok++;
        else stopped.add(account);
      }
      if(id!==generation.current)return;
      setBatch("已处理 "+(++done)+" / "+jobs.length);
    }
    setMessage("已更新 "+ok+" 项，未完成 "+(jobs.length-ok)+" 项。");
    setBatch(""); select([]); setAmount("");
  };
  const numbers = new Map<string,string>();
  const groupKey = (style:string,color:string) => JSON.stringify([productKey,style,color]);
  for (const entry of all) {
    const key = groupKey(String(obj(entry.info.style).style_id),String(entry.info.color || "默认颜色"));
    if (!numbers.has(key)) numbers.set(key,String(numbers.size+1).padStart(2,"0"));
  }
  const groups = new Map<string, { name: string; colors: Map<string, SkuRow[]> }>();
  for (const entry of visible) {
    const style = obj(entry.info.style), key = String(style.style_id);
    const group = groups.get(key) || { name: String(style.name || "款式"), colors: new Map() };
    const color = String(entry.info.color || "默认颜色");
    group.colors.set(color, [...(group.colors.get(color) || []), entry]); groups.set(key, group);
  }
  let imageIndex=0;
  return <main id="main" className="pci-page">
    <header><h1>渠道库存{numbers.size>0 && <small className="pci-total">{numbers.size} 款</small>}</h1><div className="pci-toolbar">{failedReads>0 && <span className="pci-cell-error">{failedReads} 项未读取成功</span>}{unread>0 ? <span>{unread} 项待读取</span> : updatedAt && <span>最近读取 {updatedAt}</span>}<button type="button" disabled={blocked} onClick={() => refresh()}>{loading ? "读取中…" : "↻ 刷新库存"}</button></div></header>
    <div className="pci-tools">
      <input type="search" aria-label="搜索库存" placeholder="颜色、款式、SKU" value={query} disabled={!!batch} onChange={e=>search(e.target.value)} />
      <details className="pci-sizes"><summary>{sizes.length?sizes.join(" / "):"全部尺码"}</summary>
        <div><button disabled={!!batch} onClick={()=>setSizes([])}>全部尺码</button>
        {[...new Set(all.map(r=>String(r.info.size||"均码")))].map(v=><label key={v}><input type="checkbox" aria-label={"筛选 "+v} disabled={!!batch} checked={sizes.includes(v)} onChange={()=>setSizes(old=>old.includes(v)?old.filter(x=>x!==v):[...old,v])}/>{v}</label>)}</div>
      </details>
      {["全部","缺货","异常","已修改"].map(f=><button key={f} disabled={!!batch} aria-pressed={filter===f} onClick={()=>view(f)}>{f} {all.filter(r=>match(r,f)).length}</button>)}
      <label className="pci-id-toggle"><input type="checkbox" checked={showIds} onChange={e=>setShowIds(e.target.checked)}/>显示刊登编号</label>
      <button disabled={loading} onClick={()=>void showHistory()}>修改记录</button>
    </div>
    {records&&<dialog open className="pci-log"><button onClick={()=>history(null)}>关闭</button><h2>各店最近 50 个计划中的本商品记录</h2>{records.length?records.map((s,i)=><p key={i}>{s}</p>):"暂无记录"}</dialog>}
    {photo&&<dialog open className="pci-log"><button onClick={()=>zoom("")}>关闭</button><img src={photo} alt="放大商品图"/></dialog>}
    {!!chosen.length&&<div className="pci-batch">
      已选 {chosen.length} 个规格 · 仅更新在售刊登
      <select aria-label="批量店铺" value={store} disabled={!!batch} onChange={e=>setStore(e.target.value)}><option value="">全部店铺</option>{accounts.map(a=><option key={a.channel_account_key} value={a.channel_account_key}>{a.display_name}</option>)}</select>
      <input aria-label="批量目标库存" inputMode="numeric" placeholder="目标数量" value={amount} disabled={!!batch} onChange={e=>setAmount(e.target.value)}/>
      <span>{jobs.length} 项将更新 · 跳过 {candidates.length-jobs.length} 项{jobs.some(j=>Number(j.cell.row.units_per_sale)>1)?" · 含套装，按套计":""}</span>
      <button disabled={blocked||!jobs.length||jobs.length!==unique.size||!/^\d+$/.test(amount)||Number(amount)>2147483647} onClick={()=>void runBatch()}>{batch||"批量更新"}</button>
      {batch?<button onClick={()=>{stopBatch.current=true;setBatch("正在结束当前项…")}}>停止后续更新</button>:<button onClick={()=>select([])}>取消选择</button>}
    </div>}
    {!visible.length&&!loading&&all.length>0&&<p>没有匹配的规格</p>}
    {message && <p role="alert" className="pci-alert">{message}</p>}
    {Object.values(pending).map(item => <aside className="pci-pending" key={item.accountKey}><strong>{accounts.find(a => a.channel_account_key === item.accountKey)?.display_name || item.accountKey}：结果待核对</strong>{!("invalid" in item) && item.planId && <button type="button" disabled={catalogs[item.accountKey] !== productKey || blocked} onClick={() => void checkPending(item)}>核对结果</button>}<Link to={"/channel/inventory?account="+encodeURIComponent(item.accountKey)}>查看原请求</Link>{!("invalid" in item)&&item.kind==="preview"&&item.body.reason==="商品详情库存调整"&&<button disabled={blocked} onClick={()=>discardPreview(item)}>放弃未提交预览</button>}</aside>)}
    {loading && !structure.length && <p role="status">正在读取商品规格…</p>}
    {loading && !!structure.length && !accounts.length && <p role="status">正在读取店铺…</p>}
    {!loading && accounts.length === 0 && <p>暂无可访问的 ML 或 Paris 店铺。</p>}
    {(accounts.length > 0 || (loading && structure.length>0)) && <section ref={grid} className="pci-grid" role="region" aria-label="各店铺库存，可横向滚动" tabIndex={0} style={{ "--pci-columns": `86px repeat(${accounts.length||1},minmax(156px,1fr))`, "--pci-width": `calc(var(--pci-side) + ${102 + (accounts.length||1) * 168}px)` } as CSSProperties}>
      <div className="pci-head"><span>{writable&&<input type="checkbox" aria-label="选择当前筛选结果" disabled={blocked} checked={visible.length>0&&visible.length===chosen.length} onChange={()=>toggle(visible)}/>}款式</span><span>尺码</span>{accounts.map(a => <div key={a.channel_account_key}><b>{a.display_name || a.channel_account_key}</b><button disabled={blocked} aria-label={"刷新 "+a.display_name} onClick={()=>refresh(a.channel_account_key)}>↻</button><small>{a.channel === "mercado_libre" ? "Mercado Libre" : "Paris"}</small></div>)}</div>
      {[...groups].map(([styleId, group]) => <section className="pci-style" key={styleId}><h2>{group.name}</h2>{[...group.colors].map(([color, items]) => {
        const entries = items.flatMap(i => [...i.entries.values()].flatMap(v => v));
        const channelThumb = entries.map(e => safeImageUrl(e.cell.live.thumbnail || e.cell.row.thumbnail)).find(Boolean);
        const galleryThumb = items.map(item=>thumbnail(productKey,item.info,images)).find(Boolean);
        const position = imageIndex++;
        const identity = groupKey(styleId,color);
        const expanded = !folded.has(identity);
        const number = numbers.get(identity);
        const thumb = galleryThumb || channelThumb;
        return <section className="pci-color" key={color}>
          <div className="pci-label">
            <div className="pci-index"><b>{number}</b>{writable&&<input type="checkbox" disabled={blocked} aria-label={"选择 "+color} checked={items.every(i=>chosen.includes(i))} onChange={()=>toggle(items)}/>}</div>
            <button type="button" className="pci-thumb" aria-label={"放大 "+color+" 主图"} disabled={!thumb}
              onClick={e=>{const img=e.currentTarget.querySelector("img"); if(img && img.naturalWidth)zoom(img.src.replace("?rendition=thumbnail",""));else if(img && thumb)img.src=thumb;}}>{thumb ? <img key={thumb} src={thumb} alt="" width={80} height={80} decoding="async" loading={position<6?"eager":"lazy"} fetchPriority={position<3?"high":"auto"} onError={e => {
            const image=e.currentTarget;
            const src=image.getAttribute("src");
            if(galleryThumb && src===galleryThumb)image.src=galleryThumb.split("?")[0]!;
            else if(channelThumb && src!==channelThumb)image.src=channelThumb;
            else {image.alt="重试";image.title="点击重新加载";image.onclick=event=>{event.preventDefault();event.stopPropagation();image.onclick=null;image.src=thumb;};}
          }} /> : <span aria-hidden="true">◇</span>}</button>
            <button type="button" className="pci-fold" aria-expanded={expanded} onClick={()=>setFolded(previous=>{
              const next=new Set(previous);
              if(expanded) next.add(identity); else next.delete(identity);
              return next;
            })}><strong>{color}</strong><span aria-hidden="true">{expanded?"⌄":"›"}</span></button>
          </div>
          <div className="pci-lines" hidden={!expanded}>{items.map((item, index) => <div className="pci-row" data-sku={String(item.info.internal_sku)} key={String(item.info.internal_sku || index)}><strong>{writable&&<input type="checkbox" disabled={blocked||!bySku.has(String(item.info.internal_sku))} aria-label={"选择 "+color+" "+String(item.info.size)} checked={chosen.includes(item)} onChange={()=>toggle([item])}/>}{String(item.info.size || "均码")}</strong>{accounts.map(account => {
          const linked = item.entries.get(account.channel_account_key) || [];
          const entries = linked.filter(({cell})=>!["closed","deleted"].includes(String(cell.live.listing_status)) || unresolved.includes(stockKey(cell)));
          if (accountErrors[account.channel_account_key]) return <div className="pci-cell-error" key={account.channel_account_key} title={accountErrors[account.channel_account_key]}>读取失败</div>;
          const foldedEntries = entries.filter(({cell}) => inactive(cell) && !unresolved.includes(stockKey(cell))
            && !(filter==="缺货" && manualShortage(cell))
            && !(filter==="异常" && cell.error && !isPauseNotice(cell.error))
            && !(filter==="已修改" && cell.canWrite && cell.draft!==String(cell.quantity)));
          const shown = entries.filter(entry => !foldedEntries.includes(entry));
          const renderListing = ({key,cell}:{key:string;cell:Cell}) => {
            const disabled = !!batch || !writable || !cell.canWrite || !bySku.has(String(cell.row.internal_sku)) || item.info.status !== "active" || obj(item.info.style).status !== "active" || catalogs[account.channel_account_key] !== productKey || busyAccounts.includes(account.channel_account_key) || busyAccounts.includes(stockKey(cell)) || storedLocks.current.has(stockKey(cell)) || unresolved.includes(stockKey(cell)) || !!pending[account.channel_account_key];
            const listing = String(cell.row.external_listing_id);
            const peers = foldedEntries.some(entry=>entry.key===key) ? foldedEntries : shown;
            const compact = !showIds && peers.length > 1;
            const uniqueTail = compact && listing.length > 4 &&
              !peers.some(entry=>entry.key!==key && String(entry.cell.row.external_listing_id).endsWith(listing.slice(-4)));
            const pack = Number(cell.row.units_per_sale);
            const manualPause = sellerPaused(cell);
            const dirty = cell.draft !== String(cell.quantity ?? "");
            return <div className="pci-identity" key={key} role="group" aria-label={"刊登 "+listing}>
              {(showIds || compact || pack>1) && <small className={uniqueTail ? "pci-listing pci-tail" : "pci-listing"} title={listing}>{pack>1 && <span>{String(cell.row.packaging_name || (pack+" 件装"))}</span>}{showIds || compact ? (uniqueTail ? "…"+listing.slice(-4) : listing) : null}</small>}
              <div className="pci-result">
              {cell.error==="正在刷新"&&cell.quantity!==null&&<><span>{cell.quantity} · </span>{typeof cell.live.checkedAt==="number" && <time>{new Date(cell.live.checkedAt).toLocaleTimeString("zh-CN",{hour12:false})}</time>}</>}
              {cell.quantity===null&&cell.error&&!cell.error.startsWith("正在")&&<button disabled={blocked} aria-label={"重试读取刊登 "+listing} onClick={()=>refresh(account.channel_account_key,[String(cell.row.external_listing_id)])}>重试</button>}
              {!cell.canWrite && cell.quantity !== null && !cell.error?.startsWith("正在") &&
                <b className="pci-known" aria-label={"只读库存 "+cell.quantity}>{cell.quantity}</b>}
              {cell.canWrite && <div className="pci-input"><input aria-label={`${color} ${String(item.info.size || "")} ${account.display_name} ${String(cell.row.external_listing_id)} 库存`} className={cell.quantity === 0 ? "is-zero" : ""} type="number" min="0" max="2147483647" step="1" value={cell.draft} disabled={disabled} onChange={e => change(key, e.target.value)} onKeyDown={e => { if (e.key === "Enter") { e.preventDefault(); void save(key); } }} />{Number(cell.row.units_per_sale)>1&&<small>套{ /^\d+$/.test(cell.draft)?" · "+Number(cell.draft)*Number(cell.row.units_per_sale)+"件":""}</small>}{cell.draft !== String(cell.quantity ?? "") && <button type="button" disabled={disabled} onClick={() => void save(key)}>{manualPause?"只改库存":"保存"}</button>}</div>}
              {cell.error?.includes("请先核对原结果") && <Link to={`/channel/inventory?account=${encodeURIComponent(account.channel_account_key)}`}>查看原请求</Link>}
              {unresolved.includes(stockKey(cell)) && <button type="button" disabled={blocked} onClick={()=>retryCheck(key,cell)}>重新核对</button>}
              {soldOut(cell) && <span className="pci-restock">缺货<PauseInfo paris={cell.row.isParis === true}/></span>}
              {manualShortage(cell) && <span className="pci-restock">缺货</span>}
              {manualPause && !onlyManual && <span className="pci-paused">手动暂停<PauseInfo manual/></span>}
              {cell.canWrite && manualPause && <>
                {dirty && <small className="pci-paused">补货后仍暂停</small>}
                {!!cell.quantity && !dirty && writable &&
                  <button type="button" disabled={disabled} onClick={()=>void save(key,undefined,undefined,false,true)}>恢复销售</button>}
              </>}
              {cell.canWrite && inactive(cell) && !manualPause && <small className="pci-paused">已暂停</small>}
              <StockLinks cell={cell}/>
              {(cell.error || cell.status) && <small className={isPauseNotice(cell.error) ? "pci-paused" : cell.error?.startsWith("正在") ? "pci-progress" : cell.error ? "pci-cell-error" : "pci-success"} role={cell.error && !isPauseNotice(cell.error) && !cell.error.startsWith("正在") ? "alert" : "status"}>{cell.error || cell.status}</small>}
              </div>
            </div>;
          };
          const onlyManual = foldedEntries.length > 0 && foldedEntries.every(({cell})=>sellerPaused(cell));
          const onlyPaused = foldedEntries.every(({cell})=>cell.live.listing_status==="paused" && !["rejected","pending"].includes(String(cell.live.approval_status)));
          return <div className="pci-cell" key={account.channel_account_key}>
            {!entries.length && <span className="pci-empty">{loading ? "读取中…" : linked.length ? "无在售刊登" : "未发布"}</span>}
            {shown.map(renderListing)}
            {!!foldedEntries.length && <div className="pci-folded-stock"><details className="pci-inactive">
              <summary><span>{onlyManual ? "手动暂停" : onlyPaused ? (foldedEntries[0]?.cell.row.isParis ? "已停用" : "已暂停") : "非在售"} · {foldedEntries.length} 条</span>
                {showIds && foldedEntries.length === 1 && <span className="pci-folded-id">{String(foldedEntries[0]!.cell.row.external_listing_id)}</span>}
              </summary>
              {foldedEntries.map(renderListing)}
            </details>{onlyManual && <PauseInfo manual/>}</div>}
          </div>;
        })}</div>)}</div></section>;
      })}</section>)}
    </section>}
    <footer><span>{writable ? "修改后按 Enter 或保存" : "当前身份只读"}</span><span>库存按刊登销售单位填写</span></footer>
  </main>;
}
