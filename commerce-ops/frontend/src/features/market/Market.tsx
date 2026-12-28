import { useState } from "react";
import { useQuery, useQueryClient, useMutation } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { apiRequest } from "../../shared/api/client";
import {
  analyze,
  label,
  fold,
  norm,
  translate,
  wordHint,
  resultLabels,
  emptyChartHint,
  type Overview,
  type Listing,
} from "./insights";
import Scale from "./Scale";
import "./market.css";

type Account = { account_key: string; label: string };
type Published = { groups: Record<string, Listing[]>; missing: number };
type Edit = {
  action: "schedule" | "star" | "refresh";
  category: string;
  word: string;
  enabled: boolean;
  revision: number;
};
const tabs = ["在售类目", "市场探索", "我的关注", "规模比较"] as const;
const at = (date: string | number) =>
  new Date(date).toLocaleString("zh-CN", {
    timeZone: "America/Santiago",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  });
const pretty = (day: string) => day.slice(5).replace("-", "/");
const get = <T,>(url: string, signal: AbortSignal) =>
  apiRequest<T>("/api/market/" + url, { signal });
function save(data: Overview) {
  const a = document.createElement("a"),
    url = URL.createObjectURL(
      new Blob(
        [
          JSON.stringify({
            site: "MLC",
            weeks: data.weeks,
            history: data.history,
            directory: data.directory,
          }),
        ],
        { type: "application/json" },
      ),
    );
  a.href = url;
  a.download = "MLC-" + data.weeks.at(-1) + ".json";
  a.click();
  setTimeout(() => URL.revokeObjectURL(url), 1200);
}
export default function Market() {
  const [key, choose] = useState("");
  const accounts = useQuery({
    queryKey: ["market-accounts"],
    queryFn: ({ signal }) => get<Account[]>("accounts", signal),
    retry: false,
  });
  const a =
    accounts.data?.find((x) => x.account_key === key) ?? accounts.data?.[0];
  return (
    <div className="mlmarket">
      <div className="mi-line mi-head">
        <h1>市场趋势</h1>
        <span>MLC · 智利</span>
        {a && (
          <select
            aria-label="店铺"
            value={a.account_key}
            onChange={(e) => choose(e.target.value)}
          >
            {accounts.data?.map((v) => (
              <option value={v.account_key} key={v.account_key}>
                {v.label}
              </option>
            ))}
          </select>
        )}
      </div>
      {a ? (
        <Board key={a.account_key} shop={a.account_key} />
      ) : (
        (accounts.error?.message ??
        (accounts.isPending ? "读取店铺中…" : "暂无可访问的 ML 店铺"))
      )}
    </div>
  );
}
function Board({ shop }: { shop: string }) {
  const [tab, switchTab] = useState<number>(0),
    [offset, week] = useState(0),
    [id, open] = useState(""),
    [word, focusWord] = useState(""),
    [filter, change] = useState(""),
    [search, searchFor] = useState(""),
    [only, restrict] = useState(false),
    [past, include] = useState(false),
    [archive, show] = useState(false),
    [msg, tell] = useState(""),
    [scale, compare] = useState(""),
    [root, within] = useState("");
  const client = useQueryClient(),
    acc = new URLSearchParams({ account: shop }).toString();
  const published = useQuery({
    queryKey: ["market-published", shop],
    queryFn: ({ signal }) => get<Published>("published?" + acc, signal),
    retry: false,
  });
  const q = useQuery({
    queryKey: ["market-data", shop, offset],
    queryFn: ({ signal }) =>
      get<Overview>("overview?" + acc + "&offset=" + offset, signal),
    refetchInterval: offset ? false : 60000,
    retry: false,
  });
  const edit = useMutation({
    mutationFn: (body: Edit) =>
      apiRequest<{ status: string }>("/api/market/monitor?" + acc, {
        method: "POST",
        body,
        idempotencyKey: crypto.randomUUID(),
      }),
    retry: false,
    onSuccess: async (r, b) => {
      tell(
        b.action === "refresh" ? resultLabels[r.status] || "更新未完成" : "",
      );
      await client.invalidateQueries({ queryKey: ["market-data", shop] });
    },
    onError: (e) => tell(e.message + " 请刷新核对。"),
  });
  if (!published.data || !q.data)
    return (
      <p role="status">
        {q.error?.message ?? published.error?.message ?? "读取平台记录中…"}
      </p>
    );
  const d = q.data,
    D = d.directory,
    weekNow = d.weeks.at(-1)!,
    groups = published.data.groups;
  const links = (c: string) =>
    (groups[c] ?? []).filter(
      (l) => l.status === "active" || (past && tab === 0),
    );
  const active = (c: string) =>
    (groups[c] ?? []).some((l) => l.status === "active");
  const fav = d.stars.filter((s) => s.enabled);
  const all = [
    ...new Set([
      ...Object.keys(groups),
      ...Object.keys(D),
      ...Object.keys(d.history),
      ...fav.map((f) => f.category),
    ]),
  ].filter((c) => c !== "MLC");
  const activeIds = Object.keys(groups).filter((c) => links(c).length);
  const state = (c: string) => analyze(d, c);
  const title = (c: string) => label(c, D);
  const button = (c: string, w = "") => {
    const f = d.stars.find((s) => s.category === c && norm(s.word) === norm(w));
    return (
      <button
        className="mi-star"
        disabled={edit.isPending}
        aria-pressed={!!f?.enabled}
        aria-label={(f?.enabled ? "取消关注" : "关注") + (w || title(c))}
        onClick={() =>
          edit.mutate({
            action: "star",
            category: c,
            word: f?.word ?? w,
            enabled: !f?.enabled,
            revision: f?.revision ?? 0,
          })
        }
      >
        {f?.enabled ? "★" : "☆"}
      </button>
    );
  };
  const refresh = (c: string) =>
    d.admin && !offset && d.last[c]?.status !== "no_public" ? (
      <button
        className="mi-btn"
        disabled={edit.isPending}
        onClick={() => {
          tell("正在采集…");
          edit.mutate({
            action: "refresh",
            category: c,
            enabled: true,
            word: "",
            revision: 0,
          });
        }}
      >
        {d.last[c]?.status && d.last[c]?.status !== "ok"
          ? "重试"
          : state(c).chart
            ? "更新"
            : "采集"}
      </button>
    ) : null;
  const go = (c: string, w = "", f = "") => {
    open(c);
    focusWord(w);
    change(f);
    tell("");
    show(false);
  };
  const page = (n: number) => {
    switchTab(n);
    go("");
    searchFor("");
    restrict(false);
    within("");
  };
  const size = (c: string) => {
    compare(c);
    page(3);
  };
  const term = fold(search);
  const candidates =
    tab === 0
      ? activeIds
      : tab === 1
        ? all.filter(
            (c) => (!only || !active(c)) && (!root || D[c]?.parent === root),
          )
        : all.filter((c) => fav.some((f) => f.category === c));
  const ids = candidates.filter(
    (c) =>
      !term ||
      [
        c,
        title(c),
        D[c]?.name ?? "",
        ...(groups[c] ?? []).map((l) => l.title),
        ...(state(c).chart?.rows.map(
          (w) => w.keyword + " " + translate(w.keyword),
        ) ?? []),
      ].some((s) => fold(s).includes(term)),
  );
  const ranked = ids
    .map((c) => ({ c, ...state(c) }))
    .sort(
      (a, b) =>
        b.added.length - a.added.length ||
        Number(!!b.chart) - Number(!!a.chart) ||
        Number(active(b.c)) - Number(active(a.c)) ||
        title(a.c).localeCompare(title(b.c)),
    );
  const lead = ranked.find(
    (r) =>
      r.added.length &&
      d.last[r.c]?.status === "ok" &&
      r.chart?.rows.length === 50 &&
      r.prev?.rows.length === 50,
  );
  const site = state("MLC");
  const featured = lead ?? ranked.find((r) => r.chart?.rows.length);
  const diffs =
    featured?.cells.map((cell, i) => {
      const prev = featured.cells[i - 1];
      return cell && prev && cell.size === 50 && prev.size === 50
        ? [...cell].filter((k) => !prev.has(k)).length
        : null;
    }) ?? [];
  const changes = diffs.some((n) => n !== null)
    ? diffs
    : (featured?.series.map((c) => c?.rows.length ?? null) ?? []);
  const peak = Math.max(1, ...changes.map((n) => n ?? 0));
  const status = (c: string) =>
    d.last[c]
      ? (resultLabels[d.last[c]!.status] ?? "待确认")
      : state(c).chart
        ? "共享榜单"
        : "未采集";
  const newest = (c: string) => state(c).series.filter(Boolean).at(-1);
  const manual = search.trim().toUpperCase();
  const slug =
    tab === 0
      ? "在售商品所在类目"
      : tab === 1
        ? "可探索类目"
        : "关注的类目和热词";
  const scrollWeeks = Array.from({ length: 104 }, (_, i) =>
    new Date(Date.parse(weekNow) + (offset - i) * 604800000)
      .toISOString()
      .slice(0, 10),
  );
  const refreshError = q.isError || published.isError;
  return (
    <>
      <div className="mi-bar mi-line">
        <select
          aria-label="智利周"
          value={offset}
          onChange={(e) => {
            week(Number(e.target.value));
            change("");
            focusWord("");
            tell("");
          }}
        >
          {scrollWeeks.map((w, i) => (
            <option value={i} key={w}>
              {i ? i + " 周前" : "本周"} · {w} 起
            </option>
          ))}
        </select>
        <button
          className="mi-btn"
          onClick={() => show(!archive)}
          aria-expanded={archive}
        >
          本地记录
        </button>
        <button
          className="mi-btn mi-primary"
          disabled={q.isFetching}
          onClick={() => void Promise.all([q.refetch(), published.refetch()])}
        >
          刷新页面数据
        </button>
      </div>
      <div className="mi-tabs">
        {tabs.map((t, i) => (
          <button key={i} aria-pressed={tab === i} onClick={() => page(i)}>
            {t}
            {i === 0 ? " " + activeIds.length : i === 2 ? " " + fav.length : ""}
          </button>
        ))}
      </div>
      {refreshError && (
        <p role="alert" className="mi-alert">
          最新数据未能载入，请重新核实店铺权限和连接。
        </p>
      )}
      {msg && (
        <p className="mi-alert" role="status">
          {msg}
        </p>
      )}
      {archive && (
        <section className="mi-panel">
          <div className="mi-line">
            <h2>本地记录</h2>
            <button className="mi-btn" onClick={() => save(d)}>
              导出当前窗口
            </button>
            <button className="mi-btn" onClick={() => show(false)}>
              关闭
            </button>
          </div>
          <p>
            平台 SQLite · 智利时间 · 每周采集{d.enabled ? "已开启" : "未开启"}
            。每次最多一个类目，间隔至少 30 秒。失败保留最近成功记录。
          </p>
          {d.admin && (
            <button
              className="mi-btn"
              disabled={edit.isPending}
              onClick={() =>
                edit.mutate({
                  action: "schedule",
                  category: "MLC",
                  enabled: !d.enabled,
                  word: "",
                  revision: d.revision,
                })
              }
            >
              {d.enabled ? "暂停每周采集" : "开启每周采集"}
            </button>
          )}
          <div className="mi-scroll">
            {[
              ...new Set([
                "MLC",
                ...activeIds,
                ...fav.map((f) => f.category),
                ...Object.keys(d.last),
                ...Object.keys(d.history),
              ]),
            ].map((c) => (
              <div className="mi-log" key={c}>
                <button className="mi-text" onClick={() => go(c)}>
                  {title(c)}
                </button>
                <small>
                  {status(c)} {d.last[c] ? at(d.last[c]!.at * 1000) : ""}
                </small>
                <small>
                  {newest(c)
                    ? "窗口内最近成功 " + at(newest(c)!.fetched_at)
                    : "窗口内无成功记录"}
                </small>
                {refresh(c)}
              </div>
            ))}
          </div>
        </section>
      )}
      {offset > 0 && (
        <p className="mi-alert">
          历史榜单 · 商品关联和刊登数为当前记录。
          <button className="mi-text" onClick={() => week(0)}>
            回到本周
          </button>
        </p>
      )}
      {id ? (
        <Detail
          key={id}
          {...{
            d,
            id,
            shop,
            go,
            word,
            focusWord,
            filter,
            change,
            button,
            refresh,
            historical: offset > 0,
            links: links(id),
            status,
            size,
          }}
        />
      ) : tab === 3 ? (
        <Scale ids={all} d={D} initial={scale || all[0] || ""} />
      ) : (
        <>
          {tab === 0 && featured && (
            <section className="mi-feature">
              <div>
                <b>
                  {offset ? "当周" : "本周"}看点 · {title(featured.c)}
                </b>
                <h2>
                  {lead
                    ? lead.added.length + " 个词新上榜"
                    : featured.chart?.rows[0]?.keyword}
                </h2>
                <p>
                  {lead
                    ? lead.added.slice(0, 3).join(" · ")
                    : "先查看上榜词及对应商品。完整相邻周可用于识别新词。"}
                </p>
                <button
                  className="mi-btn mi-primary"
                  onClick={() => go(featured.c, "", lead ? "new" : "")}
                >
                  {lead
                    ? "查看 " + lead.added.length + " 个新词"
                    : "查看热词与商品"}{" "}
                  →
                </button>
              </div>
              <div>
                <small>
                  {diffs.some((n) => n !== null)
                    ? "每周新上榜词数 · 仅相邻完整榜"
                    : "每周榜单词数 · 历史积累中"}
                </small>
                <div className="mi-bars">
                  {changes.map((n, i) => {
                    return (
                      <div key={i}>
                        <b>{n ?? "—"}</b>
                        <i
                          style={{ height: n === null ? 0 : (n * 62) / peak }}
                        />
                        <small>{pretty(d.weeks[i]!)}</small>
                      </div>
                    );
                  })}
                </div>
              </div>
            </section>
          )}
          {tab === 1 && (
            <section className="mi-feature">
              <div>
                <b>智利全站 · 每周趋势</b>
                <h2>{site.chart?.rows[0]?.keyword || "跨品类热搜"}</h2>
                <p>
                  增长最快、搜索量最高、本周热门三个分组。各组内保留 ML
                  原始位置。
                </p>
                <button className="mi-primary mi-btn" onClick={() => go("MLC")}>
                  查看全站榜 →
                </button>{" "}
                {refresh("MLC")}
              </div>
              <div className="mi-picks">
                {site.chart?.rows
                  .filter((r) => [1, 11, 31].includes(r.position))
                  .map((r) => (
                    <button
                      key={r.position}
                      onClick={() => go("MLC", r.keyword)}
                    >
                      <small>
                        {r.band === null
                          ? "未分组"
                          : site.chart!.bands[r.band]?.[2]}
                      </small>
                      {r.keyword} ↗
                    </button>
                  ))}
              </div>
            </section>
          )}
          <section className="mi-panel">
            <div className="mi-line">
              <h2>{slug}</h2>
              <input
                type="search"
                placeholder="搜类目、热词或编号"
                aria-label="搜索"
                value={search}
                onChange={(e) => searchFor(e.target.value)}
              />
              {tab === 0 && (
                <label>
                  <input
                    type="checkbox"
                    checked={past}
                    onChange={(e) => include(e.target.checked)}
                  />{" "}
                  包含历史刊登
                </label>
              )}
              {tab === 1 && (
                <>
                  <select
                    aria-label="上级类目"
                    value={root}
                    onChange={(e) => within(e.target.value)}
                  >
                    <option value="">所有层级</option>
                    <option value="MLC">全部一级类目</option>
                    {[...new Set(Object.values(D).map((x) => x.parent))]
                      .filter((x) => x && x !== "MLC")
                      .map((x) => (
                        <option value={x} key={x}>
                          {title(x)} 的下级
                        </option>
                      ))}
                  </select>
                  <label>
                    <input
                      type="checkbox"
                      checked={only}
                      onChange={(e) => restrict(e.target.checked)}
                    />{" "}
                    只看未上架
                  </label>
                  {/^MLC[0-9]{1,12}$/.test(manual) && (
                    <button className="mi-btn" onClick={() => go(manual)}>
                      查看 {manual}
                    </button>
                  )}
                </>
              )}
            </div>
            {tab === 2 &&
              fav
                .filter((f) => f.word || f.category === "MLC")
                .filter(
                  (f) =>
                    !term ||
                    fold(f.word + " " + title(f.category)).includes(term),
                )
                .map((f) => (
                  <div className="mi-line" key={f.category + f.word}>
                    {button(f.category, f.word)}
                    <button
                      className="mi-text"
                      onClick={() => go(f.category, f.word)}
                    >
                      {title(f.category)} · {f.word}
                    </button>
                    <small>
                      {f.word
                        ? state(f.category).trace(f.word).filter(Boolean)
                            .length + " 周上榜"
                        : ""}
                    </small>
                  </div>
                ))}
            {tab === 0 && !!published.data.missing && (
              <p>尚有 {published.data.missing} 条刊登未匹配到类目</p>
            )}
            {!ranked.length ? (
              <p>
                {term
                  ? "没有匹配项。可在市场探索中输入 MLC 类目编号。"
                  : tab === 2
                    ? "点类目或热词旁的 ☆，下周可在这里复查。"
                    : "暂无对应类目，可从市场探索查看全站榜。"}
              </p>
            ) : (
              <>
                <div className="mi-grid mi-heading">
                  <span>类目</span>
                  <span>新上榜 ↓</span>
                  <span>代表搜索词</span>
                  <span>本店在售</span>
                  <span>ML 刊登数</span>
                  <span>关注</span>
                </div>
                {ranked.map(({ c, chart, comparable, added }) => {
                  const sample =
                    chart?.rows.find((r) => added.includes(norm(r.keyword))) ??
                    chart?.rows[0];
                  return (
                    <div key={c} className="mi-grid">
                      <button className="mi-cell" onClick={() => go(c)}>
                        <strong>{title(c)}</strong>
                        <small>
                          {title(c) !== D[c]?.name ? D[c]?.name || c : c}
                        </small>
                      </button>
                      <b className="mi-growth">
                        {comparable
                          ? "+" + added.length + " 词"
                          : chart
                            ? "暂无对比"
                            : "—"}
                      </b>
                      <button
                        className="mi-cell mi-word"
                        onClick={() => go(c, sample?.keyword)}
                      >
                        {sample?.keyword ?? (chart ? "本周空榜" : status(c))}
                        <small>
                          {chart
                            ? chart.rows.length +
                              " 词 · " +
                              (chart.rows.length === 50 ? "完整榜" : "短榜")
                            : "查看详情"}{" "}
                          {chart && d.last[c] && d.last[c]!.status !== "ok"
                            ? " · " + status(c)
                            : ""}
                        </small>
                      </button>
                      <span>
                        {
                          new Set(
                            (groups[c] ?? [])
                              .filter((l) => l.status === "active")
                              .map((l) => l.product),
                          ).size
                        }{" "}
                        款
                      </span>
                      <span
                        title={
                          D[c]?.observed
                            ? at(D[c]!.observed! * 1000)
                            : "暂无刊登数"
                        }
                      >
                        {D[c]?.items?.toLocaleString("es-CL") ?? "—"}
                      </span>
                      {button(c)}
                    </div>
                  );
                })}
              </>
            )}
            <p className="mi-muted">
              新上榜按相邻非空周对比。刊登数反映供给，成交规模请看「规模比较」。
            </p>
          </section>
        </>
      )}
    </>
  );
}

type DetailProps = {
  historical: boolean;
  d: Overview;
  id: string;
  shop: string;
  go: (id: string, w?: string, f?: string) => void;
  word: string;
  focusWord: (s: string) => void;
  filter: string;
  change: (s: string) => void;
  button: (c: string, w?: string) => React.ReactNode;
  refresh: (c: string) => React.ReactNode;
  links: Listing[];
  status: (c: string) => string;
  size: (c: string) => void;
};
function Detail({
  historical,
  d,
  id,
  shop,
  go,
  word,
  focusWord,
  filter,
  change,
  button,
  refresh,
  links,
  status,
  size,
}: DetailProps) {
  const [text, find] = useState(""),
    [brief, show] = useState(false);
  const { chart, series, added, gone, trace, cells, comparable } = analyze(
    d,
    id,
  );
  const rows = (chart?.rows ?? []).filter(
    (w) =>
      (!filter ||
        (filter === "new"
          ? comparable && added.includes(norm(w.keyword))
          : String(w.band) === filter)) &&
      fold(w.keyword + " " + translate(w.keyword)).includes(fold(text)),
  );
  const current = word || rows[0]?.keyword || "",
    name = label(id, d.directory),
    history = trace(current);
  const present = history.at(-1);
  const labelNow =
    present === null
      ? "本周缺少可用榜单"
      : !present
        ? "本周未上榜"
        : !comparable
          ? "暂无相邻周对比"
          : history.at(-2)
            ? "连续上榜"
            : history.slice(0, -2).some(Boolean)
              ? "再次上榜"
              : "观察期内首次出现";
  const item = d.directory[id];
  const children = Object.entries(d.directory).filter(
    ([, r]) => r.parent === id,
  );
  const action = wordHint(current);
  const facts = [
    name + " · " + id + " · " + d.weeks.at(-1),
    current,
    labelNow +
      "，" +
      history.filter(Boolean).length +
      " / " +
      cells.filter(Boolean).length +
      " 周上榜",
    action,
    "尚需核实类目成交规模和竞争情况。",
  ].join("\n");
  const groups = [...new Set(links.map((l) => l.product))];
  return (
    <section className="mi-panel">
      <div className="mi-line">
        <button className="mi-text" onClick={() => go("")}>
          ← 返回
        </button>
        <h2>{name}</h2>
        <small>
          {item?.name} · {id}
        </small>
        {button(id)}
        {refresh(id)}
        {id !== "MLC" && (
          <button className="mi-btn" onClick={() => size(id)}>
            比较成交规模
          </button>
        )}
      </div>
      <p>
        {status(id)}{" "}
        {chart &&
          " · 最近成功 " +
            at(chart.fetched_at) +
            " · " +
            chart.rows.length +
            " 词"}{" "}
        {item?.items != null &&
          " · ML 刊登数 " + item.items.toLocaleString("es-CL") + "（仅供给）"}
      </p>
      {children.length > 0 && (
        <details>
          <summary>探索 {children.length} 个下级类目</summary>
          <div className="mi-line">
            {children.map(([c]) => (
              <button key={c} className="mi-text" onClick={() => go(c)}>
                {label(c, d.directory)}
              </button>
            ))}
          </div>
        </details>
      )}
      {!chart && (
        <p className="mi-alert">
          {emptyChartHint(d.last[id]?.status, historical, d.admin)}
          {series.some(Boolean) && " 可切换到有记录的周查看历史榜单。"}
        </p>
      )}
      {chart && (
        <p className="mi-muted">
          {chart.rows.length === 50
            ? "完整榜 · 位置仅表示返回顺序，不跨组比较。"
            : chart.rows.length
              ? "短榜 · 官方未明确分组，不能推断热度。"
              : "ML 返回空榜，本周跳过对比。"}{" "}
          {comparable
            ? "新上榜 " + added.length + " · 未再出现 " + gone.length
            : "缺少可比的相邻周。"}
        </p>
      )}
      {gone.length > 0 && (
        <details>
          <summary>查看未再出现的词</summary>
          {gone.join(" · ")}
        </details>
      )}
      <div className="mi-detail">
        <div>
          <div className="mi-line">
            <input
              type="search"
              placeholder="筛选关键词"
              value={text}
              onChange={(e) => {
                find(e.target.value);
                focusWord("");
              }}
            />
            <select
              aria-label="趋势分组"
              value={filter}
              onChange={(e) => {
                change(e.target.value);
                focusWord("");
              }}
            >
              <option value="">全部搜索词</option>
              {comparable && (
                <option value="new">新上榜 · {added.length}</option>
              )}
              {chart?.rows.length === 50 &&
                chart.bands.map((b, i) => (
                  <option key={i} value={i}>
                    {b[2]}
                  </option>
                ))}
            </select>
          </div>
          <div className="mi-scroll">
            {rows.map((r) => (
              <div
                className={
                  "mi-row " +
                  (norm(r.keyword) === norm(current) ? "chosen" : "")
                }
                key={r.position}
              >
                <small>{r.position}</small>
                <button
                  className="mi-cell"
                  onClick={() => {
                    focusWord(r.keyword);
                    show(false);
                  }}
                >
                  <strong>{r.keyword}</strong> {translate(r.keyword)}
                  <small>
                    {added.includes(norm(r.keyword)) ? "新上榜 · " : ""}
                    {r.band === null ? "未分组" : chart?.bands[r.band]?.[2]}
                  </small>
                </button>
                {r.url && (
                  <a target="_blank" rel="noreferrer" href={r.url}>
                    ML ↗
                  </a>
                )}
                {button(id, r.keyword)}
              </div>
            ))}
            {!rows.length && chart && <p>没有匹配词</p>}
          </div>
        </div>
        <aside>
          {current && (
            <>
              <div className="mi-line">
                <h2>{current}</h2>
                {button(id, current)}
              </div>
              <b>{labelNow}</b> · {history.filter(Boolean).length} /{" "}
              {cells.filter(Boolean).length} 个有效周
              <div className="mi-trace">
                {history.map((hit, i) => (
                  <div key={i}>
                    <b className={hit ? "hit" : ""}>
                      {hit === null ? "—" : hit ? "上榜" : "未上"}
                    </b>
                    <small>{pretty(d.weeks[i]!)}</small>
                  </div>
                ))}
              </div>
              <small>— 表示缺采或空榜。持续上榜不等于销量增长。</small>
              <h3>{groups.length ? "先核实商品规格" : "建议调研"}</h3>
              <p>{action}</p>
              <button
                className="mi-btn"
                onClick={() => {
                  show(true);
                  void navigator.clipboard?.writeText(facts).catch(() => {});
                }}
              >
                复制调研要点
              </button>
              {brief && (
                <textarea
                  aria-label="调研要点"
                  readOnly
                  value={facts}
                  onFocus={(e) => e.target.select()}
                />
              )}
            </>
          )}
          {id !== "MLC" && (
            <>
              <h3>本店同类商品 · {groups.length} 款</h3>
              {groups.map((g) => (
                <div className="mi-product" key={g}>
                  <Link to={"/products/" + encodeURIComponent(g)}>
                    {links.find((l) => l.product === g)?.title || g}
                  </Link>
                  <div>
                    {links
                      .filter((l) => l.product === g)
                      .map((l) => (
                        <Link
                          key={l.listing}
                          to={
                            "/channel/listings/" +
                            encodeURIComponent(shop) +
                            "/" +
                            encodeURIComponent(l.listing)
                          }
                        >
                          {l.external} · {l.status} ·
                        </Link>
                      ))}
                  </div>
                </div>
              ))}
            </>
          )}
        </aside>
      </div>
    </section>
  );
}
