import { beforeEach, describe, expect, it, vi } from "vitest";
import { beginChannelIntent, clearChannelIntent, pendingChannelIntents } from "./channelManagementIntents";

describe("channel intent persistence", () => {
  beforeEach(() => window.sessionStorage.clear());

  it("returns the original key/body for a retry and refuses to replace a pending body", () => {
    const key = vi.fn(() => "original-key");
    const body = { action: "reconcile", reason: "unchanged" };
    const first = beginChannelIntent("actor-a", "submission:acct-a:sub-a:reconcile", "reconcile", body, key);
    const restored = pendingChannelIntents("actor-a")[0];
    const retry = beginChannelIntent("actor-a", first.scope, first.action, body, key);
    expect(retry.key).toBe("original-key");
    expect(retry.body).toEqual(body);
    expect(key).toHaveBeenCalledTimes(1);
    expect(() => beginChannelIntent("actor-a", first.scope, first.action, { action: "resubmit" }, key)).toThrow(/不能用新请求覆盖/);
    expect(restored?.key).toBe("original-key");
    clearChannelIntent(first);
    expect(pendingChannelIntents("actor-a")).toEqual([]);
  });

  it("fails closed when storage cannot retain the original request", () => {
    const storage = vi.spyOn(window, "sessionStorage", "get").mockImplementation(() => { throw new DOMException("blocked", "SecurityError"); });
    expect(() => beginChannelIntent("actor-a", "price:acct-a:sku-a", "save-price", { amount: 10 }, () => "key"))
      .toThrow();
    storage.mockRestore();
  });
});
