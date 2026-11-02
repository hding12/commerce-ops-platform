import { useCallback, useEffect, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { apiRequest } from "../../shared/api/client";
import type { PlanSubmissionGroup } from "../channel-plans/planResultSchema";
import "./channelAccountTasks.css";

type Props = { channelAccountKey?: string };
type Submission = PlanSubmissionGroup["submission"];
type Job = PlanSubmissionGroup["jobs"][number];
type Task = { submission: Submission; jobs: Job[]; title?: string };
type Listing = { channel_account_key: string; listing_key: string; external_listing_id?: string | null; product_key?: string; status?: string };
const listingHref = (listing: Listing) => `/channel/listings/${encodeURIComponent(listing.channel_account_key)}/${encodeURIComponent(listing.listing_key)}`;
type AccountData = { account: { channel_account_key: string; display_name: string }; plans: Array<{ plan_id: string; channel_account_key: string; content?: { title?: string } }>; submissions: Submission[]; jobs: Job[]; listings?: Listing[] };
const pendingStatuses = new Set(["failed", "blocked", "unknown", "needs_review", "queued", "sending", "reconciling", "pending", "running"]);
const label = (value: string) => ({ succeeded: "成功", failed: "失败", blocked: "已阻断", unknown: "结果待核对", needs_review: "需要人工核对", pending: "待处理", queued: "排队中", running: "运行中", confirmed: "已确认", reconciling: "核对中" }[value] || `未知状态（${value}）`);
export function ChannelAccountTasksPage({ channelAccountKey: propKey }: Props) {
  const params = useParams<{ accountKey: string }>();
  const channelAccountKey = propKey ?? params.accountKey ?? "";
  const [account, setAccount] = useState<AccountData["account"] | null>(null);
  const [tasks, setTasks] = useState<Task[]>([]);
  const [listings, setListings] = useState<Listing[]>([]);
  const [error, setError] = useState(""); const [loading, setLoading] = useState(true);
  const [filter, setFilter] = useState<"all" | "pending">("all"); const [revision, setRevision] = useState(0);
  const refresh = useCallback(async (signal?: AbortSignal) => {
    try {
      const result = await apiRequest<{ data: AccountData }>(`/api/v1/channel/accounts/${encodeURIComponent(channelAccountKey)}`, { signal });
      if (signal?.aborted) return;
      const next = result.data;
      if (next.account?.channel_account_key !== channelAccountKey) throw new Error("账号身份与请求不一致，已停止显示。");
      const plans = new Map(next.plans.filter((p) => p.channel_account_key === channelAccountKey).map((p) => [p.plan_id, p]));
      const bySubmission = new Map<string, Job[]>();
      for (const job of next.jobs) { const list = bySubmission.get(job.submission_id) ?? []; list.push(job); bySubmission.set(job.submission_id, list); }
      const rows = next.submissions.filter((s) => s.channel_account_key === channelAccountKey && plans.has(s.plan_id)).map((submission) => ({ submission, jobs: (bySubmission.get(submission.submission_id) ?? []).filter((job) => job.submission_id === submission.submission_id), title: plans.get(submission.plan_id)?.content?.title }));
      setAccount(next.account); setTasks(rows); setListings((next.listings ?? []).filter((listing) => listing.channel_account_key === channelAccountKey && Boolean(listing.listing_key))); setError("");
    } catch (cause) { if (signal?.aborted) return; setError(cause instanceof Error ? cause.message : "请求未完成，请核对当前状态后再继续。"); }
    finally { if (!signal?.aborted) setLoading(false); }
  }, [channelAccountKey]);
  useEffect(() => {
    const controller = new AbortController();
    queueMicrotask(() => { if (!controller.signal.aborted) void refresh(controller.signal); });
    return () => controller.abort();
  }, [refresh, revision]);
  const currentAccount = account?.channel_account_key === channelAccountKey ? account : null;
  const currentListings = currentAccount ? listings : [];
  const visible = (currentAccount ? tasks : []).filter(({ submission, jobs }) => filter === "all" || pendingStatuses.has(submission.status) || jobs.some((job) => pendingStatuses.has(job.status)));
  return <main className="shell main channel-account-tasks" aria-labelledby="account-tasks-title">
    <header><Link to="/channel">返回渠道总览</Link><h1 id="account-tasks-title">{currentAccount?.display_name || "渠道账号"} · 账号任务</h1><p>店铺：{currentAccount?.display_name || "读取中"} · 账号键：<code>{channelAccountKey}</code></p></header>
    <div className="channel-account-tasks__toolbar"><div role="group" aria-label="任务筛选"><button type="button" aria-pressed={filter === "all"} onClick={() => setFilter("all")}>全部</button><button type="button" aria-pressed={filter === "pending"} onClick={() => setFilter("pending")}>待处理</button></div><button type="button" onClick={() => { setLoading(true); setRevision((v) => v + 1); }}>刷新账号任务</button></div>
    {error && <p role="alert">{error}{tasks.length > 0 && " 已保留最近一次成功读取的数据。"}</p>}{loading && tasks.length === 0 && <p role="status">正在读取账号任务…</p>}{!loading && !error && visible.length === 0 && <p>当前筛选下没有任务。</p>}
    {currentAccount && <section aria-label="账号 Listing"><h2>账号 Listing</h2><p>仅展示本地已记录的 Listing 身份。详情使用现有工作台，打开后会执行只读渠道查询。</p>
      {currentListings.length ? <ul>{currentListings.map((listing) => <li key={listing.listing_key}>
        <strong>{listing.listing_key}</strong> · 商品 {listing.product_key || "未提供"} · 远端 ID {listing.external_listing_id || "未提供"} · 状态 {listing.status || "未提供"}
        {listing.external_listing_id ? <> · <a href={listingHref(listing)}>打开 Listing 详情 {listing.external_listing_id}</a></> : <span> · 尚无远端 Listing 身份，暂不提供详情链接。</span>}
      </li>)}</ul> : <p>当前账号没有已记录的 Listing。</p>}
    </section>}
    <ul className="channel-account-tasks__list">{visible.map(({ submission: s, jobs }) => <li key={s.submission_id}><article aria-label={`提交 ${s.submission_id}`}><h2>{s.sale_item || s.listing_key}</h2><p>状态：{label(s.status)} · 提交 {s.submission_id}</p><p>最近尝试：{s.latest_attempt ? `${label(s.latest_attempt.outcome)} · ${s.latest_attempt.finished_at || s.latest_attempt.started_at}` : "暂无"}；总尝试次数：{s.attempt_count}</p><Link to={`/channel/plans/${encodeURIComponent(s.plan_id)}`}>打开计划 {s.plan_id}</Link>{currentListings.filter((listing) => listing.listing_key === s.listing_key && listing.external_listing_id).map((listing) => <a key={listing.listing_key} href={listingHref(listing)}> · 打开 Listing 详情 {listing.external_listing_id}</a>)}<details><summary>查看最近尝试与关联 Job</summary><p>仅提供最近一次尝试记录；接口未提供完整 attempts 历史。</p>{s.latest_attempt && <dl><dt>类型</dt><dd>{s.latest_attempt.kind}</dd><dt>结果</dt><dd>{label(s.latest_attempt.outcome)}</dd>{s.latest_attempt.error_code && <><dt>错误码</dt><dd>{s.latest_attempt.error_code}</dd></>}</dl>}<h3>关联 Job</h3>{jobs.length ? <ul>{jobs.map((job) => <li key={job.job_id}>{job.job_id} · {label(job.status)}</li>)}</ul> : <p>暂无关联 Job。</p>}</details></article></li>)}</ul>
  </main>;
}
