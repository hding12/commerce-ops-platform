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
const pct = (r: Product) =>
  r.operating !== null &&
  r.gross !== null &&
  r.refunds !== null &&
  Number(r.gross) > Number(r.refunds)
    ? (
        (100 * Number(r.operating)) /
        (Number(r.gross) - Number(r.refunds))
      ).toFixed(1) + "%"
    : "—";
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
  const [sort, order] = useState<"operating" | "ads" | "cash" | "contribution">(
    "operating",
  );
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
    .sort(
      (a, b) =>
        Number(b[sort] ?? -Infinity) - Number(a[sort] ?? -Infinity) ||
        Number(b.contribution) - Number(a.contribution),
    );
  const pending = list.reduce((n, x) => n + x.pending, 0);
  const comparable = list.filter((x) => x.operating !== null);
  return (
    <section className="product-pnl">
      <div className="pnl-head">
        <div>
          已核实商品 · 预估广告后贡献
          <strong>{sum(comparable.map((x) => x.operating))}</strong>
          {comparable.length} / {list.filter((x) => x.product).length} 个商品 ·
          未计公共费用
        </div>
        <div>
          订单净入账<strong>{sum(list.map((x) => x.cash))}</strong>
          {pending} 单贡献待核对
        </div>
        <div>
          刊登广告消耗（未税）
          <strong>{sum(data.months.map((m) => m.natural.items))}</strong>
          {uncardedCount > 0 ? (
            <>
              含 {uncardedCount} 条未建卡刊登 ·{" "}
              {sum(uncarded.map((a) => a.amount))}
            </>
          ) : data.complete ? (
            "逐日核对一致"
          ) : (
            "仅已采集部分"
          )}
        </div>
      </div>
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
              自然月刊登消耗 {money(m.natural.items)} · 广告活动{" "}
              {money(m.natural.campaigns)} · 逐日一致 {m.natural.aligned} /{" "}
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
            {m.bill ? (
              <>
                <p>
                  账期 {m.start} 至 {m.end} · 账单广告费 {money(m.billed)}
                  {m.modeled !== null && (
                    <>
                      {" "}
                      · 含税试算 {money(m.modeled)} · 余差{" "}
                      {money(m.model_delta)}
                    </>
                  )}
                </p>
                {Number(m.recovered) > 0 && (
                  <p>
                    已计入经账单核对的未分组消耗 {money(m.recovered ?? null)}
                    （未税）
                  </p>
                )}
                {m.modeled !== null ? (
                  <details>
                    <summary>
                      {m.billing_gaps?.length
                        ? m.billing_gaps.length + " 天明细有差异"
                        : "查看试算口径"}
                    </summary>
                    {m.billing_gaps?.map((g) => (
                      <p key={g.day}>
                        {g.day} · 账单减试算 {money(g.difference)} CLP
                      </p>
                    ))}
                    <p>
                      以每个活动前一天的消耗乘
                      1.19，逐项取整数后合计。仅用于核对，不向商品分摊差额。
                    </p>
                  </details>
                ) : (
                  <p>缺少完整的逐日投放或账单明细，无法试算。</p>
                )}
              </>
            ) : (
              <p>未取得平台账期</p>
            )}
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
          onChange={(e) => order(e.target.value as typeof sort)}
        >
          <option value="operating">广告后贡献优先</option>
          <option value="contribution">已核实贡献优先</option>
          <option value="ads">广告费从高到低</option>
          <option value="cash">净入账从高到低</option>
        </select>
      </div>
      <p>
        净入账已反映退款和渠道扣费。再减采购成本和自然月广告消耗 × 1.19（含 IVA
        估算），得到预估贡献。未计公共费用和企业纳税调整。
      </p>
      <div className="pnl-scroll">
        <table>
          <thead>
            <tr>
              {[
                "商品",
                "预估贡献",
                "贡献率",
                "已核实 / 订单",
                "净入账",
                "采购成本",
                "已核实贡献",
                "广告消耗（未税）",
              ].map((t) => (
                <th key={t}>{t}</th>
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
                    <td
                      className={
                        Number(x.operating) < 0 ? "pnl-loss" : "pnl-gain"
                      }
                    >
                      {x.operating !== null
                        ? money(x.operating)
                        : !x.product
                          ? "待归属"
                          : x.pending
                            ? "待核对"
                            : "广告待核对"}
                    </td>
                    <td>{pct(x)}</td>
                    <td>
                      {x.verified} / {x.orders.length}
                    </td>
                    <td>{money(x.cash)}</td>
                    <td>{money(x.cost)}</td>
                    <td>{money(x.contribution)}</td>
                    <td>{money(x.ads)}</td>
                  </tr>
                  {show && (
                    <tr>
                      <td colSpan={8}>
                        <Breakdown x={x} open={open} />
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
  return (
    <div className="pnl-break">
      <p>
        广告消耗 {money(x.ads)} · 含 IVA 估算 {money(x.modeled_ads)} ·
        未按销量分摊
      </p>
      <p>
        销售 {money(x.gross)} · 退款 {money(x.refunds)} · 佣金{" "}
        {money(x.commission)} · 物流 {money(x.shipping)} · 流水扣税{" "}
        {money(x.tax)} · 融资费 {money(x.financing)} · 其他差额{" "}
        {money(x.adjustment)}
      </p>
      <p>
        —
        表示缺少明细。合单核对使用逐单扣费减佣金，仅在合计与物流账单相符时列出运费。
      </p>
      {x.orders.length > 0 && (
        <table>
          <thead>
            <tr>
              {[
                "下单月 / 订单",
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
            {x.orders.map((o) => (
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
