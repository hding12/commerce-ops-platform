import { useEffect, useState } from "react";
import { apiRequest } from "../../shared/api/client";
import {
  envelope,
  releaseOrderPageSchema,
  type Overview,
  type ReleaseFilter,
} from "./financeTypes";
import type { z } from "zod";

import { releaseLabels } from "./financeTypes";
type Orders = z.infer<typeof releaseOrderPageSchema>;
export function FinanceReleaseProgress({
  overview,
  period,
  account,
  onOrder,
}: {
  overview: Overview;
  period: string;
  account: string;
  onOrder: (order: { order_id: string; account_key: string }) => void;
}) {
  const p = overview.release_progress ?? {
    total: overview.quality.order_count,
    released: 0,
    pending: 0,
    partial: 0,
    not_applicable: 0,
    unknown: overview.quality.order_count,
    percent: 0,
    checked_at: null,
  };
  const [filter, setFilter] = useState<ReleaseFilter | null>(null);
  const [page, setPage] = useState(1);
  const [data, setData] = useState<Orders | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  useEffect(() => {
    if (!filter) return;
    const controller = new AbortController();
    let live = true;
    queueMicrotask(() => {
      if (live) {
        setLoading(true);
        setData(null);
        setError("");
      }
    });
    const params = new URLSearchParams({
      period,
      release_status: filter,
      page: String(page),
      page_size: "25",
    });
    if (account) params.set("account_key", account);
    void apiRequest(`/api/v1/finance/orders?${params}`, {
      schema: envelope(releaseOrderPageSchema),
      signal: controller.signal,
    })
      .then((result) => {
        if (live) setData(result.data);
      })
      .catch((cause) => {
        if (live && !controller.signal.aborted)
          setError(cause instanceof Error ? cause.message : "订单读取失败");
      })
      .finally(() => {
        if (live) setLoading(false);
      });
    return () => {
      live = false;
      controller.abort();
    };
  }, [filter, page, period, account, overview.last_synced_at]);
  const counts: [ReleaseFilter, number][] = [
    ["all", p.total],
    ["released", p.released],
    ["pending", p.pending],
    ["not_applicable", p.not_applicable],
    ["unknown", p.unknown],
  ];
  return (
    <section className="card finance-release" aria-label="订单资金释放进度">
      <div className="finance-release-heading">
        <h2>资金释放进度</h2>
        <strong>
          {p.released} / {p.total} 单已释放
        </strong>
      </div>
      <progress
        max={Math.max(p.total, 1)}
        value={p.released}
        aria-label="已释放订单占全部订单"
      />
      <div className="finance-release-counts">
        {counts.map(([key, count]) => (
          <button
            type="button"
            key={key}
            aria-pressed={filter === key}
            onClick={() => {
              setFilter(filter === key ? null : key);
              setPage(1);
            }}
          >
            {releaseLabels[key]} <strong>{count}</strong>
          </button>
        ))}
      </div>
      {p.partial > 0 && (
        <p>
          待释放中有{" "}
          <button
            className="finance-link"
            onClick={() => {
              setFilter("partial");
              setPage(1);
            }}
          >
            {p.partial} 单部分释放
          </button>
          。
        </p>
      )}
      <p className="finance-foot">
        {p.checked_at
          ? `核对至 ${new Date(p.checked_at).toLocaleString("zh-CN", { timeZone: "America/Santiago" })}（智利时间）`
          : "尚未同步资金状态"}{" "}
        · 按下单月份查看，跨月释放仍计入原订单。
      </p>
      {filter && (
        <div aria-label="资金状态订单列表">
          <h3>{releaseLabels[filter]}</h3>
          {loading && <p role="status">正在读取本地订单…</p>}
          {error && <p role="alert">{error}</p>}
          {data && (
            <>
              <p>
                {data.total} 单 · 第 {page} 页
              </p>
              {data.items.map((row) => (
                <button
                  key={`${row.account_key}:${row.order_id}`}
                  className="finance-row"
                  onClick={() => onOrder(row)}
                >
                  <span>
                    {row.product_title}
                    <small>
                      {row.order_id} · {row.account_key}
                    </small>
                  </span>
                  <strong>{releaseLabels[row.release_status]}</strong>
                </button>
              ))}
              {!data.items.length && <p>没有此状态的订单。</p>}
              <div className="finance-pager">
                <button disabled={page <= 1} onClick={() => setPage(page - 1)}>
                  上一页
                </button>
                <button
                  disabled={page * 25 >= data.total}
                  onClick={() => setPage(page + 1)}
                >
                  下一页
                </button>
              </div>
            </>
          )}
        </div>
      )}
    </section>
  );
}
