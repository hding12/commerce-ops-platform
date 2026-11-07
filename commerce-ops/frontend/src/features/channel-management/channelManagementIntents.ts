import type { RecordValue } from "./channelManagementApi";

const PREFIX = "commerce.channel-management.intent.v1:";

export type ChannelIntent = {
  version: 1;
  actor: string;
  scope: string;
  action: string;
  key: string;
  body: RecordValue;
  createdAt: number;
  storageKey: string;
};

function storage(): Storage {
  if (typeof window === "undefined" || !window.sessionStorage) {
    throw new Error("此浏览器无法保存原请求记录，已停止写入。");
  }
  return window.sessionStorage;
}

function storageKey(actor: string, scope: string): string {
  return `${PREFIX}${encodeURIComponent(actor)}:${encodeURIComponent(scope)}`;
}

function parse(key: string, raw: string | null): ChannelIntent | null {
  if (!raw) return null;
  try {
    const value = JSON.parse(raw) as Partial<ChannelIntent>;
    if (value.version !== 1 || typeof value.actor !== "string" || typeof value.scope !== "string"
      || typeof value.action !== "string" || typeof value.key !== "string"
      || typeof value.createdAt !== "number" || !value.body || typeof value.body !== "object"
      || Array.isArray(value.body)) return null;
    return { ...value, body: value.body as RecordValue, storageKey: key } as ChannelIntent;
  } catch {
    return null;
  }
}

export function pendingChannelIntents(actor: string): ChannelIntent[] {
  const store = storage();
  const result: ChannelIntent[] = [];
  for (let index = 0; index < store.length; index += 1) {
    const key = store.key(index);
    if (!key?.startsWith(PREFIX) || !key.startsWith(`${PREFIX}${encodeURIComponent(actor)}:`)) continue;
    const intent = parse(key, store.getItem(key));
    if (intent) result.push(intent);
  }
  return result;
}

export function readChannelIntent(actor: string, scope: string): ChannelIntent | null {
  const key = storageKey(actor, scope);
  return parse(key, storage().getItem(key));
}

export function beginChannelIntent(
  actor: string,
  scope: string,
  action: string,
  body: RecordValue,
  createKey: () => string,
): ChannelIntent {
  if (!actor) throw new Error("无法确认当前操作人，已停止写入。");
  const store = storage();
  const key = storageKey(actor, scope);
  const existing = parse(key, store.getItem(key));
  if (existing) {
    if (existing.action !== action || JSON.stringify(existing.body) !== JSON.stringify(body)) {
      throw new Error("上一请求结果仍待核对；必须先读取本地记录，不能用新请求覆盖。");
    }
    return existing;
  }
  const intent: ChannelIntent = {
    version: 1, actor, scope, action, key: createKey(), body, createdAt: Date.now(), storageKey: key,
  };
  store.setItem(key, JSON.stringify(intent));
  return intent;
}

export function clearChannelIntent(intent: ChannelIntent): void {
  storage().removeItem(intent.storageKey);
}

export function isUnknownStatus(value: unknown): boolean {
  return typeof value === "string" && ["unknown", "reconciling", "needs_review"].includes(value.toLowerCase());
}
