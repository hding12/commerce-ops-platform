import { z } from "zod";

const errorEnvelopeSchema = z.object({
  error: z.object({
    code: z.string().optional(),
    details: z.record(z.string(), z.unknown()).optional(),
  }).passthrough(),
}).passthrough();

const safeMessages: Record<string, string> = {
  unauthorized: "登录状态无法验证，请刷新页面后重试。",
  forbidden: "当前账号没有执行此操作的权限。",
  invalid_argument: "提交内容未通过校验，请检查后重试。",
  invalid_state: "当前数据状态已变化，请刷新后核对。",
  version_conflict: "数据已被其他操作更新，请刷新后核对。",
  not_found: "请求的内容已不存在，请刷新后核对。",
  internal_error: "服务暂时无法完成请求，请稍后核对状态。",
};

const csrfMessages: Record<string, string> = {
  csrf_expired: "页面安全校验已过期。当前输入仍保留在本页，请先复制未保存内容，再刷新页面重新校验后手动保存；本次请求已被拒绝，不会自动重试。",
  csrf_missing: "页面安全校验信息缺失。当前输入仍保留在本页，请先复制未保存内容，再刷新页面重新校验后手动保存；本次请求已被拒绝，不会自动重试。",
  csrf_malformed: "页面安全校验信息无效。当前输入仍保留在本页，请先复制未保存内容，再刷新页面重新校验后手动保存；本次请求已被拒绝，不会自动重试。",
  csrf_invalid: "页面安全校验未通过。当前输入仍保留在本页，请先复制未保存内容，再刷新页面重新校验后手动保存；本次请求已被拒绝，不会自动重试。",
  csrf_unavailable: "页面安全校验暂不可用。当前输入仍保留在本页，请联系管理员检查；本次请求已被拒绝，不会自动重试。",
};

export class ApiError extends Error {
  readonly code: string;
  readonly reason?: string;
  readonly field?: string;
  readonly requestId?: string;
  readonly status?: number;

  constructor(input: {
    code: string;
    message: string;
    status?: number;
    reason?: string;
    field?: string;
    requestId?: string;
  }) {
    super(input.message);
    this.name = "ApiError";
    this.code = input.code;
    this.status = input.status;
    this.reason = input.reason;
    this.field = input.field;
    this.requestId = input.requestId;
  }
}

export interface ApiRequestOptions<T> {
  method?: "GET" | "POST" | "PUT" | "PATCH" | "DELETE";
  body?: unknown;
  signal?: AbortSignal;
  idempotencyKey?: string;
  schema?: z.ZodType<T>;
}

function csrfToken(): string {
  return document.querySelector<HTMLMetaElement>('meta[name="csrf-token"]')?.content ?? "";
}

function requestId(response: Response, payload: unknown): string | undefined {
  const headerId = response.headers.get("x-request-id");
  const payloadId = payload && typeof payload === "object" && "request_id" in payload
    ? (payload as { request_id?: unknown }).request_id
    : undefined;
  const candidate = typeof payloadId === "string" ? payloadId : headerId;
  return candidate && /^[a-f0-9]{32}$/i.test(candidate) ? candidate : undefined;
}

function apiError(response: Response, payload: unknown): ApiError {
  const parsed = errorEnvelopeSchema.safeParse(payload);
  const details = parsed.success ? parsed.data.error.details : undefined;
  const code = parsed.success ? parsed.data.error.code ?? "request_failed" : "invalid_response";
  const reason = details?.reason;
  const field = details?.field;
  const csrfMessage = typeof reason === "string" ? csrfMessages[reason] : undefined;
  return new ApiError({
    code,
    status: response.status,
    message: csrfMessage ?? (code === "forbidden" && reason === "maintenance_read_only"
      ? "系统当前处于维护只读模式，暂不能保存。请稍后重试；这不是账号权限问题。"
      : safeMessages[code] ?? "请求未完成，请核对当前状态后再继续。"),
    reason: typeof reason === "string" ? reason : undefined,
    field: typeof field === "string" ? field : undefined,
    requestId: requestId(response, payload),
  });
}

export async function apiRequest<T = unknown>(
  path: string,
  options: ApiRequestOptions<T> = {},
): Promise<T> {
  const method = options.method ?? "GET";
  const url = new URL(path, window.location.origin);
  if (url.origin !== window.location.origin || !url.pathname.startsWith("/api/")) {
    throw new ApiError({ code: "invalid_api_path", message: "请求地址不属于当前站点的 API。" });
  }
  if (method === "GET" && options.body !== undefined) {
    throw new ApiError({ code: "invalid_request", message: "读取请求不能携带写入内容。" });
  }

  const headers = new Headers({ Accept: "application/json" });
  const init: RequestInit = {
    method,
    headers,
    credentials: "same-origin",
    redirect: "error",
    signal: options.signal,
  };
  if (method !== "GET") {
    headers.set("X-CSRF-Token", csrfToken());
    if (options.body !== undefined) {
      headers.set("Content-Type", "application/json");
      init.body = JSON.stringify(options.body);
    }
    if (options.idempotencyKey) headers.set("Idempotency-Key", options.idempotencyKey);
  }

  let response: Response;
  try {
    response = await fetch(url, init);
  } catch (error) {
    if (options.signal?.aborted) throw error;
    throw new ApiError({ code: "network_error", message: "无法连接服务，请检查网络后重试。" });
  }

  if (response.url) {
    try {
      if (new URL(response.url).origin !== window.location.origin) {
        throw new ApiError({ code: "cross_origin_redirect", message: "API 响应跳转到了其他站点，已停止处理。" });
      }
    } catch (error) {
      if (error instanceof ApiError) throw error;
      throw new ApiError({ code: "invalid_response", message: "服务器响应地址无法识别，请刷新后核对。" });
    }
  }

  let payload: unknown;
  try {
    payload = await response.json();
  } catch {
    payload = undefined;
  }
  if (!response.ok) throw apiError(response, payload);

  if (payload === undefined) {
    throw new ApiError({
      code: "invalid_response",
      message: "服务器返回了无法识别的成功响应，请刷新后核对。",
      status: response.status,
      requestId: requestId(response, payload),
    });
  }

  if (options.schema) {
    const result = options.schema.safeParse(payload);
    if (!result.success) {
      throw new ApiError({
        code: "invalid_response",
        message: "服务器返回格式无法识别，请刷新后核对。",
        status: response.status,
        requestId: requestId(response, payload),
      });
    }
    return result.data;
  }
  return payload as T;
}
