# CLI 命令与文件契约

## 目标
为 OAuth 回调服务固定一组最小 CLI 命令、配置文件格式和授权结果文件格式，作为后续实现、自动部署和 agent 接入的稳定接口。

## CLI 总体原则
- CLI 是本项目的主入口。
- HTTP 回调服务由 CLI 子命令拉起。
- 所有命令默认基于项目根目录下的 `runtime/` 工作。
- 命令输出优先保持可读、可脚本解析、可被 agent 消费。
- 单个服务实例支持多个店铺。
- 部署实例配置与店铺配置分离。

## 命令列表

### `oauth-callback serve`
- 用途：启动 HTTP 回调服务。
- 典型参数：
- `--host`，默认 `127.0.0.1`
- `--port`，默认 `18080`
- `--runtime-dir`，默认 `../runtime`
- 结果：
- 启动健康检查接口 `/healthz`
- 启动授权回调接口 `/callbacks/meli/{shop_key}`

### `oauth-callback init-shop`
- 用途：初始化或更新某个店铺的配置文件。
- 典型参数：
- `--shop-key`
- `--shop-name`
- `--site-id`
- `--redirect-path`
- `--expected-state`
- `--enabled`
- 输出：
- 写入 `runtime/config/shops/{shop_key}.json`

### `oauth-callback list-shops`
- 用途：列出当前运行态中已配置的店铺。
- 输出：
- 打印 `runtime/config/shops/` 下的店铺配置摘要。

### `oauth-callback show-last`
- 用途：查看某个店铺最近一次授权结果。
- 典型参数：
- `--shop-key`
- `--runtime-dir`
- 输出：
- 打印 `runtime/state/authorizations/{shop_key}.json`

### `oauth-callback validate-state`
- 用途：校验输入的 `state` 是否与目标店铺配置一致。
- 典型参数：
- `--shop-key`
- `--state`
- `--runtime-dir`
- 输出：
- 返回校验成功或失败，并给出明确原因。

## 目录契约

### 部署实例配置
- 由独立部署 CLI 在私密 workdir 中维护 `site.env`
- 不写入 `runtime/`

### 运行时目录
- `runtime/config/shops/`
- `runtime/state/authorizations/`
- `runtime/logs/`
- `runtime/tmp/`

### 店铺配置文件
- 路径：`runtime/config/shops/{shop_key}.json`

### 授权结果文件
- 路径：`runtime/state/authorizations/{shop_key}.json`

## 店铺配置文件最小格式

```json
{
  "shop_key": "longsee-mlc",
  "shop_name": "Longsee",
  "site_id": "MLC",
  "enabled": true,
  "redirect_path": "/callbacks/meli/longsee-mlc",
  "expected_state": "replace-before-auth",
  "updated_at": "2026-04-30T00:00:00Z"
}
```

## 授权结果文件最小格式

```json
{
  "shop_key": "longsee-mlc",
  "shop_name": "Longsee",
  "site_id": "MLC",
  "received_at": "2026-04-30T00:00:00Z",
  "status": "success",
  "code": "TG-...",
  "error": null,
  "error_description": null,
  "state_id": "state-from-query",
  "redirect_path": "/callbacks/meli/longsee-mlc",
  "raw_query": "code=...&state=..."
}
```

## 状态约定
- `success`：收到 `code` 且 `state` 校验通过。
- `error`：收到 Mercado Libre 返回的错误参数。
- `invalid_request`：缺少必要参数或路径不匹配。
- `state_mismatch`：`state` 与店铺配置不一致。
- `shop_not_found`：店铺配置不存在。
- `shop_disabled`：店铺当前被禁用。

## 返回码约定
- CLI 执行成功返回 `0`
- 参数错误或校验失败返回非 `0`
- HTTP 成功接收授权返回 `200`
- HTTP 参数错误或校验失败返回 `400` 或 `404`

## 首轮实现边界
- 只支持“一个店铺一个最新授权结果文件”。
- 支持一个服务实例配置多个店铺。
- 不实现授权历史归档。
- 不实现自动换 token。
- 不实现复杂配置继承或多环境层叠。
