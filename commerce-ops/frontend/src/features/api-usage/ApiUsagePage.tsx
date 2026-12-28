import { RateAnalysis } from "./RateAnalysis";
import { useEffect, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { apiRequest } from "../../shared/api/client";
import {
  format,
  limited,
  retried,
  total,
  type Dimension,
  type Task,
  usageSchema,
} from "./usage";
import "./usage.css";

const ranges = ["今天", "昨天", "近 7 天"];
const dimensions: Record<Dimension, string> = {
  module: "模块",
  action: "功能",
  endpoint: "接口",
  actor: "发起方",
  shop: "店铺",
};
const statuses = [
  "全部任务",
  "需关注",
  "触发 429",
  "有重试",
  "缓存命中",
  "暂无公开榜单",
];
const pageSize = 8;
const attention = (t: Task) =>
  t.state === "待对账" || t.state === "执行异常" || t.state === "未完成";
type Selection = { by: Dimension; key: string };
type Period = { label: string; n: number; hits: number };
function Bars({
  data,
  current,
  choose,
}: {
  data: Period[];
  current: string;
  choose: (s: string) => void;
}) {
  const [hover, setHover] = useState("");
  const max = Math.max(...data.map((e) => e.n), 1);
  const unit = Math.max(1, 10 ** Math.floor(Math.log10(max / 4)));
  const ceiling = Math.ceil(max / (4 * unit)) * unit * 4;
  const peak = data.find((d) => d.n === max);
  const focus = data.find((e) => e.label === (hover || current)) ?? peak;
  return (
    <div className="au-plot">
      <div className="au-line">
        <h2>请求趋势</h2>
        <span className="au-value">
          {focus && (
            <>
              {!hover && !current && "峰值 "}
              {focus.label} <b>{format(focus.n)}</b> 次
              {focus.hits > 0 && <em> · 限流 {focus.hits} 次</em>}
            </>
          )}
        </span>
      </div>
      <div className="au-graph">
        {[0, 1, 2, 3, 4].map((i) => (
          <div key={i} className="au-gridline" style={{ bottom: i * 25 + "%" }}>
            <span>{format((ceiling * i) / 4)}</span>
          </div>
        ))}
        {data.map(({ n, label, hits }, i) => (
          <button
            type="button"
            key={label}
            aria-pressed={label === current}
            aria-label={label + "，" + n + " 次请求，限流 " + hits + " 次"}
            className={label === focus?.label ? "is-peak" : ""}
            onClick={() => choose(current === label ? "" : label)}
            onFocus={() => setHover(label)}
            onBlur={() => setHover("")}
            onMouseEnter={() => setHover(label)}
            onMouseLeave={() => setHover("")}
          >
            <span
              className="au-bar"
              style={{ height: (100 * n) / ceiling + "%" }}
            >
              {hits > 0 && <i />}
            </span>
            <span
              className={
                "au-tick " + (data.length === 7 || i % 3 === 0 ? "show" : "")
              }
            >
              {label}
            </span>
          </button>
        ))}
      </div>
      <div className="au-line au-legend">
        <span>
          <i />
          实际发送 <i />
          发生限流
        </span>
        <span>智利时间</span>
      </div>
    </div>
  );
}

function TaskDetails({ task, close }: { task: Task; close: () => void }) {
  const ref = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const d = ref.current!;
    d.showModal();
    return () => d.close();
  }, []);
  return (
    <dialog
      className="au-drawer"
      ref={ref}
      aria-labelledby="au-dialog-title"
      onCancel={close}
      onClick={(e) => {
        if (e.target === ref.current) close();
      }}
    >
      <div className="au-inside">
        <div className="au-line">
          <span className="au-muted">任务详情</span>
          <button aria-label="关闭详情" onClick={close}>
            ×
          </button>
        </div>
        <h2 id="au-dialog-title">{task.action}</h2>
        <code>{task.id}</code>
        <dl>
          {[
            ["发起方", task.actor + " · " + task.source],
            ["店铺", task.shop],
            ["模块", task.module],
            ...(task.parent ? [["关联编号", task.parent]] : []),
            ["开始时间", task.date + " " + task.time + "（智利时间）"],
            ["结果", task.state],
          ].map(([name, value]) => (
            <div key={name}>
              <dt>{name}</dt>
              <dd>{value}</dd>
            </div>
          ))}
        </dl>
        {task.note && (
          <p className={attention(task) ? "au-warning" : "au-info"}>
            {task.note}
          </p>
        )}
        <div className="au-line">
          <h3>调用过程</h3>
          <span>
            发送 {total(task.steps)} 次 · 其中重试 {total(task.steps, retried)}{" "}
            次
          </span>
        </div>
        <ol>
          {task.steps.map((s, i) => (
            <li key={i}>
              <div className="au-line">
                <strong>{s.name}</strong>
                <span
                  className={
                    s.code === 429 || (s.count && !s.code) ? "au-hot" : ""
                  }
                >
                  {s.code ?? (s.count ? s.reason : "本地")}
                </span>
              </div>
              <code>{s.endpoint}</code>
              <p>
                {s.count} 次发送 · 累计耗时 {format(s.ms)} ms
              </p>
            </li>
          ))}
        </ol>
        <p className="au-muted">
          连续同类请求按步骤汇总。耗时不含任务排队和退避等待。
        </p>
      </div>
    </dialog>
  );
}

export default function ApiUsagePage() {
  const [version, setVersion] = useState(0);
  const [range, setRange] = useState(ranges[0]!);
  const [shop, setShop] = useState("");
  const [source, setSource] = useState("");
  const [status, setStatus] = useState(statuses[0]!);
  const [query, setQuery] = useState("");
  const [page, setPage] = useState(1);
  const [by, setBy] = useState<Dimension>("module");
  const [period, setPeriod] = useState("");
  const [selection, setSelection] = useState<Selection | null>(null);
  const [detail, setDetail] = useState<Task | null>(null);
  const table = useRef<HTMLElement>(null);

  const [search, setSearch] = useState("");
  useEffect(() => {
    const timer = setTimeout(() => setSearch(query.trim()), 250);
    return () => clearTimeout(timer);
  }, [query]);
  const params = new URLSearchParams({
    span: range,
    shop,
    source,
    status,
    by,
    period,
    group: selection?.key ?? "",
    q: search,
    page: String(page),
  }).toString();
  const report = useQuery({
    queryKey: ["admin-api-usage", params],
    queryFn: ({ signal }) =>
      apiRequest("/api/v1/admin/api-usage?" + params, {
        signal,
        schema: usageSchema,
      }).then((result) => result.data),
    retry: false,
    gcTime: 0,
    placeholderData: (previous) => previous,
  });
  const daily = range === "近 7 天";
  if (report.isError || !report.data)
    return (
      <main id="main" className="shell au">
        <h1>API 用量</h1>
        {report.isError ? (
          <p role="alert">
            暂时无法读取用量记录。{" "}
            <button onClick={() => void report.refetch()}>重新加载</button>
          </p>
        ) : (
          <p role="status">读取中…</p>
        )}
      </main>
    );
  const {
    shops,
    sources,
    sent,
    count,
    cached,
    issueCount,
    retries,
    limited: limitedCount,
    periods,
    ranked,
    matched,
    rows: filtered,
    rangeLabel,
    lost,
  } = report.data;
  const pages = Math.max(1, Math.ceil(matched / pageSize));
  const reset = () => {
    setStatus(statuses[0]!);
    setPeriod("");
    setSelection(null);
    setQuery("");
    setSearch("");
    setPage(1);
  };
  const drill = (next: string) => {
    setPage(1);
    setStatus(next);
    setQuery("");
    setSearch("");
    requestAnimationFrame(() =>
      table.current?.scrollIntoView?.({ block: "nearest" }),
    );
  };
  const metric = (
    label: string,
    value: number,
    caption: string,
    filter: string,
  ) => (
    <button
      className="au-metric"
      onClick={() => {
        reset();
        drill(filter);
      }}
    >
      <span>
        {label}
        <span aria-hidden="true"> ↘</span>
      </span>
      <b>{format(value)}</b>
      <small>{caption}</small>
    </button>
  );
  return (
    <main id="main" tabIndex={-1} className="shell au">
      <div className="au-line au-head">
        <div className="au-title">
          <h1>API 用量</h1>
          <button
            className="au-demo"
            disabled={report.isFetching}
            onClick={() => {
              setVersion((v) => v + 1);
              void report.refetch();
            }}
          >
            {report.isFetching ? "更新中…" : "刷新"}
          </button>
        </div>
        <div className="au-controls">
          <select
            aria-label="店铺"
            value={shop}
            onChange={(e) => {
              setShop(e.target.value);
              reset();
            }}
          >
            <option value="">全部店铺</option>
            {(shop && !shops.includes(shop) ? [shop, ...shops] : shops).map(
              (s) => (
                <option key={s}>{s}</option>
              ),
            )}
          </select>
          <select
            aria-label="来源"
            value={source}
            onChange={(e) => {
              setSource(e.target.value);
              reset();
            }}
          >
            <option value="">全部来源</option>
            {(source && !sources.includes(source)
              ? [source, ...sources]
              : sources
            ).map((s) => (
              <option key={s}>{s}</option>
            ))}
          </select>
          <div className="au-switch">
            {ranges.map((s) => (
              <button
                key={s}
                aria-pressed={range === s}
                onClick={() => {
                  setRange(s);
                  reset();
                }}
              >
                {s}
              </button>
            ))}
          </div>
        </div>
      </div>
      <div className="au-line au-meta">
        <span>Mercado Libre · {rangeLabel} · 智利时间</span>
        <details>
          <summary>计量口径</summary>
          <div>
            仅统计已接入平台的 ML
            请求，按任务开始时间归属。发送包含失败和重试，缓存命中不计发送。限流按
            HTTP 429 统计，明确无公开榜的 404
            不算业务故障。重试仅统计可明确识别的校验重试。独立脚本和外部调用未纳入，暂无官方剩余额度数据。
          </div>
        </details>
      </div>
      {lost > 0 && (
        <p role="alert">采集不完整，期间检测到 {lost} 条记录未能写入。</p>
      )}
      <section className="au-panel au-stats" aria-label="用量概览">
        {metric("实际发送", sent, count + " 个业务任务", "全部任务")}
        {metric("缓存命中", cached, "直接复用本地结果", "缓存命中")}
        {metric("重试请求", retries, "已计入发送次数", "有重试")}
        {metric("触发限流", limitedCount, "HTTP 429", "触发 429")}
      </section>
      <div className="au-split">
        <section className="au-panel">
          <Bars
            data={periods}
            current={period}
            choose={(s) => {
              setPeriod(s);
              drill(statuses[0]!);
            }}
          />
        </section>
        <section className="au-panel au-ranking">
          <div className="au-line">
            <h2>用量排行</h2>
            <select
              aria-label="排行维度"
              value={by}
              onChange={(e) => {
                setBy(e.target.value as Dimension);
                setSelection(null);
                setPage(1);
              }}
            >
              {Object.entries(dimensions).map(([key, name]) => (
                <option value={key} key={key}>
                  按{name}
                </option>
              ))}
            </select>
          </div>
          <div className="au-ranking-list">
            {ranked.map(([key, n], i) => (
              <button
                key={key}
                title={key}
                aria-pressed={selection?.key === key}
                onClick={() => {
                  setSelection(selection?.key === key ? null : { by, key });
                  drill(statuses[0]!);
                }}
              >
                <span>{i + 1}</span>
                <div>
                  <b>{key}</b>
                  <div>
                    <i
                      style={{ width: (100 * n) / (ranked[0]?.[1] || 1) + "%" }}
                    />
                  </div>
                </div>
                <strong>{format(n)}</strong>
                <small>{((100 * n) / sent).toFixed(1)}%</small>
              </button>
            ))}
            {!ranked.length && <p className="au-muted">所选范围没有出站请求</p>}
          </div>
        </section>
      </div>
      <RateAnalysis
        span={range}
        shop={shop}
        source={source}
        version={version}
        openTasks={(key, hit) => {
          setPeriod("");
          setBy("endpoint");
          setSelection({ by: "endpoint", key });
          drill(hit ? "触发 429" : "全部任务");
        }}
      />
      <section ref={table} className="au-panel au-tasks" aria-label="任务明细">
        <div className="au-line au-tools">
          <div className="au-title">
            <h2>任务明细</h2>
            <span className="au-muted">{format(matched)} 条</span>
            {issueCount > 0 && (
              <button
                className="au-issue"
                onClick={() => {
                  reset();
                  drill("需关注");
                }}
              >
                需关注 {issueCount}
              </button>
            )}
          </div>
          <div className="au-controls">
            <input
              type="search"
              maxLength={100}
              placeholder="搜索任务、发起方或接口"
              aria-label="搜索任务、发起方或接口"
              value={query}
              onChange={(e) => {
                setQuery(e.target.value);
                setPage(1);
              }}
            />
            <select
              aria-label="任务筛选"
              value={status}
              onChange={(e) => {
                setStatus(e.target.value);
                setPage(1);
              }}
            >
              {statuses.map((s) => (
                <option key={s}>{s}</option>
              ))}
            </select>
          </div>
        </div>
        {(period || selection || query || status !== statuses[0]) && (
          <div className="au-controls au-chips">
            {period && (
              <button
                onClick={() => {
                  setPeriod("");
                  setPage(1);
                }}
              >
                {period} ×
              </button>
            )}
            {selection && (
              <button
                onClick={() => {
                  setSelection(null);
                  setPage(1);
                }}
              >
                {dimensions[selection.by]} · {selection.key} ×
              </button>
            )}
            {selection?.by === "endpoint" && (
              <span>列出包含该接口的任务，发送量为整项任务合计。</span>
            )}
            <button onClick={reset}>清除明细筛选</button>
          </div>
        )}
        <div className="au-scroll">
          <table>
            <thead>
              <tr>
                {[
                  "时间",
                  "任务 / 编号",
                  "店铺",
                  "发起方",
                  "发送",
                  "重试",
                  "限流",
                  "结果",
                  "",
                ].map((h) => (
                  <th key={h}>{h}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {filtered.map((t) => (
                <tr key={t.id} onClick={() => setDetail(t)}>
                  <td>
                    {daily && t.date + " "}
                    {t.time}
                  </td>
                  <td>
                    <button onClick={() => setDetail(t)}>{t.action}</button>
                    <code title={t.id}>{t.id.slice(0, 12)}</code>
                  </td>
                  <td>{t.shop}</td>
                  <td>{t.actor}</td>
                  <td>{total(t.steps)}</td>
                  <td>{total(t.steps, retried)}</td>
                  <td className={t.steps.some(limited) ? "au-hot" : ""}>
                    {total(t.steps, limited)}
                  </td>
                  <td>
                    <span
                      className={
                        "au-state " +
                        (attention(t)
                          ? "issue"
                          : t.state === "请求成功" || t.state === "重试成功"
                            ? "ok"
                            : "")
                      }
                    >
                      {t.state}
                    </span>
                  </td>
                  <td aria-hidden="true">›</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        {!filtered.length && (
          <div className="au-empty">
            没有匹配任务 <button onClick={reset}>清除明细筛选</button>
          </div>
        )}
        {(matched > 0 || page > 1) && (
          <div className="au-page">
            <button disabled={page <= 1} onClick={() => setPage(page - 1)}>
              上一页
            </button>
            {page} / {pages}
            <button disabled={page >= pages} onClick={() => setPage(page + 1)}>
              下一页
            </button>
          </div>
        )}
      </section>
      {detail && <TaskDetails task={detail} close={() => setDetail(null)} />}
    </main>
  );
}
