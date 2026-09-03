# 授权与 Token 方案

## 目标
让内部工具以受控方式访问公司自己的 Mercado Libre 卖家数据。

## 当前方案
- 采用服务端授权码模式作为默认方案。
- 按官方建议启用 PKCE。
- 申请 `offline_access`，支持工具在授权后持续刷新 token。
- 当前 OAuth Flow 选择为 `Authorization Code + Refresh Token`。
- 当前不将 `Client Credentials` 作为一期授权方案。

## Flow 选择说明

### `Authorization Code`
- 用于让卖家主账号显式授权应用。
- 适合“应用代卖家访问私有资源”的场景，是一期主流程。

### `Refresh Token`
- 用于在 `access_token` 过期后续签，避免频繁重新登录授权。
- 当前文档约束下，只有在启用 `offline_access` 后，该流程才有业务意义。
- 刷新后必须保存新返回的 `refresh_token`，旧值不可继续复用。

### `Client Credentials`
- 不作为一期方案。
- 原因不是它“永远不能用”，而是它不符合当前目标资源模型。
- 一期访问的是卖家私有资源，不是单纯访问应用自己的公开能力。
- 同时，官方当前认证文档的 `unsupported_grant_type` 说明中，允许值只列出 `authorization_code` 和 `refresh_token`，因此不应把 `client_credentials` 作为当前接入基线。

## Token 处理原则
- `access_token` 用于接口访问，按官方时效管理。
- `refresh_token` 用于换取新的访问令牌。
- token 不写入源码目录，只保存在 `workspace/` 下的运行时空间。

## 保存约定
- 密钥类信息放在 `workspace/secrets/`。
- token 状态与刷新结果放在 `workspace/state/`。

## 刷新原则
- 在调用 Mercado Libre API 前检查 token 是否即将过期。
- 刷新成功后立即更新本地状态。
- 若刷新失败，保留错误信息并进入人工重新授权流程。
- `refresh_token` 视为一次性轮换凭证，刷新成功后只保留最新值。

## 回调地址原则
- `redirect_uri` 必须与应用配置中的值完全一致。
- `redirect_uri` 不允许拼接动态参数。
- 需要透传环境、操作者或请求上下文时，统一使用 `state` 参数。
- 当前方案改为公网 HTTPS 回调。
- 建议格式为 `https://<public-domain>/callbacks/meli/<store_key>`。
- 对当前店铺 `longsee-mlc`，目标回调地址应为 `https://<public-domain>/callbacks/meli/longsee-mlc`。

## 公网回调流程
1. 浏览器完成卖家授权。
2. Mercado Libre 把 `code` 和 `state` 回跳到公网 `redirect_uri`。
3. 回调服务先校验 `state`，再把授权结果写入 `workspace/state/<store_key>/oauth-callback.json`。
4. 工具从运行态读取最新 `code`，向 `https://api.mercadolibre.com/oauth/token` 发起换 token 请求。
5. 换 token 成功后，把 `access_token`、`refresh_token`、过期时间写回 `workspace/state/<store_key>/`。

## 当前实现取舍
- 当前先采用“公网回调只接收 code，不在回调链路内直接执行业务 API”的最小模型。
- 这样可以把授权接入问题和后续 API 调用问题拆开，先保证授权链路稳定。
- 等 token 获取与刷新稳定后，再决定是否把换 token 自动化放进回调服务。

## 当前边界
- 本文档只说明授权模式和保存位置。
- 不展开数据库表、分布式锁或多账号授权编排。

## 参考
- 认证与授权：
  [https://developers.mercadolibre.cl/es_ar/como-empezar/autenticacion-y-autorizacion](https://developers.mercadolibre.cl/es_ar/como-empezar/autenticacion-y-autorizacion)
