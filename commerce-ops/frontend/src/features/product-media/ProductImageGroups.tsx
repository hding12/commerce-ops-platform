import { Link } from "react-router-dom";
import { activeVariants, type GalleryAsset, type HeroVersion, type Workspace } from "./productMediaDomain";
export function HeroImageGroups({ version, actives, imageUrl, onPreview }: { version: HeroVersion; actives: ReturnType<typeof activeVariants>; imageUrl: (sha: string) => string; onPreview: (sha: string, label: string) => void }) {
  const groups = new Map<string, typeof actives>();
  for (const row of actives) {
    const sha = version.bindings.find(binding => binding.variant_id === row.variant.variant_id)?.sha256 ?? "";
    groups.set(sha, [...(groups.get(sha) ?? []), row]);
  }
  return <div className="pm-image-groups">{[...groups].map(([sha, rows]) => <article className="pm-image-group" key={sha || "unassigned"}>
    {sha ? <button type="button" className="pm-group-image" onClick={() => onPreview(sha, version.version_name)} aria-label={`预览${version.version_name}，适用 ${rows.length} 个规格`}><img src={`${imageUrl(sha)}?rendition=thumbnail`} alt="" /></button> : <div className="pm-group-missing">尚未配图</div>}
    <strong>{[...new Set(rows.map(row => row.style.name))].join("、")}</strong><div className="pm-spec-chips">{rows.map(({ variant }) => <span key={variant.variant_id}>{[variant.dimensions.color, variant.dimensions.size].filter(Boolean).join(" · ") || variant.name || variant.variant_key}</span>)}</div>
    <details><summary>规格明细 · {rows.length}</summary>{rows.map(({ variant }) => <p key={variant.variant_id}>{variant.name || variant.variant_key} · {variant.internal_sku || "未分配 SKU"}</p>)}</details>
  </article>)}</div>;
}
export function AssetUsage({ asset, workspace, versions, productKey }: { asset: GalleryAsset; workspace: Workspace; versions: HeroVersion[]; productKey: string }) {
  const base = `/products/${encodeURIComponent(productKey)}`;
  const heroes = versions.filter(version => version.bindings.some(binding => binding.sha256 === asset.sha256));
  const specs = workspace.styles.flatMap(style => style.variants.filter(variant => variant.detail_media.some(media => media.sha256 === asset.sha256)).map(variant => ({ style, variant })));
  return <><span>{heroes.length || specs.length ? `主图 ${heroes.length} 个版本 · 详情图 ${specs.length} 个规格` : "尚未使用"}</span>
    <details><summary>用途与文件信息</summary>{heroes.map(hero => <Link key={hero.hero_version_id} to={`${base}/hero?hero_version_id=${encodeURIComponent(hero.hero_version_id)}`}>{hero.version_name}{hero.status === "archived" ? "（历史）" : ""}</Link>)}{specs.map(({ style, variant }) => <Link key={variant.variant_id} to={`${base}/detail-media?variant_id=${encodeURIComponent(variant.variant_id)}`}>{style.name} · {variant.name || variant.variant_key}{variant.status !== "active" || style.status !== "active" ? "（历史）" : ""}</Link>)}<p>{asset.image_format.toUpperCase()} · {asset.width} × {asset.height} · {Math.ceil(asset.byte_size / 1024)} KB</p><code>{asset.sha256.slice(0, 12)}…</code></details></>;
}
