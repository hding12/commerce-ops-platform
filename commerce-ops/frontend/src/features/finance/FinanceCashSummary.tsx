import type { Overview } from "./financeTypes";

const money = (value: string) => new Intl.NumberFormat("es-CL", { style: "currency", currency: "CLP", currencyDisplay: "code", maximumFractionDigits: 2 }).format(Number(value));

export function FinanceCashSummary({ cash }: { cash: NonNullable<Overview["cash"]> }) {
  const coverage = cash.cost_coverage;
  const contributed = cash.contribution_orders ?? 0;
  const partialContribution = contributed > 0 && cash.known_contribution !== undefined;
  const blockers = cash.operating_surplus_blockers ?? ["common_expenses_unreconciled"];
  const profitPending = blockers.includes("cash_incomplete") ? "待资金与公共费用核对"
    : blockers.includes("cost_incomplete") ? "待成本与公共费用核对" : "待公共费用核对";
  return <section className="card" aria-label="订单到账核对">
    <h2>订单到账核对</h2>
    <p>所选期间下单的全部订单，含跨月入账及待释放流水。这里按流水核对，不代表当月店铺可提现余额。</p>
    <p>{cash.matched_orders} 单已关联流水 · 截至 {cash.as_of ? new Date(cash.as_of).toLocaleString("zh-CN", { timeZone: "America/Santiago" }) : "待核对"}（智利时间）</p>
    {!cash.complete && <p role="status">资金报表或订单关联尚未全部核对，以下仅显示已确认部分。</p>}
    <div className="finance-metrics finance-cash-metrics">
      <div><span>净入账</span><strong>{cash.net !== null ? money(cash.net) : "待核对流水"}</strong></div>
      <div><span>商品成本{cash.goods_cost === null ? "（已确认）" : ""}</span><strong>{money(cash.goods_cost ?? cash.known_goods_cost)}</strong>
        {coverage && <small>{coverage.known} / {coverage.total} 单成本完整</small>}
      </div>
      <div><span>订单贡献{cash.contribution === null && partialContribution ? "（已确认）" : ""}</span><strong>{cash.contribution !== null ? money(cash.contribution) : partialContribution ? money(cash.known_contribution!) : "待核对成本与流水"}</strong>
        {cash.contribution === null && partialContribution && <small>仅 {contributed} 单，不是全部订单盈余</small>}
      </div>
      <div><span>经营盈余</span><strong>{cash.operating_surplus != null ? money(cash.operating_surplus) : "待核对"}</strong>{cash.operating_surplus == null && <small>{profitPending}</small>}</div>
    </div>
    {coverage && coverage.known < coverage.total && <details className="finance-cost-gaps">
      <summary>还有 {coverage.total - coverage.known} 单成本待核对</summary>
      <ul>
        {coverage.unlinked > 0 && <li>{coverage.unlinked} 单需关联内部 SKU</li>}
        {coverage.missing > 0 && <li>{coverage.missing} 单需补充有效的历史成本</li>}
        {coverage.return_pending > 0 && <li>{coverage.return_pending} 单需核对退款商品是否回收</li>}
      </ul>
      {coverage.return_pending > 0 && cash.return_original_goods_cost !== undefined && <p>退款订单已有原始成本 {money(cash.return_original_goods_cost)}；可冲回成本尚未确认，未计入上方已确认净成本。</p>}
      {cash.known_original_goods_cost !== undefined && <p>含退款订单，已找到的原始商品成本合计 {money(cash.known_original_goods_cost)}。</p>}
    </details>}
    <details><summary>到账与扣款明细</summary><p>入账 {cash.credits === null ? "待核对" : money(cash.credits)} − 后续扣款 {cash.debits === null ? "待核对" : money(cash.debits)} = 净入账 {cash.net === null ? "待核对" : money(cash.net)}</p></details>
    <p className="finance-foot">订单贡献 = 已核对净入账 − 同一批订单的商品净成本。佣金、运费等已扣费用不重复扣除；公共费用尚未归属，经营盈余待核对。</p>
  </section>;
}
