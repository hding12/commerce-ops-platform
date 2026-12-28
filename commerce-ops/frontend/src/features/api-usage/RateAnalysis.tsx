import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { z } from "zod";
import { apiRequest } from "../../shared/api/client";
import { format } from "./usage";

const number = z.number().nonnegative();
const schema = z.object({
  data: z.object({
    pending: number,
    faults: z.array(z.tuple([z.string(), number])),
    lost: number,
    routes: z.array(
      z.object({
        endpoint: z.string(),
        sent: number,
        limited: number,
        peak: number,
        affected: number,
        errors: number,
        blocked: number,
        waitMs: number,
        retryAfter: number,
        rpm: number,
        cap: number,
        latency: z.array(number),
        until: number.nullable(),
        lastHit: number.nullable(),
        recovered: number.nullable(),
      }),
    ),
  }),
});
const clock = (t: number) =>
  new Date(1000 * t).toLocaleString("zh-CN", {
    timeZone: "America/Santiago",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hourCycle: "h23",
  });
const names: Record<string, string> = {
  "GET /post-purchase/v2/claims/{id}/returns": "退货详情",
  "GET /post-purchase/v1/claims/{id}/detail": "投诉详情",
  "GET /moderations/last_moderation/{id}": "刊登违规",
  "GET /users/me": "身份核实",
  "GET /items": "商品列表",
  "GET /items/bulk": "批量读取商品",
  "GET /items/{id}": "商品详情",
  "GET /shipments/{id}": "物流详情",
  "GET /shipments/{id}/history": "物流历史",
  "GET /shipments/{id}/sla": "物流时效",
  "GET /shipments/{id}/items": "包裹商品",
};
type Props = {
  span: string;
  shop: string;
  source: string;
  openTasks: (key: string, hit: boolean) => void;
  version: number;
};
export function RateAnalysis({
  span,
  shop,
  source,
  openTasks,
  version,
}: Props) {
  const [expanded, toggle] = useState(false);
  const [only, setOnly] = useState(false);
  const params = new URLSearchParams({
    span,
    shop,
    source,
    analysis: "true",
  }).toString();
  const query = useQuery({
    queryKey: ["admin-api-rates", params, version],
    enabled: expanded,
    retry: false,
    gcTime: 0,
    queryFn: ({ signal }) =>
      apiRequest("/api/v1/admin/api-usage?" + params, { signal, schema }).then(
        (row) => row.data,
      ),
  });
  const data = query.data;
  const routes = data?.routes.filter(
    (r) => !only || r.limited > 0 || r.blocked > 0,
  );
  return (
    <section className="au-panel au-rates">
      <div className="au-line">
        <h2>限流分析</h2>
        <button aria-expanded={expanded} onClick={() => toggle(!expanded)}>
          {expanded ? "收起" : "查看全部接口"}
        </button>
      </div>
      {expanded &&
        (!data ? (
          <p role="status">
            {query.isError
              ? "暂时无法读取，请刷新重试。"
              : "正在汇总实际发送时间…"}
          </p>
        ) : (
          <>
            <div className="au-line au-rates-hint">
              <small>
                按实际发送时间统计 · 峰值取滚动 60 秒 · 当前配额为平台共享保护值
              </small>
              <label>
                <input
                  type="checkbox"
                  checked={only}
                  onChange={(e) => setOnly(e.target.checked)}
                />
                只看限流或延迟
              </label>
            </div>
            {(data.pending > 0 || data.faults.length > 0) && (
              <p role="status">
                全局待补写 {data.pending} 批{" "}
                {data.faults
                  .map(([reason, n]) => reason + " " + n + " 条")
                  .join(" · ")}
              </p>
            )}
            {routes?.map((r) => (
              <details className="au-rate" key={r.endpoint}>
                <summary>
                  <span>
                    <b>{names[r.endpoint] || r.endpoint}</b>
                    {names[r.endpoint] && <small>{r.endpoint}</small>}
                  </span>
                  <span>
                    {format(r.sent)} 次<small>峰值 {r.peak} 次/分</small>
                  </span>
                  <span className={r.limited ? "au-hit" : ""}>
                    {r.limited} 次限流
                    <small>
                      {r.sent
                        ? ((100 * r.limited) / r.sent).toFixed(2) + "%"
                        : "—"}{" "}
                      · {r.affected} 个任务
                    </small>
                  </span>
                  <span>
                    {r.rpm} 次/分
                    <small>
                      {r.until
                        ? "冷却至 " + clock(r.until)
                        : r.rpm < r.cap
                          ? "降速中 · 上限 " + r.cap
                          : "当前配额"}{" "}
                    </small>
                  </span>
                </summary>
                <div className="au-rate-body">
                  <p>
                    本地延迟 {r.blocked} 次 · 累计等待 {r.waitMs} ms · 请求异常{" "}
                    {r.errors} 次（含 429）
                  </p>
                  {!!r.latency.length && (
                    <p>耗时 P50 / P95 / P99 {r.latency.join(" / ")} ms</p>
                  )}
                  {r.lastHit && (
                    <p>
                      最近限流 {clock(r.lastHit)} ·{" "}
                      {r.recovered
                        ? "随后首次成功 " + clock(r.recovered)
                        : "时段内尚未观测到恢复"}{" "}
                      · 最长建议等待{" "}
                      {r.retryAfter ? r.retryAfter + " 秒" : "未提供"}
                    </p>
                  )}
                  {r.sent > 0 && (
                    <button
                      onClick={() => openTasks(r.endpoint, r.limited > 0)}
                    >
                      {r.limited ? "查看受限任务" : "查看相关任务"}
                    </button>
                  )}
                </div>
              </details>
            ))}
            {!routes?.length && <p>当前范围没有符合条件的请求。</p>}
            <small>
              本地延迟未计入发送或 HTTP
              429。任务明细按任务开始时间筛选，跨日时数量可能不同。
            </small>
          </>
        ))}
    </section>
  );
}
