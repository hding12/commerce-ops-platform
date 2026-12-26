import { useState } from "react";
import { label, comparableSize, type Directory } from "./insights";

const format = (v: number) => v.toLocaleString("es-CL");
function quantity(s: string) {
  const v = s.trim().replace(/^(?:CLP\s*|\$)\s*/i, "");
  return /^(?:\d{1,3}(?:\.\d{3})+|\d+)$/.test(v) &&
    Number.isSafeInteger(Number(v.replace(/\./g, "")))
    ? Number(v.replace(/\./g, ""))
    : NaN;
}
export default function Scale({
  ids,
  d,
  initial,
}: {
  ids: string[];
  d: Directory;
  initial: string;
}) {
  const [start, from] = useState(""),
    [end, until] = useState(""),
    [confirmed, confirm] = useState(false);
  const [pair, set] = useState([initial, ids.find((c) => c !== initial) ?? ""]);
  const [amounts, edit] = useState(["", "", "", ""]);
  const nums = amounts.map(quantity);
  const [sa, ua, sb, ub] = nums as [number, number, number, number];
  const valid =
    confirmed &&
    start &&
    end &&
    start <= end &&
    pair[0] &&
    pair[1] &&
    pair[0] !== pair[1] &&
    nums.every(Number.isFinite) &&
    (sa === 0) === (ua === 0) &&
    (sb === 0) === (ub === 0);
  const size = comparableSize(sa, sb);
  const included = [...new Set([...ids, ...pair])].filter(Boolean);
  return (
    <section className="mi-panel mi-scale">
      <h2>比较两个类目的成交规模</h2>
      <p>
        从 ML 卖家后台「Métricas → Análisis de mercado → Tendencias por
        categoría」取得同一周期的类目汇总。只有热搜或头部商品明细时，请留空。
        <a
          href="https://vendedores.mercadolibre.cl/nota/explora-oportunidades-de-venta-y-potencia-tus-resultados"
          target="_blank"
          rel="noreferrer"
        >
          官方说明 ↗
        </a>
      </p>
      <div className="mi-line">
        <label>
          开始日期{" "}
          <input
            type="date"
            value={start}
            onChange={(e) => {
              from(e.target.value);
              confirm(false);
            }}
          />
        </label>
        <label>
          截止日期{" "}
          <input
            type="date"
            value={end}
            onChange={(e) => {
              until(e.target.value);
              confirm(false);
            }}
          />
        </label>
      </div>
      {pair.map((c, i) => (
        <div className="mi-entry" key={i}>
          <label>
            类目 {i ? "B" : "A"}
            <select
              value={c}
              onChange={(e) => {
                set(pair.map((v, k) => (k === i ? e.target.value : v)));
                edit(amounts.map((v, k) => (Math.floor(k / 2) === i ? "" : v)));
                confirm(false);
              }}
            >
              <option value="">选择类目</option>
              {included.map((x) => (
                <option key={x} value={x}>
                  {label(x, d)} · {x}
                </option>
              ))}
            </select>
          </label>
          {["销售总额 CLP", "售出件数"].map((txt, k) => (
            <label key={txt}>
              {txt}
              <input
                inputMode="numeric"
                placeholder={k ? "Unidades vendidas" : "Ventas brutas"}
                value={amounts[i * 2 + k]}
                onChange={(e) => {
                  edit(
                    amounts.map((v, n) =>
                      n === i * 2 + k ? e.target.value : v,
                    ),
                  );
                  confirm(false);
                }}
              />
            </label>
          ))}
          <small>
            {d[c]?.items != null
              ? "ML 刊登数 " + format(d[c]!.items!) + " · 仅供给参考"
              : "暂无刊登数"}
          </small>
        </div>
      ))}
      <label>
        <input
          type="checkbox"
          checked={confirmed}
          onChange={(e) => confirm(e.target.checked)}
        />{" "}
        两组均为同层级、同周期的完整类目汇总，已排除本店与榜单样本
      </label>
      {valid ? (
        <div className="mi-summary" aria-live="polite">
          <h3>
            {size === null
              ? "B 类目成交额为零，无法计算倍数"
              : "A 的成交额为 B 的 " +
                size.toLocaleString("zh-CN", { maximumSignificantDigits: 3 }) +
                " 倍"}
          </h3>
          {pair.map((c, i) => (
            <div key={c}>
              <strong>{label(c, d)}</strong> · {format(nums[2 * i]!)} CLP ·
              {format(nums[2 * i + 1]!)} 件 · 件均价{" "}
              {nums[2 * i + 1]
                ? format(Math.round(nums[2 * i]! / nums[2 * i + 1]!)) + " CLP"
                : "—"}
              <div className="mi-meter">
                <i
                  style={{
                    width: (100 * nums[2 * i]!) / Math.max(sa, sb, 1) + "%",
                  }}
                />
              </div>
            </div>
          ))}
        </div>
      ) : (
        <p role="status">
          {confirmed
            ? "请核对日期、两个不同类目、整数金额和件数。"
            : "待核实成交规模 · 数据仅用于本次页面计算，不会上传。"}
        </p>
      )}
    </section>
  );
}
