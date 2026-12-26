import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { ReactNode } from "react";
import { Link } from "react-router-dom";
import { ErrorState, EmptyState, LoadingState } from "../../shared/components/States";
import {
  apiRows, cancelPlan, fetchChannelAccount, fetchChannelListing, fetchChannelOverview,
  newChannelManagementKey, runSubmissionAction, saveChannelPrice,
} from "./channelManagementApi";
import type { RecordValue } from "./channelManagementApi";
import {
  accountCheck, accountStats, accountStatusLabel, asRecord, asRows, attemptDiagnostics, channelLabel, dateText, listingModeLabel,
  moderationRows, pendingDescription, roleCanPublish, roleCanWrite, snapshotEntries, stateLabel, stateTone, submissionActions, text,
} from "./channelManagementModel";
import "./channelManagement.css";
import { ListingContentMaintenance } from "./ListingContentMaintenance";
import { beginChannelIntent, clearChannelIntent, isUnknownStatus, pendingChannelIntents, readChannelIntent } from "./channelManagementIntents";
import type { ChannelIntent } from "./channelManagementIntents";

function meta(name: string) { return typeof document === "undefined" ? "" : document.querySelector<HTMLMetaElement>(`meta[name="${name}"]`)?.content || ""; }
const actor = () => meta("app-actor");
const role = () => meta("app-role").trim().toLowerCase();
const canWrite = () => roleCanWrite(role());
const canPublish = () => roleCanPublish(role());
const DESCRIPTION_PAYLOAD = "mercado.item-description.v1";
const descriptionSource = (submissionId: unknown) => typeof submissionId === "string"
  ? /^(.+)\.description(?:\.\d+)?$/.exec(submissionId)?.[1] || "" : "";
function Tone({ value }: { value: unknown }) { return <span className={`cm-tone cm-tone-${stateTone(value)}`}>{stateLabel(value)}</span>; }
function DataTable({ headers, children }: { headers: string[]; children: ReactNode }) {
  return <div className="cm-table-wrap"><table className="cm-table"><thead><tr>{headers.map((header) => <th key={header}>{header}</th>)}</tr></thead><tbody>{children}</tbody></table></div>;
}
function PendingIntentRecovery({ intents, reviewed, onReview, onResume, busy }: {
  intents: ChannelIntent[]; reviewed: Set<string>; onReview: (intent: ChannelIntent) => void; onResume: (intent: ChannelIntent) => void; busy: boolean;
}) {
  if (!intents.length) return null;
  return <section className="cm-card" aria-label="待核对请求"><h2>待核对的原请求</h2>{intents.map((intent) => <article className="cm-notice" key={intent.storageKey}>
    <p>{intent.action} · {new Date(intent.createdAt).toLocaleString("zh-CN")}。先读取本地状态，再按原请求标识继续；不会创建新标识。</p>
    <button type="button" onClick={() => onReview(intent)} disabled={busy}>读取当前记录</button>
    {reviewed.has(intent.scope) && <button type="button" onClick={() => onResume(intent)} disabled={busy}>核对后继续原请求</button>}
  </article>)}</section>;
}
function resolveAccountIntents(actorId: string, data: RecordValue): ChannelIntent[] {
  const rows = pendingChannelIntents(actorId);
  const submissions = asRows(data.submissions).map((row) => asRecord(row.submission).submission_id ? asRecord(row.submission) : row);
  const plans = asRows(data.plans); const prices = asRows(data.prices);
  const resolved = rows.filter((intent) => {
    const parts = intent.scope.split(":");
    if (intent.scope.startsWith("submission:")) {
      const [, , submissionId] = parts;
      const row = submissions.find((candidate) => candidate.submission_id === submissionId);
      if (!row) return false;
      const status = String(row.status || "").toLowerCase();
      if (intent.body.action === "cancel") return ["canceled", "cancelled", "partially_canceled"].includes(status);
      if (intent.body.action === "reconcile") return !isUnknownStatus(status);
      if (intent.body.action === "resubmit" || intent.body.action === "requeue") return ["queued", "sending", "succeeded", "completed", "canceled", "cancelled"].includes(status);
      return false;
    }
    if (intent.action === "cancel-plan") {
      const planId = parts[parts.length - 1]; const row = plans.find((candidate) => candidate.plan_id === planId);
      return ["canceled", "cancelled"].includes(String(row?.status || "").toLowerCase());
    }
    if (intent.action === "save-price") {
      return prices.some((row) => row.internal_sku === intent.body.internal_sku
        && row.amount === intent.body.amount && (row.note || "") === (intent.body.note || "")
        && Date.parse(String(row.occurred_at || "")) >= intent.createdAt);
    }
    return false;
  });
  for (const intent of resolved) clearChannelIntent(intent);
  return rows.filter((intent) => !resolved.includes(intent));
}
export function ChannelOverviewPage() {
  const [data, setData] = useState<RecordValue | null>(null); const [error, setError] = useState(""); const [loading, setLoading] = useState(true);
  const generationRef = useRef(0); const controllerRef = useRef<AbortController | null>(null);
  const load = useCallback(async () => {
    const id = ++generationRef.current; controllerRef.current?.abort(); const abort = new AbortController(); controllerRef.current = abort;
    setLoading(true); setError("");
    try { const result = await fetchChannelOverview(abort.signal); if (id === generationRef.current) setData(result); }
    catch (cause) { if (id === generationRef.current && !abort.signal.aborted) setError(cause instanceof Error ? cause.message : "总览加载失败，请刷新后重试。"); }
    finally { if (id === generationRef.current) setLoading(false); }
  }, []);
  /* Initial load is an intentional read synchronization; results are generation and AbortSignal guarded. */
  /* eslint-disable react-hooks/set-state-in-effect */
  useEffect(() => { void load(); return () => { controllerRef.current?.abort(); }; }, [load]);
  /* eslint-enable react-hooks/set-state-in-effect */
  const accounts = asRows(data?.accounts);
  return <main id="main" tabIndex={-1} className="main shell cm-page">
    <header className="cm-heading"><div><h1>渠道总览</h1><p>按账号查看发布记录和渠道审核提醒。</p></div><button type="button" onClick={() => void load()} disabled={loading}>重新检查</button></header>
    {error && <ErrorState>{error}</ErrorState>}{loading && !data && <LoadingState>正在检查可见渠道账号…</LoadingState>}
    {!loading && data && accounts.length === 0 && <EmptyState>当前没有可见渠道账号。</EmptyState>}
    <section className="cm-account-grid" aria-label="渠道账号">
      {accounts.map((account) => {
        const key = text(account.channel_account_key, ""); const check = accountCheck(account.check); const local = asRecord(account.local);
        return <article className="cm-card cm-account" key={key}>
          <div className="cm-account-title"><div><h2>{text(account.display_name, key)}</h2><code>{key}</code></div><span className="cm-channel">{channelLabel(account.channel)}</span></div>
          <p className="cm-account-enabled">账号状态：<strong>{accountStatusLabel(account.status)}</strong></p>
          <div className="cm-check"><Tone value={check.tone === "good" ? "succeeded" : check.tone === "bad" ? "failed" : check.tone === "warn" ? "unknown" : ""} /><span>{check.label}</span>{check.expires && <small>凭证到期 {dateText(check.expires)}</small>}</div>
          <div className="cm-stats">
            {[ ["草稿计划", local.plan_drafts], ["已确认计划", local.plans_confirmed], ["活动 Listing", local.listings_active], ["待处理", local.pending], ["运行中任务", local.jobs_running] ].map(([label, value]) => <div key={String(label)}><span>{String(label)}</span><strong>{Number.isInteger(value) ? String(value) : "未知"}</strong></div>)}
          </div>
          {Number(local.listing_alerts) > 0 && <p className="cm-notice" role="alert">需核查 {String(local.listing_alerts)} 条刊登</p>}
          <Link className="cm-link-button" to={`/channel/accounts/${encodeURIComponent(key)}`}>查看账号详情 <span aria-hidden="true">→</span></Link>
        </article>;
      })}
    </section>
    {typeof data?.fetched_at === "string" && <p className="cm-footnote">轻量检查时间：{dateText(data.fetched_at)}</p>}
  </main>;
}

type AccountData = RecordValue & { account?: RecordValue };
type PriceEditor = { sku: string; amount: string; note: string } | null;
const ACCOUNT_TABS = ["待处理", "计划", "Listing", "提交与任务", "渠道售价"] as const;

export function ChannelAccountPage({ channelAccountKey }: { channelAccountKey: string }) {
  const [data, setData] = useState<AccountData | null>(null); const [error, setError] = useState(""); const [loading, setLoading] = useState(true);
  const [tab, setTab] = useState<(typeof ACCOUNT_TABS)[number]>("待处理"); const [busy, setBusy] = useState(""); const [notice, setNotice] = useState(""); const [priceEditor, setPriceEditor] = useState<PriceEditor>(null);
  const tabRefs = useRef<Array<HTMLButtonElement | null>>([]);
  const [pendingIntents, setPendingIntents] = useState<ChannelIntent[]>([]); const [reviewedScopes, setReviewedScopes] = useState<Set<string>>(() => new Set());
  const generationRef = useRef(0); const controllerRef = useRef<AbortController | null>(null);
  const load = useCallback(async (): Promise<boolean> => {
    const id = ++generationRef.current; controllerRef.current?.abort(); const abort = new AbortController(); controllerRef.current = abort;
    setLoading(true); setError("");
    try { const result = await fetchChannelAccount(channelAccountKey, abort.signal); if (id === generationRef.current) { setData(result as AccountData); setPendingIntents(resolveAccountIntents(actor(), result)); } return true; }
    catch (cause) { if (id === generationRef.current && !abort.signal.aborted) setError(cause instanceof Error ? cause.message : "账号记录加载失败，请刷新后核对。"); return false; }
    finally { if (id === generationRef.current) setLoading(false); }
  }, [channelAccountKey]);
  /* eslint-disable react-hooks/set-state-in-effect */
  useEffect(() => { void load(); return () => { controllerRef.current?.abort(); }; }, [load]);
  /* eslint-enable react-hooks/set-state-in-effect */
  const account = asRecord(data?.account); const plans = asRows(data?.plans); const listings = asRows(data?.listings); const submissions = asRows(data?.submissions); const jobs = asRows(data?.jobs); const prices = asRows(data?.prices); const products = asRows(data?.products);
  useEffect(() => {
    if (account.channel !== "mercado_libre" || loading || busy || priceEditor) return;
    const timer = window.setInterval(() => {
      if (!document.hidden) void load();
    }, 300000);
    return () => window.clearInterval(timer);
  }, [account.channel, loading, busy, priceEditor, load]);
  const latestPrices = [...new Map(prices.filter((price) => typeof price.internal_sku === "string").map((price) => [String(price.internal_sku), price])).values()];
  const stats = useMemo(() => accountStats(data || {}), [data]);
  const relevantIntents = pendingIntents.filter((intent) => {
    if (intent.scope.startsWith(`submission:${channelAccountKey}:`)) {
      const submissionId = intent.scope.split(":")[2]; const sub = submissions.find((row) => row.submission_id === submissionId);
      return !!sub && submissionActions(sub.status, role(), sub.recovery).some((item) => item.action === intent.body.action);
    }
    if (intent.scope.startsWith(`plan-cancel:${channelAccountKey}:`)) return canPublish();
    return intent.scope.startsWith(`price:${channelAccountKey}:`) && canWrite();
  });
  const submitAction = async (sub: RecordValue, action: string, reason = "", existingIntent?: ChannelIntent) => {
    const id = text(sub.submission_id, ""); if (!id || busy) return;
    let intent: ChannelIntent;
    const body: RecordValue = { action }; if (reason.trim()) body.reason = reason.trim();
    const scope = `submission:${channelAccountKey}:${id}:${action}`;
    try {
      if (!existingIntent && readChannelIntent(actor(), scope)) throw new Error("上一请求仍待核对；先读取当前记录，再从恢复入口继续原请求。");
      intent = existingIntent || beginChannelIntent(actor(), scope, action, body, newChannelManagementKey);
    }
    catch (cause) { setError(cause instanceof Error ? cause.message : "无法保存原请求，未发送操作。"); return; }
    setBusy(id); setError(""); setNotice("");
    try { const result = await runSubmissionAction(id, intent.body, intent.key); const status = asRecord(result.submission).status; if (!isUnknownStatus(status)) clearChannelIntent(intent); setNotice(isUnknownStatus(status) ? "操作状态未知；仅可读取记录或按原请求标识核对恢复。" : "操作已提交，正在刷新本地状态。"); await load(); }
    catch (cause) { setError(cause instanceof Error ? cause.message : "请求结果待核对；不会生成新请求标识。"); await load(); }
    finally { setBusy(""); setPendingIntents(pendingChannelIntents(actor())); }
  };
  const submitPrice = async (existingIntent?: ChannelIntent) => {
    if ((!priceEditor && !existingIntent) || busy) return;
    const amount = Number(existingIntent?.body.amount ?? priceEditor?.amount);
    if (!Number.isSafeInteger(amount) || amount <= 0) { setError("售价必须是正整数 CLP。"); return; }
    if (!actor()) { setError("无法确认当前操作人，已停止保存。"); return; }
    const sku = String(existingIntent?.body.internal_sku ?? priceEditor?.sku ?? "");
    const note = String(existingIntent?.body.note ?? priceEditor?.note.trim().slice(0, 500) ?? "");
    const body: RecordValue = existingIntent?.body ?? { channel_account_key: channelAccountKey, internal_sku: sku, amount, ...(note ? { note } : {}) };
    let intent: ChannelIntent;
    const scope = `price:${channelAccountKey}:${sku}`;
    try {
      if (!existingIntent && readChannelIntent(actor(), scope)) throw new Error("该 SKU 的原售价请求仍待核对；先读取记录，再从恢复入口继续。");
      intent = existingIntent || beginChannelIntent(actor(), scope, "save-price", body, newChannelManagementKey);
    }
    catch (cause) { setError(cause instanceof Error ? cause.message : "无法保存原请求，未发送售价更新。"); return; }
    setBusy("price"); setError("");
    try { await saveChannelPrice(intent.body, intent.key); clearChannelIntent(intent); setPriceEditor(null); setNotice("本地渠道售价已追加保存；不会自动推送渠道。"); await load(); }
    catch (cause) { setError(cause instanceof Error ? cause.message : "售价保存结果待核对；不会生成新请求标识。"); await load(); }
    finally { setBusy(""); setPendingIntents(pendingChannelIntents(actor())); }
  };
  const cancel = async (plan: RecordValue, existingIntent?: ChannelIntent) => {
    const reason = existingIntent ? String(existingIntent.body.reason || "") : window.prompt("请输入取消原因（必填）") || "";
    if (!reason.trim() || !actor() || busy) return;
    const planId = text(plan.plan_id, ""); const body = { action: "cancel", reason: reason.trim().slice(0, 500) };
    let intent: ChannelIntent;
    const scope = `plan-cancel:${channelAccountKey}:${planId}`;
    try {
      if (!existingIntent && readChannelIntent(actor(), scope)) throw new Error("原取消请求仍待核对；先读取当前记录，再从恢复入口继续。");
      intent = existingIntent || beginChannelIntent(actor(), scope, "cancel-plan", body, newChannelManagementKey);
    }
    catch (cause) { setError(cause instanceof Error ? cause.message : "无法保存原请求，未发送取消操作。"); return; }
    setBusy(planId || "plan"); setError("");
    try { const result = await cancelPlan(planId, String(intent.body.reason || ""), intent.key); if (!isUnknownStatus(asRecord(result.plan).status)) clearChannelIntent(intent); setNotice("取消请求已返回，正在刷新本地状态。"); await load(); }
    catch (cause) { setError(cause instanceof Error ? cause.message : "请求结果待核对；不会生成新请求标识。"); await load(); }
    finally { setBusy(""); setPendingIntents(pendingChannelIntents(actor())); }
  };
  const reviewIntent = async (intent: ChannelIntent) => { if (await load()) setReviewedScopes((current) => new Set(current).add(intent.scope)); };
  const resumeIntent = (intent: ChannelIntent) => {
    const parts = intent.scope.split(":");
    if (intent.scope.startsWith("submission:")) {
      const submissionId = parts[2]; const sub = submissions.find((row) => row.submission_id === submissionId);
      if (sub) void submitAction(sub, String(intent.body.action), String(intent.body.reason || ""), intent);
    } else if (intent.action === "cancel-plan") {
      const planId = parts[parts.length - 1]; const source = plans.find((row) => row.plan_id === planId);
      if (source && canPublish()) void cancel(source, intent);
    } else if (intent.action === "save-price" && canWrite()) void submitPrice(intent);
  };
  const jobsBySubmission = new Map<string, RecordValue[]>(); for (const job of jobs) { const id = text(job.submission_id, ""); if (!jobsBySubmission.has(id)) jobsBySubmission.set(id, []); jobsBySubmission.get(id)?.push(job); }
  const alerts = listings.filter(row => asRecord(row.observation).alert === true);
  const pending = [
    ...alerts.map(row => ({
      kind: "刊登审核", id: row.external_listing_id, status: "needs_review",
      href: `/channel/listings/${encodeURIComponent(channelAccountKey)}/${encodeURIComponent(text(row.listing_key))}`,
      detail: text(row.product_key) + " · " + text(asRecord(row.observation).code, "查看渠道审核"),
      time: asRecord(row.observation).observed_at,
    })),
    ...plans.filter((plan) => plan.status === "blocked_price_changed").map((plan) => ({ kind: "计划", id: plan.plan_id, status: plan.status, href: `/channel/plans/${encodeURIComponent(text(plan.plan_id, ""))}`, detail: "确认后售价变化；原计划不会执行，请克隆为新草稿重新确认。", time: plan.updated_at || plan.created_at })),
    ...listings.filter((listing) => listing.lifecycle_status === "stopping").map((listing) => ({ kind: "Listing", id: listing.listing_key, status: listing.lifecycle_status, href: `/channel/listings/${encodeURIComponent(channelAccountKey)}/${encodeURIComponent(text(listing.listing_key, ""))}`, detail: "下架处理中；结果未知前仍可能在线。", time: listing.created_at })),
    ...submissions.filter((sub) => ["queued", "blocked", "sending", "unknown", "reconciling", "needs_review", "failed"].includes(String(sub.status))).map((sub) => ({ kind: "提交", id: sub.submission_id, status: sub.status, href: `/channel/listings/${encodeURIComponent(channelAccountKey)}/${encodeURIComponent(text(sub.listing_key, ""))}`, detail: pendingDescription(sub.status), time: sub.updated_at || sub.created_at })),
  ].sort((a, b) => String(a.time || "").localeCompare(String(b.time || "")));
  return <main id="main" tabIndex={-1} className="main shell cm-page">
    <nav className="cm-crumb"><Link to="/channel">渠道总览</Link><span>/</span><span>账号详情</span></nav>
    {error && <ErrorState>{error}</ErrorState>}{notice && <p className="cm-notice" role="status">{notice}</p>}
    {loading && !data ? <LoadingState>正在读取账号本地记录…</LoadingState> : data && <>
      <header className="cm-heading"><div><p className="cm-eyebrow">{channelLabel(account.channel)} · 账号</p><h1>{text(account.display_name, channelAccountKey)}</h1><code>{channelAccountKey}</code><div className="cm-account-status"><strong>账号状态：{accountStatusLabel(account.status)}</strong><span>{accountCheck(account.check).label}</span></div></div><div className="cm-toolbar"><button type="button" onClick={() => void load()} disabled={loading || !!busy}>刷新本地记录</button><Link to={`/channel/plans/new?channel_account_key=${encodeURIComponent(channelAccountKey)}`}>新建上架计划</Link><Link to={`/channel/costing?channel_account_key=${encodeURIComponent(channelAccountKey)}`}>店铺成本规则</Link></div></header>
      <section className="cm-stats cm-card" aria-label="账号统计">{[["草稿计划", stats.drafts], ["已确认计划", stats.confirmed], ["活动 Listing", stats.active], ["待处理", stats.pending + alerts.length], ["运行中任务", stats.jobs]].map(([label, value]) => <div key={String(label)}><span>{label}</span><strong>{value}</strong></div>)}</section>
      {alerts.length > 0 && <section className="cm-card" role="alert">
        <h2>刊登审核提醒 · {alerts.length}</h2>
        {alerts.map(row => {
          const state = asRecord(row.observation);
          return <p key={text(row.listing_key)}>
            <Link to={`/channel/listings/${encodeURIComponent(channelAccountKey)}/${encodeURIComponent(text(row.listing_key))}`}>{text(row.product_key)} · {text(row.external_listing_id)}</Link>
            {" · "}{state.forbidden ? "已禁售" : "需核查"}
            {" · "}{state.code === "DOMAIN_WRONG_CATEG_V2" ? "类目错误" : text(state.reason, text(state.code, "查看审核详情"))}
            {" · "}{state.stale || state.reason_stale ? "历史记录，待复核 · " : ""}{dateText(state.observed_at)}
          </p>;
        })}
      </section>}
      <PendingIntentRecovery intents={relevantIntents} reviewed={reviewedScopes} onReview={(intent) => void reviewIntent(intent)} onResume={resumeIntent} busy={!!busy || loading} />
      <div className="cm-tabs" role="tablist" aria-label="账号内容">{ACCOUNT_TABS.map((name, index) => <button ref={(node) => { tabRefs.current[index] = node; }} id={`account-tab-${index}`} role="tab" aria-controls={`account-panel-${index}`} aria-selected={tab === name} tabIndex={tab === name ? 0 : -1} key={name} onKeyDown={(event) => { let next = index; if (event.key === "ArrowRight") next = (index + 1) % ACCOUNT_TABS.length; else if (event.key === "ArrowLeft") next = (index - 1 + ACCOUNT_TABS.length) % ACCOUNT_TABS.length; else if (event.key === "Home") next = 0; else if (event.key === "End") next = ACCOUNT_TABS.length - 1; else return; event.preventDefault(); setTab(ACCOUNT_TABS[next]!); tabRefs.current[next]?.focus(); }} onClick={() => setTab(name)}>{name}</button>)}</div>
      {tab === "待处理" && <section id="account-panel-0" role="tabpanel" aria-labelledby="account-tab-0" tabIndex={0} className="cm-card"><h2>待处理事项</h2>{pending.length === 0 ? <EmptyState>目前没有需要关注的事项。</EmptyState> : <DataTable headers={["类型", "记录", "状态", "说明", "时间"]}>{pending.map((item, index) => <tr key={`${item.kind}-${String(item.id)}-${index}`}><td>{item.kind}</td><td><Link to={item.href}>{text(item.id)}</Link></td><td><Tone value={item.status} /></td><td>{item.detail}</td><td>{dateText(item.time)}</td></tr>)}</DataTable>}</section>}
      {tab === "计划" && <section id="account-panel-1" role="tabpanel" aria-labelledby="account-tab-1" tabIndex={0} className="cm-card"><h2>上架计划</h2>{plans.length === 0 ? <EmptyState>暂无上架计划。</EmptyState> : <DataTable headers={["计划 ID", "商品", "组合方式", "成员", "状态", "更新时间", "操作"]}>{plans.map((plan) => <tr key={text(plan.plan_id)}><td><code>{text(plan.plan_id)}</code></td><td><code>{text(plan.product_key)}</code></td><td>{listingModeLabel(plan.listing_mode)}</td><td>{asRows(plan.members).length}</td><td><Tone value={plan.status} /></td><td>{dateText(plan.updated_at || plan.created_at)}</td><td className="cm-actions">{plan.status === "draft" && <Link to={`/channel/plans/${encodeURIComponent(text(plan.plan_id, ""))}`}>{canWrite() ? "继续编辑" : "查看"}</Link>}{plan.status === "blocked_price_changed" && <Link to={`/channel/plans/${encodeURIComponent(text(plan.plan_id, ""))}`}>{canPublish() ? "克隆为新草稿并编辑" : "查看"}</Link>}{plan.status === "confirmed" && canPublish() && <button type="button" disabled={!!busy} onClick={() => void cancel(plan)}>取消计划</button>}{plan.status !== "draft" && plan.status !== "blocked_price_changed" && <Link to={`/channel/plans/${encodeURIComponent(text(plan.plan_id, ""))}`}>查看</Link>}</td></tr>)}</DataTable>}</section>}
      {tab === "Listing" && <section id="account-panel-2" role="tabpanel" aria-labelledby="account-tab-2" tabIndex={0} className="cm-card"><h2>Listing</h2><p className="cm-muted">MLC 新刊登和异常每小时轮询，其他每 8 小时轮询。点击详情实时核查。</p>{listings.length === 0 ? <EmptyState>暂无 Listing。</EmptyState> : <DataTable headers={["Listing", "商品", "组合方式", "成员", "外部 ID", "状态", "创建时间"]}>{listings.map((listing) => <tr key={text(listing.listing_key)}><td><Link to={`/channel/listings/${encodeURIComponent(channelAccountKey)}/${encodeURIComponent(text(listing.listing_key, ""))}`}>{text(listing.listing_key)}</Link></td><td><code>{text(listing.product_key)}</code></td><td>{listingModeLabel(listing.listing_mode)}</td><td>{asRows(listing.members).length}</td><td><code>{text(listing.external_listing_id)}</code></td><td><ListingState row={listing} /></td><td>{dateText(listing.created_at)}</td></tr>)}</DataTable>}</section>}
      {tab === "提交与任务" && <section id="account-panel-3" role="tabpanel" aria-labelledby="account-tab-3" tabIndex={0} className="cm-card"><h2>提交与任务</h2><p className="cm-notice">UNKNOWN 只允许只读对账，不会显示重发动作。</p>{submissions.length === 0 ? <EmptyState>暂无提交记录。</EmptyState> : <DataTable headers={["提交", "动作", "Listing", "状态", "任务", "说明与诊断", "操作"]}>{submissions.map((sub) => { const relatedJobs = jobsBySubmission.get(text(sub.submission_id, "")) || []; const details = [...attemptDiagnostics(sub.latest_attempt), ...(!(asRecord(sub.latest_attempt).kind === "send") ? attemptDiagnostics(sub.latest_send_attempt) : [])]; return <tr key={text(sub.submission_id)}><td><code>{text(sub.submission_id)}</code></td><td>{text(sub.operation)}</td><td><Link to={`/channel/listings/${encodeURIComponent(channelAccountKey)}/${encodeURIComponent(text(sub.listing_key, ""))}`}>{text(sub.listing_key)}</Link></td><td><Tone value={sub.status} /></td><td>{relatedJobs.map((job) => <div key={text(job.job_id)}><Tone value={job.status} /> <code>{text(job.job_id)}</code></div>)}</td><td><div>{text(sub.blocked_reason || sub.needs_review_reason || sub.canceled_reason || sub.scheduler_reason, pendingDescription(sub.status))}</div>{details.map((detail) => <small className="cm-diagnostic" key={detail}>{detail}</small>)}</td><td><ActionButtons submission={sub} busy={busy === text(sub.submission_id, "")} onAction={(action, reason) => void submitAction(sub, action, reason)} /></td></tr>; })}</DataTable>}</section>}
      {tab === "渠道售价" && <section id="account-panel-4" role="tabpanel" aria-labelledby="account-tab-4" tabIndex={0} className="cm-card"><h2>渠道售价</h2><p className="cm-notice">CLP 正整数；保存会追加本地历史，不会自动推送渠道。</p>{latestPrices.length === 0 ? <EmptyState>尚无渠道售价记录。</EmptyState> : <DataTable headers={["内部 SKU", "最近售价 CLP", "设置者", "时间", "备注", "操作"]}>{latestPrices.map((price) => <tr key={text(price.internal_sku)}><td><code>{text(price.internal_sku)}</code></td><td>{text(price.amount)}</td><td>{text(price.set_by)}</td><td>{dateText(price.occurred_at)}</td><td>{text(price.note, "")}</td><td>{canWrite() && <button type="button" onClick={() => setPriceEditor({ sku: text(price.internal_sku, ""), amount: String(price.amount || ""), note: text(price.note, "") })}>修改售价</button>}</td></tr>)}</DataTable>}{canWrite() && priceEditor && <div className="cm-editor"><h3>设置新售价 · {priceEditor.sku}</h3><label>售价（CLP 正整数）<input type="number" min="1" step="1" value={priceEditor.amount} onChange={(event) => setPriceEditor({ ...priceEditor, amount: event.target.value })} /></label><label>备注（可选）<input maxLength={500} value={priceEditor.note} onChange={(event) => setPriceEditor({ ...priceEditor, note: event.target.value })} /></label><button type="button" disabled={!!busy} onClick={() => void submitPrice()}>保存售价</button><button type="button" disabled={!!busy} onClick={() => setPriceEditor(null)}>取消</button></div>}</section>}
      {products.length > 0 && <section className="cm-card"><h2>本账号商品</h2><div className="cm-product-list">{products.map((product) => <div key={text(product.product_key)}><code>{text(product.product_key)}</code><span>Listing {text(product.listing_count, "0")} · 草稿 {text(product.draft_plan_count, "0")}</span>{canWrite() && <Link to={`/channel/plans/new?channel_account_key=${encodeURIComponent(channelAccountKey)}&product_key=${encodeURIComponent(text(product.product_key, ""))}`}>新建上架计划</Link>}</div>)}</div></section>}
      <p className="cm-footnote">刷新只读本地记录。打开刊登详情可实时核查。</p>
    </>}
  </main>;
}

function ActionButtons({ submission, busy, onAction }: { submission: RecordValue; busy: boolean; onAction: (action: string, reason?: string) => void }) {
  const actions = submissionActions(submission.status, role(), submission.recovery);
  return <div className="cm-action-list">{actions.map((item) => <button type="button" key={item.action} disabled={busy || !actor()} onClick={() => { if (item.reason) { const reason = window.prompt("请输入取消原因（必填）") || ""; if (reason.trim()) onAction(item.action, reason.trim().slice(0, 500)); } else onAction(item.action); }}>{busy ? "处理中…" : item.label}</button>)}</div>;
}

export function ChannelListingPage({ channelAccountKey, listingKey }: { channelAccountKey: string; listingKey: string }) {
  const [data, setData] = useState<RecordValue | null>(null); const [error, setError] = useState(""); const [loading, setLoading] = useState(true); const [busy, setBusy] = useState(""); const [notice, setNotice] = useState("");
  const [pendingIntents, setPendingIntents] = useState<ChannelIntent[]>([]); const [reviewedScopes, setReviewedScopes] = useState<Set<string>>(() => new Set());
  const generationRef = useRef(0); const controllerRef = useRef<AbortController | null>(null);
  const load = useCallback(async (): Promise<RecordValue | null> => {
    const id = ++generationRef.current; controllerRef.current?.abort(); const abort = new AbortController(); controllerRef.current = abort;
    setLoading(true); setError("");
    try { const result = await fetchChannelListing(channelAccountKey, listingKey, abort.signal); if (id === generationRef.current) { setData(result); setPendingIntents(pendingChannelIntents(actor()).filter((intent) => intent.scope.startsWith(`submission:${channelAccountKey}:`))); } return result; }
    catch (cause) { if (id === generationRef.current && !abort.signal.aborted) setError(cause instanceof Error ? cause.message : "Listing 查询失败，请手动重试。"); return null; }
    finally { if (id === generationRef.current) setLoading(false); }
  }, [channelAccountKey, listingKey]);
  /* eslint-disable react-hooks/set-state-in-effect */
  useEffect(() => { void load(); return () => { controllerRef.current?.abort(); }; }, [load]);
  /* eslint-enable react-hooks/set-state-in-effect */
  const listing = asRecord(data?.listing); const plan = asRecord(data?.plan); const query = asRecord(data?.query); const snapshot = asRecord(query.snapshot); const values = snapshotEntries(snapshot); const moderation = moderationRows(snapshot); const submissions = apiRows(data?.submissions);
  const relevantListingIntents = pendingIntents.filter((intent) => intent.scope.startsWith(`submission:${channelAccountKey}:`)
    && submissions.some((group) => { const sub = asRecord(group.submission); return sub.submission_id === intent.scope.split(":")[2]
      && submissionActions(sub.status, role(), sub.recovery).some((item) => item.action === intent.body.action); }));
  const resumeListingIntent = (intent: ChannelIntent) => {
    const submissionId = intent.scope.split(":")[2]; const group = submissions.find((candidate) => asRecord(candidate.submission).submission_id === submissionId);
    const sub = asRecord(group?.submission); const action = String(intent.body.action || "");
    if (sub.submission_id && submissionActions(sub.status, role(), sub.recovery).some((candidate) => candidate.action === action)) {
      void runAction(sub, action, String(intent.body.reason || ""), intent);
    }
  };
  const runAction = async (sub: RecordValue, action: string, reason = "", existingIntent?: ChannelIntent) => {
    const id = text(sub.submission_id, ""); if (!id || busy) return;
    const body: RecordValue = { action }; if (reason.trim()) body.reason = reason.trim();
    let intent: ChannelIntent;
    const scope = `submission:${channelAccountKey}:${id}:${action}`;
    try {
      if (!existingIntent && readChannelIntent(actor(), scope)) throw new Error("上一请求仍待核对；先读取当前记录，再从恢复入口继续原请求。");
      intent = existingIntent || beginChannelIntent(actor(), scope, action, body, newChannelManagementKey);
    }
    catch (cause) { setError(cause instanceof Error ? cause.message : "无法保存原请求，未发送操作。"); return; }
    setBusy(id); setError(""); setNotice("");
    try { const result = await runSubmissionAction(id, intent.body, intent.key); if (!isUnknownStatus(asRecord(result.submission).status)) clearChannelIntent(intent); setNotice("操作已返回，正在核对本地状态。"); await load(); }
    catch (cause) { setError(cause instanceof Error ? cause.message : "请求结果待核对；不会生成新请求标识。"); await load(); }
    finally { setBusy(""); setPendingIntents(pendingChannelIntents(actor()).filter((item) => item.scope.startsWith(`submission:${channelAccountKey}:`))); }
  };
  const reviewListingIntent = async (intent: ChannelIntent) => { if (await load()) setReviewedScopes((current) => new Set(current).add(intent.scope)); };
  const succeeded = query.query_status === "succeeded" && Object.keys(snapshot).length > 0;
  const stale = query.snapshot_is_stale === true;
  return <main id="main" tabIndex={-1} className="main shell cm-page cm-listing-page">
    <nav className="cm-crumb"><Link to="/channel">渠道总览</Link><span>/</span><Link to={`/channel/accounts/${encodeURIComponent(channelAccountKey)}`}>账号</Link><span>/</span><span>Listing</span></nav>
    {error && <ErrorState>{error}</ErrorState>}{notice && <p className="cm-notice" role="status">{notice}</p>}
    <header className="cm-heading"><div><p className="cm-eyebrow">渠道 Listing · {channelLabel(listing.channel)}</p><h1>{text(listing.listing_key, listingKey)}</h1><p>本地身份与本次渠道观测分开展示，旧快照不会当作实时状态。</p></div><button type="button" onClick={() => void load()} disabled={loading}>重新查询渠道状态</button></header>
    {loading && !data && <LoadingState>正在查询渠道实时状态…本次请求最多执行一次查询。</LoadingState>}
    {data && <>
      <section className="cm-card"><h2>渠道实时状态</h2>{succeeded ? <><p className="cm-observation"><Tone value="succeeded" /> 观测时间：{dateText(snapshot.observed_at)}</p><div className="cm-snapshot">{values.map(([key, value]) => <div key={key}><span>{key}</span><strong>{typeof value === "string" || typeof value === "number" ? String(value) : "未知"}</strong></div>)}</div><p className="cm-footnote">渠道侧只读观测，不会写回本地售价、库存或商品资料。</p></> : <><p className="cm-failure"><Tone value="failed" /> 本次查询{query.query_status === "failed" ? "失败" : "结果未确认"} · {dateText(query.queried_at)}</p><p>{text(asRecord(query.failure).message, "实时状态暂不可用。请核对后再手动重试。")}</p>{stale && Object.keys(snapshot).length > 0 ? <div className="cm-history"><h3>历史观测记录（不代表当前渠道状态）</h3><p>观测时间：{dateText(snapshot.observed_at)}</p><div className="cm-snapshot">{values.map(([key, value]) => <div key={key}><span>{key}</span><strong>{typeof value === "string" || typeof value === "number" ? String(value) : "未知"}</strong></div>)}</div></div> : <p className="cm-muted">尚无可展示的历史观测记录。</p>}</>}
        {moderation.length > 0 && <div className="cm-moderation"><h3>审核原因{stale ? " · 历史信息" : ""}</h3>{moderation.map((item, index) => <article key={index}><strong>{text(item.reason, "渠道未提供原因")}</strong>{typeof item.code === "string" && <span>代码：{item.code}</span>}{typeof item.remedy === "string" && <p>建议处理：{item.remedy}</p>}{item.evidenceCount != null && <small>证据项：{String(item.evidenceCount)}</small>}</article>)}</div>}
      </section>
      <section className="cm-card"><h2>本地 Listing 身份</h2><dl className="cm-details"><div><dt>渠道账号</dt><dd><Link to={`/channel/accounts/${encodeURIComponent(channelAccountKey)}`}>{channelAccountKey}</Link></dd></div><div><dt>生命周期</dt><dd><Tone value={listing.lifecycle_status} /></dd></div><div><dt>组合方式</dt><dd>{listingModeLabel(listing.listing_mode)}</dd></div><div><dt>外部 ID</dt><dd><code>{text(listing.external_listing_id, "尚未回填")}</code></dd></div><div><dt>来源计划</dt><dd>{listing.created_from_plan_id ? <Link to={`/channel/plans/${encodeURIComponent(text(listing.created_from_plan_id, ""))}`}>{text(listing.created_from_plan_id)}</Link> : "无（可能是历史迁移记录）"}</dd></div><div><dt>创建时间</dt><dd>{dateText(listing.created_at)}</dd></div><div><dt>替代自</dt><dd>{listing.supersedes_listing_key ? <Link to={`/channel/listings/${encodeURIComponent(channelAccountKey)}/${encodeURIComponent(text(listing.supersedes_listing_key, ""))}`}>{text(listing.supersedes_listing_key)}</Link> : "—"}</dd></div></dl>
        <h3>成员 SKU</h3>{asRows(listing.members).length ? <DataTable headers={["成员键", "内部 SKU", "变体", "销售身份与包装", "Seller SKU", "外部变体 ID"]}>{asRows(listing.members).map((member, index) => { const components = asRows(member.components); const packageLabel = member.packaging_kind === "fixed_bundle" ? `${text(member.packaging_name, "固定组合")} · ${components.map((part) => `${text(part.internal_sku)} × ${Number.isInteger(part.quantity) ? String(part.quantity) : "数量未知"}`).join("、") || "组成未返回"}` : text(member.packaging_name, text(member.packaging_kind, "普通销售项")); return <tr key={text(member.member_key, String(index))}><td><code>{text(member.member_key)}</code></td><td><code>{text(member.internal_sku, member.packaging_kind === "fixed_bundle" ? "固定组合（无单件 SKU）" : "—")}</code></td><td><code>{text(member.variant_key)}</code></td><td><span>{packageLabel}</span>{typeof member.sale_identity === "string" && <small className="cm-diagnostic">销售身份：{member.sale_identity}</small>}</td><td>{text(member.seller_sku)}</td><td><code>{text(member.external_variant_id)}</code></td></tr>; })}</DataTable> : <EmptyState>本地记录没有成员信息。</EmptyState>}
      </section>
      <ListingContentMaintenance channelAccountKey={channelAccountKey} listingKey={listingKey} channel={listing.channel} externalListingId={listing.external_listing_id} plan={plan} submissions={submissions} onRefresh={load} />
      <PendingIntentRecovery intents={relevantListingIntents} reviewed={reviewedScopes} onReview={(intent) => void reviewListingIntent(intent)} onResume={resumeListingIntent} busy={!!busy || loading} />
      <section className="cm-card"><h2>来源上架计划</h2>{Object.keys(plan).length === 0 ? <EmptyState>本地无来源计划记录。</EmptyState> : <p><Link to={`/channel/plans/${encodeURIComponent(text(plan.plan_id, ""))}`}>{text(plan.plan_id)}</Link> · <Tone value={plan.status} /> · {listingModeLabel(plan.listing_mode)} · 更新于 {dateText(plan.updated_at)}</p>}</section>
      <section className="cm-card"><h2>提交与任务</h2>{submissions.length === 0 ? <EmptyState>暂无提交记录。</EmptyState> : submissions.map((group, index) => {
        const sub = asRecord(group.submission); const jobs = asRows(group.jobs); const isDescription = asRecord(sub.payload).payload_schema_version === DESCRIPTION_PAYLOAD;
        const source = descriptionSource(sub.submission_id); const sameSource = isDescription && source ? submissions.map((entry) => asRecord(entry.submission)).filter((entry) => asRecord(entry.payload).payload_schema_version === DESCRIPTION_PAYLOAD && descriptionSource(entry.submission_id) === source) : [];
        const latestDescriptionId = [...sameSource].sort((a, b) => String(b.created_at || "").localeCompare(String(a.created_at || "")))[0]?.submission_id;
        const showBackfillLink = isDescription && sub.submission_id === latestDescriptionId && ["failed", "canceled"].includes(String(sub.status)) && canPublish();
        const actions = submissionActions(sub.status, role(), sub.recovery).filter((item) => !(isDescription && item.action === "resubmit")); const latestAttempt = asRecord(sub.latest_attempt); const diagnostics = [...attemptDiagnostics(latestAttempt), ...(latestAttempt.kind !== "send" ? attemptDiagnostics(sub.latest_send_attempt) : [])];
        return <article className="cm-submission" key={text(sub.submission_id, String(index))}><header><code>{text(sub.submission_id)}</code><Tone value={sub.status} /><span>{text(sub.operation)} · {dateText(sub.updated_at || sub.created_at)}</span></header>{sub.status === "unknown" && <p className="cm-notice">结果未知：禁止重发，只能先发起只读对账。</p>}{typeof sub.blocked_reason === "string" && <p>阻断原因：{sub.blocked_reason}</p>}{typeof sub.needs_review_reason === "string" && <p>复核说明：{sub.needs_review_reason}</p>}{diagnostics.map((detail) => <p className="cm-diagnostic" key={detail}>{detail}</p>)}{jobs.map((job) => <p key={text(job.job_id)}><Tone value={job.status} /> <code>{text(job.job_id)}</code> · {dateText(job.updated_at)}</p>)}<ActionButtons submission={sub} busy={busy === text(sub.submission_id, "")} onAction={(action, reason) => void runAction(sub, action, reason)} />{showBackfillLink && <button type="button" onClick={() => document.getElementById("listing-description-state")?.scrollIntoView({ block: "center" })}>预览并补齐描述</button>}{actions.length === 0 && !showBackfillLink && <p className="cm-muted">当前角色与状态没有可执行动作。</p>}</article>;
      })}</section>
    </>}
  </main>;
}

function ListingState({ row }: { row: RecordValue }) {
  const obs = asRecord(row.observation);
  if (!obs.status) return <Tone value={row.lifecycle_status} />;
  const labels: Record<string, string> = { active: "在售", paused: "暂停", closed: "已关闭", under_review: "审核中", unknown: "待同步" };
  return <>{obs.forbidden ? "已禁售" : labels[String(obs.status)] || text(obs.status)}
    {!!obs.observed_at && <div className="cm-muted">{obs.stale ? "历史 · " : ""}{dateText(obs.observed_at)}</div>}
  </>;
}
