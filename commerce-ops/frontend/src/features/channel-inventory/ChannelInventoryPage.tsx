import { useEffect, useMemo, useState } from "react";
import { apiRequest } from "../../shared/api/client";
import "./channelInventory.css";

type Account = { channel_account_key: string; channel: string; display_name: string; status: string };
type Row = { row_key: string; deleted?: boolean; pending?: boolean; title?: string | number | null; label?: string | null; external_listing_id: string; external_member_id?: string | number | null; internal_sku?: string | null; listing_status?: string | null; lifecycle_status?: string; channel_inventory?: { quantity?: number | null; can_write?: boolean; pending?: boolean; read_failed?: boolean; unsupported?: boolean; listing_status?: string; fingerprint?: string; stock_identity?: string; observed_at?: string; reason?: string } };
type ReadRow = { item_id: string; variation_id: string | null; quantity: number | null; can_write: boolean; pending?: boolean; listing_status?: string; fingerprint?: string; stock_identity?: string; observed_at?: string; reason?: string; read_reason?: string };
type Preview = { plan_id: string; status: string; version: number; rows: Array<{ item_id: string; variation_id: string | null; before_quantity: number | null; target_quantity: number; status: string; reason?: string }> };
type Catalog = { rows: Row[]; account: { channel_account_key: string; channel: string } };
const path = (account: string, suffix: string) => `/api/v1/channel/inventory/accounts/${encodeURIComponent(account)}/${suffix}`;
const newIdempotencyKey = () => { const bytes = new Uint8Array(16); crypto.getRandomValues(bytes); return [...bytes].map((value) => value.toString(16).padStart(2, "0")).join(""); };
async function data<T>(url: string, method: "GET" | "POST" = "GET", body?: unknown, idempotencyKey?: string): Promise<T> {
  const result = await apiRequest<{ data: T }>(url, { method, body, idempotencyKey });
  return result.data;
}
const rowTitle = (row: Row) => String(row.title || row.label || row.internal_sku || row.external_listing_id);
const unavailable = (row: Row) => row.deleted === true || [row.lifecycle_status, row.listing_status, row.channel_inventory?.listing_status]
  .some((value) => ["deleted", "external_deleted", "removed", "archived", "inactive", "disabled", "closed"].includes(String(value ?? "").toLowerCase()));
const pendingRow = (row: Row) => row.pending === true || row.channel_inventory?.pending === true
  || ["pending", "preview", "running", "unknown", "sending"].includes(String(row.channel_inventory?.listing_status || row.listing_status || "").toLowerCase());
const canChoose = (row: Row) => !unavailable(row) && !pendingRow(row) && row.channel_inventory?.can_write === true && row.channel_inventory.read_failed !== true
  && row.channel_inventory.unsupported !== true && Number.isInteger(row.channel_inventory.quantity) && Number(row.channel_inventory.quantity) >= 0
  && typeof row.channel_inventory.fingerprint === "string" && !!row.channel_inventory.fingerprint
  && typeof row.channel_inventory.stock_identity === "string" && !!row.channel_inventory.stock_identity && !!row.external_listing_id;
const rowStatus = (row: Row) => unavailable(row) ? "inactive" : row.channel_inventory?.read_failed ? "failed" : pendingRow(row) ? "pending" : canChoose(row) ? "writable" : "readonly";
const statusLabels: Record<string, string> = { writable: "可写", readonly: "只读 / 无权限", failed: "读取失败", inactive: "已删除 / 停用", pending: "待核对" };
const rowReason = (row: Row) => {
  const status = rowStatus(row);
  const fallback = status === "inactive" ? "商品已删除或停用，不可选择。" : status === "failed" ? "远端库存读取失败，不可选择。"
    : status === "pending" ? "状态待核对，不可选择。" : row.channel_inventory?.unsupported ? "该渠道暂不支持库存修改。"
    : "当前无写入权限或缺少可核验的库存身份，不可选择。";
  return row.channel_inventory?.reason ? `${fallback} ${row.channel_inventory.reason}` : fallback;
};
const groupKey = (row: Row) => row.external_listing_id || row.row_key;


export function ChannelInventoryPage() {
  const [accounts, setAccounts] = useState<Account[]>([]); const [account, setAccount] = useState(""); const [reload, setReload] = useState(0);
  const [rows, setRows] = useState<Row[]>([]); const [selected, setSelected] = useState<string[]>([]); const [quantity, setQuantity] = useState("");
  const [reason, setReason] = useState(""); const [accountsBusy, setAccountsBusy] = useState(false); const [catalogBusy, setCatalogBusy] = useState(false); const [previewBusy, setPreviewBusy] = useState(false); const busy = accountsBusy || catalogBusy || previewBusy; const [error, setError] = useState(""); const [preview, setPreview] = useState<Preview | null>(null); const [previewUnknown, setPreviewUnknown] = useState(false);
  const [search, setSearch] = useState(""); const [statusFilter, setStatusFilter] = useState("all");
  const [sort, setSort] = useState("title"); const [collapsed, setCollapsed] = useState<string[]>([]);
  const filtered = useMemo(() => rows.filter((row) => {
    const matches = [rowTitle(row), row.internal_sku, row.external_listing_id, row.external_member_id].join(" ").toLocaleLowerCase().includes(search.trim().toLocaleLowerCase());
    return matches && (statusFilter === "all" || rowStatus(row) === statusFilter);
  }).sort((left, right) => {
    if (sort === "quantity" || sort === "quantity-desc") {
      const a = left.channel_inventory?.quantity; const b = right.channel_inventory?.quantity;
      if (!Number.isInteger(a)) return Number.isInteger(b) ? 1 : left.row_key.localeCompare(right.row_key);
      if (!Number.isInteger(b)) return -1;
      const difference = (Number(a) - Number(b)) * (sort === "quantity-desc" ? -1 : 1);
      if (difference) return difference;
    }
    return rowTitle(left).localeCompare(rowTitle(right), "zh-CN", { numeric: true }) || left.row_key.localeCompare(right.row_key);
  }), [rows, search, statusFilter, sort]);
  const groups = useMemo(() => {
    const result = new Map<string, Row[]>();
    for (const row of filtered) { const key = groupKey(row); result.set(key, [...(result.get(key) ?? []), row]); }
    return [...result.entries()];
  }, [filtered]);
  const visible = useMemo(() => filtered.filter((row) => !collapsed.includes(groupKey(row))), [filtered, collapsed]);
  const chosen = useMemo(() => visible.filter((row) => selected.includes(row.row_key) && canChoose(row)), [visible, selected]);
  useEffect(() => { let live = true; setAccountsBusy(true); void data<{ accounts: Account[] }>("/api/v1/channel/inventory/accounts").then((result) => { if (!live) return; const list = result.accounts ?? []; setAccounts(list); if (!account && list[0]) setAccount(list[0].channel_account_key); }).catch((e) => { if (live) setError(e instanceof Error ? e.message : "账号目录读取失败"); }).finally(() => { if (live) setAccountsBusy(false); }); return () => { live = false; }; }, [reload]);
  useEffect(() => { if (!account) { setRows([]); return; } let live = true; setRows([]); setSelected([]); setCollapsed([]); setPreview(null); setQuantity(""); setError(""); setCatalogBusy(true);
    void (async () => { try { const catalog = await data<Catalog>(path(account, "catalog")); if (!live) return; if (catalog.account?.channel_account_key !== account) throw new Error("目录账号与当前选择不一致，已停止处理。"); const channel = catalog.account?.channel; if (!/mercado|meli/i.test(channel ?? "") && channel !== "ML") { setRows((catalog.rows ?? []).map((row) => ({ ...row, channel_inventory: { unsupported: true, can_write: false, reason: "该渠道暂未支持店铺库存修改" } }))); return; }
      const sourceRows = catalog.rows ?? []; const uniqueTargets = new Map<string, { item_id: string; variation_id: string | null }>(); for (const row of sourceRows) if (row.external_listing_id) { const target = { item_id: row.external_listing_id, variation_id: row.external_member_id == null ? null : String(row.external_member_id) }; uniqueTargets.set(`${target.item_id}\u0000${target.variation_id ?? ""}`, target); } const targetRows = [...uniqueTargets.values()]; if (targetRows.length > 100) throw new Error("当前账号销售项目超过单次只读查询上限 100 项，请使用原工作台分批核对。");
      setRows(sourceRows.map((row) => ({ ...row, channel_inventory: { can_write: false } })));
      if (targetRows.length) { const observed = await data<{ rows: ReadRow[] }>(path(account, "read"), "POST", { targets: targetRows }, newIdempotencyKey()); if (!live) return; const byId = new Map(observed.rows.map((result) => [`${result.item_id}\u0000${result.variation_id ?? ""}`, result])); setRows(sourceRows.map((row) => { const key = `${row.external_listing_id}\u0000${row.external_member_id ?? ""}`; const liveRow = byId.get(key); return { ...row, channel_inventory: liveRow ? { quantity: liveRow.quantity, can_write: liveRow.can_write, pending: liveRow.pending, read_failed: !!liveRow.read_reason, listing_status: liveRow.listing_status, fingerprint: liveRow.fingerprint, stock_identity: liveRow.stock_identity, observed_at: liveRow.observed_at, reason: liveRow.reason || liveRow.read_reason } : { can_write: false, read_failed: true, reason: "远端库存读取结果缺失" } }; })); }
    } catch (e) { if (live) setError(e instanceof Error ? e.message : "渠道目录或远端库存读取失败"); } finally { if (live) setCatalogBusy(false); } })(); return () => { live = false; };
  }, [account, reload]);
  const toggle = (key: string) => { setSelected((old) => old.includes(key) ? old.filter((item) => item !== key) : [...old, key]); setPreview(null); };
  const submitPreview = async () => { const count = quantity.trim() === "" ? NaN : Number(quantity); if (!Number.isSafeInteger(count) || count < 0 || count > 2147483647 || !reason.trim() || !chosen.length || previewUnknown) return; setPreviewBusy(true); setError(""); setPreview(null); try { const targets = chosen.map((row) => ({ item_id: row.external_listing_id, variation_id: row.external_member_id == null ? null : String(row.external_member_id), quantity: count, expected_quantity: row.channel_inventory!.quantity as number })); const result = await data<Preview | { plan: Preview }>(path(account, "preview"), "POST", { targets, reason: reason.trim() }, newIdempotencyKey()); const plan = "plan" in result ? result.plan : result; const expected = new Set(targets.map((target) => `${target.item_id}\u0000${target.variation_id ?? ""}`)); const actual = new Set((plan.rows ?? []).map((row) => `${row.item_id}\u0000${row.variation_id ?? ""}`)); if (actual.size !== expected.size || [...expected].some((key) => !actual.has(key))) throw new Error("服务器预览目标与所选项目不一致，已停止展示。"); setPreview(plan); } catch (e) { setPreviewUnknown(true); setError(e instanceof Error ? `${e.message} 状态未核对前，请到原工作台查询计划，不要重新创建预览。` : "预览状态未知，请到原工作台查询计划。"); } finally { setPreviewBusy(false); } };
  return <main className="shell main ci-page" id="main"><header className="page-head"><span className="status status-preview">渠道库存</span><h1>店铺可售数量</h1><p>只调整所选店铺商品的远端可售数量；不读取或修改本地实物库存。此页面只生成预览，不确认执行。</p></header>
    <section className="card ci-section"><h2>1. 账号目录</h2><div className="ci-toolbar"><label>店铺账号<select value={account} disabled={busy} onChange={(e) => setAccount(e.target.value)}><option value="">选择账号</option>{accounts.map((item) => <option key={item.channel_account_key} value={item.channel_account_key}>{item.display_name} · {item.channel}</option>)}</select></label><button type="button" disabled={busy} onClick={() => setReload((value) => value + 1)}>刷新账号目录</button></div></section>
    <section className="card ci-section"><div className="ci-toolbar"><h2>2. 选择销售项目</h2><button type="button" disabled={busy || !account} onClick={() => setReload((value) => value + 1)}>重新读取目录与远端库存</button></div><p>每行数量来自最近一次渠道只读请求；权限不足、渠道不支持、读取失败或状态待核对的项目不可选择。</p><div className="ci-toolbar ci-filters">
      <label>搜索销售项目<input value={search} disabled={busy} onChange={(event) => { setSearch(event.target.value); setPreview(null); }} placeholder="标题、SKU 或渠道身份" /></label>
      <label>状态筛选<select value={statusFilter} disabled={busy} onChange={(event) => { setStatusFilter(event.target.value); setPreview(null); }}><option value="all">全部状态</option>{Object.entries(statusLabels).map(([value, label]) => <option key={value} value={value}>{label}</option>)}</select></label>
      <label>排序<select value={sort} disabled={busy} onChange={(event) => { setSort(event.target.value); setPreview(null); }}><option value="title">标题升序</option><option value="quantity">库存从少到多</option><option value="quantity-desc">库存从多到少</option></select></label>
      <button type="button" disabled={busy || !visible.some(canChoose)} onClick={() => { setSelected(visible.filter(canChoose).map((row) => row.row_key)); setPreview(null); }}>只选择当前可见可写项</button>
      <button type="button" disabled={busy || !selected.length} onClick={() => { setSelected([]); setPreview(null); }}>清空选择</button>
    </div><p>当前可见 {visible.length} 项，已选可预览 {chosen.length} 项。筛选或折叠隐藏的项目不会进入预览。</p>
    {groups.map(([key, group]) => <section className="ci-group" key={key} aria-label={`渠道商品 ${key}`}>
      <button className="ci-group-toggle" type="button" aria-expanded={!collapsed.includes(key)} disabled={busy} onClick={() => { setCollapsed((old) => old.includes(key) ? old.filter((item) => item !== key) : [...old, key]); setPreview(null); }}>{collapsed.includes(key) ? "展开" : "折叠"} {key} · {group.length} 项</button>
      {!collapsed.includes(key) && group.map((row) => <label className="ci-row" key={row.row_key}><input type="checkbox" checked={selected.includes(row.row_key)} disabled={!canChoose(row) || busy} onChange={() => toggle(row.row_key)} /><span><strong>{rowTitle(row)}</strong><small>{row.external_listing_id}{row.external_member_id != null ? ` / ${row.external_member_id}` : ""} · SKU {row.internal_sku || "未关联"} · 远端可售 {row.channel_inventory?.quantity ?? "未知"}</small><small>{statusLabels[rowStatus(row)]}</small>{!canChoose(row) && <small className="ci-muted">{rowReason(row)}</small>}</span></label>)}
    </section>)}{rows.length > 0 && !filtered.length && <p>没有符合当前搜索与状态筛选的项目。</p>}{!rows.length && <p>{busy ? "正在读取账号目录与远端库存…" : "该账号暂无可展示销售项目。"}</p>}</section>
    <section className="card ci-section"><h2>3. 统一设置并预览</h2><div className="ci-toolbar"><label>目标渠道可售数量<input inputMode="numeric" disabled={busy} value={quantity} onChange={(e) => { setQuantity(e.target.value); setPreview(null); }} /></label><label>修改原因<input disabled={busy} value={reason} maxLength={500} onChange={(e) => { setReason(e.target.value); setPreview(null); }} /></label><button type="button" disabled={busy || previewUnknown || !chosen.length || quantity.trim() === "" || !Number.isSafeInteger(Number(quantity)) || Number(quantity) < 0 || Number(quantity) > 2147483647 || !reason.trim()} onClick={() => void submitPreview()}>预览所选 {chosen.length} 项</button></div>{error && <p role="alert" className="ci-error">{error} 预览状态不确定时，请从原渠道库存工作台查询计划后再继续。</p>}{preview && <div className="ci-preview" aria-live="polite"><h3>服务器预览</h3><p>计划 {preview.plan_id} · 状态 {preview.status} · 版本 {preview.version}</p><ul>{preview.rows.map((item, index) => <li key={`${item.item_id}-${item.variation_id}-${index}`}>{item.item_id}{item.variation_id ? ` / ${item.variation_id}` : ""}: {item.before_quantity ?? "未知"} → {item.target_quantity} · {item.status}{item.reason ? ` · ${item.reason}` : ""}</li>)}</ul><p>本页不执行确认。请返回原渠道库存工作台继续核对并确认。</p><a href="/channel/inventory">打开原工作台</a></div>}</section>
  </main>;
}
