import { useState } from "react";
import { Modal } from "../../shared/ui/Modal";
import { addDays, validDate } from "./adsAnalyticsModel";

export function AdsDateRange({ from, to, latest, onApply, onClose }: {
  from: string; to: string; latest: string;
  onApply: (from: string, to: string) => void; onClose: () => void;
}) {
  const [error, setError] = useState("");
  return <Modal className="ads-dialog ads-date-dialog" label="统计日期范围" onClose={onClose}>
    <form noValidate onSubmit={(event) => {
      event.preventDefault();
      const values = new FormData(event.currentTarget);
      const first = String(values.get("date_from") ?? "");
      const last = String(values.get("date_to") ?? "");
      if (!validDate(first) || !validDate(last)) { setError("请填写完整日期。"); return; }
      if (first > last) { setError("开始日期不能晚于结束日期。"); return; }
      if (last > latest) { setError("请选择截至昨日的完整站点日期。"); return; }
      if (first < addDays(last, -89)) { setError("日期范围最多 90 天。"); return; }
      onApply(first, last);
    }}>
      <header><h2>统计日期范围</h2><button type="button" className="ads-icon-button" aria-label="关闭日期选择" onClick={onClose}>×</button></header>
      <div className="ads-date-shortcuts" role="group" aria-label="快捷区间">{[7, 14, 30].map((days) => <button key={days} type="button" className="ads-button" onClick={() => onApply(addDays(latest, 1 - days), latest)}>近 {days} 天</button>)}</div>
      <p className="ads-subtle">按站点日期统计，最多 90 天。</p>
      <div className="ads-date-fields">
        <label>开始日期<input type="date" name="date_from" required max={latest} defaultValue={from} aria-describedby={error ? "ads-date-error" : undefined} onChange={() => setError("")} /></label>
        <label>结束日期<input type="date" name="date_to" required max={latest} defaultValue={to} aria-describedby={error ? "ads-date-error" : undefined} onChange={() => setError("")} /></label>
      </div>
      {error && <p className="ads-message ads-message-error" id="ads-date-error" role="alert">{error}</p>}
      <footer><button type="button" className="ads-button" onClick={onClose}>取消</button><button type="submit" className="ads-button ads-button-primary">应用日期</button></footer>
    </form>
  </Modal>;
}
