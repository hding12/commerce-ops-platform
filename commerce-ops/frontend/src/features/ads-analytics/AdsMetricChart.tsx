import { useEffect, useMemo, useRef, useState } from "react";
import { addDays, datesBetween, smoothAt, metricDefinitions, formatMetric } from "./adsAnalyticsModel";
import type { DailyPoint, MetricKey } from "./adsAnalyticsModel";
const labelDate = (date: string) => `${Number(date.slice(5, 7))}/${Number(date.slice(8, 10))}`;

export function MetricChart({
  daily, metrics, smooth, dateFrom, dateTo, currency, selectedDate, onInspect,
}: { daily: DailyPoint[]; metrics: MetricKey[]; smooth: number; dateFrom: string; dateTo: string; currency: string; selectedDate?: string; onInspect: (date: string, values: Partial<Record<MetricKey, number | null>>) => void }) {
  const grid = useRef<HTMLDivElement>(null);
  const [cardWidth, setCardWidth] = useState(560);
  useEffect(() => {
    if (!grid.current || typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver((entries) => {
      const width = entries[0]?.contentRect.width;
      if (width) setCardWidth(Math.max(260, width - 20));
    });
    observer.observe(grid.current);
    return () => observer.disconnect();
  }, [metrics.length, daily.length]);
  const chartDays = useMemo(() => {
    if (!daily.length) return [];
    const map = new Map(daily.map((point) => [point.date, point.metrics]));
    const first = addDays(dateFrom, -(smooth - 1));
    return datesBetween(first, dateTo).map((date) => ({ date, metrics: map.get(date) ?? null }));
  }, [daily, smooth, dateFrom, dateTo]);
  const groups = useMemo(() => {
    const result: { key: string; title: string; unit: string; metrics: MetricKey[] }[] = [];
    for (const key of metrics) {
      const definition = metricDefinitions[key];
      const groupKey = definition.unit === "CLP" ? "money" : ["share", "topShare"].includes(key) ? "share" : key;
      const found = result.find((group) => group.key === groupKey);
      if (found) found.metrics.push(key);
      else result.push({ key: groupKey, title: definition.unit === "CLP" ? "金额" : definition.label, unit: key === "cpc" ? `${currency}/点击` : definition.unit === "CLP" ? currency : definition.unit, metrics: [key] });
    }
    return result;
  }, [metrics, currency]);

  if (!metrics.length) return <div className="ads-empty">请选择至少一个指标以显示趋势。</div>;
  if (!chartDays.length) return <div className="ads-empty">当前范围还没有可绘制的每日数据。</div>;

  return <div className="ads-chart-grid" ref={grid}>
    {groups.map((group) => {
      const width = group.key === "money" || cardWidth <= 660 ? cardWidth : (cardWidth - 30) / 2;
      const height = 180;
      const left = 52;
      const right = 12;
      const top = 16;
      const bottom = 28;
      const plotWidth = width - left - right;
      const plotHeight = height - top - bottom;
      const visibleStart = smooth - 1;
      const visible = chartDays.slice(visibleStart);
      const series = group.metrics.map((key) => ({
        key,
        values: visible.map((_day, index) => smoothAt(chartDays, visibleStart + index, key, smooth)),
      }));
      const all = series.flatMap((item) => item.values).filter((value): value is number => value !== null && Number.isFinite(value));
      const highest = Math.max(0, ...all);
      const max = highest > 0 ? highest * 1.12 : 1;
      const axisDigits = Math.min(6, Math.max(group.unit === "倍" || group.unit === "%" ? 2 : 0, Math.ceil(-Math.log10(max / 3)) + 1));
      const xAt = (index: number) => left + (visible.length <= 1 ? 0 : index * plotWidth / (visible.length - 1));
      const yAt = (value: number) => top + plotHeight - value / max * plotHeight;
      const ticks = Array.from({ length: Math.min(Math.max(2, Math.floor(width / 90)), visible.length) }, (_, index) => Math.round(index * (visible.length - 1) / Math.max(1, Math.min(Math.max(2, Math.floor(width / 90)), visible.length) - 1)));
      const activeIndex = Math.max(0, visible.findIndex((point) => point.date === selectedDate));
      const select = (index: number) => {
        const point = visible[index];
        if (point) onInspect(point.date, Object.fromEntries(metrics.map((metric) => [metric, smoothAt(chartDays, visibleStart + index, metric, smooth)])));
      };
      return <section className={`ads-chart-card ${group.key === "money" ? "ads-chart-money" : ""}`} key={group.key} aria-label={`${group.title}趋势图`}>
        <header><strong>{group.metrics.map((key) => metricDefinitions[key].label).join(" + ")}</strong><span>{group.unit}{group.key === "share" ? " · 日均份额" : ""}</span></header>
        <svg viewBox={`0 0 ${width} ${height}`} role="group" tabIndex={0} aria-label={`${group.metrics.map((key) => metricDefinitions[key].label).join("、")}趋势图，左右方向键逐日查看`} onFocus={(event) => { if (event.target === event.currentTarget) select(activeIndex); }} onPointerDown={(event) => {
          const bounds = event.currentTarget.getBoundingClientRect();
          if (!bounds.width) return;
          const x = (event.clientX - bounds.left) * width / bounds.width;
          if (x >= left && x <= width - right) select(Math.round((x - left) / plotWidth * Math.max(0, visible.length - 1)));
        }} onKeyDown={(event) => {
          if (["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) {
            event.preventDefault();
            select(event.key === "Home" ? 0 : event.key === "End" ? visible.length - 1 : Math.max(0, Math.min(visible.length - 1, activeIndex + (event.key === "ArrowRight" ? 1 : -1))));
          }
        }}>
          {[0, 1, 2, 3].map((tick) => <g key={tick}><line x1={left} x2={width - right} y1={top + tick * plotHeight / 3} y2={top + tick * plotHeight / 3} className="ads-gridline" /><text x={left - 7} y={top + tick * plotHeight / 3 + 4} textAnchor="end" className="ads-axis-label">{(max * (1 - tick / 3)).toLocaleString("es-CL", { maximumFractionDigits: axisDigits, ...(max >= 100000 ? { notation: "compact" as const } : {}) })}</text></g>)}
          {ticks.map((index) => <text key={`${visible[index]?.date}-${index}`} x={xAt(index)} y={height - 5} textAnchor={index === 0 ? "start" : index === visible.length - 1 ? "end" : "middle"} className="ads-axis-label">{labelDate(visible[index]?.date || "")}</text>)}
          {selectedDate && visible[activeIndex]?.date === selectedDate && <line className="ads-chart-cursor" aria-label={`选中日期 ${selectedDate}`} x1={xAt(activeIndex)} x2={xAt(activeIndex)} y1={top} y2={top + plotHeight} />}
          {series.map(({ key, values }) => {
            const paths: { index: number; value: number }[][] = [];
            let segment: { index: number; value: number }[] = [];
            values.forEach((value, index) => {
              if (value === null || !Number.isFinite(value)) { if (segment.length) paths.push(segment); segment = []; }
              else segment.push({ index, value });
            });
            if (segment.length) paths.push(segment);
            return <g key={key}>
              {paths.map((points, pathIndex) => <polyline key={pathIndex} fill="none" stroke={metricDefinitions[key].color} strokeDasharray={group.metrics.indexOf(key) > 0 ? "6 3" : undefined} strokeWidth="2.2" strokeLinejoin="round" strokeLinecap="round" points={points.map(({ index, value }) => `${xAt(index)},${yAt(value)}`).join(" ")} />)}
              {values.map((value, index) => {
                const point = visible[index];
                if (value === null || !Number.isFinite(value) || !point) return null;
                return <circle
                key={`${key}-${index}`} cx={xAt(index)} cy={yAt(value)} r="4" fill={metricDefinitions[key].color} tabIndex={-1} role="button"
                aria-label={`${labelDate(point.date)} ${metricDefinitions[key].label} ${formatMetric(value, key, currency)}`}
                onClick={() => select(index)}
                onMouseEnter={() => onInspect(point.date, Object.fromEntries(metrics.map((metric) => [metric, smoothAt(chartDays, visibleStart + index, metric, smooth)])))}
                onFocus={() => onInspect(point.date, Object.fromEntries(metrics.map((metric) => [metric, smoothAt(chartDays, visibleStart + index, metric, smooth)])))}
                onKeyDown={(event) => {
                  if (event.key === "Enter" || event.key === " ") {
                    event.preventDefault();
                    onInspect(point.date, Object.fromEntries(metrics.map((metric) => [metric, smoothAt(chartDays, visibleStart + index, metric, smooth)])));
                  }
                }}
              />;
              })}
            </g>;
          })}
        </svg>
        <footer>{group.metrics.map((key) => <span key={key}><i style={{ background: metricDefinitions[key].color }} />{metricDefinitions[key].label}</span>)}</footer>
      </section>;
    })}
  </div>;
}
