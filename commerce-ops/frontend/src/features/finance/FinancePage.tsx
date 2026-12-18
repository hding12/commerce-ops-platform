import { ProductProfit } from "./ProductProfit";
import { Ledger, Summary } from "./Business";
import {
  useLayoutEffect,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { apiRequest } from "../../shared/api/client";
import { secureMutationKey } from "../../shared/api/secureMutationKey";
import { FinanceReleaseProgress } from "./FinanceReleaseProgress";
import { FinanceCashSummary } from "./FinanceCashSummary";
import { FinanceOrderDetail } from "./FinanceOrderDetail";
import {
  sections,
  type Section,
  accountSchema,
  envelope,
  jobSchema,
  orderDetailSchema,
  overviewSchema,
  pageSchema,
  type Account,
  type Entry,
  type Job,
  type OrderDetail,
  type Overview,
} from "./financeTypes";
import "./finance.css";

const money = (value: string | null) =>
  value === null
    ? "未知"
    : new Intl.NumberFormat("es-CL", {
        style: "currency",
        currency: "CLP",
        currencyDisplay: "code",
        maximumFractionDigits: 2,
      }).format(Number(value));
const thisMonth = () => {
  const parts = new Intl.DateTimeFormat("en", {
    timeZone: "America/Santiago",
    year: "numeric",
    month: "2-digit",
  }).formatToParts(new Date());
  return `${parts.find((p) => p.type === "year")?.value}-${parts.find((p) => p.type === "month")?.value}`;
};
const terminal = (status: Job["status"]) =>
  !["queued", "running"].includes(status);
const categoryNames = new Set([
  "gross",
  "refunds",
  "goods",
  "shipping",
  "commission",
  "ads",
  "other",
  "unclassified",
  "cancel",
]);

function query(period: string, account: string) {
  const params = new URLSearchParams({ period });
  if (account) params.set("account_key", account);
  return params;
}

export function FinancePage() {
  const [section, change] = useState<Section>("经营总览");
  const [day, setDay] = useState("");
  const [detailError, setDetailError] = useState("");
  const drawer = useRef<HTMLDialogElement>(null);
  function go(next: Section, selectedDay = "") {
    change(next);
    setDay(selectedDay);
    closeDetail();
    setCategory(null);
  }
  const [mode, setMode] = useState<"month" | "year">("month");
  const [period, setPeriod] = useState(thisMonth());
  const [account, setAccount] = useState("");
  const [accounts, setAccounts] = useState<Account[]>([]);
  const [snapshotId, setSnapshotId] = useState(0);
  const [overview, setOverview] = useState<Overview | null>(null);
  const [overviewScope, setOverviewScope] = useState("");
  const [entries, setEntries] = useState<Entry[]>([]);
  const [total, setTotal] = useState(0);
  const [entriesLoading, setEntriesLoading] = useState(false);
  const [entriesError, setEntriesError] = useState("");
  const [detailLoading, setDetailLoading] = useState(false);
  const [page, setPage] = useState(1);
  const [metric, setMetric] = useState<"income" | "expenses" | "surplus">(
    "expenses",
  );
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
  const latestController = useRef<AbortController | null>(null);
  const latestGeneration = useRef(0);
  const viewer =
    document
      .querySelector<HTMLMetaElement>('meta[name="app-role"]')
      ?.content.trim()
      .toLowerCase() === "viewer";
  const admin =
    document
      .querySelector<HTMLMetaElement>('meta[name="app-role"]')
      ?.content.trim()
      .toLowerCase() === "admin";
  const periodValue = mode === "month" ? period : period.slice(0, 4);
  const scope = `${periodValue}\u0000${account}`;
  const scopeRef = useRef(scope);
  useLayoutEffect(() => {
    scopeRef.current = scope;
  }, [scope]);
  const accountOrOnly = account || accounts.length === 1;
  const canSync =
    admin &&
    accounts.some(
      (item) => item.can_sync && (!account || item.account_key === account),
    );

  const loadOverview = useCallback(async () => {
    if (viewer) return;
    const requestId = ++generation.current;
    overviewController.current?.abort();
    const controller = new AbortController();
    overviewController.current = controller;
    try {
      const [o, a] = await Promise.all([
        apiRequest(`/api/v1/finance/overview?${query(periodValue, account)}`, {
          schema: envelope(overviewSchema),
          signal: controller.signal,
        }),
        apiRequest("/api/v1/finance/accounts", {
          schema: envelope(accountSchema.array()),
          signal: controller.signal,
        }),
      ]);
      if (requestId !== generation.current) return;
      if (o.data.period !== periodValue) return;
      setError("");
      setOverview(o.data);
      setSnapshotId(requestId);
      if (!o.data.business || o.data.status === "empty") change("经营总览");
      setOverviewScope(scope);
      setAccounts(a.data);
    } catch (cause) {
      if (requestId === generation.current)
        setError(
          cause instanceof Error ? cause.message : "财务数据暂时无法读取",
        );
    } finally {
      if (requestId === generation.current) setLoading(false);
    }
    return () => controller.abort();
  }, [account, periodValue, scope, viewer]);

  useEffect(() => {
    let live = true;
    queueMicrotask(() => {
      if (live) void loadOverview();
    });
    return () => {
      live = false;
      generation.current += 1;
      overviewController.current?.abort();
    };
  }, [loadOverview]);
  function resetScope() {
    setLoading(true);
    setError("");
    setDay("");
    closeDetail();
    setCategory(null);
    setPage(1);
    setEntries([]);
    setTotal(0);
    setJob(null);
    setSyncing(false);
    setSyncMessage("");
    setUncertain(false);
  }
  function switchMode(next: "month" | "year") {
    if (next !== mode) {
      resetScope();
      setMode(next);
    }
  }
  function switchPeriod(next: string) {
    if (next !== period) {
      resetScope();
      setPeriod(next);
    }
  }

  useEffect(() => {
    if (!category || !categoryNames.has(category) || metric === "surplus")
      return;
    let live = true;
    const controller = new AbortController();
    queueMicrotask(() => {
      if (live) {
        setEntriesLoading(true);
        setEntriesError("");
        setEntries([]);
        setTotal(0);
      }
    });
    const params = query(periodValue, account);
    params.set("category", category);
    params.set("page", String(page));
    params.set("page_size", "25");
    apiRequest(`/api/v1/finance/entries?${params}`, {
      schema: envelope(pageSchema),
      signal: controller.signal,
    })
      .then((result) => {
        if (live) {
          setEntries(result.data.items);
          setTotal(result.data.total);
        }
      })
      .catch((cause) => {
        if (live && !controller.signal.aborted) {
          setEntries([]);
          setTotal(0);
          setEntriesError(
            cause instanceof Error ? cause.message : "账单暂时无法读取",
          );
        }
      })
      .finally(() => {
        if (live) setEntriesLoading(false);
      });
    return () => {
      live = false;
      controller.abort();
    };
  }, [account, category, metric, page, periodValue, viewer]);

  const checkLatest = useCallback(
    async (manual = false) => {
      if (viewer) return;
      const requestId = ++latestGeneration.current;
      latestController.current?.abort();
      const controller = new AbortController();
      latestController.current = controller;
      try {
        const result = await apiRequest(
          `/api/v1/finance/sync/latest?${query(periodValue, account)}`,
          { schema: envelope(jobSchema.nullable()), signal: controller.signal },
        );
        if (requestId !== latestGeneration.current) return;
        const latest = result.data;
        setJob(latest);
        setUncertain(false);
        if (latest && !terminal(latest.status)) setSyncing(true);
        else {
          setSyncing(false);
          setSyncMessage(
            latest
              ? jobStatusMessage(latest)
              : manual
                ? "没有找到此筛选条件的同步任务。未重新提交。"
                : "",
          );
          if (manual && latest) void loadOverview();
        }
      } catch {
        if (
          requestId === latestGeneration.current &&
          !controller.signal.aborted
        )
          setSyncMessage(
            "仍无法确认同步状态。请稍后再次核对；不会自动重新提交。",
          );
      }
    },
    [account, loadOverview, periodValue, viewer],
  );

  useEffect(() => {
    let live = true;
    queueMicrotask(() => {
      if (live) void checkLatest();
    });
    return () => {
      live = false;
      latestGeneration.current += 1;
      latestController.current?.abort();
    };
  }, [checkLatest]);
  useEffect(() => {
    if (!job || !syncing) return;
    let live = true;
    const timer = window.setInterval(() => {
      void apiRequest(
        `/api/v1/finance/sync/${encodeURIComponent(job.job_id)}`,
        { schema: envelope(jobSchema) },
      )
        .then(({ data }) => {
          if (!live) return;
          setJob(data);
          if (terminal(data.status)) {
            setSyncing(false);
            setUncertain(false);
            setSyncMessage(jobStatusMessage(data));
            void loadOverview();
          }
        })
        .catch(() => {
          if (live) {
            setSyncing(false);
            setUncertain(true);
            setSyncMessage(
              "任务状态暂时无法读取。请核对最近任务；不要重新提交。",
            );
          }
        });
    }, 2000);
    return () => {
      live = false;
      window.clearInterval(timer);
    };
  }, [job, loadOverview, syncing]);

  const startSync = async (local: boolean | "bill" = false) => {
    if (!canSync || syncing || uncertain) return;
    const requestScope = scope;
    const idempotencyKey = secureMutationKey();
    setSyncing(true);
    setSyncMessage("");
    try {
      const result = await apiRequest(
        local === "bill"
          ? "/api/v1/finance/refresh-bill"
          : local
            ? "/api/v1/finance/refresh-costs"
            : "/api/v1/finance/sync",
        {
          method: "POST",
          body: {
            period: periodValue,
            ...(account ? { account_key: account } : {}),
            idempotency_key: idempotencyKey,
          },
          idempotencyKey,
          schema: envelope(jobSchema),
        },
      );
      if (scopeRef.current !== requestScope) return;
      setJob(result.data);
      if (terminal(result.data.status)) {
        setSyncing(false);
        setSyncMessage(jobStatusMessage(result.data));
        void loadOverview();
      }
    } catch (cause) {
      if (scopeRef.current !== requestScope) return;
      setSyncing(false);
      setUncertain(true);
      setSyncMessage(
        cause instanceof Error
          ? `${cause.message} 正在等待人工核对，不会自动重发。`
          : "同步请求结果未知，不会自动重发。",
      );
    }
  };

  const openOrder = async (entry: Pick<Entry, "order_id" | "account_key">) => {
    const requestId = ++detailGeneration.current;
    setSelected(null);
    if (!entry.order_id) {
      setSelected(null);
      return;
    }
    setDetailError("");
    setDetailLoading(true);
    try {
      const params = query(periodValue, entry.account_key);
      const result = await apiRequest(
        `/api/v1/finance/orders/${encodeURIComponent(entry.order_id)}?${params}`,
        { schema: envelope(orderDetailSchema) },
      );
      if (requestId === detailGeneration.current) setSelected(result.data);
    } catch (cause) {
      if (requestId === detailGeneration.current)
        setDetailError(
          cause instanceof Error ? cause.message : "订单账目暂时无法读取",
        );
    } finally {
      if (requestId === detailGeneration.current) setDetailLoading(false);
    }
  };

  const closeDetail = () => {
    detailGeneration.current += 1;
    setDetailError("");
    setDetailLoading(false);
    setSelected(null);
  };

  const activeDetail = !!(selected || detailLoading || detailError);
  useEffect(() => {
    if (activeDetail && drawer.current) {
      if (drawer.current.showModal) drawer.current.showModal();
      else drawer.current.open = true;
    } else drawer.current?.close?.();
  }, [activeDetail]);
  const scopedOverview = overviewScope === scope ? overview : null;
  const categories =
    metric === "income"
      ? (scopedOverview?.income ?? [])
      : (scopedOverview?.expenses ?? []);
  const yearMonths = useMemo(
    () => scopedOverview?.months ?? [],
    [scopedOverview],
  );
  const viewerBlocked = viewer;

  return (
    <main className="shell main finance" id="main" tabIndex={-1}>
      <header className="finance-head">
        <div>
          <h1>财务</h1>
          <p>Mercado Libre · CLP</p>
        </div>
        <div className="finance-controls">
          <button
            type="button"
            aria-pressed={mode === "month"}
            onClick={() => switchMode("month")}
          >
            月
          </button>
          <button
            type="button"
            aria-pressed={mode === "year"}
            onClick={() => switchMode("year")}
          >
            年
          </button>
          <input
            aria-label={mode === "month" ? "选择月份" : "选择年份"}
            type={mode === "month" ? "month" : "number"}
            min={mode === "year" ? "2000" : undefined}
            max={mode === "year" ? thisMonth().slice(0, 4) : thisMonth()}
            value={mode === "month" ? period : period.slice(0, 4)}
            onChange={(event) =>
              switchPeriod(
                mode === "month"
                  ? event.target.value
                  : `${event.target.value}-01`,
              )
            }
          />
          {accounts.length > 1 && (
            <select
              aria-label="店铺"
              value={account}
              onChange={(event) => {
                resetScope();
                setAccount(event.target.value);
              }}
            >
              <option value="">全部获准店铺</option>
              {accounts.map((item) => (
                <option key={item.account_key} value={item.account_key}>
                  {item.display_name}
                </option>
              ))}
            </select>
          )}
          {canSync && (
            <button
              type="button"
              disabled={syncing || uncertain}
              onClick={() => void startSync()}
            >
              {syncing ? "同步进行中…" : "手动同步"}
            </button>
          )}
          {uncertain && (
            <button type="button" onClick={() => void checkLatest(true)}>
              核对同步状态
            </button>
          )}
        </div>
      </header>
      {viewerBlocked ? (
        <p role="alert">当前账号不能访问财务页面。</p>
      ) : (
        <>
          {loading && <p role="status">正在读取本地财务快照…</p>}
          {error && (
            <p className="finance-error" role="alert">
              {error}
            </p>
          )}
          {syncMessage && job?.status !== "succeeded" && (
            <p className="finance-warning" role="status">
              {syncMessage}
            </p>
          )}
          {syncing && job && (
            <p role="status">
              同步{job.status === "queued" ? "排队中" : "进行中"} ·{" "}
              {job.completed_months}/{job.total_months} 月
            </p>
          )}
          {scopedOverview && (
            <>
              {scopedOverview.business && scopedOverview.status !== "empty" && (
                <nav className="ledger-nav" aria-label="财务视图">
                  {sections.map((k) => (
                    <button
                      key={k}
                      aria-current={section === k ? "page" : undefined}
                      onClick={() => go(k)}
                    >
                      {k}
                      {k === "待核对"
                        ? " " +
                          (scopedOverview.quality.order_count -
                            scopedOverview.business!.verified)
                        : ""}
                    </button>
                  ))}
                </nav>
              )}
              <p className="finance-status" role="status">
                {scopedOverview.status === "empty"
                  ? "暂无本地数据"
                  : scopedOverview.status === "partial"
                    ? "部分数据" +
                      (scopedOverview.last_synced_at
                        ? " · 同步于 " +
                          new Date(
                            scopedOverview.last_synced_at,
                          ).toLocaleString("zh-CN", {
                            timeZone: "America/Santiago",
                          }) +
                          " 智利时间"
                        : "")
                    : `${job?.status === "succeeded" ? "同步完成" : "数据已就绪"}${scopedOverview.last_synced_at ? ` · 更新于 ${new Date(scopedOverview.last_synced_at).toLocaleString("zh-CN")}` : ""}`}
              </p>
              <details className="finance-basis">
                <summary>计算口径</summary>
                <p>{scopedOverview.basis_label}</p>
                <p>
                  订单按创建自然月归档；退款金额是截至同步时订单累计退款，不按退款发生日期归月。
                </p>
                {scopedOverview.billing_periods.length > 0 ? (
                  <table>
                    <caption>平台账单期间</caption>
                    <thead>
                      <tr>
                        <th scope="col">店铺</th>
                        <th scope="col">文档类型</th>
                        <th scope="col">起止日期</th>
                      </tr>
                    </thead>
                    <tbody>
                      {scopedOverview.billing_periods.map((row) => (
                        <tr
                          key={`${row.account_key}:${row.month}:${row.document_type}`}
                        >
                          <td>
                            {accounts.find(
                              (item) => item.account_key === row.account_key,
                            )?.display_name ?? row.account_key}
                          </td>
                          <td>
                            {row.document_type === "BILL"
                              ? "账单（BILL）"
                              : "贷项通知单（CREDIT_NOTE）"}
                          </td>
                          <td>
                            {row.date_from && row.date_to
                              ? `${row.date_from} – ${row.date_to}`
                              : "未知"}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                ) : (
                  <p>平台未提供账单期间信息。</p>
                )}
              </details>
              {scopedOverview.status !== "empty" && section === "经营总览" && (
                <Summary overview={scopedOverview} go={go} />
              )}
              {scopedOverview.business &&
                scopedOverview.status !== "empty" &&
                section !== "经营总览" &&
                section !== "资金与账单" && (
                  <>
                    {section === "待核对" &&
                      canSync &&
                      mode === "month" &&
                      !!accountOrOnly && (
                        <div className="finance-controls">
                          <button
                            disabled={syncing || uncertain}
                            onClick={() => void startSync(true)}
                          >
                            重算本地成本
                          </button>
                          <span>仅补齐已有历史成本，不请求渠道</span>
                        </div>
                      )}
                    <ProductProfit
                      key={JSON.stringify([scope, section, day, snapshotId])}
                      overview={scopedOverview}
                      period={periodValue}
                      account={account}
                      open={openOrder}
                      active={section === "商品利润"}
                    >
                      <Ledger
                        overview={scopedOverview}
                        key={JSON.stringify([scope, section, day, snapshotId])}
                        day={day}
                        period={periodValue}
                        total={scopedOverview.quality.order_count}
                        account={account}
                        section={section}
                        open={openOrder}
                      />
                    </ProductProfit>
                  </>
                )}
              {section === "经营总览" && scopedOverview.status !== "empty" && (
                <FinanceReleaseProgress
                  key={scope}
                  overview={scopedOverview}
                  period={periodValue}
                  account={account}
                  onOrder={openOrder}
                />
              )}
              {(section === "资金与账单" || !scopedOverview.business) && (
                <>
                  {scopedOverview.monthly_bills?.length ? (
                    <section aria-label="月度结算">
                      <div className="finance-controls">
                        <h3>月度结算</h3>
                        {canSync && mode === "month" && !!accountOrOnly && (
                          <button
                            type="button"
                            disabled={syncing || uncertain}
                            onClick={() => void startSync("bill")}
                          >
                            仅更新结算
                          </button>
                        )}
                      </div>
                      {scopedOverview.monthly_bills.map((b) => (
                        <MonthlyBill
                          key={b.account_key + b.month}
                          bill={b}
                          expanded={mode === "month" && !!accountOrOnly}
                        />
                      ))}
                      <p>
                        账单付款用于结清已计费用，不再从订单收益中扣除。代征金额单列，不代表全部税款。
                      </p>
                    </section>
                  ) : null}
                  {scopedOverview.cash && (
                    <FinanceCashSummary cash={scopedOverview.cash} />
                  )}
                  <details
                    open={section === "资金与账单" || !scopedOverview.cash}
                  >
                    <summary>平台账单与费用（参考）</summary>
                    <p className="finance-foot">
                      以下销售收入与平台账单可能跨期，仅作费用核对；经营结果以上方订单到账口径为准。
                    </p>
                    <section className="finance-metrics" aria-label="财务汇总">
                      {(
                        [
                          [
                            "income",
                            "总收入",
                            scopedOverview.totals.income,
                            scopedOverview.totals.known_income,
                            "已扣退款",
                          ],
                          [
                            "expenses",
                            "总支出",
                            scopedOverview.totals.expenses,
                            scopedOverview.totals.known_expenses,
                            "含已售商品成本",
                          ],
                          [
                            "surplus",
                            "账期参考差额",
                            scopedOverview.totals.surplus,
                            null,
                            `参考差额率 ${scopedOverview.totals.margin_pct === null ? "未知" : `${scopedOverview.totals.margin_pct.toFixed(1)}%`}`,
                          ],
                        ] as const
                      ).map(([id, label, value, known, hint]) => (
                        <button
                          key={id}
                          type="button"
                          aria-pressed={metric === id}
                          onClick={() => {
                            setMetric(id);
                            setCategory(null);
                            closeDetail();
                            setPage(1);
                          }}
                        >
                          {label}
                          <strong>
                            {value === null &&
                            known !== null &&
                            scopedOverview.status !== "empty"
                              ? `已确认 ${money(known)}`
                              : money(value)}
                          </strong>
                          <small>
                            {hint}
                            {value === null &&
                            known !== null &&
                            scopedOverview.status !== "empty"
                              ? "（仍有未知金额）"
                              : ""}
                          </small>
                        </button>
                      ))}
                    </section>
                    {metric === "surplus" && (
                      <section className="card" aria-label="账期参考核对">
                        <h2>账期参考核对</h2>
                        <p>
                          <button
                            className="finance-link"
                            onClick={() => {
                              setMetric("income");
                              setCategory(null);
                            }}
                          >
                            总收入 {money(scopedOverview.totals.income)}
                          </button>{" "}
                          −{" "}
                          <button
                            className="finance-link"
                            onClick={() => {
                              setMetric("expenses");
                              setCategory(null);
                            }}
                          >
                            总支出 {money(scopedOverview.totals.expenses)}
                          </button>{" "}
                          = {money(scopedOverview.totals.surplus)}
                        </p>
                      </section>
                    )}
                    {mode === "year" && (
                      <section className="card">
                        <h2>月度账期参考差额</h2>
                        {yearMonths.map((item) => (
                          <button
                            className="finance-row"
                            key={item.period}
                            onClick={() => {
                              resetScope();
                              setMode("month");
                              setPeriod(item.period);
                            }}
                          >
                            {item.period} · {monthStatus(item.status)}
                            <strong>{money(item.surplus)}</strong>
                          </button>
                        ))}
                      </section>
                    )}
                    {metric !== "surplus" &&
                      scopedOverview.status !== "empty" && (
                        <section className="card finance-category-card">
                          <h2>
                            {metric === "income" ? "收入分类" : "支出分类"}
                          </h2>
                          {categories.map((item) => (
                            <button
                              className="finance-row"
                              key={item.key}
                              aria-expanded={category === item.key}
                              onClick={() => {
                                setCategory(
                                  category === item.key ? null : item.key,
                                );
                                closeDetail();
                                setPage(1);
                              }}
                            >
                              {item.label}
                              <strong>
                                {item.amount === null
                                  ? `已确认 ${money(item.known_amount)}（总额未知）`
                                  : money(item.amount)}
                              </strong>
                            </button>
                          ))}
                          {metric === "expenses" && (
                            <button
                              className="finance-row"
                              aria-expanded={category === "cancel"}
                              onClick={() => {
                                setCategory("cancel");
                                closeDetail();
                                setPage(1);
                              }}
                            >
                              取消/退款相关费用（已含在支出）
                              <strong>
                                {money(scopedOverview.cancel_loss)}
                              </strong>
                            </button>
                          )}
                          {!categories.length && <p>当前没有可显示的分类。</p>}
                        </section>
                      )}
                    {category && metric !== "surplus" && (
                      <section className="card">
                        <h2>
                          {categories.find((item) => item.key === category)
                            ?.label ??
                            (category === "cancel"
                              ? "取消/退款相关费用"
                              : category)}{" "}
                          · 账单
                        </h2>
                        <p>
                          {total} 笔 · 第 {page} 页
                        </p>
                        {entriesLoading && <p role="status">正在读取账单…</p>}
                        {entriesError && <p role="alert">{entriesError}</p>}
                        {entries.map((entry) =>
                          entry.order_id ? (
                            <button
                              className="finance-row"
                              key={entry.entry_id}
                              onClick={() => void openOrder(entry)}
                            >
                              {entry.order_id} · {entry.product_title}
                              <strong>{money(entry.amount)}</strong>
                            </button>
                          ) : (
                            <div className="finance-row" key={entry.entry_id}>
                              <span>
                                {entry.description} · {entry.entry_id}
                              </span>
                              <strong>{money(entry.amount)}</strong>
                            </div>
                          ),
                        )}
                        {!entries.length &&
                          !entriesLoading &&
                          !entriesError && <p>当前分类暂无账单。</p>}
                        <div className="finance-pager">
                          <button
                            type="button"
                            disabled={page <= 1}
                            onClick={() => setPage((p) => p - 1)}
                          >
                            上一页
                          </button>
                          <button
                            type="button"
                            disabled={page * 25 >= total}
                            onClick={() => setPage((p) => p + 1)}
                          >
                            下一页
                          </button>
                        </div>
                      </section>
                    )}
                  </details>
                </>
              )}
              {activeDetail && (
                <dialog
                  ref={drawer}
                  className="ledger-drawer"
                  aria-label="订单明细"
                  onCancel={closeDetail}
                  onClick={(e) => {
                    if (e.target === e.currentTarget) closeDetail();
                  }}
                >
                  {!selected && <button onClick={closeDetail}>关闭</button>}
                  {detailError && <p role="alert">{detailError}</p>}
                  {detailLoading && <p role="status">正在读取订单账目…</p>}
                  {selected && (
                    <FinanceOrderDetail
                      detail={selected}
                      onClose={closeDetail}
                    />
                  )}
                </dialog>
              )}
              {scopedOverview.quality.issues.length > 0 && (
                <details className="finance-foot">
                  <summary>查看数据缺口</summary>
                  {scopedOverview.quality.issues
                    .map((item) => `${item.message}（${item.count}）`)
                    .join("；")}
                </details>
              )}
            </>
          )}
        </>
      )}
    </main>
  );
}

function jobStatusMessage(job: Job) {
  if (job.status === "succeeded")
    return `同步完成：${job.completed_months}/${job.total_months} 月。`;
  if (
    job.status === "partial" &&
    ["cash_order_unmatched", "cash_group_unverified"].includes(
      job.last_error_code ?? "",
    )
  )
    return "订单、账单和资金流水已保存；部分付款尚未与流水对齐，暂不计算最终盈余。";
  if (job.status === "partial" && job.last_error_code === "cash_report_pending")
    return "订单与账单已保存；资金报表仍在生成或待核对，下次手动同步将读取原任务结果。";
  if (job.status === "partial")
    return `同步部分完成：${job.completed_months}/${job.total_months} 月。失败月份未返回，本地快照可能不完整。`;
  if (job.status === "failed")
    return `同步失败：${safeJobError(job.last_error_code)}。现有财务快照保持可查。`;
  if (job.status === "interrupted")
    return "同步任务已中断；请先核对本地快照与任务状态。";
  return "";
}

function safeJobError(code: string | null) {
  const messages: Record<string, string> = {
    unauthorized: "平台认证失败",
    credential_unavailable: "平台凭证不可用",
    write_not_allowed: "当前为只读模式",
    billing_summary_mismatch: "账单明细与平台汇总不一致",
    incomplete_billing_paging: "平台账单记录不完整",
    invalid_billing_summary: "平台账单格式待核对",
    request_budget_exceeded: "本次读取超出时间或分页上限",
    forbidden: "账号权限不足",
    rate_limited: "平台限流，请稍后查看状态",
    incomplete_response: "平台账单响应不完整",
    interrupted: "任务中断",
    billing_request_invalid: "平台账单请求参数未被接受",
    upstream_unavailable: "平台暂时不可用，请稍后查看状态",
    upstream_error: "平台请求未完成",
    disconnect: "连接中断，请先查看任务状态",
    response_lost: "平台响应中断，请先查看任务状态",
    malformed_response: "平台响应格式异常",
  };
  return code ? (messages[code] ?? "服务未能完成任务") : "服务未能完成任务";
}

function monthStatus(status: string) {
  const labels: Record<string, string> = {
    ready: "已就绪",
    partial: "部分数据",
    empty: "无数据",
    unavailable: "暂不可用",
    missing: "缺少数据",
  };
  return labels[status] ?? "状态未知";
}

function MonthlyBill({
  bill: b,
  expanded,
}: {
  bill: NonNullable<Overview["monthly_bills"]>[number];
  expanded: boolean;
}) {
  const status = {
    missing: "待同步",
    incomplete: "字段不全",
    mismatch: "账单不平",
    open: "尚未结清",
    settled: "已结清",
  };
  const proof = {
    unavailable: "缺少可核对的流水或账期",
    not_needed: "本期无单独付款",
    amount_date: "金额与日期吻合，交易编号未核实",
    ambiguous: "存在多笔同额扣款，需核对",
    unmatched: "已读取的流水中未找到同额扣款",
  };
  return (
    <details
      open={expanded}
      style={{ paddingBlock: 12, borderBottom: "1px solid #ddd" }}
    >
      <summary style={{ cursor: "pointer" }}>
        {b.month} · {b.account_key} · <strong>{status[b.state]}</strong>·
        剩余应付 {money(b.total_debt)}
      </summary>
      {b.state === "missing" ? (
        <p>此快照尚无月账单，请按店铺和月份更新结算。</p>
      ) : (
        <>
          <p>
            账期 {b.date_from ?? "未知"} 至 {b.date_to ?? "未知"} · 到期日{" "}
            {b.expiration_date ?? "未知"} · 更新于{" "}
            {b.checked_at?.slice(0, 10) ?? "未知"}
          </p>
          <dl
            style={{
              display: "grid",
              gridTemplateColumns: "1fr auto",
              gap: 8,
              maxWidth: 560,
              fontVariantNumeric: "tabular-nums",
            }}
          >
            {(
              [
                ["账单总额", b.total_amount],
                ["交易时已扣", b.operation_discount],
                ["贷项抵扣", b.total_credit_note],
                ["抵扣后应付", b.due],
                ["平台记录付款", b.total_payment],
                ["剩余应付", b.total_debt],
                ["代征金额（参考）", b.total_perception],
              ] as const
            ).map(([label, v]) => (
              <div key={label} style={{ display: "contents" }}>
                <dt>{label}</dt>
                <dd
                  style={{
                    textAlign: "right",
                    margin: 0,
                    fontWeight: label.includes("应付") ? 700 : 400,
                  }}
                >
                  {money(v)}
                </dd>
              </div>
            ))}
          </dl>
          {b.tax ? (
            <details open>
              <summary>票据净 IVA · {money(b.tax.iva)}</summary>
              <p>
                开票 IVA {money(b.tax.billed)} − 贷项税额{" "}
                {money(b.tax.credited)}。已包含在费用中。
              </p>
              <p>
                未税 {money(b.tax.net)} · 免税 {money(b.tax.exempt)} · 票据净额{" "}
                {money(b.tax.gross)}
              </p>
            </details>
          ) : (
            <p>暂无已核对的 IVA 票据，税额未知。</p>
          )}
          {b.state === "mismatch" && (
            <p role="alert">
              请核对收款合计 {money(b.total_collected)}
              、各项符号与余额。分项计算差额 {money(b.difference)}
            </p>
          )}
          <p>
            <strong>资金流水</strong> ·
            {b.payment_date && (
              <>
                {b.payment_date} 扣款 {money(b.ledger_amount)} ·{" "}
              </>
            )}
            {proof[b.match]}
          </p>
        </>
      )}
    </details>
  );
}
