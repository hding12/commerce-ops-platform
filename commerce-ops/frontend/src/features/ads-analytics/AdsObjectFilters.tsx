import { useState } from "react";
import { Modal } from "../../shared/ui/Modal";
import type { ObjectFilters } from "./adsAnalyticsModel";

export function AdsObjectFilters({ value, onApply, onClose }: {
  value: ObjectFilters; onApply: (next: ObjectFilters) => void; onClose: () => void;
}) {
  const [status, setStatus] = useState(value.statusFilter);
  const [performance, setPerformance] = useState(value.performanceFilter);
  const [threshold, setThreshold] = useState(String(value.roasBelow));
  const [error, setError] = useState("");
  return <Modal label="筛选广告对象" className="ads-dialog" onClose={onClose}>
    <header><h2>筛选广告对象</h2><button type="button" className="ads-icon-button" aria-label="关闭筛选" onClick={onClose}>×</button></header>
    <form className="ads-object-filter-form" noValidate onSubmit={(event) => {
      event.preventDefault();
      const number = Number(threshold);
      if (performance === "roas_below" && (!threshold.trim() || !Number.isFinite(number) || number <= 0 || number > 1_000_000)) {
        setError("ROAS阈值须大于0，且不超过1,000,000。"); return;
      }
      onApply({ statusFilter: status, performanceFilter: performance, roasBelow: performance === "roas_below" ? number : value.roasBelow });
    }}>
      <label>投放状态<select value={status} onChange={(event) => setStatus(event.target.value as ObjectFilters["statusFilter"])}><option value="all">全部状态</option><option value="active">投放中</option><option value="paused">已暂停</option></select></label>
      <label>表现<select value={performance} onChange={(event) => { setPerformance(event.target.value as ObjectFilters["performanceFilter"]); setError(""); }}><option value="all">全部表现</option><option value="spend_no_revenue">有花费，广告销售额为零</option><option value="roas_below">ROAS低于指定值</option></select></label>
      {performance === "roas_below" && <label>ROAS低于<input type="number" min="0" max="1000000" step="any" value={threshold} aria-invalid={Boolean(error)} aria-describedby={error ? "ads-filter-error" : undefined} onChange={(event) => { setThreshold(event.target.value); setError(""); }} /></label>}
      {error && <p id="ads-filter-error" className="ads-sync-failure" role="alert">{error}</p>}
      <p className="ads-subtle">按已采集数据筛选对象及当前分析导出。缺失值不当作零；KPI与趋势仍表示完整分析范围。</p>
      <footer><button type="button" className="ads-button" onClick={onClose}>取消</button><button type="submit" className="ads-button ads-button-primary">应用筛选</button></footer>
    </form>
  </Modal>;
}
