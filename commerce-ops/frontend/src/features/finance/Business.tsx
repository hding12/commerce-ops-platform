import { useEffect, useState } from "react";
import { catalogEnvelopeSchema } from "../products-list/productsListDomain";
import { Link } from "react-router-dom";
import type { z } from "zod";
import { apiRequest } from "../../shared/api/client";
import { releaseLabels } from "./financeTypes";
import {
  envelope,
  releaseOrderPageSchema,
  type Overview,
} from "./financeTypes";

import type { Section } from "./financeTypes";
type Row = z.infer<typeof releaseOrderPageSchema>["items"][number];
const cache = new WeakMap<Overview, Row[]>();
const images = new WeakMap<Overview, Map<string, string>>();
const fmt = new Intl.NumberFormat("es-CL", { maximumFractionDigits: 2 });
const money = (x: string | number | null | undefined) =>
  x == null ? "—" : fmt.format(Number(x));
const date = (s: string | null) =>
  s
    ? new Date(s).toLocaleDateString("sv-SE", { timeZone: "America/Santiago" })
    : "—";
const missing = (r: Row) =>
  r.lines?.some((i) => i.original_cost_amount === null) || !r.lines?.length;
const returned = (r: Row) =>
  r.lines?.some((i) => i.cost_state === "return_pending");
const product = (r: Row) =>
  r.lines?.length === 1 ? r.lines[0]?.product_key : null;
function reasons(r: Row) {
  const labels = [];
  if (missing(r))
    labels.push(
      r.lines?.some((i) => !i.internal_sku) ? "待关联" : "缺采购成本",
    );
  if (returned(r)) labels.push("待确认回收");
  if (r.cash_net == null) labels.push("待核流水");
  if (r.release_status !== "released")
    labels.push(releaseLabels[r.release_status]);
  return labels.join(" · ") || "核对收入";
}

export function Summary({
  overview: o,
  go,
}: {
  overview: Overview;
  go: (s: Section, day?: string) => void;
}) {
  const b = o.business;
  if (!b) return null;
  const n = o.quality.order_count;
  const max = Math.max(1, ...b.days.map((d) => Number(d.sales)));
  return (
    <>
      {o.estimate ? (
        <Profit overview={o} value={o.estimate} go={go} />
      ) : (
        <p className="finance-foot">
          预估盈余待核对 · 需要完整的订单流水、成本和平台费用。
        </p>
      )}
      <details open={!o.estimate}>
        <summary>
          已核实订单贡献 · {b.verified} / {n} 单
        </summary>
        <section className="ledger-lead">
          <div>
            <span>已核实订单贡献 · CLP</span>
            <strong>{money(b.contribution)}</strong>
            <span>
              {b.verified} / {n} 单 · 已释放且流水、成本齐全
            </span>
            <button onClick={() => go("待核对")}>
              查看待核对 {n - b.verified} 单 →
            </button>
          </div>
          <dl>
            {[
              ["净销售额", b.sales],
              ["净入账", b.cash],
              ["商品净成本", b.cost],
              ["订单贡献", b.contribution],
            ].map(([name, value]) => (
              <div key={name}>
                <dt>{name}</dt>
                <dd>{money(value)}</dd>
              </div>
            ))}
          </dl>
        </section>
        <p className="finance-foot">
          以上金额仅含已核实订单。净入账减去商品净成本得到订单贡献。广告等公共费用尚未核清，期间盈余待定。
        </p>
      </details>
      {b.days.length > 0 && (
        <section className="card ledger-chart">
          <h2>
            全部订单净销售额 <small>按智利下单日 · 已扣退款</small>
          </h2>
          <div>
            {b.days.map((d) => (
              <button
                key={d.date}
                title={
                  d.date +
                  " · " +
                  money(d.sales) +
                  " CLP · " +
                  d.verified +
                  "/" +
                  d.orders +
                  " 单已核实"
                }
                style={{
                  height: Math.max(3, (Number(d.sales) / max) * 100) + "%",
                  background: d.sales === null ? "#aaa" : undefined,
                }}
                onClick={() => go("订单明细", d.date)}
                aria-label={d.date + " 净销售额 " + money(d.sales)}
              />
            ))}
          </div>
          <footer>
            <span>{b.days[0]?.date}</span>仅列有订单的日期
            <span>{b.days.at(-1)?.date}</span>
          </footer>
        </section>
      )}
    </>
  );
}

function groups(rows: Row[], bySku: boolean) {
  const map = new Map<string, Row[]>();
  for (const r of rows) {
    const key =
      (bySku
        ? r.lines?.length === 1
          ? r.lines[0]?.internal_sku
          : null
        : product(r)) || "未归属或多商品订单";
    if (!map.has(key)) map.set(key, []);
    map.get(key)!.push(r);
  }
  return Array.from(map, ([name, all]) => {
    const valid = all.filter((r) => r.verified);
    const sum = (field: "cash_net" | "cost_amount" | "contribution") =>
      valid.length ? valid.reduce((s, r) => s + Number(r[field]), 0) : null;
    return {
      name,
      all,
      valid,
      cash: sum("cash_net"),
      cost: sum("cost_amount"),
      profit: sum("contribution"),
    };
  });
}

export function Ledger({
  overview,
  period,
  account,
  section,
  open,
  total,
  day,
}: {
  overview: Overview;
  period: string;
  account: string;
  section: Section;
  open: (r: Row) => void;
  total: number;
  day: string;
}) {
  const [rows, setRows] = useState<Row[] | undefined>(() =>
    cache.get(overview),
  );
  const photo = useFinancePhoto(overview);
  const [error, setError] = useState(false);
  const [retry, setRetry] = useState(0);
  const [q, search] = useState(day);
  const [filter, setFilter] = useState("全部");
  const [sort, setSort] = useState("最新");
  const [group, setGroup] = useState("");
  const pending = section === "待核对";
  const grouped = section === "商品利润" || pending;
  useEffect(() => {
    const known = cache.get(overview);

    if (known) return;
    const controller = new AbortController();

    async function read() {
      const all: Row[] = [];
      for (let page = 1; page === 1 || all.length < total; page++) {
        const params = new URLSearchParams({
          period,
          page: String(page),
          page_size: "200",
        });
        if (account) params.set("account_key", account);
        const { data } = await apiRequest("/api/v1/finance/orders?" + params, {
          schema: envelope(releaseOrderPageSchema),
          signal: controller.signal,
        });
        if (
          data.total !== total ||
          (!data.items.length && total) ||
          data.items.some((r) => r.verified === undefined)
        )
          throw Error();
        all.push(...data.items);
      }
      if (
        all.length !== total ||
        new Set(all.map((r) => r.account_key + ":" + r.order_id)).size !== total
      )
        throw Error();
      if (!controller.signal.aborted) {
        cache.set(overview, all);
        setRows(all);
      }
    }
    void read().catch(() => {
      if (!controller.signal.aborted) setError(true);
    });
    return () => controller.abort();
  }, [overview, account, period, retry, total]);
  if (error)
    return (
      <p role="alert">
        订单明细不完整，请刷新总览或{" "}
        <button
          onClick={() => {
            setError(false);
            setRetry(retry + 1);
          }}
        >
          重试读取
        </button>
      </p>
    );
  if (!rows) return <p role="status">正在读取本地订单…</p>;
  const pool = pending ? rows.filter((r) => !r.verified) : rows;
  const filters: Record<string, (r: Row) => boolean> = pending
    ? {
        缺采购成本: missing,
        待确认回收: (r) => !!returned(r),
        资金待核: (r) => r.release_status !== "released" || r.cash_net == null,
      }
    : {
        已核实: (r) => !!r.verified,
        贡献为负: (r) => !!r.verified && Number(r.contribution) < 0,
        有退款: (r) => Number(r.refund_amount) > 0,
        未核实: (r) => !r.verified,
      };
  const list = pool.filter(
    (r) =>
      (filters[filter]?.(r) ?? true) &&
      [
        r.order_id,
        r.product_title,
        r.account_key,
        date(r.occurred_at),
        ...(r.lines?.flatMap((i) => [i.product_key, i.internal_sku]) ?? []),
      ]
        .join(" ")
        .toLowerCase()
        .includes(q.trim().toLowerCase()),
  );
  const buckets = groups(list, pending).sort((a, b) =>
    pending
      ? b.all.length - a.all.length
      : (b.profit ?? -Infinity) - (a.profit ?? -Infinity),
  );
  const shown = group
    ? (buckets.find((g) => g.name === group)?.all ?? [])
    : list;
  if (sort !== "最新")
    shown.sort((a, b) =>
      a.verified && b.verified
        ? (sort === "贡献升序" ? 1 : -1) *
          (Number(a.contribution) - Number(b.contribution))
        : Number(!!b.verified) - Number(!!a.verified),
    );
  return (
    <section className="card ledger-list">
      <div className="finance-controls">
        <input
          type="search"
          aria-label="搜索订单"
          placeholder="商品、SKU、订单号、日期"
          value={q}
          onChange={(e) => {
            search(e.target.value);
            setGroup("");
          }}
        />
        {["全部", ...Object.keys(filters)].map((k) => (
          <button
            key={k}
            aria-pressed={filter === k}
            onClick={() => {
              setFilter(k);
              setGroup("");
            }}
          >
            {k} {filters[k] ? pool.filter(filters[k]!).length : pool.length}
          </button>
        ))}
        {(!grouped || group) && (
          <select
            aria-label="订单排序"
            value={sort}
            onChange={(e) => setSort(e.target.value)}
          >
            {["最新", "贡献升序", "贡献降序"].map((k) => (
              <option key={k}>{k}</option>
            ))}
          </select>
        )}
      </div>
      {pending && (
        <p>
          按 SKU 汇总，同一订单可同时缺成本和待确认回收。退款不自动冲回成本。
        </p>
      )}
      {section === "商品利润" && (
        <p>按已核实订单贡献排序 · 不含未分摊公共费用。多商品订单单列。</p>
      )}
      {group && (
        <button className="finance-link" onClick={() => setGroup("")}>
          ← 返回分组 {group}
        </button>
      )}
      {!shown.length ? (
        <p>没有符合条件的订单。</p>
      ) : (
        <div className="ledger-scroll">
          {grouped && !group ? (
            <table>
              <thead>
                <tr>
                  <th>{pending ? "SKU" : "商品"}</th>
                  <th>订单</th>
                  {pending ? (
                    <>
                      <th>待办</th>
                      <th>操作</th>
                    </>
                  ) : (
                    <>
                      <th>已核实</th>
                      <th>净入账</th>
                      <th>净成本</th>
                      <th>贡献</th>
                    </>
                  )}
                </tr>
              </thead>
              <tbody>
                {buckets.map((g) => {
                  const first = g.all[0]!;
                  const pk = product(first);
                  return (
                    <tr key={g.name}>
                      <td>
                        {photo(pk)}
                        <button onClick={() => setGroup(g.name)}>
                          {g.name}
                        </button>
                        <small>{first.product_title}</small>
                      </td>
                      <td>{g.all.length}</td>
                      {pending ? (
                        <>
                          <td>
                            {[...new Set(g.all.map(reasons))].join(" / ")}
                          </td>
                          <td>
                            {pk && g.all.some(missing) && (
                              <Link
                                to={
                                  "/products/" +
                                  encodeURIComponent(pk) +
                                  "/cost"
                                }
                              >
                                查看成本
                              </Link>
                            )}
                          </td>
                        </>
                      ) : (
                        <>
                          <td>{g.valid.length}</td>
                          <td>{money(g.cash)}</td>
                          <td>{money(g.cost)}</td>
                          <td>{money(g.profit)}</td>
                        </>
                      )}
                    </tr>
                  );
                })}
              </tbody>
            </table>
          ) : (
            <table>
              <thead>
                <tr>
                  {[
                    "商品 / 订单",
                    "下单日",
                    "销售额",
                    "退款",
                    "净入账",
                    "成本",
                    "核实贡献",
                    "状态",
                  ].map((k) => (
                    <th key={k}>{k}</th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {shown.map((r) => (
                  <tr key={r.account_key + ":" + r.order_id}>
                    <td>
                      {photo(product(r))}
                      <button onClick={() => open(r)}>
                        {r.product_title} · {r.order_id}
                      </button>
                      <small>
                        {r.account_key} ·{" "}
                        {r.lines?.map((i) => i.internal_sku).join(" / ")}
                      </small>
                    </td>
                    <td>{date(r.occurred_at)}</td>
                    <td>{money(r.gross_amount)}</td>
                    <td>{money(r.refund_amount)}</td>
                    <td>{money(r.cash_net)}</td>
                    <td>{money(r.cost_amount)}</td>
                    <td>{money(r.verified ? r.contribution : null)}</td>
                    <td>{r.verified ? "已核实" : reasons(r)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
      )}
    </section>
  );
}

function Profit({
  overview: o,
  value: v,
  go,
}: {
  overview: Overview;
  value: NonNullable<Overview["estimate"]>;
  go: (s: Section) => void;
}) {
  const range = Number(v.low) !== Number(v.high);
  const pct = (x: string | null) => (x === null ? "—" : x + "%");
  const result =
    Number(v.high) < 0
      ? "预估亏损"
      : Number(v.low) > 0
        ? "预估盈利"
        : "预估经营盈余";
  const loss = Number(v.high) < 0;
  const span = loss
    ? [Math.abs(Number(v.high)), Math.abs(Number(v.low))]
    : [v.low, v.high];
  const row = (
    label: string,
    x: string | null | undefined,
    note: string,
    section: Section,
  ) => (
    <details>
      <summary>
        <span>{label}</span>
        <b>{money(x)}</b>
      </summary>
      <p>
        {note}{" "}
        <button type="button" onClick={() => go(section)}>
          查看{section} →
        </button>
      </p>
    </details>
  );
  return (
    <section className="profit-report">
      <div className="profit-head">
        <div>
          <span>{result} · CLP</span>
          <strong className={loss ? "loss" : ""}>
            {money(span[0])}
            {range ? " – " + money(span[1]) : ""}
          </strong>
          <span>
            利润率 {pct(v.margin_low)}
            {range ? " 至 " + pct(v.margin_high) : ""}
          </span>
        </div>
        <div>
          <span>净销售额</span>
          <strong>{money(v.sales)}</strong>
          <span>{o.quality.order_count} 单 · 已扣退款</span>
        </div>
        <div>
          <span>广告费占销售额</span>
          <strong>{pct(v.ads_pct)}</strong>
          <span>已确认采购成本占比 {pct(v.goods_pct)}</span>
        </div>
      </div>
      <div className="profit-bridge">
        <div>
          <h3>从到账到盈余</h3>
          {row(
            "订单净入账",
            v.net,
            "入账 " +
              money(o.cash?.credits) +
              " − 扣款 " +
              money(o.cash?.debits) +
              "。已扣佣金和运费不重复扣除。",
            "资金与账单",
          )}
          {row(
            "减 · 已确认商品成本",
            v.goods,
            "按订单中的实际销售包装换算采购成本。",
            "订单明细",
          )}
          {row(
            "扣除已确认成本后",
            v.contribution,
            "尚未扣除广告费、主页费与待核实的退货损失。",
            "商品利润",
          )}
          {row("减 · 广告费", v.ads, "取平台账期广告费，含税。", "资金与账单")}
          {row(
            "减 · 店铺主页费",
            v.shop,
            "收费 " +
              money(v.fee) +
              "，减免 " +
              money(Math.abs(Number(v.discount))) +
              "。",
            "资金与账单",
          )}
          {row(
            "减 · 待确认损失上限",
            v.exposure,
            v.pending + " 单待确认商品回收。",
            "待核对",
          )}
        </div>
        <div>
          <h3>估算依据</h3>
          {range && (
            <>
              <p>
                {v.pending} 单待确认商品回收，涉及 {money(v.exposure)} CLP。
              </p>
              <p>
                全部可回收 <b>{money(v.high)}</b>
                <br />
                全部损失 <b>{money(v.low)}</b>
              </p>
              <button type="button" onClick={() => go("待核对")}>
                核对退货与成本 →
              </button>
            </>
          )}
          <p>
            保持销售和其他成本不变，
            {Number(v.break_even) < 0
              ? "即使广告费为零也会亏损。"
              : "全部回收时，广告费盈亏平衡点为 " +
                money(v.break_even) +
                " CLP。"}
          </p>
          <small>
            订单按智利下单日，流水截至 {date(o.cash?.as_of ?? null)}
            。广告和主页费按平台账期，未分摊跨期差异，非最终结账。
          </small>
        </div>
      </div>
    </section>
  );
}

export function useFinancePhoto(overview: Overview) {
  const [photos, setPhotos] = useState(() => images.get(overview));
  useEffect(() => {
    const c = new AbortController();
    const known = images.get(overview);
    if (known) {
      return;
    }
    void apiRequest("/api/v1/products/catalog", {
      schema: catalogEnvelopeSchema,
      signal: c.signal,
    })
      .then(({ data }) => {
        if (c.signal.aborted) return;
        const map = new Map<string, string>();
        for (const item of data.items)
          if (item.thumbnail_sha256)
            map.set(item.product_key, item.thumbnail_sha256);
        images.set(overview, map);
        setPhotos(map);
      })
      .catch(() => {
        /* financial records remain readable without catalog access */
      });
    return () => c.abort();
  }, [overview]);
  function photo(key: string | null | undefined) {
    const hash = key && photos?.get(key);
    return key && hash ? (
      <img
        loading="lazy"
        width="42"
        height="42"
        alt=""
        title="商品主图"
        src={
          "/api/v1/products/" +
          encodeURIComponent(key) +
          "/gallery/" +
          encodeURIComponent(hash) +
          "?rendition=thumbnail"
        }
        onError={(e) => {
          e.currentTarget.hidden = true;
        }}
      />
    ) : null;
  }
  return photo;
}
