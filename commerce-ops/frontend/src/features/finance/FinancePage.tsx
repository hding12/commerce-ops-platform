import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { apiRequest } from "../../shared/api/client";
import { secureMutationKey } from "../../shared/api/secureMutationKey";
import { FinanceOrderDetail } from "./FinanceOrderDetail";
import { accountSchema, envelope, jobSchema, orderDetailSchema, overviewSchema, pageSchema, type Account, type Entry, type Job, type OrderDetail, type Overview } from "./financeTypes";
import "./finance.css";

const money = (value: string | null) => value === null ? "未知" : new Intl.NumberFormat("es-CL", { style: "currency", currency: "CLP", maximumFractionDigits: 0 }).format(Number(value));
const thisMonth = () => new Date().toISOString().slice(0, 7);
const terminal = (status: Job["status"]) => !["queued", "running"].includes(status);
const categoryNames = new Set(["gross", "refunds", "goods", "shipping", "commission", "ads", "other", "unclassified", "cancel"]);

function query(period: string, account: string) {
  const params = new URLSearchParams({ period });
  if (account) params.set("account_key", account);
  return params;
}

export function FinancePage() {
  const [mode, setMode] = useState<"month" | "year">("month");
  const [period, setPeriod] = useState(thisMonth());
  const [account, setAccount] = useState("");
  const [accounts, setAccounts] = useState<Account[]>([]);
  const [overview, setOverview] = useState<Overview | null>(null);
  const [entries, setEntries] = useState<Entry[]>([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [metric, setMetric] = useState<"income" | "expenses" | "surplus">("expenses");
  const [category, setCategory] = useState<string | null>(null);
  const [selected, setSelected] = useState<OrderDetail | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [job, setJob] = useState<Job | null>(null);
  const [syncing, setSyncing] = useState(false);
  const [uncertain, setUncertain] = useState(false);
  const [syncMessage, setSyncMessage] = useState("");
  const generation = useRef(0);
  const detailGeneration = useRef(0);
  const overviewController = useRef<AbortController | null>(null);
  const viewer = document.querySelector<HTMLMetaElement>('meta[name="app-role"]')?.content.trim().toLowerCase() === "viewer";
  const admin = document.querySelector<HTMLMetaElement>('meta[name="app-role"]')?.content.trim().toLowerCase() === "admin";
  const periodValue = mode === "month" ? period : period.slice(0, 4);
  const canSync = admin && accounts.some((item) => item.can_sync && (!account || item.account_key === account));

  const loadOverview = useCallback(async () => {
    if (viewer) { setLoading(false); return; }
    const requestId = ++generation.current;
    overviewController.current?.abort();
    const controller = new AbortController();
    overviewController.current = controller;
    setLoading(true);
    setError("");
    try {
      const [o, a] = await Promise.all([
        apiRequest(`/api/v1/finance/overview?${query(periodValue, account)}`, { schema: envelope(overviewSchema), signal: controller.signal }),
        apiRequest("/api/v1/finance/accounts", { schema: envelope(accountSchema.array()), signal: controller.signal }),
      ]);
      if (requestId !== generation.current) return;
      setOverview(o.data);
      setAccounts(a.data);
    } catch (cause) {
      if (requestId === generation.current) setError(cause instanceof Error ? cause.message : "财务数据暂时无法读取");
    } finally {
      if (requestId === generation.current) setLoading(false);
    }
    return () => controller.abort();
  }, [account, periodValue, viewer]);

  useEffect(() => { void loadOverview(); }, [loadOverview]);
  useEffect(() => {
    if (viewer) return;
    setCategory(null); setSelected(null); setPage(1); setEntries([]); setTotal(0);
  }, [account, periodValue]);

  useEffect(() => {
    if (!category || !categoryNames.has(category) || metric === "surplus") { setEntries([]); setTotal(0); return; }
    let live = true;
    const controller = new AbortController();
    const params = query(periodValue, account);
    params.set("category", category); params.set("page", String(page)); params.set("page_size", "25");
    apiRequest(`/api/v1/finance/entries?${params}`, { schema: envelope(pageSchema), signal: controller.signal })
      .then((result) => { if (live) { setEntries(result.data.items); setTotal(result.data.total); } })
      .catch(() => { if (live) { setEntries([]); setTotal(0); } });
    return () => { live = false; controller.abort(); };
  }, [account, category, metric, page, periodValue, viewer]);

  const checkLatest = useCallback(async (manual = false) => {
    if (viewer) return;
    try {
      const result = await apiRequest(`/api/v1/finance/sync/latest?${query(periodValue, account)}`, { schema: envelope(jobSchema.nullable()) });
      const latest = result.data;
      setJob(latest);
      setUncertain(false);
      if (latest && !terminal(latest.status)) setSyncing(true);
      else {
        setSyncing(false);
        setSyncMessage(latest ? jobStatusMessage(latest) : manual ? "没有找到此筛选条件的同步任务。未重新提交。" : "");
        if (latest) void loadOverview();
      }
    } catch { setSyncMessage("仍无法确认同步状态。请稍后再次核对；不会自动重新提交。"); }
  }, [account, loadOverview, periodValue, viewer]);

  useEffect(() => { void checkLatest(); }, [checkLatest]);
  useEffect(() => {
    if (!job || !syncing) return;
    let live = true;
    const timer = window.setInterval(() => {
      void apiRequest(`/api/v1/finance/sync/${encodeURIComponent(job.job_id)}`, { schema: envelope(jobSchema) })
        .then(({ data }) => {
          if (!live) return;
          setJob(data);
          if (terminal(data.status)) { setSyncing(false); setUncertain(false); setSyncMessage(jobStatusMessage(data)); void loadOverview(); }
        }).catch(() => {
          if (live) { setSyncing(false); setUncertain(true); setSyncMessage("任务状态暂时无法读取。请核对最近任务；不要重新提交。"); }
        });
    }, 2000);
    return () => { live = false; window.clearInterval(timer); };
  }, [job, loadOverview, syncing]);

  const startSync = async () => {
    if (!canSync || syncing || uncertain) return;
    const idempotencyKey = secureMutationKey();
    setSyncing(true); setSyncMessage("");
    try {
      const result = await apiRequest("/api/v1/finance/sync", { method: "POST", body: { period: periodValue, ...(account ? { account_key: account } : {}), idempotency_key: idempotencyKey }, idempotencyKey, schema: envelope(jobSchema) });
      setJob(result.data);
    } catch (cause) {
      setSyncing(false); setUncertain(true);
      setSyncMessage(cause instanceof Error ? `${cause.message} 正在等待人工核对，不会自动重发。` : "同步请求结果未知，不会自动重发。");
    }
  };

  const openOrder = async (entry: Entry) => {
    const requestId = ++detailGeneration.current;
    setSelected(null);
    if (!entry.order_id) return;
    try {
      const params = query(periodValue, entry.account_key);
      const result = await apiRequest(`/api/v1/finance/orders/${encodeURIComponent(entry.order_id)}?${params}`, { schema: envelope(orderDetailSchema) });
      if (requestId === detailGeneration.current) setSelected(result.data);
    } catch (cause) { setError(cause instanceof Error ? cause.message : "订单账目暂时无法读取"); }
  };

  const categories = metric === "income" ? overview?.income ?? [] : overview?.expenses ?? [];
  const yearMonths = useMemo(() => overview?.months ?? [], [overview]);
  const viewerBlocked = viewer;

  return <main className="shell main finance" id="main" tabIndex={-1}>
    <header className="finance-head"><div><h1>财务</h1><p>Mercado Libre · {overview?.basis_label ?? "本地财务快照"}</p></div>
      <div className="finance-controls"><button type="button" aria-pressed={mode === "month"} onClick={() => setMode("month")}>月</button><button type="button" aria-pressed={mode === "year"} onClick={() => setMode("year")}>年</button>
        <input aria-label={mode === "month" ? "选择月份" : "选择年份"} type={mode === "month" ? "month" : "number"} value={mode === "month" ? period : period.slice(0, 4)} onChange={(event) => setPeriod(mode === "month" ? event.target.value : `${event.target.value}-01`)} />
        {accounts.length > 1 && <select aria-label="店铺" value={account} onChange={(event) => setAccount(event.target.value)}><option value="">全部获准店铺</option>{accounts.map((item) => <option key={item.account_key} value={item.account_key}>{item.display_name}</option>)}</select>}
        {canSync && <button type="button" disabled={syncing || uncertain} onClick={() => void startSync()}>{syncing ? "同步进行中…" : "手动同步"}</button>}
        {uncertain && <button type="button" onClick={() => void checkLatest(true)}>核对同步状态</button>}
      </div>
    </header>
    {viewerBlocked ? <p role="alert">当前账号不能访问财务页面。</p> : <>
      {loading && <p role="status">正在读取本地财务快照…</p>}{error && <p className="finance-error" role="alert">{error}</p>}
      {syncMessage && <p className="finance-warning" role="status">{syncMessage}</p>}
      {syncing && job && <p role="status">同步{job.status === "queued" ? "排队中" : "进行中"} · {job.completed_months}/{job.total_months} 月</p>}
      {overview && <>
        <p className="finance-status" role="status">{overview.status === "empty" ? "暂无本地数据" : overview.status === "partial" ? "部分数据 · 缺失月份或分类仍为未知" : `数据已就绪${overview.last_synced_at ? ` · 更新于 ${new Date(overview.last_synced_at).toLocaleString("zh-CN")}` : ""}`}</p>
        <section className="finance-metrics" aria-label="财务汇总">{([
          ["income", "总收入", overview.totals.income, "已扣退款"], ["expenses", "总支出", overview.totals.expenses, "含已售商品成本"], ["surplus", "经营盈余", overview.totals.surplus, `盈余率 ${overview.totals.margin_pct === null ? "未知" : `${overview.totals.margin_pct}%`}`],
        ] as const).map(([id, label, value, hint]) => <button key={id} type="button" aria-pressed={metric === id} onClick={() => { setMetric(id); setCategory(null); setSelected(null); setPage(1); }}>{label}<strong>{money(value)}</strong><small>{hint} · 展开分类</small></button>)}</section>
        {mode === "year" && <section className="card"><h2>月度盈余</h2>{yearMonths.map((item) => <button className="finance-row" key={item.period} onClick={() => { setMode("month"); setPeriod(item.period); }}>{item.period} · {item.status}<strong>{money(item.surplus)}</strong></button>)}</section>}
        {metric !== "surplus" && <section className="card finance-category-card"><h2>{metric === "income" ? "收入分类" : "支出分类"}</h2>{categories.map((item) => <button className="finance-row" key={item.key} aria-expanded={category === item.key} onClick={() => { setCategory(category === item.key ? null : item.key); setSelected(null); setPage(1); }}>{item.label}<strong>{money(item.amount)}</strong></button>)}{metric === "expenses" && overview.cancel_loss !== null && <p className="finance-foot">取消损失（支出内含）：{money(overview.cancel_loss)}</p>}{!categories.length && <p>当前没有可显示的分类。</p>}</section>}
        {category && metric !== "surplus" && <section className="card"><h2>{categories.find((item) => item.key === category)?.label ?? category} · 账单</h2><p>{total} 笔 · 第 {page} 页</p>{entries.map((entry) => <button className="finance-row" key={entry.entry_id} onClick={() => void openOrder(entry)}>{entry.order_id ?? entry.entry_id} · {entry.product_title}<strong>{money(entry.amount)}</strong></button>)}{!entries.length && <p>当前分类暂无账单。</p>}<div className="finance-pager"><button type="button" disabled={page <= 1} onClick={() => setPage((p) => p - 1)}>上一页</button><button type="button" disabled={page * 25 >= total} onClick={() => setPage((p) => p + 1)}>下一页</button></div></section>}
        {selected && <FinanceOrderDetail detail={selected} onClose={() => setSelected(null)} />}
        {overview.quality.issues.length > 0 && <p className="finance-foot">{overview.quality.issues.map((item) => `${item.message}（${item.count}）`).join("；")}</p>}
      </>}
    </>}
  </main>;
}

function jobStatusMessage(job: Job) {
  if (job.status === "succeeded") return `同步完成：${job.completed_months}/${job.total_months} 月。`;
  if (job.status === "partial") return `同步部分完成：${job.completed_months}/${job.total_months} 月；请核对失败月份。`;
  if (job.status === "failed") return "同步失败。现有财务快照保持可查，请核对任务后再决定后续操作。";
  if (job.status === "interrupted") return "同步任务已中断；请先核对本地快照与任务状态。";
  return "";
}
