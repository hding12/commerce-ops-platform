import { useState, useEffect, Fragment, type ReactNode } from "react";
import { z } from "zod";
import { apiRequest } from "../../shared/api/client";
import { envelope, type Overview } from "./financeTypes";
import { useFinancePhoto } from "./Business";
import "./productProfit.css";

const amount = z
  .string()
  .regex(/^-?\d+(\.\d+)?$/)
  .nullable();
const amounts = z.object({
  gross: amount,
  refunds: amount,
  cash: amount,
  cost: amount,
  commission: amount,
  shipping: amount,
  tax: amount,
  financing: amount,
  adjustment: amount,
});
const dayTotals = z.object({
  gaps: z.array(z.object({ day: z.string(), difference: amount })),
  days: z.number(),
  observed: z.number(),
  campaign_days: z.number().optional(),
  aligned: z.number(),
  items: amount,
  campaigns: amount,
});
const schema = z.object({
  months: z.array(
    z.object({
      account: z.string(),
      month: z.string(),
      natural: dayTotals,
      bill: dayTotals.nullable(),
      start: z.string().nullable(),
      end: z.string().nullable(),
      billed: amount,
      low: amount,
      high: amount,
      excluded: amount,
      recovered: amount.optional(),
      release_pending: z.number().optional(),
      recovery_pending: z.number().optional(),
      pending_cash: amount.optional(),
      billing_gaps: dayTotals.shape.gaps.optional(),
      delta: amount,
      model_delta: amount,
      modeled: amount,
      unmatched: amount,
      uncarded: z
        .array(z.object({ item: z.string(), amount: z.string() }))
        .default([]),
      invoice_iva: amount,
      tax_missing: z.number(),
      fee_missing: z.number(),
      orders: z.number(),
      verified: z.number(),
      cost: amount,
      cash: amount,
      exposure: amount,
    }),
  ),
  missing: z.array(z.string()),
  complete: z.boolean(),
  ads_allowed: z.boolean(),
  products: z.array(
    amounts.extend({
      product: z.string().nullable(),
      sold_units: z.number().int().nonnegative().nullable().default(null),
      income: amount.default(null),
      expense: amount.default(null),
      verified: z.number(),
      pending: z.number(),
      ads: amount,
      operating: amount,
      modeled_ads: amount,
      contribution: amount,
      orders: z.array(
        amounts.extend({
          account: z.string(),
          id: z.string(),
          month: z.string(),
          sold_units: z.number().nullable().optional(),
          verified: z.boolean(),
          release_pending: z.boolean().optional(),
          recovery_pending: z.boolean().optional(),
          fee_source: z.enum(["cash", "bill", "pack"]),
          exposure: amount,
        }),
      ),
      spend: z.array(
        z.object({
          account: z.string(),
          item: z.string(),
          reviewed: z.boolean().optional(),
          day: z.string(),
          amount: z.string(),
        }),
      ),
    }),
  ),
});
type Report = z.infer<typeof schema>;
type Product = Report["products"][number];
type Open = (e: { account_key: string; order_id: string }) => void;
const fmt = new Intl.NumberFormat("es-CL", { maximumFractionDigits: 2 });
const money = (s: string | null | number) =>
  s === null ? "—" : fmt.format(Number(s));
type Metric =
  | "sold_units"
  | "income"
  | "expense"
  | "operating"
  | "margin"
  | "average"
  | "ads";
const columns = [
  ["sold_units", "成交量"],
  ["income", "总收入"],
  ["expense", "总支出"],
  ["operating", "经营利润"],
  ["margin", "利润率"],
  ["average", "单位利润"],
] as const;
function ratio(a: number | string | null, b: number | string | null) {
  return a !== null && b !== null && Number(b) > 0
    ? Number(a) / Number(b)
    : null;
}
const percent = (r: number | null) =>
  r === null ? "—" : (r * 100).toFixed(1) + "%";
function metric(x: Product, key: Metric) {
  if (key === "margin") return ratio(x.operating, x.income);
  if (key === "average") return ratio(x.operating, x.sold_units);
  return x[key] === null ? null : Number(x[key]);
}
const sum = (a: (string | null)[]) =>
  a.length && a.every((x) => x !== null)
    ? money(a.reduce((t, v) => t + Number(v), 0))
    : "—";

export function ProductProfit({
  active,
  children,
  ...props
}: {
  active: boolean;
  children: ReactNode;
  period: string;
  account: string;
  open: Open;
  overview: Overview;
}) {
  if (!active) return <>{children}</>;
  return <Panel {...props}>{children}</Panel>;
}
function Panel({
  period,
  account,
  overview,
  open,
  children,
}: {
  period: string;
  account: string;
  open: Open;
  overview: Overview;
  children: ReactNode;
}) {
  const [data, set] = useState<Report>();
  const [failed, fail] = useState(false);
  const [q, search] = useState("");
  const [sort, order] = useState<Metric>("operating");
  const [ascending, direction] = useState(false);
  const [expanded, expand] = useState<string | null>(null);
  const photo = useFinancePhoto(overview);
  useEffect(() => {
    const c = new AbortController();
    const params = new URLSearchParams({ period });
    if (account) params.set("account_key", account);
    void apiRequest("/api/v1/finance/product-profit?" + params, {
      schema: envelope(schema),
      signal: c.signal,
    })
      .then(({ data }) => {
        if (!c.signal.aborted) {
          if (
            data.months.reduce((n, m) => n + m.orders, 0) !==
            overview.quality.order_count
          )
            fail(true);
          else set(data);
        }
      })
      .catch(() => {
        if (!c.signal.aborted) fail(true);
      });
    return () => c.abort();
  }, [account, period, overview]);
  if (failed)
    return (
      <>
        <p role="alert">商品对账暂不可用，以下仅显示扣广告前的已核实贡献。</p>
        {children}
      </>
    );
  if (!data) return <p role="status">正在核对订单与广告明细…</p>;
  const list = data.products;
  const uncarded = data.months.flatMap((m) => m.uncarded);
  const uncardedCount = new Set(uncarded.map((a) => a.item)).size;
  const term = q.trim().toLowerCase();
  const rows = list
    .filter(
      (x) =>
        !term ||
        (x.product || "未归属").toLowerCase().includes(term) ||
        x.spend.some((a) => a.item.toLowerCase().includes(term)) ||
        x.orders.some((o) => o.id.includes(term)),
    )
    .sort((a, b) => {
      const x = metric(a, sort),
        y = metric(b, sort);
      if (x === null || y === null)
        return Number(x === null) - Number(y === null);
      return (ascending ? 1 : -1) * (x - y);
    });
  const pending = list.reduce((n, x) => n + x.pending, 0);
  const comparable = list.filter((x) => x.operating !== null);
  return (
    <section className="product-pnl">
      <div className="pnl-head">
        <div>
          经营利润 · 估算
          <strong>{sum(comparable.map((x) => x.operating))}</strong>
          合计仅含可核算的 {comparable.length} /{" "}
          {list.filter((x) => x.product).length} 个商品
        </div>
        <div>
          总收入<strong>{sum(comparable.map((x) => x.income))}</strong>
          销售额扣除退款
        </div>
        <div>
          总支出<strong>{sum(comparable.map((x) => x.expense))}</strong>
          含采购、平台扣费与广告
        </div>
      </div>
      <p>
        按下单月统计，广告按投放日归集 · CLP。
        {pending > 0 && pending + " 单待核对。"}
        {uncardedCount > 0 &&
          "未建卡广告费（未税）" +
            sum(uncarded.map((a) => a.amount)) +
            "，未分摊。"}
      </p>
      <details>
        <summary>查看计算口径</summary>
        <p>
          成交量按成交件或套计算，不含取消单。退款不推算退回件数。总收入 =
          销售额 − 退款。总支出 = 总收入 − 订单净入账 + 采购成本 +
          含税广告估算。
        </p>
        <p>
          经营利润 = 总收入 −
          总支出。利润率按总收入计算，单位利润按成交量计算。未分摊公共费用及企业纳税调整。缺少依据或分母为零时显示
          —。
        </p>
      </details>
      <details className="pnl-audit">
        <summary>
          {data.ads_allowed
            ? data.complete
              ? uncardedCount > 0
                ? "未建卡广告费仅计全店"
                : "广告归属已核对"
              : "广告覆盖或商品归属不完整"
            : "缺少广告读取权限"}{" "}
          · 查看月度账单差异
        </summary>
        {data.missing.length > 0 && (
          <p>缺少财务快照 · {data.missing.join("、")}</p>
        )}
        {data.months.map((m) => (
          <article key={m.account + m.month}>
            <b>
              {m.month} · {m.account}
            </b>
            <p>
              订单已核实 {m.verified} / {m.orders} · 缺佣金或物流拆分{" "}
              {m.fee_missing} 单 · 缺扣税明细 {m.tax_missing} 单 · 退货成本待定{" "}
              {m.recovery_pending !== undefined &&
                m.recovery_pending + " 单 · "}
              {money(m.exposure)}
            </p>
            {!!m.release_pending && (
              <p>
                仍有 {m.release_pending} 单待释放，相关净流水{" "}
                {money(m.pending_cash ?? null)} 计入全店测算，未计入已核实贡献。
              </p>
            )}
            <p>
              已采刊登消耗 {money(m.natural.items)} · 逐日一致 {m.natural.aligned} /{" "}
              {m.natural.days} 天 · 未归属 {money(m.unmatched)} · 未绑定活动另列{" "}
              {money(m.excluded)}
            </p>
            {m.uncarded.length > 0 && (
              <details>
                <summary>
                  商品库尚未建卡 · {m.uncarded.length} 条 ·{" "}
                  {sum(m.uncarded.map((a) => a.amount))} CLP
                </summary>
                {m.uncarded.map((a) => (
                  <p key={a.item}>
                    {a.item} · {money(a.amount)} CLP
                  </p>
                ))}
              </details>
            )}
            {m.natural.gaps.length > 0 && (
              <details>
                <summary>查看刊登与活动差额</summary>
                {m.natural.gaps.map((g) => (
                  <p key={g.day}>
                    {g.day} · {money(g.difference)}
                  </p>
                ))}
              </details>
            )}
            {m.low !== null && (
              <p>
                全店订单净入账 {money(m.cash)} − 已确认成本 {money(m.cost)} −
                按活动合计估算的含税广告费，计入退货成本区间后，预计贡献{" "}
                {money(m.low)} 至 {money(m.high)}。
              </p>
            )}
            <AdBill month={m} />
            <p>平台票据净 IVA {money(m.invoice_iva)}，未重复扣入订单。</p>
          </article>
        ))}
      </details>
      <div className="pnl-tools">
        <input
          type="search"
          aria-label="查找商品、订单或广告刊登"
          placeholder="商品、订单或广告刊登"
          value={q}
          onChange={(e) => search(e.target.value)}
        />
        <select
          aria-label="商品利润排序"
          value={sort}
          onChange={(e) => {
            order(e.target.value as Metric);
            direction(false);
          }}
        >
          {columns.map(([k, title]) => (
            <option key={k} value={k}>
              {title}排序
            </option>
          ))}
          <option value="ads">广告费排序</option>
        </select>
        <button type="button" onClick={() => direction(!ascending)}>
          {ascending ? "从低到高 ↑" : "从高到低 ↓"}
        </button>
      </div>
      <div className="pnl-scroll">
        <table>
          <thead>
            <tr>
              <th>商品</th>
              {columns.map(([k, title]) => (
                <th
                  key={k}
                  aria-sort={
                    sort === k
                      ? ascending
                        ? "ascending"
                        : "descending"
                      : "none"
                  }
                >
                  <button
                    type="button"
                    onClick={() => {
                      direction(sort === k ? !ascending : false);
                      order(k);
                    }}
                  >
                    {title}
                    {sort === k ? (ascending ? " ↑" : " ↓") : ""}
                  </button>
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.map((x) => {
              const key = x.product || "未归属或多商品订单";
              const show = expanded === key;
              return (
                <Fragment key={key}>
                  <tr className={show ? "pnl-selected" : ""}>
                    <td>
                      <button
                        aria-expanded={show}
                        onClick={() => expand(show ? null : key)}
                      >
                        {photo(x.product)}
                        <span>{key}</span>
                        <span aria-hidden>{show ? "−" : "+"}</span>
                      </button>
                    </td>
                    {columns.map(([k, title]) => {
                      const v = metric(x, k);
                      const profit = [
                        "operating",
                        "margin",
                        "average",
                      ].includes(k);
                      return (
                        <td
                          data-metric={title}
                          key={k}
                          className={
                            profit && v !== null
                              ? v < 0
                                ? "pnl-loss"
                                : "pnl-gain"
                              : ""
                          }
                        >
                          {k === "operating" && v === null
                            ? !x.product
                              ? "待归属"
                              : x.pending
                                ? "待核对"
                                : "广告待核对"
                            : k === "margin"
                              ? percent(v)
                              : money(v)}
                        </td>
                      );
                    })}
                  </tr>
                  {show && (
                    <tr>
                      <td colSpan={7}>
                        <Breakdown key={key} x={x} open={open} />
                      </td>
                    </tr>
                  )}
                </Fragment>
              );
            })}
          </tbody>
        </table>
      </div>
      {!rows.length && <p>没有匹配记录</p>}
    </section>
  );
}
function Breakdown({ x, open }: { x: Product; open: Open }) {
  const [refundsOnly, filterRefunds] = useState(false);
  const refunded = x.orders.filter(
    (o) => o.refunds !== null && Number(o.refunds) > 0,
  );
  const shown = refundsOnly ? refunded : x.orders;
  return (
    <div className="pnl-break">
      <ExpenseMix x={x} />
      <p>
        销售额 {money(x.gross)} − 退款 {money(x.refunds)} = 总收入{" "}
        {money(x.income)} · 订单净入账 {money(x.cash)} · 已核实 {x.verified} /{" "}
        {x.orders.length} 单
      </p>
      <p>
        广告消耗 {money(x.ads)} · 含 IVA 估算 {money(x.modeled_ads)}
        。广告税额已单列，流水扣税不含该估算。
      </p>
      <p>
        售后相关费用未单独拆分。退款已冲减收入，退货运费等可能包含在平台扣费中，不重复计费。
      </p>
      {refunded.length > 0 && (
        <div className="pnl-refunds">
          <button
            type="button"
            aria-pressed={refundsOnly}
            onClick={() => filterRefunds(!refundsOnly)}
          >
            {refundsOnly ? "查看全部订单" : "只看退款订单"} · {refunded.length}{" "}
            单
          </button>
          <span>
            已知退款 {sum(refunded.map((o) => o.refunds))} · 这些订单的净物流费{" "}
            {sum(refunded.map((o) => o.shipping))}（已在物流中核算）
          </span>
        </div>
      )}
      {x.orders.length > 0 && (
        <div className="pnl-orders">
          <table>
            <thead>
              <tr>
                {[
                  "下单月 / 订单",
                  "成交量",
                  "费用来源",
                  "销售",
                  "退款",
                  "佣金",
                  "物流",
                  "扣税",
                  "净入账",
                  "成本",
                ].map((t) => (
                  <th key={t}>{t}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {shown.map((o) => (
                <tr key={o.account + o.id}>
                  <td>
                    <button
                      onClick={() =>
                        open({ account_key: o.account, order_id: o.id })
                      }
                    >
                      {o.month} · {o.id}
                      {!o.verified &&
                        (o.recovery_pending
                          ? " · 退货成本待定"
                          : o.release_pending
                            ? " · 待释放"
                            : " · 待核对")}
                    </button>
                  </td>
                  <td>{money(o.sold_units ?? null)}</td>
                  <td>
                    {o.fee_source === "pack"
                      ? "合单核对"
                      : o.fee_source === "bill"
                        ? "账单参考"
                        : "资金流水"}
                  </td>
                  {[
                    o.gross,
                    o.refunds,
                    o.commission,
                    o.shipping,
                    o.tax,
                    o.cash,
                    o.cost,
                  ].map((v, i) => (
                    <td key={i}>{money(v)}</td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {x.spend.length > 0 && (
        <details>
          <summary>
            按刊登查看每日广告费 ·{" "}
            {new Set(x.spend.map((a) => a.account + a.item)).size} 条刊登
          </summary>
          <table>
            <thead>
              <tr>
                <th>投放日</th>
                <th>店铺</th>
                <th>刊登</th>
                <th>消耗</th>
              </tr>
            </thead>
            <tbody>
              {x.spend.map((a) => (
                <tr key={a.account + a.item + a.day}>
                  <td>{a.day}</td>
                  <td>{a.account}</td>
                  <td>
                    {a.item}
                    {a.reviewed && " · 人工确认"}
                  </td>
                  <td>{money(a.amount)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </details>
      )}
    </div>
  );
}

function ExpenseMix({ x }: { x: Product }) {
  const taxAd =
    x.modeled_ads !== null && x.ads !== null
      ? Number(x.modeled_ads) - Number(x.ads)
      : null;
  const parts = [
    ["商品成本", x.cost, "#196b60"],
    ["平台佣金", x.commission, "#426bb1"],
    ["物流", x.shipping, "#cb8237"],
    ["广告（未税）", x.ads, "#7556a8"],
    ["流水扣税", x.tax, "#ad5263"],
    ["广告 IVA（估算）", taxAd, "#bd749b"],
    ["融资费", x.financing, "#608b43"],
    ["其他收支差额", x.adjustment, "#697987"],
  ] as const;
  const rows = parts
    .map(([name, value, color]) => ({
      name,
      value: value === null ? null : Number(value),
      color,
    }))
    .sort((a, b) => (b.value ?? -Infinity) - (a.value ?? -Infinity));
  const total = Number(x.expense);
  const chart =
    total > 0 &&
    rows.every((r) => r.value !== null && r.value >= 0) &&
    Math.abs(total - rows.reduce((s, r) => s + Number(r.value), 0)) < 0.005;
  let end = 0;
  const segments = chart
    ? rows
        .map((r) => {
          const start = end;
          end += (Number(r.value) / total) * 100;
          return r.color + " " + start + "% " + end + "%";
        })
        .join(",")
    : "";
  return (
    <section className="expense-mix" aria-label="支出构成">
      <div
        className="expense-total"
        style={
          chart ? { background: "conic-gradient(" + segments + ")" } : undefined
        }
      >
        <div>
          总支出<strong>{money(x.expense)}</strong>
        </div>
      </div>
      <div>
        <table>
          <thead>
            <tr>
              {["支出项目", "金额", "占总支出", "占总收入", "每销售单位"].map(
                (h) => (
                  <th key={h}>{h}</th>
                ),
              )}
            </tr>
          </thead>
          <tbody>
            {rows.map((r) => (
              <tr key={r.name}>
                <td>
                  <i style={{ background: r.color }} />
                  {r.name}
                </td>
                <td>{money(r.value)}</td>
                <td data-metric="占总支出">
                  {percent(ratio(r.value, x.expense))}
                </td>
                <td data-metric="占总收入">
                  {percent(ratio(r.value, x.income))}
                </td>
                <td data-metric="每单位">
                  {money(ratio(r.value, x.sold_units))}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
        {!chart && (
          <p>费用未拆齐、存在冲销或总支出非正时，仅展示可核对的金额和占比。</p>
        )}
      </div>
    </section>
  );
}

export function AdBill({month: m}: {month: Pick<Report["months"][number],
  "bill" | "start" | "end" | "billed" | "modeled" | "model_delta" | "billing_gaps" | "recovered" | "natural">}) {
  const days = m.natural.campaign_days;
  const gaps = m.billing_gaps ?? [];
  const covered = days !== undefined && days === m.natural.days;
  return <section className="pnl-ad-bill" aria-label="广告支出核对">
    <div>
      <span>账期广告费</span>
      <strong>{m.billed === null ? (m.bill ? "缺少广告账单金额" : "无独立账单记录") : money(m.billed) + " CLP"}</strong>
      {m.start && m.end && <small>{m.start} 至 {m.end}</small>}
    </div>
    <div>
      <span>自然月广告消耗 · 未税</span>
      <strong>{m.natural.campaigns === null || days === 0 ? "无逐日记录" :
        (covered ? "" : "已采部分 ") + money(m.natural.campaigns) + " CLP"}</strong>
      {days !== undefined && <small>已采 {days} / {m.natural.days} 天{!covered && "，缺失日期不计为零"}</small>}
    </div>
    {Number(m.recovered) > 0 && <p>已计入经账单核对的未分组消耗 {money(m.recovered ?? null)}（未税）</p>}
    {m.billed !== null && m.modeled !== null && m.model_delta !== null ? (
      <details open={Number(m.model_delta) !== 0 || gaps.length > 0}>
        <summary>账单与含税试算相差 {money(m.model_delta)} CLP{gaps.length > 0 && " · " + gaps.length + " 天明细有差异"}</summary>
        <p>账单 {money(m.billed)} − 试算 {money(m.modeled)} = {money(m.model_delta)} CLP</p>
        {gaps.map(g => {
          const day = new Date(g.day + "T00:00:00Z");
          day.setUTCDate(day.getUTCDate() - 1);
          return <p key={g.day}>{Number.isFinite(day.getTime()) && day.toISOString().slice(0,10) + " 投放 → "}{g.day} 计费 · 差额 {money(g.difference)} CLP</p>;
        })}
        <p>试算按前一天各活动消耗乘 1.19 后逐项取整。账期支出以账单为准，差额不另扣、不分摊到商品。</p>
      </details>
    ) : m.billed !== null ? <p>逐日依据不足，未计算账单差额。</p> : <p>无法核对账期，未将广告费认定为零。</p>}
  </section>;
}
