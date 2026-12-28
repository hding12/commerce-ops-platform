export type Word = {
  keyword: string;
  position: number;
  band: number | null;
  url: string | null;
};
export type Listing = {
  product: string;
  listing: string;
  title: string;
  status: string;
  external: string;
};
export type Chart = {
  rows: Word[];
  bands: [number, number, string][];
  fetched_at: string;
};
export type Directory = Record<
  string,
  {
    name: string;
    items: number | null;
    parent: string;
    observed: number | null;
  }
>;
export type Overview = {
  weeks: string[];
  history: Record<string, Record<string, Chart>>;
  directory: Directory;
  stars: {
    category: string;
    word: string;
    enabled: boolean;
    revision: number;
  }[];
  last: Record<string, { at: number; status: string }>;
  revision: number;
  enabled: boolean;
  admin: boolean;
};
export const labels: Record<string, string> = {
  MLC: "智利全站",
  MLC47740: "露营灯",
  MLC47781: "手电筒",
  MLC179777: "太阳能灯",
  MLC174442: "泛光灯",
  MLC457530: "便携风扇",
  MLC161360: "风扇",
};
export const norm = (s: string) =>
  s.trim().normalize("NFC").replace(/\s+/g, " ").toLocaleLowerCase("es-CL");
export const fold = (s: string) =>
  norm(s).normalize("NFD").replace(/\p{M}/gu, "");
const names: Record<string, string> = {
  mochilas: "背包",
  mochila: "背包",
  "mochila para notebook": "电脑背包",
  "mochila escolar": "学生背包",
  "mochila para trabajo": "通勤背包",
  cinturones: "腰带",
  linternas: "手电筒",
  linterna: "手电筒",
  ventiladores: "风扇",
  ventilador: "风扇",
  lamparas: "灯具",
  herramientas: "工具",
  "hogar, muebles y jardin": "家居、家具与花园",
  "ropa y accesorios": "服饰配件",
  "vestuario y calzado": "服装鞋靴",
  "accesorios para vehiculos": "汽车配件",
  "deportes y fitness": "运动健身",
  computacion: "电脑办公",
  "juegos y juguetes": "游戏玩具",
  "belleza y cuidado personal": "美妆个护",
  "animales y mascotas": "宠物",
  electrodomesticos: "家电",
  "celulares y telefonia": "手机通讯",
  "electronica, audio y video": "电子影音",
  "salud y equipamiento medico": "健康与医疗",
  construccion: "建筑",
  bebes: "母婴",
  "alimentos y bebidas": "食品饮料",
  otros: "其他",
  "autos, motos y otros": "汽车与摩托车",
  inmuebles: "房地产",
  "libros, revistas y comics": "图书杂志",
  "industrias y oficinas": "工业及办公",
  "joyas y relojes": "珠宝钟表",
  "instrumentos musicales": "乐器",
  "consolas y videojuegos": "游戏机与电玩",
  "arte, libreria y cordoneria": "文具与艺术",
  "camaras y accesorios": "相机配件",
  "materiales de construccion": "建材",
  muebles: "家具",
  bolsos: "手提包",
  maletas: "行李箱",
  termos: "保温瓶",
  "accesorios de moda": "时尚配件",
};
export const translate = (s: string) => names[fold(s)] ?? "";
export const label = (id: string, d: Directory) =>
  labels[id] || translate(d[id]?.name ?? "") || d[id]?.name || id;
export function analyze(d: Overview, id: string) {
  const series = d.weeks.map((w) => d.history[id]?.[w]);
  const chart = series.at(-1),
    prev = series.at(-2);
  const cells = series.map((c) =>
    c?.rows.length ? new Set(c.rows.map((w) => norm(w.keyword))) : null,
  );
  const latest = cells.at(-1),
    prior = cells.at(-2);
  const comparable = !!latest && !!prior;
  const added = comparable ? [...latest].filter((k) => !prior.has(k)) : [];
  const gone = comparable ? [...prior].filter((k) => !latest.has(k)) : [];
  const trace = (keyword: string) =>
    cells.map((cell) => (cell ? cell.has(norm(keyword)) : null));
  return { series, chart, prev, cells, comparable, added, gone, trace };
}
export function wordHint(text: string) {
  const t = fold(text);
  if (/notebook|laptop|computador/.test(t))
    return "核实隔层内尺寸、缓冲结构与适配机型。仅有内袋无法证明适合装电脑。";
  if (/impermeable|agua|lluvia/.test(t))
    return "核实防水等级和测试依据，区分防泼溅与防水。";
  if (/solar|recargable|bateria/.test(t))
    return "对照供电方式、接口、电池与续航测试条件，避免引用未经确认的参数。";
  if (/cuero|piel/.test(t)) return "先核实真皮或合成革材质，再确定西语描述。";
  return "先核对商品用途和规格，再决定是否调整标题或图片。选新品前还要比较类目成交额、竞品售价和履约成本。";
}
export const resultLabels: Record<string, string> = {
  ok: "已更新",
  failed: "更新失败",
  pending: "采集中",
  timeout: "超时",
  limited: "ML 限流，已暂停",
  auth: "请检查店铺授权",
  missing: "未取得榜单",
  no_public: "ML 暂无公开榜单",
  cached: "近期已有结果，已复用",
  cooldown: "采集保护中，请稍后再试",
};
export function comparableSize(a: number, b: number) {
  if (!Number.isSafeInteger(a) || !Number.isSafeInteger(b) || a < 0 || b < 0)
    return null;
  return b > 0 ? a / b : null;
}

export function emptyChartHint(status: string | undefined, historical: boolean, admin: boolean) {
  if (status === "no_public")
    return historical ? "该周 ML 未提供公开榜单。" : "ML 暂未提供公开榜单。本周不再请求，下周可重新采集。";
  if (historical) return "所选周没有留存榜单，无法补采历史数据。";
  if (status === "pending") return "正在采集，请稍候。";
  if (status === "limited") return "ML 请求受限，请等待限流解除。";
  if (status === "auth") return "请管理员检查店铺授权。";
  if (status) return admin ? "未取得有效榜单，请稍后重试。" : "未取得有效榜单，请联系管理员。";
  return admin ? "本周尚未采集，可手动采集。" : "本周尚未采集，请联系管理员。";
}
