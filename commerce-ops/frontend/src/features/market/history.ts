// 仅保留本浏览器看到的市场词，不保存店铺、刊登、凭证或原始链接。
export function week(iso: string) {
  const parts = new Intl.DateTimeFormat("sv-SE", {
    timeZone: "America/Santiago",
    dateStyle: "short",
  }).format(new Date(iso));
  return Math.floor((Date.parse(parts + "T00:00:00Z") / 86400000 + 3) / 7);
}
export function compare(current: string[], prior?: string[]) {
  if (!prior) return null;
  const now = new Set(current),
    before = new Set(prior);
  const added = current.filter((k) => !before.has(k));
  const gone = prior.filter((k) => !now.has(k));
  return { added, gone, kept: current.length - added.length };
}
export function record(category: string, iso: string, words: string[]) {
  const key = "mlc-weekly-v1:" + category;
  const current = week(iso);
  const normalized = [
    ...new Set(words.map((w) => w.trim().replace(/\s+/g, " ").toLowerCase())),
  ];
  try {
    const saved: Record<string, string[]> = JSON.parse(
      localStorage.getItem(key) ?? "{}",
    );
    const valid = Object.fromEntries(
      Object.entries(saved).filter(
        ([n, list]) =>
          Number(n) > current - 52 &&
          Number(n) <= current &&
          Array.isArray(list) &&
          list.length <= 50 &&
          list.every((k) => typeof k === "string"),
      ),
    );
    const change = compare(normalized, valid[current - 1]);
    valid[current] = normalized;
    localStorage.setItem(key, JSON.stringify(valid));
    return { change, available: true };
  } catch {
    return { change: null, available: false };
  }
}
