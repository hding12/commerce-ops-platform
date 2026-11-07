export type IntakeAsset = { media_id: string; filename: string; mime_type: string; width: number; height: number; thumbnail_url?: string };
export type ProductType = { product_type_key: string; label_es: string };
export type IntakeSession = {
  session_id: string; status: string; version: number; created_at?: string; updated_at?: string;
  natural_language: string | null; proposal_source: string | null;
  ai: { status: string; run_id: string | null; model?: string | null; started_at?: string | null; finished_at?: string | null; errors: string[]; warnings: string[] };
  proposal: Record<string, unknown> | null; media: { assets: IntakeAsset[] };
  product_types: ProductType[]; capabilities: string[];
  diagnostics: Record<string, unknown>; category_catalog: unknown[];
  field_repair?: unknown; recovery?: Record<string, unknown>;
};
export type IntakeFileIntent = { name: string; size: number; lastModified: number; type: string; sha256: string };
export type CreateIntent = { version: 1; actor: string; description: string; files: IntakeFileIntent[]; key: string };
export type AiIntent = { version: 1; actor: string; sessionId: string; key: string; body: { expected_version: number; product_type_key: string | null }; runId: string };
export type MutationIntent = { version: 1; actor: string; sessionId: string; key: string; method: "review" | "validate" | "apply" | "media" | "recovery" | "cancel"; body: Record<string, unknown>; files?: IntakeFileIntent[]; variantId?: string | null; runId?: string };

const isObject = (value: unknown): value is Record<string, unknown> => Boolean(value && typeof value === "object" && !Array.isArray(value));
export const unwrapData = (value: unknown): unknown => isObject(value) && "data" in value ? value.data : value;
export const opaqueToken = (value: unknown): value is string => typeof value === "string" && /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/.test(value);
export const supportedImageTypes = ["image/jpeg", "image/png", "image/webp"] as const;

export function normalizeSession(payload: unknown, expectedId: string): IntakeSession | null {
  const data = unwrapData(payload);
  if (!isObject(data) || data.session_id !== expectedId || !opaqueToken(data.session_id)
    || typeof data.status !== "string" || !Number.isSafeInteger(data.version) || Number(data.version) < 0
    || !(data.natural_language === null || typeof data.natural_language === "string")
    || !(data.proposal_source === null || typeof data.proposal_source === "string")
    || !(data.proposal === null || isObject(data.proposal)) || !isObject(data.ai) || typeof data.ai.status !== "string"
    || !(data.ai.run_id === null || typeof data.ai.run_id === "string") || !Array.isArray(data.ai.errors) || !Array.isArray(data.ai.warnings)
    || !isObject(data.media) || !Array.isArray(data.media.assets) || !Array.isArray(data.product_types)
    || !Array.isArray(data.capabilities) || data.capabilities.some((item) => typeof item !== "string")) return null;
  const assets: IntakeAsset[] = [];
  for (const asset of data.media.assets) {
    if (!isObject(asset) || !opaqueToken(asset.media_id) || typeof asset.filename !== "string"
      || typeof asset.mime_type !== "string" || !Number.isFinite(asset.width) || !Number.isFinite(asset.height)) return null;
    assets.push({ media_id: asset.media_id, filename: asset.filename, mime_type: asset.mime_type,
      width: Number(asset.width), height: Number(asset.height), ...(typeof asset.thumbnail_url === "string" ? { thumbnail_url: asset.thumbnail_url } : {}) });
  }
  const productTypes: ProductType[] = [];
  for (const item of data.product_types) {
    if (!isObject(item) || typeof item.product_type_key !== "string" || !item.product_type_key
      || typeof item.label_es !== "string") return null;
    productTypes.push({ product_type_key: item.product_type_key, label_es: item.label_es });
  }
  return { session_id: data.session_id, status: data.status, version: Number(data.version),
    ...(typeof data.created_at === "string" ? { created_at: data.created_at } : {}),
    ...(typeof data.updated_at === "string" ? { updated_at: data.updated_at } : {}),
    natural_language: data.natural_language, proposal_source: data.proposal_source,
    ai: { status: data.ai.status, run_id: typeof data.ai.run_id === "string" ? data.ai.run_id : null,
      ...(typeof data.ai.model === "string" || data.ai.model === null ? { model: data.ai.model as string | null } : {}),
      ...(typeof data.ai.started_at === "string" || data.ai.started_at === null ? { started_at: data.ai.started_at as string | null } : {}),
      ...(typeof data.ai.finished_at === "string" || data.ai.finished_at === null ? { finished_at: data.ai.finished_at as string | null } : {}),
      errors: data.ai.errors.filter((value): value is string => typeof value === "string"),
      warnings: data.ai.warnings.filter((value): value is string => typeof value === "string") },
    proposal: data.proposal, media: { assets }, product_types: productTypes,
    capabilities: data.capabilities as string[],
    diagnostics: isObject(data.diagnostics) ? data.diagnostics : { errors: [], warnings: [], structure_issues: [] },
    category_catalog: Array.isArray(data.category_catalog) ? data.category_catalog : [],
    ...(Object.prototype.hasOwnProperty.call(data, "field_repair") ? { field_repair: data.field_repair } : {}),
    ...(isObject(data.recovery) ? { recovery: data.recovery } : {}) };
}

export function parseValueJson(text: unknown): Record<string, unknown> | null {
  if (typeof text !== "string") return null;
  try {
    const value: unknown = JSON.parse(text);
    return isObject(value) ? value : null;
  } catch { return null; }
}

export function fieldDisplayText(field: Record<string, unknown>): string {
  const value = parseValueJson(field.value_json);
  if (!value || value.state === "unset" || value.state === "not_applicable") return "";
  if (value.state === "value") {
    const inner = value.value;
    if (isObject(inner) && typeof inner.value === "string" && inner.locale) return inner.value;
    if (inner !== null && inner !== undefined && typeof inner !== "object") return String(inner);
    if (isObject(inner) && typeof inner.code === "string") return inner.code;
  }
  if (typeof value.es === "string") return value.es;
  const entries = Object.entries(value);
  if (entries.length === 1 && entries[0] && entries[0][1] !== null && typeof entries[0][1] !== "object") return String(entries[0][1]);
  return JSON.stringify(value);
}

export function editFieldValueJson(originalValueJson: unknown, editedText: string, manualSource = false): string {
  if (manualSource) return JSON.stringify({ manual_text: editedText });
  const value = parseValueJson(originalValueJson);
  if (!value) throw new Error("字段原值格式无法识别，已禁止覆盖。");
  if (value.state === "value" && isObject(value.value) && value.value.locale && typeof value.value.value === "string") {
    value.value.value = editedText;
  } else if (typeof value.es === "string") value.es = editedText;
  else {
    const entries = Object.entries(value);
    if (entries.length === 1 && entries[0] && entries[0][1] !== null && typeof entries[0][1] !== "object") value[entries[0][0]] = editedText;
    else value.es = editedText;
  }
  return JSON.stringify(value);
}

export function parseMutationIntent(raw: string | null, actor: string, sessionId: string): MutationIntent | null {
  if (!raw || !actor || !opaqueToken(sessionId)) return null;
  try {
    const value: unknown = JSON.parse(raw);
    const allowedKeys = ["actor", "body", "files", "key", "method", "runId", "sessionId", "variantId", "version"];
    const requiredKeys = ["actor", "body", "key", "method", "sessionId", "version"];
    if (!isObject(value) || Object.keys(value).some((key) => !allowedKeys.includes(key)) || requiredKeys.some((key) => !Object.prototype.hasOwnProperty.call(value, key))
      || value.version !== 1 || value.actor !== actor || value.sessionId !== sessionId || typeof value.key !== "string" || !/^[a-f0-9]{32}$/.test(value.key)
      || !["review", "validate", "apply", "media", "recovery", "cancel"].includes(String(value.method)) || !isObject(value.body)
      || !(value.variantId === undefined || value.variantId === null || opaqueToken(value.variantId)) || !(value.runId === undefined || opaqueToken(value.runId))
      || !(value.files === undefined || Array.isArray(value.files))) return null;
    const body = value.body;
    if (!Number.isSafeInteger(body.expected_version) || Number(body.expected_version) < 0) return null;
    if (value.method === "review" && (Object.keys(body).sort().join(",") !== "action,expected_version,params" || typeof body.action !== "string" || !isObject(body.params))) return null;
    if (value.method === "validate" || value.method === "recovery" || value.method === "cancel") {
      if (Object.keys(body).sort().join(",") !== "expected_version") return null;
      if (value.method === "cancel" && !opaqueToken(value.runId)) return null;
    }
    if (value.method === "apply" && (Object.keys(body).sort().join(",") !== "expected_version,warnings_confirmed" || typeof body.warnings_confirmed !== "boolean")) return null;
    if (value.method === "media" && (Object.keys(body).sort().join(",") !== "expected_version,role" || body.role !== "detail" || !Array.isArray(value.files) || value.files.length === 0)) return null;
    if (value.files !== undefined && value.files.some((file) => !isObject(file) || Object.keys(file).sort().join(",") !== "lastModified,name,sha256,size,type"
      || typeof file.name !== "string" || typeof file.type !== "string" || !Number.isSafeInteger(file.size) || Number(file.size) < 1
      || !Number.isSafeInteger(file.lastModified) || typeof file.sha256 !== "string" || !/^[a-f0-9]{64}$/.test(file.sha256))) return null;
    return value as unknown as MutationIntent;
  } catch { return null; }
}

export function createResponseSessionId(payload: unknown): string | null {
  const data = unwrapData(payload);
  return isObject(data) && opaqueToken(data.session_id) ? data.session_id : null;
}

export function validateImageFacts(facts: { mimeType: string; decoded: boolean; width: number; height: number }) {
  const issues: string[] = [];
  if (!(supportedImageTypes as readonly string[]).includes(facts.mimeType)) return ["format_unsupported"];
  if (!facts.decoded || !Number.isFinite(facts.width) || !Number.isFinite(facts.height) || facts.width <= 0 || facts.height <= 0) return ["decode_failed"];
  if (facts.width < 800 || facts.height < 800) issues.push("dimensions_too_small");
  if (facts.width > facts.height) issues.push("orientation_invalid");
  return issues;
}

export function parseCreateIntent(raw: string | null, actor: string): CreateIntent | null {
  if (!raw || !actor) return null;
  try {
    const value: unknown = JSON.parse(raw);
    if (!isObject(value) || Object.keys(value).sort().join(",") !== "actor,description,files,key,version"
      || value.version !== 1 || value.actor !== actor || typeof value.description !== "string"
      || typeof value.key !== "string" || !/^[a-f0-9]{32}$/.test(value.key) || !Array.isArray(value.files)) return null;
    const files: IntakeFileIntent[] = [];
    for (const file of value.files) {
      if (!isObject(file) || typeof file.name !== "string" || !Number.isSafeInteger(file.size) || Number(file.size) < 1
        || !Number.isSafeInteger(file.lastModified) || typeof file.type !== "string" || typeof file.sha256 !== "string"
        || !/^[a-f0-9]{64}$/.test(file.sha256)) return null;
      files.push({ name: file.name, size: Number(file.size), lastModified: Number(file.lastModified), type: file.type, sha256: file.sha256 });
    }
    return { version: 1, actor, description: value.description, files, key: value.key };
  } catch { return null; }
}

export function parseAiIntent(raw: string | null, actor: string, sessionId: string): AiIntent | null {
  if (!raw || !actor || !opaqueToken(sessionId)) return null;
  try {
    const value: unknown = JSON.parse(raw);
    if (!isObject(value) || Object.keys(value).sort().join(",") !== "actor,body,key,runId,sessionId,version"
      || value.version !== 1 || value.actor !== actor || value.sessionId !== sessionId
      || typeof value.key !== "string" || !/^[a-f0-9]{32}$/.test(value.key)
      || !opaqueToken(value.runId) || !isObject(value.body) || !Number.isSafeInteger(value.body.expected_version)
      || !(value.body.product_type_key === null || typeof value.body.product_type_key === "string")) return null;
    return value as unknown as AiIntent;
  } catch { return null; }
}

export function createSessionId(actor: string, key: string): Promise<string> {
  return tokenFromKey("session", actor, key);
}
export function createRunId(actor: string, key: string): Promise<string> {
  return tokenFromKey("ai-run", actor, key);
}
async function tokenFromKey(kind: string, actor: string, key: string) {
  const bytes = new TextEncoder().encode(`${kind}\0${actor.trim()}\0${key}`);
  const digest = await crypto.subtle.digest("SHA-256", bytes);
  const hex = Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, "0")).join("");
  return `${kind}-${hex.slice(0, 48)}`;
}
