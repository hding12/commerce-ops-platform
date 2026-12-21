import { releaseLabels } from "./financeTypes";
import type { OrderDetail } from "./financeTypes";
import { Link } from "react-router-dom";

const formatMoney = (value: string | null) =>
  value === null
    ? "未知"
    : new Intl.NumberFormat("es-CL", {
        style: "currency",
        currency: "CLP",
        currencyDisplay: "code",
        maximumFractionDigits: 2,
      }).format(Number(value));

export function FinanceOrderDetail({
  detail,
  onClose,
}: {
  detail: OrderDetail;
  onClose: () => void;
}) {
  return (
    <article className="finance-detail" aria-label="订单完整账目">
      <button type="button" onClick={onClose}>
        关闭
      </button>
      <h3>{detail.order_id} · 单笔账</h3>
      <p>
        {detail.occurred_at
          ? new Date(detail.occurred_at).toLocaleDateString("sv-SE", {
              timeZone: "America/Santiago",
            })
          : "日期未知"}{" "}
        ·{" "}
        {(
          {
            paid: "已支付",
            cancelled: "已取消",
            refunded: "已退款",
            payment_required: "待付款",
            payment_in_process: "付款处理中",
          } as Record<string, string>
        )[detail.status] ?? "状态待核对"}
      </p>
      <p>资金状态：{releaseLabels[detail.release?.status ?? "unknown"]}</p>
      {detail.cash && (
        <section aria-label="订单到账流水">
          <h4>{detail.cash.group ? "订单结算拆分" : "到账流水"}</h4>
          {detail.cash.group && (
            <p>
              已核对合并到账：共 {detail.cash.group.order_count} 单，净入账{" "}
              {formatMoney(detail.cash.group.net)}。下表为本订单的结算明细。
            </p>
          )}
          <table>
            <thead>
              <tr>
                <th>时间</th>
                <th>类型</th>
                <th>入账</th>
                <th>扣款</th>
              </tr>
            </thead>
            <tbody>
              {detail.cash.movements.map((m, i) => (
                <tr key={`${m.payment_id}:${i}`}>
                  <td>
                    {new Date(m.date).toLocaleString("zh-CN", {
                      timeZone: "America/Santiago",
                    })}
                  </td>
                  <td>{m.description}</td>
                  <td>{formatMoney(m.credit)}</td>
                  <td>{formatMoney(m.debit)}</td>
                </tr>
              ))}
            </tbody>
          </table>
          <p className="finance-foot">
            智利时间 · 以下账单费用供对照，已从到账金额扣除的费用不重复计入。
          </p>
        </section>
      )}
      <div className="finance-detail-columns">
        <section>
          <h4>收入</h4>
          {detail.income.map((row) => (
            <p className="finance-detail-row" key={row.key}>
              <span>{row.label}</span>
              <strong>{formatMoney(row.amount)}</strong>
            </p>
          ))}
        </section>
        <section>
          <h4>支出</h4>
          {detail.expenses.map((row) => (
            <p className="finance-detail-row" key={row.key}>
              <span>{row.label}</span>
              <strong>{formatMoney(row.amount)}</strong>
            </p>
          ))}
        </section>
      </div>
      <h4>商品成本</h4>
      {detail.items.map((item, index) => (
        <p
          className="finance-detail-row"
          key={`${item.product_key ?? "product"}-${index}`}
        >
          <span>
            {item.product_key ? (
              <Link to={`/products/${encodeURIComponent(item.product_key)}`}>
                {item.title}
              </Link>
            ) : (
              item.title
            )}{" "}
            · {item.internal_sku ?? "需关联内部 SKU"} ·{" "}
            {item.units_per_sale === 1
              ? `${item.quantity} 件`
              : `${item.quantity} 套 × ${item.units_per_sale ?? "待确认"} 件/套`}
          </span>
          <strong>
            {item.cost_state === "return_pending"
              ? `原始成本 ${item.original_cost_amount != null ? formatMoney(item.original_cost_amount) : "待补充"}`
              : item.cost_amount !== null
                ? formatMoney(item.cost_amount)
                : item.internal_sku
                  ? "需补历史成本"
                  : "需关联 SKU"}
          </strong>
        </p>
      ))}
      {detail.cost_breakdown?.recovery_pending && (
        <section aria-label="退款商品成本核对">
          <p className="finance-detail-row">
            <span>
              原始商品成本
              {detail.cost_breakdown.original_cost === null
                ? "（已确认部分）"
                : ""}
            </span>
            <strong>
              {formatMoney(
                detail.cost_breakdown.original_cost ??
                  detail.cost_breakdown.known_original_cost,
              )}
            </strong>
          </p>
          <p className="finance-detail-row">
            <span>回收可冲回成本</span>
            <strong>待确认</strong>
          </p>
          <p className="finance-foot">
            退款不代表商品已经回收；确认回收情况后，才能确定商品净成本和订单贡献。
          </p>
        </section>
      )}
      <p className="finance-detail-row">
        <span>订单贡献</span>
        <strong>
          {detail.contribution === null
            ? "待核对成本与流水"
            : formatMoney(detail.contribution)}
        </strong>
      </p>
      <p className="finance-foot">订单贡献未分摊店铺广告等公共费用。</p>
      <details>
        <summary>来源证据</summary>
        {detail.evidence.map((item, index) => (
          <p key={`${item.reference}-${index}`}>
            {item.label} · {item.reference} · {formatMoney(item.amount)}
          </p>
        ))}
      </details>
      {detail.issues.length > 0 && (
        <ul>
          {detail.issues.map((issue) => (
            <li key={issue.code}>{issue.message}</li>
          ))}
        </ul>
      )}
    </article>
  );
}
