import type { ChannelListing, ProductChannelIndex } from "../product-channels/productChannelsDomain";
import { versionEvidence } from "./heroShopUpdates";
import { colorMediaGroups, type HeroVersion } from "./productMediaDomain";

type Group = ReturnType<typeof colorMediaGroups>[number];
type Change = "新增" | "换图" | "沿用" | "补配" | "部分缺图";
export type Photo = {
  version: HeroVersion;
  change: Change;
  hashes: string[];
  bySize: (string | undefined)[];
};
export type AlbumRow = Group & {
  number: string;
  title: string;
  keywords: string;
  photos: Photo[];
};

export function matchesStyle(row: AlbumRow, query: string) {
  return query.trim().toLocaleLowerCase().split(/\s+/).every(word => row.keywords.includes(word));
}

// A release is a snapshot, not a batch. Use the first active release carrying
// a colour to group it and the last available binding for the product view.
export function heroAlbum(groups: Group[], versions: HeroVersion[]) {
  const editions = versions.filter(v => v.status === "ready")
    .sort((a,b) => Date.parse(a.updated_at || a.created_at) - Date.parse(b.updated_at || b.created_at))
    .map(version => ({version, bindings: new Map(version.bindings.map(b => [b.variant_id, b.sha256]))}));
  const multiple = new Set<string>();
  const styles = new Set<string>();
  for (const {style} of groups) {
    if (styles.has(style.style_id)) multiple.add(style.style_id);
    styles.add(style.style_id);
  }
  const rows = groups.map((group, index): AlbumRow => {
    const {style, variant, members} = group;
    const photos: Photo[] = [];
    for (const {version, bindings} of editions) {
      const bySize = members.map(m => bindings.get(m.variant.variant_id));
      const hashes = [...new Set(bySize.filter((sha): sha is string => Boolean(sha)))];
      if (!hashes.length) continue;
      const prior = photos.at(-1);
      const change = !prior ? "新增"
        : bySize.every((sha,i) => sha === prior.bySize[i]) ? "沿用"
        : bySize.some((sha,i) => sha && prior.bySize[i] && sha !== prior.bySize[i]) ? "换图"
        : bySize.some((sha,i) => !sha && prior.bySize[i]) ? "部分缺图" : "补配";
      photos.push({version, bySize, hashes, change});
    }
    const number = String(index + 1).padStart(2, "0");
    const color = variant.dimensions.color || variant.name || variant.variant_key;
    const title = multiple.has(style.style_id) && color !== style.name ? [style.name,color].filter(Boolean).join(" · ") : style.name || color;
    const keywords = [number, style.name, style.style_key, ...members.flatMap(({variant:v}) =>
      [v.internal_sku, v.variant_key, v.name, ...Object.values(v.dimensions)])].join(" ").toLocaleLowerCase();
    return {...group, number, title, photos, keywords};
  });
  const batches = editions.map(({version}) => version).filter(v => rows.some(r => r.photos[0]?.version === v));
  const summaries = new Map(editions.map(({version}) => {
    const photos = rows.flatMap(row => row.photos.filter(p => p.version === version));
    const labels: Change[] = ["新增", "换图", "补配", "部分缺图", "沿用"];
    const counts = labels.map(label => [label, photos.filter(p => p.change === label).length] as const).filter(([,n]) => n > 0);
    const cover = photos.find(p => p.change !== "沿用") ?? photos[0];
    return [version.hero_version_id, {counts, cover:cover?.hashes[0], total:photos.length}];
  }));
  return {rows, batches, summaries, latest:editions.at(-1)?.version};
}
export type Album = ReturnType<typeof heroAlbum>;

export function styleShopRecords(row: AlbumRow, photo: Photo | undefined, index: ProductChannelIndex) {
  const facts = new Map<ChannelListing, {version: HeroVersion; verifiedAt?: string}>();
  for (const candidate of row.photos) {
    const evidence = versionEvidence(index, candidate.version.hero_version_id);
    for (const item of evidence.verified) facts.set(item, {version:candidate.version, verifiedAt:evidence.verifiedAt.get(item)});
    for (const item of evidence.published) facts.set(item, {version:candidate.version});
  }
  const listings = index.listings.flatMap(listing => {
    if (["stopped","archived","external_deleted"].includes(listing.lifecycle_status)) return [];
    const members = listing.effective_members?.length ? listing.effective_members : listing.members;
    const positions = members.map(m => row.members.findIndex(({variant:v}) =>
      (!m.target_product_key || m.target_product_key === index.product_key) &&
      (m.internal_sku ? m.internal_sku === v.internal_sku : Boolean(m.variant_key)) &&
      (!m.variant_key || m.variant_key === v.variant_key)));
    if (!positions.some(i => i >= 0)) return [];
    const fact = facts.get(listing);
    const source = row.photos.find(p => p.version === fact?.version);
    // Mixed-colour listings do not prove which member supplied the cover.
    const comparable = photo && source && positions.every(i => i >= 0 && photo.bySize[i] && source.bySize[i])
      && new Set(positions.map(i => source.bySize[i])).size === 1;
    const same = comparable && positions.every(i => photo.bySize[i] === source.bySize[i]);
    const label = !comparable ? "无法确认" : fact?.verifiedAt
      ? (same ? "核验时同图" : "核验时不同图") : (same ? "发布时同图" : "发布时不同图");
    return [{listing, label, verifiedAt:fact?.verifiedAt, version:fact?.version, same}];
  });
  return index.accounts.map(account => ({
    account, records:listings.filter(r => r.listing.channel_account_key === account.channel_account_key),
  }));
}
