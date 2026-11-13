import { useEffect, useState } from "react";
import { Modal } from "../../shared/ui/Modal";
import { costReferenceValues, fetchAdsCostReference } from "./adsCostReferenceApi";
import type { AdsCostEstimate } from "./adsCostReferenceApi";
import { formatMetric } from "./adsAnalyticsModel";

type Props = { accountKey: string; itemId: string; itemName: string; onClose: () => void };
const money = (value: number | null | undefined) => formatMetric(value ?? null, "spend", "CLP");
const reasons: Record<string, string> = { rules_changed: "费用规则已变更", source_changed: "商品或成本资料已变更", quote_expired: "报价已超过24小时", quote_time_unknown: "报价时间未知" };
const observedTime = (value: string) => {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "保存时间未知" : date.toLocaleString("zh-CN", { timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" });
};

export function AdsCostReference(props: Props) {
  return <CostReferenceSession key={`${props.accountKey}:${props.itemId}`} {...props} />;
}

function CostReferenceSession({ accountKey, itemId, itemName, onClose }: Props) {
  const [attempt, setAttempt] = useState(0);
  const [rows, setRows] = useState<AdsCostEstimate[] | null>(null);
  const [error, setError] = useState("");
  useEffect(() => {
    const controller = new AbortController();
    void fetchAdsCostReference(accountKey, itemId, controller.signal).then((value) => {
      if (!controller.signal.aborted) setRows(value);
    }).catch(() => {
      if (!controller.signal.aborted) setError("成本暂时无法读取，请检查连接和账号权限后重试。");
    });
    return () => controller.abort();
  }, [accountKey, itemId, attempt]);
  return <Modal className="ads-dialog ads-cost-dialog" label="成本参考" onClose={onClose}>
    <header><h2>成本参考</h2><button type="button" className="ads-icon-button" aria-label="关闭成本参考" onClick={onClose}>×</button></header>
    <p className="ads-cost-identity">{itemName} · {itemId}</p>
    <p className="ads-subtle">最近保存的成本预估，不是所选广告区间的历史利润。各变体、日常价与活动价分别查看。</p>
    {error ? <div role="alert"><p>{error}</p><button type="button" className="ads-button" onClick={() => { setError(""); setAttempt((value) => value + 1); }}>重试读取成本</button></div>
      : rows === null ? <p role="status">正在读取已保存成本…</p>
      : rows.length === 0 ? <p>尚未保存此商品的成本预估。</p>
      : rows.map((row) => {
        const values = costReferenceValues(row);
        const stale = row.staleness.status !== "fresh";
        const scenario = row.scenario === "regular" ? "日常价" : row.scenario === "promotion" ? "活动价" : "其他场景";
        return <section className="ads-cost-estimate" key={`${row.calculation_id}:${row.subject.variation_id ?? "item"}:${row.scenario}`}>
          <h3>{row.subject.variation_id ? `变体 ${row.subject.variation_id}` : "商品级预估"} · {scenario}</h3>
          <p className="ads-subtle">{observedTime(row.calculated_at)}（北京时间）{stale && " · 需重新核算"}</p>
          {stale && <p role="status">{(row.staleness.reasons || []).map((reason) => reasons[reason] || "预估依据待核对").join("；") || "预估状态待核对"}</p>}
          <dl className="ads-cost-values">
            <div><dt>保存时售价</dt><dd>{money(row.price_clp)}</dd></div>
            <div><dt>{values.total === null ? "已知成本小计" : "预估总成本"}</dt><dd>{money(values.total ?? row.totals.known_subtotal_clp)}</dd></div>
            <div><dt>扣广告前毛利（预估）</dt><dd>{money(values.gross)}</dd></div>
            <div><dt>保本 ROAS（预估）</dt><dd>{values.breakEven === null ? values.reason : formatMetric(values.breakEven, "roas")}</dd></div>
          </dl>
          <details><summary>查看计算依据</summary><p>保本 ROAS = 保存时售价 ÷（保存时售价 − 预估总成本）。仅在售价与费用条件相同、成本齐全且预估未过期时供参考；不据此判断历史盈利。</p><dl className="ads-cost-values"><div><dt>采购成本</dt><dd>{money(row.cost?.total_clp)}</dd></div><div><dt>平台费用</dt><dd>{money(row.fees?.listing.amount)}</dd></div><div><dt>卖家物流费用</dt><dd>{money(row.fees?.shipping.amount)}</dd></div>{row.custom_fees?.map((fee, index) => <div key={index}><dt>{fee.label}</dt><dd>{money(fee.amount_clp)}</dd></div>)}<div><dt>规则版本</dt><dd>{row.rule_revision}</dd></div></dl><p className="ads-subtle">预估编号：{row.calculation_id}</p></details>
        </section>;
      })}
    <footer><button type="button" className="ads-button" onClick={onClose}>返回广告分析</button></footer>
  </Modal>;
}
