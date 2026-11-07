export type JsonObject = Record<string, unknown>;
export type GridField = {
  id: string;
  name?: string;
  description_zh?: string;
  value_type: string;
  required?: boolean;
  read_only?: boolean;
  multivalued?: boolean;
  values?: Array<{ id: string; name?: string }>;
  units?: Array<string | { id: string; name?: string }>;
  supported_measure_types?: string[];
  [key: string]: unknown;
};
export type GridRow = Record<string, unknown>;
export type GridSchema = {
  category_id?: string;
  domain_id?: string;
  site_id?: string;
  enabled?: boolean;
  required?: boolean;
  supported?: boolean;
  unsupported_reason?: string | null;
  missing_template_attribute_ids?: string[];
  template_attributes: GridField[];
  filter_fields: GridField[];
  row_fields: GridField[];
  supported_measure_types: string[];
  validation_errors?: Array<{ field?: string; reason?: string; message?: string }>;
  unsupported?: GridField[];
  [key: string]: unknown;
};

const TOKEN = /^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$/;
export const isSafeToken = (value: unknown): value is string => typeof value === "string" && TOKEN.test(value);
export const isObject = (value: unknown): value is JsonObject => Boolean(value && typeof value === "object" && !Array.isArray(value));
export const dataOf = (payload: unknown): unknown => isObject(payload) && "data" in payload ? payload.data : payload;
export const textValue = (value: unknown): string => typeof value === "string" ? value : "";
export const gridId = (grid: JsonObject): string => textValue(grid.grid_id) || textValue(grid.id);
export const fieldLabel = (field: GridField): string => field.description_zh || field.name || field.id;
export const unitIds = (field: GridField): string[] => (field.units ?? []).map((unit) => typeof unit === "string" ? unit : unit.id).filter(Boolean);
export const formatValue = (value: unknown): string => {
  if (Array.isArray(value)) return value.map(formatValue).filter(Boolean).join(" / ");
  if (isObject(value)) {
    const struct = isObject(value.struct) ? value.struct : value;
    const number = struct.number ?? struct.value;
    if (number !== undefined) return `${String(number)}${struct.unit ? ` ${String(struct.unit)}` : ""}`;
    return textValue(value.name) || textValue(value.id) || JSON.stringify(value);
  }
  return value == null ? "" : String(value);
};
export const measureTypeLabel = (value: unknown): string => (({ BODY_MEASURE: "人体尺寸", CLOTHING_MEASURE: "衣服平铺尺寸" }[String(value)] ?? textValue(value)) || "未标注");
export const gridQueryPath = (suffix: string, values: Record<string, string | undefined>) => {
  const params = new URLSearchParams();
  Object.entries(values).forEach(([key, value]) => { if (value) params.set(key, value); });
  return `/api/v1/channel/size-grids/${suffix}?${params.toString()}`;
};

function parseField(value: unknown): GridField | null {
  if (!isObject(value) || !isSafeToken(value.id) || typeof value.value_type !== "string") return null;
  if (value.values !== undefined && (!Array.isArray(value.values) || value.values.some((option) => !isObject(option) || typeof option.id !== "string"))) return null;
  if (value.units !== undefined && (!Array.isArray(value.units) || value.units.some((unit) => typeof unit !== "string" && (!isObject(unit) || typeof unit.id !== "string")))) return null;
  return value as GridField;
}

export function parseGridSchema(payload: unknown): GridSchema | null {
  const raw = dataOf(payload);
  if (!isObject(raw)) return null;
  const schema = isObject(raw.schema) ? raw.schema : raw;
  const fields = (key: string): GridField[] | null => {
    const rows = schema[key];
    if (!Array.isArray(rows)) return null;
    const parsed = rows.map(parseField);
    return parsed.some((row) => row === null) ? null : parsed as GridField[];
  };
  const template = fields("template_attributes");
  const filters = fields("filter_fields");
  const rows = fields("row_fields");
  if (!template || !filters || !rows) return null;
  if (schema.supported_measure_types !== undefined && (!Array.isArray(schema.supported_measure_types) || schema.supported_measure_types.some((item) => typeof item !== "string"))) return null;
  return { ...schema, template_attributes: template, filter_fields: filters, row_fields: rows,
    supported_measure_types: Array.isArray(schema.supported_measure_types) ? schema.supported_measure_types as string[] : [] } as GridSchema;
}

function validateCell(field: GridField, raw: string, line: number): unknown {
  const fail = (reason: string): never => { throw new Error(`第 ${line} 行 · ${fieldLabel(field)}（${field.id}）：${reason}`); };
  const value = raw.trim();
  if (!value) return null;
  const options = new Set((field.values ?? []).map((option) => option.id));
  if (["number", "integer"].includes(field.value_type)) {
    const number = Number(value);
    if (!Number.isFinite(number) || (field.value_type === "integer" && !Number.isInteger(number))) return fail("请输入有效数值。");
    return number;
  }
  if (field.value_type === "number_unit") {
    const units = new Set(unitIds(field));
    try {
      const parsed: unknown = value.startsWith("{") ? JSON.parse(value) : null;
      if (isObject(parsed) && typeof parsed.value === "number" && Number.isFinite(parsed.value)
        && typeof parsed.unit === "string" && units.has(parsed.unit)) return { value: parsed.value, unit: parsed.unit };
    } catch { /* fall through to explicit numeric unit syntax */ }
    const match = value.match(/^(-?(?:\d+\.?\d*|\.\d+))\s+([^\s]+)$/);
    if (!match || !Number.isFinite(Number(match[1])) || !units.has(match[2]!)) return fail(`请填写数值并明确使用允许单位：${[...units].join("、") || "无"}。`);
    return { value: Number(match[1]), unit: match[2] };
  }
  if (["enum", "list"].includes(field.value_type) && (!options.size || !options.has(value))) return fail(options.size ? "请使用官方返回的选项 ID。" : "官方候选值尚未提供，不能自由填写此字段。");
  if (["array", "list"].includes(field.value_type) && field.multivalued) {
    const selected = value.split(",").map((item) => item.trim()).filter(Boolean);
    if (!options.size || selected.some((item) => !options.has(item))) return fail(options.size ? "请使用官方返回的选项 ID。" : "官方候选值尚未提供，不能自由填写此字段。");
    return selected;
  }
  return value;
}

export function parseRowsTsv(input: string, fields: GridField[]): GridRow[] {
  const lines = input.replace(/\r/g, "").split("\n").filter((line) => line.trim() !== "");
  if (lines.length < 2) throw new Error("TSV 需要字段 ID 表头和至少一行数据。");
  const header = lines.shift()!.split("\t").map((value) => value.trim());
  const byId = new Map(fields.map((field) => [field.id, field]));
  if (!header.includes("SIZE") || header.some((key) => !byId.has(key)) || new Set(header).size !== header.length) {
    throw new Error("TSV 表头需包含不重复的官方字段 ID，并且必须包含 SIZE。");
  }
  return lines.map((line, index) => {
    const cells = line.split("\t");
    if (cells.length > header.length) throw new Error(`第 ${index + 2} 行有多余的单元格。`);
    const row: GridRow = {};
    header.forEach((id, cellIndex) => {
      const field = byId.get(id)!;
      const raw = cells[cellIndex] ?? "";
      if (["object", "list"].includes(field.value_type) && !field.multivalued && id !== "FILTRABLE_SIZE") {
        throw new Error(`${fieldLabel(field)}（${id}）暂不支持安全编辑；保留服务端草稿并使用官方预览反馈。`);
      }
      const value = validateCell(field, raw, index + 2);
      if (value !== null) row[id] = value;
    });
    return row;
  });
}

export function safeReturnPath(value: unknown): string {
  if (typeof value !== "string" || !value.startsWith("/channel/plans/") || value.startsWith("//")) return "";
  try {
    const parsed = new URL(value, window.location.origin);
    if (parsed.origin !== window.location.origin || !/^\/channel\/plans\/(?:new|[A-Za-z0-9][A-Za-z0-9._-]{0,255})$/.test(parsed.pathname)) return "";
    if ([...parsed.searchParams.keys()].some((key) => !["channel_account_key", "product_key"].includes(key))) return "";
    return parsed.pathname + parsed.search;
  } catch { return ""; }
}
