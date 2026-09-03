# 2026-06-15 Meli Token 安全刷新与恢复方案

## 背景

`jingjing-mlc` 最近一次事故不是 Mercado Libre 要求“重复授权”，而是本地 token 运行态被错误响应覆盖。

事故链路可以还原为：

1. `access_token` 过期，这是正常现象。
2. 某次 refresh 请求参数不完整或执行方式不安全。
3. 错误响应被写进了 `workspace/state/<store_key>/meli-token.json`。
4. 原文件中的 `refresh_token` 丢失。
5. 后续流程失去自动刷新能力，只能重新浏览器授权。

所以问题核心不是运营登录动作，而是本地 token 生命周期管理缺少“最后一份可用状态保护”。

## 目标

- 任何 refresh 或 code->token 失败，都不能破坏最后一份可用 token。
- 正式 token 文件必须只接受“校验通过的成功响应”，不能接收任意错误 JSON。
- 运营不需要手工编辑 `meli-token.json`，也不需要手工 `curl` 刷新。
- 工具要能明确区分：
  - 可自动恢复
  - 需要稍后重试
  - 必须重新授权
- 同一店铺同一时刻只允许一条 token 写链。

## 非目标

- 当前不把真实 token 交换放进 `mercado-oauth-callback/` 服务端。
- 当前不引入数据库或集中式密钥管理。
- 当前不解决多机分布式锁；先保证本地单工作区和单 CLI 链路安全。

## 设计结论

### 1. 保留回调服务“只接 code，不换 token”的边界

`mercado-oauth-callback/` 继续只负责：

- 接收 `code` / `state`
- 校验 `state`
- 把授权结果落盘

真实 token 交换和刷新继续由 `mercado-ops/` 主项目负责。原因是：

- 回调服务部署在公网节点，不应持有业务运行态写权限。
- token 交换后还要做 `users/me` 验证、店铺身份确认和本地状态提交，这些都属于主项目职责。
- 把“接回调”和“改业务状态”拆开，故障面更小。

### 2. `meli-token.json` 仍保留为兼容入口，但只能通过安全提交器写入

继续保留：

- `workspace/state/<store_key>/meli-token.json`

作为现有代码兼容入口，不做重命名迁移。  
但从现在起，任何正式代码路径都不能直接把远端响应写到这个文件，必须走：

1. 读取当前 active token
2. 获取写锁
3. 请求远端 token
4. 校验成功响应结构
5. 备份当前 active 为 last-good
6. 原子替换 active
7. 清理旧错误状态

这样可以避免“错误响应覆盖正式 token 文件”。

### 3. 增加 3 类运行态保护文件

在 `workspace/state/<store_key>/` 下新增并固定以下文件语义：

- `meli-token.last-good.json`
  - 最近一次提交前的可用 token 备份。
  - 只在成功提交新 token 前更新。
- `meli-token.refresh-error.json`
  - 最近一次 refresh 失败结果。
  - 用于诊断，不参与 API 鉴权。
- `meli-token.lock`
  - 当前店铺 token 写锁。
  - 防止并发 refresh 或 exchange 同时写入。

后续再补：

- `meli-token.exchange-error.json`
- `meli-auth-status.json`
- `meli-token.events.jsonl`

## 运行态文件契约

### 稳定状态文件

- `workspace/secrets/<store_key>/meli-app.json`
  - `app_id`
  - `client_secret`
  - `redirect_uri`
- `workspace/state/<store_key>/meli-auth-session.json`
  - 当前授权会话和 PKCE 参数
- `workspace/state/<store_key>/oauth-callback.json`
  - 最近一次授权回调结果
- `workspace/state/<store_key>/meli-token.json`
  - 当前唯一有效的 active token
- `workspace/state/<store_key>/meli-token.last-good.json`
  - 上一份可回滚 token
- `workspace/state/<store_key>/meli-users-me.json`
  - 当前授权账号验证结果

### 诊断/保护文件

- `workspace/state/<store_key>/meli-token.refresh-error.json`
  - 最近一次 refresh 失败详情
- `workspace/state/<store_key>/meli-token.lock`
  - token 写链文件锁

## 高层流程

```mermaid
flowchart LR
    A["auth prepare<br/>生成 state + PKCE"] --> B["浏览器授权"]
    B --> C["oauth-callback<br/>只接收 code/state"]
    C --> D["mercado-ops auth exchange-code<br/>读取 callback + session"]
    D --> E["校验 token 响应"]
    E --> F["GET /users/me 验证账号"]
    F --> G["原子提交 meli-token.json"]

    H["业务 API 调用"] --> I["读取 active token"]
    I --> J{"401 或即将过期?"}
    J -- 否 --> K["继续业务请求"]
    J -- 是 --> L["refresh_token 安全刷新"]
    L --> M["校验成功响应"]
    M --> N["备份 last-good + 原子提交"]
    N --> K
```

## 刷新状态机

### 正常态

- `TOKEN_ACTIVE`
  - `meli-token.json` 结构完整
  - 当前 API 可以直接使用

### 过渡态

- `TOKEN_REFRESHING`
  - 持有 `meli-token.lock`
  - 正在用 `refresh_token` 请求新 token

### 故障态

- `TOKEN_REFRESH_FAILED_RETRYABLE`
  - 例如网络错误、5xx
  - 保留 active token，不覆盖
  - 记录 `meli-token.refresh-error.json`
- `TOKEN_REFRESH_FAILED_REAUTH_REQUIRED`
  - 例如 `invalid_grant`
  - active token 保留，但视为不可续期
  - 进入人工浏览器授权
- `TOKEN_STATE_CORRUPTED`
  - active token 文件缺 `access_token` 或 `refresh_token`
  - 停止自动刷新
  - 优先从 `meli-token.last-good.json` 恢复，否则重新授权

## Refresh 提交流程

### 输入

- `meli-app.json`
- `meli-token.json`

### 提交步骤

1. 获取 `meli-token.lock`。
2. 读取 `meli-token.json`，至少校验：
   - `access_token`
   - `refresh_token`
3. 发起 `POST /oauth/token`，`grant_type=refresh_token`。
4. 若返回 HTTP 错误或网络错误：
   - 写 `meli-token.refresh-error.json`
   - 保留旧 `meli-token.json`
   - 退出
5. 若返回 200：
   - 校验 `access_token`
   - 校验 `refresh_token`
   - 校验 `token_type`
   - 校验 `expires_in`
   - 校验 `user_id`
6. 计算：
   - `issued_at`
   - `expires_at`
   - `updated_at`
7. 把旧 `meli-token.json` 写到 `meli-token.last-good.json`。
8. 用临时文件 + `rename` 原子替换 `meli-token.json`。
9. 删除旧的 `meli-token.refresh-error.json`。
10. 释放锁。

## Code -> Token 交流程

这是下一步必须补齐的 CLI，而不是继续依赖手工 `curl`。

建议新增：

- `mercado-ops auth exchange-code --store-key <store_key>`
- `mercado-ops auth refresh --store-key <store_key> [--force]`
- `mercado-ops auth status --store-key <store_key>`

### `auth exchange-code` 目标行为

1. 读取 `meli-auth-session.json`
2. 读取 `oauth-callback.json`
3. 校验：
   - callback `status=success`
   - callback `code` 存在
   - callback `state` 与 session 一致
4. 用 `authorization_code` + `code_verifier` 交换 token
5. 校验 token 成功响应
6. 调 `GET /users/me`
7. 校验：
   - `site_id`
   - `user_id`
   - `company.brand_name`
8. 成功后再提交 `meli-token.json`
9. 失败则写 `meli-token.exchange-error.json`，不破坏 active token

## 失败分流规则

### 可自动重试

- DNS / TLS / timeout
- Mercado Libre 5xx
- 临时连接中断

动作：

- 保留 active token
- 写 `refresh-error`
- 下次请求再尝试

### 需要人工重新授权

- `invalid_grant`
- 当前 `refresh_token` 被吊销
- 回调 `code` 过期或已被消费

动作：

- 不删 active token
- 明确提示“需要重新授权”
- 重新生成 auth session 和授权链接

### 需要先恢复本地状态

- `meli-token.json` 缺少 `refresh_token`
- `meli-token.json` 不是 token，而是错误响应体

动作：

- 若 `meli-token.last-good.json` 存在，先恢复
- 否则重新授权

## 运营操作边界

运营侧只负责：

1. 打开授权链接
2. 登录正确的卖家账号
3. 确认授权结果页

运营侧不应再做：

- 手工编辑 `meli-token.json`
- 手工执行 `curl /oauth/token`
- 用错误响应覆盖状态文件

这不是把责任甩给运营，而是明确哪些动作应该被工具收敛。

## 当前落地状态

### 本轮已落地

已在 `mercado_ops.meli.api_client` 上线 refresh 保护：

- active token 结构校验
- `meli-token.lock`
- `meli-token.last-good.json`
- `meli-token.refresh-error.json`
- 原子写入 `meli-token.json`
- refresh 成功后清理旧错误文件

### 仍待实现

- `auth exchange-code`
- `auth refresh`
- `auth status`
- `users/me` 验证后再提交首个 token
- `exchange-error` 和 `events.jsonl`

## 验收标准

满足以下条件才算链路稳定：

1. refresh 失败时，`meli-token.json` 字节级不变。
2. refresh 成功时，旧 token 一定进入 `meli-token.last-good.json`。
3. refresh 返回畸形 JSON 时，不提交 active token。
4. 并发 refresh 时，只有一条链路真正写入。
5. 浏览器授权后的 token 交换不需要手工 `curl`。
6. 任意故障后，操作者都能通过状态文件判断：
   - 当前还能不能自动恢复
   - 是否必须重新授权

## 推荐实施顺序

1. 先把 refresh 提交器做安全化。
2. 再补 `auth exchange-code`，收掉手工 token 交换。
3. 再补 `auth status` 和事件日志，让排障更直接。

这次事故的直接修复重点是第 1 步；要从根上消除“授权后人工乱写 token”的风险，还需要第 2 步。
