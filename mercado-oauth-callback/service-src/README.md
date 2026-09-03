# OAuth Callback Service Source

本目录只存放 OAuth 回调中转服务源码。

## 这是什么
这是 OAuth 回调服务的“运行时本体”。

它不是部署脚本，不负责购买机器，也不负责 SSH 到远端安装环境。它只负责在目标服务器上运行后，对外提供最小 HTTP 能力：
- `GET /healthz`
- `GET /callbacks/meli/{shop_key}`

## 它解决什么问题
Mercado Libre 在 OAuth 授权完成后，需要把结果回跳到一个固定的公网 HTTPS `redirect_uri`。

这个服务的职责就是：
- 把这个 `redirect_uri` 托管在你自己的独立服务器上
- 接收回调里的 `code`、`state`、`error`
- 根据店铺配置校验是否合法
- 把结果写到运行态文件，供后续工具读取

## 它不做什么
- 不负责 SSH 部署
- 不负责安装 `Caddy` 或 `systemd`
- 不负责购买服务器或域名
- 不负责真实 token 交换
- 不负责 Mercado Libre 商品、库存、订单等业务 API

这些事情分别由：
- `deployer-src/` 里的 `oauth-callback-deploy`
- 主项目 `mercado-ops/`
- 人工前置准备文档

来承担。

## 当前工程约定
- 使用 Python 3.10+。
- 以 `Typer` 作为 CLI 主入口。
- 以 `FastAPI + Uvicorn` 作为 `serve` 子命令启动的最小 HTTP 能力。

## 目录说明
- `src/cli/`：CLI 入口与子命令。
- `src/http/`：HTTP 路由、回调处理和结果页。
- `src/auth/`：授权回调参数解析。
- `src/state/`：`state` 校验逻辑。
- `src/store/`：授权结果落盘逻辑。
- `src/config/`：配置读取。
- `src/app/`：应用装配与 HTTP 服务启动入口。
- `tests/`：测试目录。

## 当前原则
- 只保留最小 CLI + 服务骨架。
- CLI 是主入口，HTTP 能力由 `serve` 子命令拉起。
- 不引入业务 API 代码。

## 当前命令
- `oauth-callback serve`
- `oauth-callback init-shop`
- `oauth-callback show-last`
- `oauth-callback validate-state`
- `oauth-callback list-shops`

## 命令说明

### `oauth-callback serve`
- 在服务器上启动 HTTP 服务
- 一般由 `systemd` 长驻执行

### `oauth-callback init-shop`
- 初始化或更新某个店铺配置
- 会写入 `runtime/config/shops/{shop_key}.json`

### `oauth-callback show-last`
- 读取某个店铺最近一次授权结果
- 会读取 `runtime/state/authorizations/{shop_key}.json`

### `oauth-callback validate-state`
- 检查某个 `state` 是否与店铺当前预期一致

### `oauth-callback list-shops`
- 列出当前运行态中已配置的店铺

## 运行态依赖
本服务运行时依赖的不是 `site.env`，而是项目运行态目录：

```text
runtime/config/shops/
runtime/state/authorizations/
runtime/logs/
runtime/tmp/
```

其中：
- `runtime/config/shops/*.json` 是店铺配置
- `runtime/state/authorizations/*.json` 是授权结果

`site.env` 是部署工具 `oauth-callback-deploy` 使用的部署实例配置，不属于本服务本体的运行输入。
