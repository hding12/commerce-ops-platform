import { useState } from "react";
import { Modal } from "../../shared/ui/Modal";
import { adsStatusText, formatMetric, metricDefinitions, metricValue, supportedMetric } from "./adsAnalyticsModel";
import type { AnalyticsEntity, MetricKey } from "./adsAnalyticsModel";

const comparisonMetrics: MetricKey[] = ["spend", "revenue", "roas", "clicks", "cpc", "impressions", "units", "ctr", "cvr", "share", "topShare"];

export function AdsObjectComparison({ rows, valid, context, currency, onClose, onExport, onCopyLink }: {
  rows: AnalyticsEntity[]; valid: boolean; context: string; currency: string; onClose: () => void;
  onExport: (format: "csv" | "json") => Promise<void>; onCopyLink: () => Promise<void>;
}) {
  const [busy, setBusy] = useState(false);
  const [feedback, setFeedback] = useState("");
  const run = async (action: () => Promise<void>, success: string) => {
    if (busy) return;
    setBusy(true); setFeedback("");
    try { await action(); setFeedback(success); }
    catch (cause) { setFeedback(cause instanceof Error ? cause.message : "操作未完成，请重试。"); }
    finally { setBusy(false); }
  };
  return <Modal className="ads-dialog ads-comparison-dialog" label="对象比较" onClose={onClose}>
    <header><h2>对象比较</h2><button type="button" className="ads-icon-button" aria-label="关闭比较" onClick={onClose}>×</button></header>
    <p className="ads-subtle">{context}</p>
    {valid ? <div className="ads-table-scroll" role="region" aria-label="对象指标比较表" tabIndex={0}><table className="ads-comparison-table"><thead><tr><th scope="col">指标</th>{rows.map((row) => <th scope="col" key={row.key}><strong>{row.name || row.id || "未知对象"}</strong><small>{row.id}</small></th>)}</tr></thead>
      <tbody><tr><th scope="row">状态</th>{rows.map((row) => <td key={row.key}>{adsStatusText(row.status)}</td>)}</tr>{comparisonMetrics.map((key) => <tr key={key}><th scope="row"><span title={metricDefinitions[key].description}>{metricDefinitions[key].label}</span></th>{rows.map((row) => <td key={row.key}>{supportedMetric(key, row.level) ? formatMetric(metricValue(row.metrics, key), key, currency) : <span title="该对象层级不支持此指标">不支持</span>}</td>)}</tr>)}</tbody></table></div>
      : <p role="alert">所选对象已不可用或不在同一层级。请返回列表清除后重新选择。</p>}
    <p className="ads-subtle">按已采集数据比较；缺失不当作零，ROAS不代表利润。</p>
    {feedback && <p role="status">{feedback}</p>}
    <footer><button type="button" className="ads-button" disabled={!valid || busy} onClick={() => void run(onCopyLink, "比较链接已复制。")}>复制比较链接</button><button type="button" className="ads-button" disabled={!valid || busy} onClick={() => void run(() => onExport("csv"), "比较 CSV 已下载，仅包含所选对象。")}>比较 CSV</button><button type="button" className="ads-button" disabled={!valid || busy} onClick={() => void run(() => onExport("json"), "比较 JSON 已下载，仅包含所选对象。")}>比较 JSON</button></footer>
  </Modal>;
}
