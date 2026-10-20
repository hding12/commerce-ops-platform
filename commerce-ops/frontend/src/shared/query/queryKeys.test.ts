import { describe, expect, it } from "vitest";
import { queryKey } from "./queryKeys";

describe("queryKey", () => {
  it("separates cached results by actor, account, and resource context", () => {
    const base = { actor: "operator-a", accountKey: "store-a", channel: "ml", productKey: "product-a", revision: 2 };
    expect(queryKey(base, "detail")).not.toEqual(queryKey({ ...base, actor: "operator-b" }, "detail"));
    expect(queryKey(base, "detail")).not.toEqual(queryKey({ ...base, accountKey: "store-b" }, "detail"));
    expect(queryKey(base, "detail")).not.toEqual(queryKey({ ...base, revision: 3 }, "detail"));
  });

  it("uses stable ordering for a set of SKU identifiers", () => {
    const base = { actor: "operator-a", skuIds: ["sku-b", "sku-a"] };
    expect(queryKey(base, "attributes")).toEqual(queryKey({ ...base, skuIds: ["sku-a", "sku-b"] }, "attributes"));
  });
});
