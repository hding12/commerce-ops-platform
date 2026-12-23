import { useState, useEffect, useRef } from "react";
import {
  useQuery,
  useQueries,
  queryOptions,
  useQueryClient,
} from "@tanstack/react-query";
import { Link } from "react-router-dom";
import "./market.css";
import { record } from "./history";

type Account = { account_key: string; label: string };
type Listing = {
  title: string;
  product: string;
  external: string;
  listing: string;
  status: string;
};
type Published = { groups: Record<string, Listing[]>; missing: number };
type Word = {
  position: number;
  keyword: string;
  url: string | null;
  band: number | null;
};
type Trend = {
  category: string;
  rows: Word[];
  bands: [number, number, string][];
  fetched_at: string;
};
const labels: Record<string, string> = {
  MLC47740: "露营灯",
  MLC47781: "手电",
  MLC179777: "太阳能灯",
  MLC174442: "泛光灯",
  MLC457530: "便携风扇",
  MLC161360: "风扇",
};
async function get<T>(path: string, signal: AbortSignal): Promise<T> {
  const r = await fetch("/api/market/" + path, { signal, cache: "no-store" });
  if (!r.ok)
    throw new Error(
      r.status === 403
        ? "没有该店铺的访问权限"
        : "读取失败，请检查 ML 授权或稍后重试",
    );
  return r.json();
}
export default function Market() {
  const [key, choose] = useState("");
  const accounts = useQuery({
    queryKey: ["market-accounts"],
    queryFn: ({ signal }) => get<Account[]>("accounts", signal),
    retry: false,
  });
  const account =
    accounts.data?.find((a) => a.account_key === key) ?? accounts.data?.[0];
  return (
    <div className="mlmarket">
      <div className="mtop">
        <h1>
          市场趋势 <small>MLC · 智利</small>
        </h1>
        {account && (
          <select
            aria-label="店铺"
            value={account.account_key}
            onChange={(e) => choose(e.target.value)}
          >
            {accounts.data?.map((a) => (
              <option key={a.account_key} value={a.account_key}>
                {a.label}
              </option>
            ))}
          </select>
        )}
      </div>
      {account ? (
        <Board key={account.account_key} account={account.account_key} />
      ) : (
        (accounts.error?.message ??
        (accounts.isPending ? "正在获取店铺…" : "暂无可访问的 ML 店铺"))
      )}
    </div>
  );
}
function Board({ account }: { account: string }) {
  const [favorites, star] = useState<string[]>(() => {
    try {
      const ids = JSON.parse(localStorage.getItem("mlc-favorites") ?? "[]");
      return Array.isArray(ids)
        ? ids.filter(
            (id) => typeof id === "string" && /^MLC[0-9]{1,12}$/.test(id),
          )
        : [];
    } catch {
      return [];
    }
  });
  const [manual, setManual] = useState(""),
    [input, setInput] = useState(""),
    [all, setAll] = useState(false);
  const published = useQuery({
    queryKey: ["market-published", account],
    queryFn: ({ signal }) =>
      get<Published>(
        "published?account=" + encodeURIComponent(account),
        signal,
      ),
    retry: false,
  });
  const groups = published.data?.groups ?? {};
  const ids = Object.keys(groups)
    .filter((id) => all || groups[id]?.some((x) => x.status === "active"))
    .sort((a, b) => groups[b]!.length - groups[a]!.length);
  const client = useQueryClient();
  const summaries = useQueries({
    queries: ids.map((id) => ({ ...options(account, id), enabled: false })),
  });
  const running = useRef(false);
  const [busy, setBusy] = useState(false);
  useEffect(
    () => () => {
      running.current = false;
    },
    [],
  );
  async function collect() {
    if (running.current) return;
    running.current = true;
    setBusy(true);
    try {
      for (const id of ids) {
        if (!running.current) break;
        try {
          await client.fetchQuery(options(account, id));
        } catch {
          break;
        }
        await new Promise((done) => setTimeout(done, 1000));
      }
    } finally {
      running.current = false;
      setBusy(false);
    }
  }
  const category = manual || ids[0] || "";
  return (
    <div className="mgrid">
      <aside>
        <h2>在售品类 · {ids.length}</h2>
        <label>
          <input
            type="checkbox"
            checked={all}
            onChange={(e) => {
              setAll(e.target.checked);
              setManual("");
            }}
          />{" "}
          包含历史品类
        </label>
        <p>
          {published.error?.message ??
            (published.isPending
              ? "正在匹配刊登…"
              : !ids.length
                ? "暂无匹配刊登"
                : "按发布计划归类 · 活跃刊登 / 全部")}
        </p>
        {ids.length > 0 && (
          <button disabled={busy} onClick={() => void collect()}>
            {busy ? "逐类查询中…" : "汇总品类趋势"}
          </button>
        )}
        {ids.map((id, index) => {
          const result = summaries[index],
            summary = result?.data;
          const items = groups[id]!;
          return (
            <button
              key={id}
              className={id === category ? "sel" : ""}
              onClick={() => setManual(id)}
            >
              <b>{labels[id] ?? items[0]?.title}</b>
              <small>
                {id} {items.filter((x) => x.status === "active").length} /{" "}
                {items.length}
              </small>
              {result?.isError ? (
                <div>读取失败，汇总暂停</div>
              ) : (
                summary && (
                  <div>
                    {summary.rows.length} 词{" "}
                    {summary.change &&
                      " · 新增 " +
                        summary.change.added.length +
                        " · 消失 " +
                        summary.change.gone.length}
                    <progress
                      aria-label="返回词数"
                      max={50}
                      value={summary.rows.length}
                      style={{ width: "100%", accentColor: "#087564" }}
                    />
                  </div>
                )
              )}
            </button>
          );
        })}
        {!!published.data?.missing && (
          <p>{published.data.missing} 条刊登缺少有效类目</p>
        )}
        <h2>关注类目 · 本机</h2>
        {category && (
          <button
            onClick={() => {
              const next = favorites.includes(category)
                ? favorites.filter((x) => x !== category)
                : [...favorites, category];
              star(next);
              try {
                localStorage.setItem("mlc-favorites", JSON.stringify(next));
              } catch {
                /* Session only */
              }
            }}
          >
            {favorites.includes(category) ? "取消关注" : "＋ 关注当前类目"}
          </button>
        )}
        {favorites.map((id) => (
          <button key={id} onClick={() => setManual(id)}>
            {labels[id] ?? id}
          </button>
        ))}
        <h2>探索类目</h2>
        <form
          onSubmit={(e) => {
            e.preventDefault();
            setManual(input);
          }}
        >
          <input
            aria-label="类目编号"
            required
            pattern="MLC[0-9]{1,12}"
            placeholder="MLC 类目编号"
            value={input}
            onChange={(e) => setInput(e.target.value.trim().toUpperCase())}
          />
          <button>查询</button>
        </form>
        {Object.entries(labels).map(([id, name]) => (
          <button
            className={id === category ? "sel" : ""}
            key={id}
            onClick={() => setManual(id)}
          >
            {name}
          </button>
        ))}
      </aside>
      {category ? (
        <Detail
          key={category}
          category={category}
          account={account}
          items={groups[category] ?? []}
        />
      ) : (
        <section>从左侧选择一个类目查看趋势</section>
      )}
    </div>
  );
}
function Detail({
  category,
  account,
  items,
}: {
  category: string;
  account: string;
  items: Listing[];
}) {
  const [filter, setFilter] = useState(-1),
    [word, setWord] = useState("");
  const q = useQuery(options(account, category));
  const d = q.data;
  const rows = d?.rows.filter(
    (x) =>
      (filter < 0 || d.rows.length !== 50 || x.band === filter) &&
      x.keyword.toLowerCase().includes(word.toLowerCase().trim()),
  );
  return (
    <section>
      <div className="mtop">
        <h2>
          {labels[category] ?? "发布类目"} · {category}
        </h2>
        <button
          disabled={q.isFetching}
          onClick={() => {
            setFilter(-1);
            void q.refetch();
          }}
        >
          {q.isFetching ? "获取中…" : "更新趋势"}
        </button>
      </div>
      <details>
        <summary>
          {new Set(items.map((x) => x.product)).size} 个关联商品
          {items.filter((x) => x.status === "active").length} 条活跃刊登
          查看全部 {items.length} 条
        </summary>
        {items.map((x) => (
          <p key={x.listing}>
            <Link to={"/products/" + encodeURIComponent(x.product)}>
              {x.title}
            </Link>
            <Link
              to={
                "/channel/listings/" +
                encodeURIComponent(account) +
                "/" +
                encodeURIComponent(x.listing)
              }
            >
              {x.external}
            </Link>{" "}
            · {x.status}
          </p>
        ))}
      </details>
      {q.error && (
        <p role="alert">
          {q.error.message}
          {d && "，当前保留上次结果"}
        </p>
      )}
      {d && (
        <>
          <h2>{d.rows.length} 条搜索趋势</h2>
          <p>
            采集于 {new Date(d.fetched_at).toLocaleString("zh-CN")} · ML
            按周更新
          </p>
          <div className="mbands">
            {d.bands.map(([lo, hi, label], i) => (
              <button
                key={lo}
                disabled={d.rows.length !== 50}
                className={filter === i ? "sel" : ""}
                onClick={() => setFilter(filter === i ? -1 : i)}
              >
                <b>
                  {lo}–{hi} 位
                </b>
                {label}
              </button>
            ))}
          </div>
          <p>
            官方热度指数 未提供。数字为接口返回位置，不能跨组比较热度。
            {d.rows.length !== 50 &&
              "本次不足 50 条，官方未说明短榜分组，保留原顺序。"}{" "}
            <a
              href="https://developers.mercadolibre.cl/es_cl/tendencias"
              target="_blank"
              rel="noreferrer"
            >
              官方说明 ↗
            </a>
          </p>
          <details>
            <summary>
              {!d.available
                ? "浏览器存储不可用"
                : !d.change
                  ? "周度变化 · 尚无上周快照"
                  : "周度变化 新增 " +
                    d.change.added.length +
                    " 持续 " +
                    d.change.kept +
                    " 未再出现 " +
                    d.change.gone.length}
            </summary>
            <p>
              仅在查询成功时保存本浏览器的公开趋势词，按智利周一换周，保留 52
              周。对比相邻周的最后一次结果，按词去重。
            </p>
            {d.change && (
              <>
                <p>新增 {d.change.added.join(" · ") || "无"}</p>
                <p>未再出现 {d.change.gone.join(" · ") || "无"}</p>
              </>
            )}
          </details>
          <input
            placeholder="筛选西语关键词"
            aria-label="筛选西语关键词"
            value={word}
            onChange={(e) => setWord(e.target.value)}
          />
          <table>
            <thead>
              <tr>
                <th>位置</th>
                <th>搜索词</th>
                <th>官方信号</th>
              </tr>
            </thead>
            <tbody>
              {rows?.map((x) => (
                <tr key={x.position}>
                  <td>{x.position}</td>
                  <td>
                    {x.url ? (
                      <a href={x.url} rel="noreferrer" target="_blank">
                        {x.keyword} ↗
                      </a>
                    ) : (
                      x.keyword
                    )}
                  </td>
                  <td>
                    {x.band === null ? "未明确分组" : d.bands[x.band]?.[2]}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          {!rows?.length && (
            <p>{d.rows.length ? "没有匹配词" : "该类目本次未返回关键词"}</p>
          )}
        </>
      )}
    </section>
  );
}
function options(account: string, category: string) {
  return queryOptions({
    queryKey: ["market", account, category],
    queryFn: async ({ signal }) => {
      const result = await get<Trend>(
        "trends?" + new URLSearchParams({ account, category }),
        signal,
      );
      return {
        ...result,
        ...record(
          category,
          result.fetched_at,
          result.rows.map((x) => x.keyword),
        ),
      };
    },
    retry: false,
    staleTime: 3600000,
    refetchOnWindowFocus: false,
  });
}
