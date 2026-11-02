export type SizeVariantOption = {
  variant_id: string;
  variant_key: string;
  internal_sku: string;
  style_id: string;
  style_key: string;
  style_name: string;
  label: string;
  dimensions: { color: string | null; size: string | null };
  detail_media: Array<{ sha256: string; filename: string | null }>;
};

export type SizeWorkspace = { product_key: string; revision_id: string; options: SizeVariantOption[] };
export type SizeHero = { hero_version_id: string; product_key: string; version_name: string; status: string; bindings: Array<{ variant_id: string; sha256: string }> };
export type SizeConfigurationBody = {
  expected_revision_id: string;
  source_variant_ids: string[];
  sizes: string[];
  hero_version_id: string;
  source_colors: Record<string, string>;
  retire_variant_ids: string[];
};
export type PendingSizeConfiguration = {
  version: 1;
  productKey: string;
  actor: string;
  key: string;
  sources: SizeVariantOption[];
  options: SizeVariantOption[];
  body: SizeConfigurationBody;
};

const text = (value: unknown) => typeof value === "string" ? value.normalize("NFKC").trim() : "";
const object = (value: unknown): value is Record<string, unknown> => Boolean(value && typeof value === "object" && !Array.isArray(value));
const dataOf = (payload: unknown): unknown => object(payload) && "data" in payload ? payload.data : payload;
const ONE_SIZE_ALIASES = new Set(["one_size", "onesize", "one size", "unica", "única", "talla unica", "talla única"]);

export function canonicalSizeKey(value: unknown): string {
  const key = text(value).replace(/\s+/gu, " ").toLocaleLowerCase("es");
  return ONE_SIZE_ALIASES.has(key) ? "one_size" : key;
}

export function parseProductSizes(value: string): string[] {
  const sizes = text(value).split(/[,，;；、\n]+/u).map((chunk) => chunk.trim()).filter(Boolean)
    .flatMap((chunk) => canonicalSizeKey(chunk) === "one_size" ? [chunk] : chunk.split(/\s+/u).filter(Boolean));
  if (!sizes.length) throw new Error("请填写尺码，例如 S M L XL 2XL。");
  if (sizes.length > 200 || sizes.some((size) => size.length > 80)) throw new Error("尺码过多或名称过长。");
  if (new Set(sizes.map(canonicalSizeKey)).size !== sizes.length) throw new Error("尺码不能重复，请合并重复项。");
  return sizes;
}

/** Normalize the frozen media-workspace API projection; malformed active rows fail closed. */
export function normalizeSizeWorkspace(payload: unknown, expectedProductKey: string): SizeWorkspace | null {
  const data = dataOf(payload);
  if (!object(data) || data.product_key !== expectedProductKey || !text(data.revision_id) || !Array.isArray(data.styles)) return null;
  const options: SizeVariantOption[] = [];
  for (const rawStyle of data.styles) {
    if (!object(rawStyle) || !text(rawStyle.style_key) || !["active", "archived"].includes(String(rawStyle.status))) return null;
    if (rawStyle.status === "archived") continue;
    if (!text(rawStyle.style_id) || !Array.isArray(rawStyle.variants)) return null;
    for (const raw of rawStyle.variants) {
      if (!object(raw) || !["active", "archived"].includes(String(raw.status))) return null;
      if (raw.status === "archived") continue;
      if (!text(raw.variant_id) || !text(raw.variant_key) || !(raw.internal_sku === null || typeof raw.internal_sku === "string")
        || !object(raw.dimensions) || !Array.isArray(raw.detail_media)) return null;
      const detailMedia: SizeVariantOption["detail_media"] = [];
      for (const media of raw.detail_media) {
        if (!object(media) || !/^[a-f0-9]{64}$/.test(text(media.sha256))
          || !(media.filename === null || typeof media.filename === "string")) return null;
        detailMedia.push({ sha256: text(media.sha256), filename: text(media.filename) || null });
      }
      const color = raw.dimensions.color === undefined ? null : text(raw.dimensions.color);
      const size = raw.dimensions.size === undefined ? null : text(raw.dimensions.size);
      if ((raw.dimensions.color !== undefined && typeof raw.dimensions.color !== "string")
        || (raw.dimensions.size !== undefined && typeof raw.dimensions.size !== "string")) return null;
      options.push({
        variant_id: text(raw.variant_id), variant_key: text(raw.variant_key), internal_sku: text(raw.internal_sku),
        style_id: text(rawStyle.style_id), style_key: text(rawStyle.style_key), style_name: text(rawStyle.name),
        label: text(raw.name) || text(raw.variant_key) || text(raw.variant_id),
        dimensions: { color: color || null, size: size || null }, detail_media: detailMedia,
      });
    }
  }
  return { product_key: expectedProductKey, revision_id: text(data.revision_id), options };
}

/** Normalize the frozen hero-versions endpoint DTO; only READY versions are selectable. */
export function normalizeSizeHeroes(payload: unknown, expectedProductKey: string): SizeHero[] | null {
  const data = dataOf(payload);
  if (!Array.isArray(data)) return null;
  const heroes: SizeHero[] = [];
  for (const raw of data) {
    if (!object(raw) || raw.product_key !== expectedProductKey || !text(raw.hero_version_id)
      || typeof raw.version_name !== "string" || !["draft", "ready", "archived"].includes(String(raw.status)) || !Array.isArray(raw.bindings)) return null;
    const bindings: SizeHero["bindings"] = [];
    for (const binding of raw.bindings) {
      if (!object(binding) || !text(binding.variant_id) || !/^[a-f0-9]{64}$/.test(text(binding.sha256))) return null;
      bindings.push({ variant_id: text(binding.variant_id), sha256: text(binding.sha256) });
    }
    if (raw.status === "ready") heroes.push({ hero_version_id: text(raw.hero_version_id), product_key: expectedProductKey,
      version_name: text(raw.version_name) || text(raw.hero_version_id), status: "ready", bindings });
  }
  return heroes;
}

const colorKey = (value: unknown) => text(value).toLocaleLowerCase("es");

export function groupSizeSources(options: SizeVariantOption[]): SizeVariantOption[] {
  const groups = new Map<string, SizeVariantOption[]>();
  for (const option of options) {
    const key = JSON.stringify([option.style_key, colorKey(option.dimensions.color)]);
    groups.set(key, [...(groups.get(key) ?? []), option]);
  }
  const out: SizeVariantOption[] = [];
  for (const rows of groups.values()) {
    const sizes = new Map<string, SizeVariantOption[]>();
    for (const row of rows) {
      const key = canonicalSizeKey(row.dimensions.size);
      sizes.set(key, [...(sizes.get(key) ?? []), row]);
    }
    const duplicate = [...sizes.values()].find((items) => items.length > 1);
    if (duplicate) { out.push(...duplicate); continue; }
    out.push(rows.find((row) => !canonicalSizeKey(row.dimensions.size)) ?? rows[0]!);
  }
  return out;
}

export function hasDuplicateSizeSources(sources: SizeVariantOption[]): boolean {
  const seen = new Set<string>();
  return sources.some((source) => {
    const size = canonicalSizeKey(source.dimensions.size);
    if (!size) return false;
    const key = JSON.stringify([source.style_key, colorKey(source.dimensions.color), size]);
    if (seen.has(key)) return true;
    seen.add(key);
    return false;
  });
}

export function retirableSizeVariants(sources: SizeVariantOption[], options: SizeVariantOption[], sizes: string[]): SizeVariantOption[] {
  const targets = new Set(sizes.map(canonicalSizeKey));
  const groups = new Set(sources.map((source) => JSON.stringify([source.style_key, colorKey(source.dimensions.color)])));
  return options.filter((option) => Boolean(canonicalSizeKey(option.dimensions.size))
    && !targets.has(canonicalSizeKey(option.dimensions.size))
    && groups.has(JSON.stringify([option.style_key, colorKey(option.dimensions.color)])));
}

export function automaticSizeRetireVariantIds(sources: SizeVariantOption[]): string[] {
  return sources.filter((source) => !canonicalSizeKey(source.dimensions.size)).map((source) => source.variant_id).sort();
}

export function sizeConfigurationPreview(options: SizeVariantOption[], sources: SizeVariantOption[], sizes: string[], retireIds: string[]) {
  if (!sources.length) throw new Error("请至少选择一组款式与颜色。");
  if (hasDuplicateSizeSources(sources)) throw new Error("同一款式与颜色已选择多个等价尺码 SKU，请二选一后再继续。");
  if (sources.length * sizes.length > 200) throw new Error("一次最多生成 200 个目标 SKU。");
  const candidates = retirableSizeVariants(sources, options, sizes);
  const allowed = new Set(candidates.map((option) => option.variant_id));
  const optional = retireIds.filter((id) => allowed.has(id));
  const automatic = automaticSizeRetireVariantIds(sources);
  let reused = 0;
  for (const source of sources) for (const size of sizes) {
    if (options.some((option) => option.style_key === source.style_key
      && colorKey(option.dimensions.color) === colorKey(source.dimensions.color)
      && canonicalSizeKey(option.dimensions.size) === canonicalSizeKey(size))) reused += 1;
  }
  const target = sources.length * sizes.length;
  const retire_variant_ids = [...new Set([...automatic, ...optional])].sort();
  return { target, reused, created: target - reused, retired: retire_variant_ids.length,
    final: options.length + target - reused - retire_variant_ids.length, candidates, retire_variant_ids };
}

export function planSizeConfigurationTargets(options: SizeVariantOption[], sources: SizeVariantOption[], sizes: string[]) {
  return sources.flatMap((source) => sizes.map((size) => {
    const existing = options.find((option) => option.style_key === source.style_key
      && colorKey(option.dimensions.color) === colorKey(source.dimensions.color)
      && canonicalSizeKey(option.dimensions.size) === canonicalSizeKey(size));
    return {
      key: JSON.stringify([source.style_key, colorKey(source.dimensions.color), canonicalSizeKey(size)]),
      label: `${source.style_name || source.style_key} · ${source.dimensions.color || "未设置颜色"} · ${size}`,
      existing: existing ?? null,
    };
  }));
}

export function validateSizeConfigurationResult(payload: unknown, body: SizeConfigurationBody) {
  const value = dataOf(payload);
  if (!object(value) || !Array.isArray(value.assignments) || !text(value.revision_id)
    || !text(value.hero_version_id) || !Number.isInteger(value.created_count) || !Number.isInteger(value.reused_count)
    || !Number.isInteger(value.retired_count) || Number(value.created_count) < 0 || Number(value.reused_count) < 0
    || Number(value.retired_count) < 0 || typeof value.no_op !== "boolean" || typeof value.replayed !== "boolean"
    || Number(value.created_count) + Number(value.reused_count) !== value.assignments.length) return null;
  const assignments = value.assignments;
  if (assignments.length !== body.source_variant_ids.length * body.sizes.length
    || assignments.some((item) => !object(item) || !text(item.source_variant_id) || !text(item.variant_id)
      || !text(item.internal_sku) || !body.source_variant_ids.includes(text(item.source_variant_id))
      || !body.sizes.some((size) => canonicalSizeKey(size) === canonicalSizeKey(item.size)))) return null;
  const identities = assignments.map((item) => JSON.stringify([text(item.source_variant_id), canonicalSizeKey(item.size)]));
  if (new Set(identities).size !== identities.length) return null;
  return value as { revision_id: string; assignments: Array<{ source_variant_id: string; variant_id: string; internal_sku: string; size: string }>; created_count: number; reused_count: number; retired_count: number; no_op: boolean; replayed: boolean; hero_version_id: string };
}

export function parsePendingSizeConfiguration(raw: string | null, productKey: string, actor: string): PendingSizeConfiguration | null {
  if (!raw) return null;
  try {
    const value: unknown = JSON.parse(raw);
    if (!object(value) || Object.keys(value).sort().join(",") !== "actor,body,key,options,productKey,sources,version"
      || value.version !== 1 || value.productKey !== productKey || value.actor !== actor
      || !text(value.key) || !Array.isArray(value.sources) || !Array.isArray(value.options) || !object(value.body)) return null;
    const body = value.body;
    if (Object.keys(body).sort().join(",") !== "expected_revision_id,hero_version_id,retire_variant_ids,sizes,source_colors,source_variant_ids") return null;
    if (!text(body.expected_revision_id) || !Array.isArray(body.source_variant_ids) || !body.source_variant_ids.length
      || body.source_variant_ids.some((id) => !text(id)) || !Array.isArray(body.sizes) || !body.sizes.length
      || body.sizes.some((size) => !text(size)) || !text(body.hero_version_id) || !object(body.source_colors)
      || !Array.isArray(body.retire_variant_ids) || body.retire_variant_ids.some((id) => !text(id))) return null;
    if (new Set(body.source_variant_ids as string[]).size !== body.source_variant_ids.length
      || new Set(body.sizes.map(canonicalSizeKey)).size !== body.sizes.length
      || new Set(body.retire_variant_ids as string[]).size !== body.retire_variant_ids.length
      || (body.sizes as string[]).some((size) => size.length > 80) || body.sizes.length > 200
      || (body.source_variant_ids as string[]).length * body.sizes.length > 200) return null;
    const bodySourceIds = body.source_variant_ids as string[];
    if (Object.entries(body.source_colors).some(([id, color]) => !bodySourceIds.includes(id) || !text(color))) return null;
    const sources = value.sources as unknown[];
    const options = value.options as unknown[];
    const validOption = (item: unknown): item is SizeVariantOption => object(item) && Boolean(text(item.variant_id)) && Boolean(text(item.variant_key))
      && typeof item.internal_sku === "string" && Boolean(text(item.style_id)) && Boolean(text(item.style_key))
      && typeof item.style_name === "string" && typeof item.label === "string" && object(item.dimensions)
      && (item.dimensions.color === null || typeof item.dimensions.color === "string")
      && (item.dimensions.size === null || typeof item.dimensions.size === "string") && Array.isArray(item.detail_media)
      && item.detail_media.every((media) => object(media) && /^[a-f0-9]{64}$/.test(text(media.sha256))
        && (media.filename === null || typeof media.filename === "string"));
    if (!sources.length || !options.length || !sources.every(validOption) || !options.every(validOption)
      || (sources as SizeVariantOption[]).map((source) => source.variant_id).join("\u001f") !== (body.source_variant_ids as string[]).join("\u001f")
      || (sources as SizeVariantOption[]).some((source) => !(options as SizeVariantOption[]).some((option) => option.variant_id === source.variant_id))) return null;
    return value as PendingSizeConfiguration;
  } catch { return null; }
}
