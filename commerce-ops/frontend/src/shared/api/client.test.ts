import { describe, expect, it, vi } from "vitest";
import { z } from "zod";
import { apiRequest, ApiError } from "./client";

describe("apiRequest", () => {
  it("uses the same-origin session and the server-issued CSRF meta token for writes", async () => {
    document.head.innerHTML = '<meta name="csrf-token" content="signed-token">';
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(JSON.stringify({ data: "ok" }), { status: 200 }),
    );

    await apiRequest("/api/example", { method: "POST", body: { choice: "local" }, idempotencyKey: "once" });

    const [, init] = fetchMock.mock.calls[0]!;
    const headers = new Headers(init?.headers);
    expect(init?.credentials).toBe("same-origin");
    expect(init?.redirect).toBe("error");
    expect(headers.get("X-CSRF-Token")).toBe("signed-token");
    expect(headers.get("Idempotency-Key")).toBe("once");
    expect(init?.body).toBe('{"choice":"local"}');
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("preserves stable error fields without exposing the server message", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response(JSON.stringify({
      error: { code: "invalid_argument", message: "private or unstable detail", details: { reason: "bad_value", field: "title" } },
    }), { status: 400 }));

    const error = await apiRequest("/api/example").catch((caught: unknown) => caught);
    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({ code: "invalid_argument", reason: "bad_value", field: "title", status: 400 });
    expect((error as Error).message).not.toContain("private or unstable detail");
  });

  it("distinguishes maintenance from missing permission without exposing raw details", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response(JSON.stringify({
      error: { code: "forbidden", message: "private path", details: { reason: "maintenance_read_only" } },
    }), { status: 403 }));
    await expect(apiRequest("/api/example")).rejects.toMatchObject({
      message: "系统当前处于维护只读模式，暂不能保存。请稍后重试；这不是账号权限问题。",
      reason: "maintenance_read_only",
    });
  });

  it("explains an expired CSRF token and does not expose the server message", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response(JSON.stringify({
      error: { code: "forbidden", message: "private security detail", details: { reason: "csrf_expired" } },
    }), { status: 403 }));
    await expect(apiRequest("/api/example")).rejects.toMatchObject({
      message: "页面安全校验已过期。当前输入仍保留在本页，请先复制未保存内容，再刷新页面重新校验后手动保存；本次请求已被拒绝，不会自动重试。",
      reason: "csrf_expired",
      status: 403,
    });
  });

  it("validates critical successful response shapes when a schema is supplied", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response(JSON.stringify({ unexpected: true }), { status: 200 }));
    await expect(apiRequest("/api/example", { schema: z.object({ data: z.string() }) }))
      .rejects.toMatchObject({ code: "invalid_response" });
  });

  it("rejects a successful non-JSON response when no schema is supplied", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response("<html>login</html>", {
      status: 200,
      headers: { "content-type": "text/html" },
    }));
    await expect(apiRequest("/api/example")).rejects.toMatchObject({ code: "invalid_response", status: 200 });
  });

  it("rejects a same-origin request that follows a redirect to another origin", async () => {
    const response = new Response(JSON.stringify({ ok: true }), { status: 200 });
    Object.defineProperty(response, "url", { value: "https://other.invalid/api/example" });
    vi.spyOn(globalThis, "fetch").mockResolvedValue(response);
    await expect(apiRequest("/api/example")).rejects.toMatchObject({ code: "cross_origin_redirect" });
  });

  it("rejects external URLs before making a request", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch");
    await expect(apiRequest("https://example.invalid/api/example"))
      .rejects.toMatchObject({ code: "invalid_api_path" });
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("does not retry a failed mutation", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockRejectedValue(new TypeError("offline"));
    await expect(apiRequest("/api/example", { method: "POST", body: {} }))
      .rejects.toMatchObject({ code: "network_error" });
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });
});
