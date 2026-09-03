# Walmart Chile 认证与 Header 契约

|更新时间：2026-06-03（修复：form Content-Type 收归 transport）

本文件记录 `walmart-ops/` 当前已验证的认证与请求头契约。

## 状态分级

- `verified`：官方文档 + live probe 已验证
- `partial`：有官方依据，但尚未覆盖全部 endpoint
- `rejected`：live probe 已证伪

## 1. Token 请求契约

状态：`verified`

代码位置：

- [auth.py](/Users/huangweiding/Documents/CodexProject/mercado-ops/walmart-ops/tool-src/src/walmart_ops/walmart/auth.py:103)

### 1.1 Endpoint

- `production`: `https://marketplace.walmartapis.com/v3/token`
- `sandbox`: `https://sandbox.walmartapis.com/v3/token`

### 1.2 Required headers

以下头已通过 live probe 验证：

```text
Authorization: Basic Base64Encode(clientId:clientSecret)
Accept: application/json
WM_SVC.NAME: Walmart Marketplace
WM_MARKET: cl
WM_QOS.CORRELATION_ID: <uuid>
```

### 1.3 Optional / non-blocking headers

- `WM_CONSUMER.CHANNEL.TYPE: SWA`

当前结论：

- 加或不加 `WM_CONSUMER.CHANNEL.TYPE`，token endpoint 都可返回 `200`
- 因此它不是 token gate 的当前 blocker

### 1.4 Content-Type 所有权

``Content-Type: application/x-www-form-urlencoded`` 不由 token header builder
管理，而是由 ``http_post_form()`` transport 层在请求时自动注入。

理由：
- 避免 urllib3 ``fields=`` 路径自动添加 Content-Type 与 header 中手动添加造成重复
- Walmart WAF 会将重复 ``Content-Type`` 判为异常请求（HTTP 444）
- 单一所有权确保后续任何 form POST 不会踩这个坑

### 1.4 Rejected variants

以下方案均已 live 证伪：

- 仅 `Authorization + Accept + Content-Type`
- `Authorization + WM_SVC.NAME + WM_CONSUMER.CHANNEL.TYPE`，但缺 `WM_MARKET / WM_QOS.CORRELATION_ID`

错误表现：

- `400 INVALID_REQUEST_HEADER.GMP_GATEWAY_API`
- `field = Authorization`

## 2. Business API header 契约

状态：`verified`

代码位置：

- [auth.py](/Users/huangweiding/Documents/CodexProject/mercado-ops/walmart-ops/tool-src/src/walmart_ops/walmart/auth.py:102)

### 2.1 当前通过 live probe 的头模型

```text
Authorization: Basic Base64Encode(clientId:clientSecret)
WM_SEC.ACCESS_TOKEN: <oauth_access_token>
WM_CONSUMER.CHANNEL.TYPE: SWA
Accept: application/json
WM_SVC.NAME: Walmart Marketplace
WM_MARKET: cl
WM_QOS.CORRELATION_ID: <uuid>
```

### 2.2 已证伪模型

状态：`rejected`

```text
Authorization: Bearer <access_token>
WM_SVC.NAME
WM_QOS.CORRELATION_ID
WM_CONSUMER.CHANNEL.TYPE
```

live 结果：

- taxonomy probe 返回 `401 Unauthorized`
- 响应明确提示应使用 `Authorization: Basic Base64Encode(clientId:clientSecret)`

### 2.3 当前未完全确认项

- 某些 endpoint 是否还要求附加 query/body 参数才能避免 `404`

## 3. 单点 header policy

当前代码已收为单点 builder：

- `build_token_request_headers()`
- `build_marketplace_api_headers()`

要求：

1. 所有模块只能走 builder，不允许局部再拼 auth 头
2. `feeds.py` 的 multipart 场景也必须复用 builder
3. `debug probe` 必须使用同一套 builder，避免 probe 与正式请求漂移

## 4. Live 结论

1. 凭据本身有效，不是 `ClientId/ClientSecret` 错误。
2. token gate 已打通。
3. 业务 API 的 auth 模型已从 `Bearer` 修正为 `Basic + WM_SEC.ACCESS_TOKEN`。
4. 当前剩余 blocker 已从认证层转移到 taxonomy/spec 的 path/params 契约层。
