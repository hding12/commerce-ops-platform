# 授权后 Token 交换与刷新

> 当前安全基线与故障恢复策略，以 [2026-06-15-Meli-Token安全刷新与恢复方案.md](/Users/huangweiding/Documents/CodexProject/mercado-ops/mercado-ops/design/02-接入方案/2026-06-15-Meli-Token安全刷新与恢复方案.md) 为准。本文保留“授权后主流程”说明，不再单独定义 token 安全提交细节。

## 目标
固定授权完成后的运行流程：接收 `code`、交换 `access_token` / `refresh_token`、保存本地状态、按需刷新 token。

## 适用范围
- 当前店铺：`longsee-mlc`
- 当前站点：`MLC`
- 当前 OAuth Flow：`Authorization Code + Refresh Token`

## 运行时文件
- 应用密钥：`workspace/secrets/<store_key>/meli-app.json`
- 授权会话：`workspace/state/<store_key>/meli-auth-session.json`
- 回调结果：`workspace/state/<store_key>/oauth-callback.json`
- 当前 token：`workspace/state/<store_key>/meli-token.json`
- 当前账号信息：`workspace/state/<store_key>/meli-users-me.json`

## 总流程
1. 卖家在浏览器完成授权。
2. Mercado Libre 回跳 `redirect_uri`，附带 `code` 和 `state`。
3. 回调服务校验 `state`，把结果写入 `oauth-callback.json`。
4. 主项目读取 `code`，调用 `POST /oauth/token` 交换首个 token。
5. 主项目把 `access_token`、`refresh_token`、过期时间写入 `meli-token.json`。
6. 主项目调用 `GET /users/me` 验证当前授权账号、站点和公司信息。
7. 后续所有 API 调用前，都先检查 token 是否即将过期；若接近过期则先刷新。

## 授权与解授权入口

### 给店铺授权
- 先在主项目里生成本次授权会话
- 再用该会话中的 `state` / PKCE 参数发起浏览器授权
- 授权完成后进入本文件后续的 `code -> token` 流程

### 给店铺解授权
- 先在 Mercado Libre 侧移除该店铺对当前 App 的授权关系
- 再在本地删除或归档旧 token 运行态
- 若需要重新接入，必须重新生成新的授权会话

## 1. 用授权码交换 token

### 前置输入
- `client_id`
- `client_secret`
- `code`
- `redirect_uri`
- `code_verifier`

### 请求
```bash
curl -X POST https://api.mercadolibre.com/oauth/token \
  -H 'accept: application/json' \
  -H 'content-type: application/json' \
  -d '{
    "grant_type":"authorization_code",
    "client_id":"<APP_ID>",
    "client_secret":"<CLIENT_SECRET>",
    "code":"<AUTH_CODE>",
    "redirect_uri":"<REDIRECT_URI>",
    "code_verifier":"<CODE_VERIFIER>"
  }'
```

### 成功输出
- `access_token`
- `token_type`
- `expires_in`
- `scope`
- `user_id`
- `refresh_token`

### 本地处理
- 立即写入 `workspace/state/<store_key>/meli-token.json`
- 计算 `issued_at` 和 `expires_at`
- 覆盖旧的 `refresh_token`

## 2. 用 `/users/me` 验证授权账号

### 目标
- 确认 token 可用
- 确认 `site_id`
- 确认 `user_id`
- 确认企业主体是否为目标店铺

### 请求
```bash
curl -H "Authorization: Bearer <ACCESS_TOKEN>" \
  https://api.mercadolibre.com/users/me
```

### 验证点
- `id`
- `site_id`
- `company.brand_name`
- `status.site_status`

## 3. 刷新 token

### 触发条件
- 当前时间接近 `expires_at`
- 或业务调用返回 token 过期相关错误

### 请求
```bash
curl -X POST https://api.mercadolibre.com/oauth/token \
  -H 'accept: application/json' \
  -H 'content-type: application/json' \
  -d '{
    "grant_type":"refresh_token",
    "client_id":"<APP_ID>",
    "client_secret":"<CLIENT_SECRET>",
    "refresh_token":"<REFRESH_TOKEN>"
  }'
```

### 刷新后的处理
- 用新返回的 `access_token` 覆盖旧值
- 用新返回的 `refresh_token` 覆盖旧值
- 重算 `issued_at` 与 `expires_at`
- 保留最近一次刷新时间和结果

## 4. 刷新策略
- 不等到 token 已过期才刷新。
- 建议在 `expires_at` 前 10 分钟内触发刷新。
- 所有 Mercado Libre API 请求都统一经过同一个 token 检查入口。
- 若刷新失败，立即保留错误结果并停止后续业务 API 写操作。

## 5. 错误处理

### 授权码交换失败
- 检查 `redirect_uri` 是否与授权阶段完全一致
- 检查 `code_verifier` 是否与本次 PKCE 对应
- 检查 `code` 是否重复使用或已过期

### 刷新失败
- 检查当前 `refresh_token` 是否为最近一次返回的新值
- 若刷新返回失败，不继续使用旧 `refresh_token` 反复重试
- 进入人工重新授权流程

## 6. 当前实现边界
- 当前先用运行态文件保存 token
- 当前不引入数据库
- 当前不在 OAuth 回调服务里直接执行 token 交换
- 当前先做 CLI 驱动的显式交换与刷新

## 参考官方文档
- Authentication and Authorization
- Authorization and Token Recommendations
