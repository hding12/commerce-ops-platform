import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { apiRequest } from "../../shared/api/client";
import { activeVariants, workspaceEnvelope, heroEnvelope, type Workspace, type HeroVersion } from "../product-media/productMediaDomain";
import { useHeroShopUsage } from "../product-media/useHeroShopUsage";

export function ProductOverview({ productKey, revision }: { productKey: string; revision: string }) {
  const base = `/products/${encodeURIComponent(productKey)}`;
  const [state, setState] = useState<{ workspace?: Workspace; heroes?: HeroVersion[]; error?: boolean }>({});
  const [attempt, setAttempt] = useState(0);
  const shops = useHeroShopUsage(productKey, true);
  useEffect(() => {
    const controller = new AbortController();
    void Promise.all([
      apiRequest(`/api/v1${base}/media-workspace`, { schema: workspaceEnvelope, signal: controller.signal }),
      apiRequest(`/api/v1${base}/hero-versions`, { schema: heroEnvelope, signal: controller.signal }),
    ]).then(([workspace, heroes]) => {
      if (!controller.signal.aborted && workspace.data.product_key === productKey && heroes.data.every(hero => hero.product_key === productKey)) setState({ workspace: workspace.data, heroes: heroes.data });
      else if (!controller.signal.aborted) setState({ error: true });
    }).catch(() => { if (!controller.signal.aborted) setState({ error: true }); });
    return () => controller.abort();
  }, [base, productKey, revision, attempt]);
  const variants = state.workspace ? activeVariants(state.workspace) : [];
  const ready = (id: string) => state.heroes?.find(hero => hero.status === "ready" && hero.bindings.some(binding => binding.variant_id === id));
  const linked = shops.index?.listings.filter(row => row.lifecycle_status === "active" && row.external_listing_id);
  const accounts = linked ? shops.index?.accounts.filter(account => linked.some(row => row.channel_account_key === account.channel_account_key)) : undefined;
  return <section className="product-overview" aria-label="商品概况摘要">
    <div className="overview-specs"><header><h2>颜色与尺码</h2><Link to={`${base}/styles`}>管理规格</Link></header>
      {state.error ? <p role="status">规格概况读取失败 <button type="button" onClick={() => setAttempt(n => n + 1)}>重试</button></p> : !state.workspace ? <p role="status">正在读取规格…</p> : variants.length === 0 ? <Link to={`${base}/styles`}>添加第一个颜色与尺码</Link> : state.workspace.styles.filter(style => style.status === "active").map(style => {
        const rows = variants.filter(row => row.style.style_id === style.style_id);
        if (!rows.length) return null;
        const cover = ready(rows[0]!.variant.variant_id)?.bindings.find(binding => binding.variant_id === rows[0]!.variant.variant_id)?.sha256;
        return <div className="overview-style" key={style.style_id}>{cover ? <img src={`/api/v1${base}/gallery/${cover}?rendition=thumbnail`} alt="" loading="lazy" /> : <div className="overview-no-image">待配图</div>}<div><strong>{style.name}</strong><div className="overview-spec-links">{rows.map(({ variant }) => <Link key={variant.variant_id} to={`${base}/detail-media?variant_id=${encodeURIComponent(variant.variant_id)}`}>{[variant.dimensions.color, variant.dimensions.size].filter(Boolean).join(" · ") || variant.name || variant.variant_key}{(!ready(variant.variant_id) || !variant.detail_media.length) && <span>待配图</span>}</Link>)}</div></div></div>;
      })}
    </div>
    <aside className="overview-next"><h2>店铺与图片</h2>{shops.error ? <p role="status">{shops.error} <button type="button" onClick={shops.retry}>重试</button></p> : accounts ? <><Link to={`${base}/channels`}>{accounts.length ? accounts.map(account => account.display_name).join("、") : "尚无有效店铺关联"}</Link><small>依据本系统关联记录</small></> : <p role="status">正在读取店铺…</p>}
      {state.workspace && <><Link to={`${base}/hero`}>主图 · {variants.filter(row => ready(row.variant.variant_id)).length}/{variants.length} 个规格已配置</Link><Link to={`${base}/detail-media`}>详情图 · {variants.filter(row => row.variant.detail_media.length > 0).length}/{variants.length} 个规格已配置</Link></>}
    </aside>
  </section>;
}
