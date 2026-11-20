import { Link } from "react-router-dom";
import type { useHeroShopUsage } from "./useHeroShopUsage";
const historyStates = new Set(["stopped", "archived", "external_deleted"]);
export function HeroShopUsage({ heroId, usage }: { heroId: string; usage: ReturnType<typeof useHeroShopUsage> }) {
  if (usage.error) return <div className="pm-shop-usage" role="status">{usage.error}<button type="button" onClick={usage.retry}>重试店铺查询</button></div>;
  if (!usage.index) return <p className="pm-shop-usage" role="status">正在读取使用店铺…</p>;
  const replacements = usage.index.listings.filter(row => row.media_replacements?.some(record => record.hero_version_id === heroId));
  const matches = usage.index.listings.filter(row => row.frozen_hero_version_refs?.includes(heroId));
  const current = matches.filter(row => row.external_listing_id && row.lifecycle_status === "active");
  const history = matches.filter(row => historyStates.has(row.lifecycle_status));
  const uncertain = matches.filter(row => !current.includes(row) && !history.includes(row));
  const unknown = usage.index.listings.filter(row => !historyStates.has(row.lifecycle_status) && (!row.frozen_hero_version_refs?.length));
  const group = (rows: typeof matches) => [...new Set(rows.map(row => row.channel_account_key))].map(key => {
    const account = usage.index!.accounts.find(row => row.channel_account_key === key);
    const listings = rows.filter(row => row.channel_account_key === key);
    return <div key={key} className="pm-shop-row"><strong>{account?.display_name ?? key}</strong><span>{account?.channel === "paris" ? "Paris" : "Mercado Libre"}</span><div>{listings.map(row => <Link key={row.listing_key} to={`/channel/listings/${encodeURIComponent(key)}/${encodeURIComponent(row.listing_key)}`}>{row.external_listing_id || "尚无渠道编号"}</Link>)}</div></div>;
  });
  return <section className="pm-shop-usage" aria-label="主图使用店铺">
    <h3>店铺使用记录{current.length > 0 && <span>{new Set(current.map(row => row.channel_account_key)).size}</span>}</h3>
    {current.length ? group(current) : replacements.length === 0 && <p>暂无可确认的有效店铺关联</p>}
    {replacements.length > 0 && <div><h4>图片替换记录</h4>{replacements.map(row => <div key={row.listing_key}>{group([row])}<span>{row.media_replacements?.filter(record => record.hero_version_id === heroId).map(record => ({succeeded: "已提交，待核验渠道图片", failed: "替换失败", unknown: "结果不确定，待核对", canceled: "已取消", needs_review: "待核对", reconciling: "核对中", queued: "等待执行", sending: "提交中"}[record.status] ?? "待核对")).join(" · ")}</span></div>)}</div>}
    {uncertain.length > 0 && <details><summary>待核对的关联 · {uncertain.length}</summary>{group(uncertain)}</details>}
    {history.length > 0 && <details><summary>历史关联 · {history.length}</summary>{group(history)}</details>}
    {unknown.length > 0 && <p>另有 {unknown.length} 条渠道链接缺少主图版本记录，无法判断是否使用此版本。</p>}
    <small>本地发布记录 · 未实时核验店铺图片</small>
  </section>;
}
