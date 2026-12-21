import { versionEvidence } from "./heroShopUpdates";
import { Link } from "react-router-dom";
import type { useHeroShopUsage } from "./useHeroShopUsage";

export function HeroShopUsage({ heroId, usage, archived }: { archived?:boolean; heroId: string; usage: ReturnType<typeof useHeroShopUsage> }) {
  if (usage.error) return <div className="pm-shop-usage" role="status">{usage.error}<button type="button" onClick={usage.retry}>重试店铺查询</button></div>;
  if (!usage.index) return <p className="pm-shop-usage" role="status">正在读取使用店铺…</p>;
  const replacements = usage.index.listings.filter(row => row.media_replacements?.some(record => record.hero_version_id === heroId));
  const {verified,verifiedAt,published,uncertain,history,unknown}=versionEvidence(usage.index,heroId);
  const group = (rows: typeof verified) => [...new Set(rows.map(row => row.channel_account_key))].map(key => {
    const account = usage.index!.accounts.find(row => row.channel_account_key === key);
    const listings = rows.filter(row => row.channel_account_key === key);
    return <div key={key} className="pm-shop-row">
      <strong>{account?.display_name ?? key}</strong>
      <span>{account?.channel === "paris" ? "Paris" : "Mercado Libre"}</span>
      <details open={listings.length===1}>
        <summary>{listings.length} 条刊登</summary>
        <div>{listings.map(row=>{
          const stamp=verifiedAt.get(row);
          return <span key={row.listing_key}>
            <Link to={`/channel/listings/${encodeURIComponent(key)}/${encodeURIComponent(row.listing_key)}`}>{row.external_listing_id || "尚无渠道编号"}</Link>
            {stamp && <time dateTime={stamp}>核验于 {new Date(stamp).toLocaleString("zh-CN",{dateStyle:"short",timeStyle:"short"})}</time>}
          </span>;
        })}</div>
      </details>
    </div>;
  });
  return <section className="pm-shop-usage" aria-label="主图使用店铺">
    {verified.length>0 && <div className="pm-confirmed"><h3>{archived?"最近一次核验仍在使用":"已核验使用"} · {new Set(verified.map(row=>row.channel_account_key)).size} 家店铺</h3>{group(verified)}</div>}
    {published.length>0 && <div><h3>仅有发布记录 · 当前主图未核验</h3>{group(published)}</div>}
    {!verified.length&&!published.length&&!replacements.length&&!uncertain.length&&<p>暂无可确认的有效店铺关联</p>}
    {replacements.length > 0 && <div><h4>图片替换记录</h4>{replacements.map(row => <div key={row.listing_key}>{group([row])}<span>{row.media_replacements?.filter(record => record.hero_version_id === heroId).map(record => ({succeeded: "已提交，待核验渠道图片", failed: "替换失败", unknown: "结果不确定，待核对", canceled: "已取消", needs_review: "待核对", reconciling: "核对中", queued: "等待执行", sending: "提交中"}[record.status] ?? "待核对")).join(" · ")}</span></div>)}</div>}
    {uncertain.length > 0 && <details><summary>待核对的关联 · {uncertain.length}</summary>{group(uncertain)}</details>}
    {history.length > 0 && <details><summary>历史关联 · {history.length}</summary>{group(history)}</details>}
    {unknown.length > 0 && <p>另有 {unknown.length} 条渠道链接缺少主图版本记录，无法判断是否使用此版本。</p>}
  </section>;
}
