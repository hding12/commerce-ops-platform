# 独立服务器部署 CLI 方案

## 目标
参考 `s-ui-deployer` 的组织方式，为 OAuth 回调服务设计一套独立服务器、一键部署、一键管理的 CLI 工具。该工具负责把回调服务部署到单独的 Linux VPS 上，并保持与现有 `s-ui` 服务器零运行时耦合。

## 设计原则
- 独立服务器，不与 `s-ui` 争用 `80/443`。
- 独立域名或子域名，不复用 `s-ui` 的面板或订阅域名。
- 独立证书，不复用 `s-ui` 的 `/root/cert/<domain>/`。
- 独立 CLI，不依赖 `s-ui` 面板 API。
- 复用 `s-ui-deployer` 的工程模式，而不是复用其业务逻辑。

## 参考来源
当前方案参考 `s-ui-deployer` 的几个关键模式：
- 源码仓库和私密 workdir 分离。
- 每台服务器一个站点目录。
- 先 `check`、再 `diagnose`、再 `bootstrap`、再 `deploy`。
- 通过 SSH 执行远端安装与更新。
- 所有可写操作前先做本地校验和明确输出。

## 人工前置准备
- 开始部署前，先完成 [09-人工前置准备.md](/Users/huangweiding/Documents/CodexProject/mercado-ops/mercado-oauth-callback/design/09-人工前置准备.md)。
- 包括：购买独立云服务器、准备 SSH key、配置安全组、准备域名和 DNS、创建私密 workdir、填写 `site.env`。

## 目标结构

### 源码仓库
```text
mercado-oauth-callback/
  design/
  service-src/
  deployer-src/
  examples/
```

### 私密工作目录
```text
oauth-callback-work/
  sites/
    meli-oauth-prod-01/
      site.env
      logs/
      backups/
      generated/
  shared/
    ssh-keys/
    secrets/
```

真实 `site.env` 应放在：
- `<workdir>/sites/<site-id>/site.env`
- 例如：`$HOME/oauth-callback-work/sites/meli-oauth-prod-01/site.env`

仓库内提供的：
- [site.env.example](/Users/huangweiding/Documents/CodexProject/mercado-ops/mercado-oauth-callback/examples/site.env.example)
- [workdir-template](/Users/huangweiding/Documents/CodexProject/mercado-ops/mercado-oauth-callback/examples/workdir-template)

都只是模板，不是你的真实私密配置。

## 角色划分

### `service-src/`
- 存放 OAuth 回调服务本体源码。
- 负责 `oauth-callback serve` 等运行时命令。

### `deployer-src/`
- 存放部署与管理 CLI。
- 负责 SSH 连接、远端目录初始化、依赖安装、systemd 单元下发、Caddy 配置下发、更新和状态检查。

### `oauth-callback-work/`
- 存放真实服务器配置、SSH 私钥引用、日志、备份和生成文件。
- 不进入 Git 仓库。

## CLI 名称建议
- 部署 CLI：`oauth-callback-deploy`
- 服务 CLI：`oauth-callback`

这样保持分工清晰：
- `oauth-callback` 是服务自身命令。
- `oauth-callback-deploy` 是远端部署和运维命令。

## 部署 CLI 命令闭环

### `oauth-callback-deploy check <site.env>`
- 校验本地配置是否合法。
- 校验：
- `SITE_ID`
- `VPS_HOST`
- `SSH_USER`
- `SSH_KEY_PATH`
- `DOMAIN`
- `PUBLIC_BASE_URL`
- `SERVICE_PORT`

### `oauth-callback-deploy diagnose <site.env>`
- 只读 SSH 连接远端。
- 检查：
- SSH 可达
- 当前用户是否可 `sudo`
- 系统是否为 Ubuntu/Debian
- `80/443` 是否空闲
- 域名是否已解析到目标服务器

### `oauth-callback-deploy bootstrap <site.env>`
- 在远端安装基础依赖：
- `python3`
- `python3-venv`
- `curl`
- `tar`
- `unzip`
- `caddy`
- 创建远端目录，例如：
- `/opt/mercado-oauth-callback/`
- `/opt/mercado-oauth-callback/runtime/`

### `oauth-callback-deploy render <site.env>`
- 只在本地生成待下发文件。
- 输出到：
- `generated/`
- 生成内容建议包括：
- `Caddyfile`
- `oauth-callback.service`
- 部署清单摘要

### `oauth-callback-deploy apply <site.env>`
- 上传服务源码或构建产物。
- 创建或更新 Python 虚拟环境。
- 安装依赖。
- 写入 `runtime/config/shops/{shop_key}.json`
- 安装 `systemd` 单元。
- 安装 `Caddyfile`
- 重启服务并重载 `Caddy`
- 检查 `/healthz`

### `oauth-callback-deploy status <site.env>`
- 读取远端状态。
- 输出：
- `systemctl status`
- `ss -lntp`
- `curl https://<domain>/healthz`

### `oauth-callback-deploy tail-logs <site.env>`
- 查看远端应用日志和 Caddy 日志。

### `oauth-callback-deploy backup <site.env>`
- 备份远端：
- `runtime/`
- `Caddyfile`
- `systemd` 单元

### `oauth-callback-deploy upgrade <site.env>`
- 拉起一次安全升级流程：
- 同步新版本源码
- 重装依赖
- 重启服务
- 健康检查

## 最小 `site.env` 结构

`site.env` 只描述“部署实例”，不描述某个具体店铺。

```bash
SITE_ID="meli-oauth-prod-01"

VPS_HOST="203.0.113.10"
SSH_USER="ubuntu"
SSH_PORT="22"
SSH_KEY_PATH="/absolute/path/to/private-key.pem"

DOMAIN="auth.example.com"
PUBLIC_BASE_URL="https://auth.example.com"

SERVICE_PORT="18080"
```

## 店铺配置模型

店铺配置不再放在 `site.env` 中，而由服务运行态统一管理：

```text
runtime/config/shops/{shop_key}.json
```

例如：

```json
{
  "shop_key": "longsee-mlc",
  "shop_name": "Longsee",
  "site_id": "MLC",
  "enabled": true,
  "redirect_path": "/callbacks/meli/longsee-mlc",
  "expected_state": "replace-before-auth"
}
```

## 远端目录建议

```text
/opt/mercado-oauth-callback/
  app/
  .venv/
  runtime/
    config/shops/
    state/authorizations/
    logs/
    tmp/
```

## systemd 约定
- 服务名建议：`mercado-oauth-callback.service`
- 启动命令建议：

```text
/opt/mercado-oauth-callback/.venv/bin/oauth-callback serve --host 127.0.0.1 --port 18080 --runtime-dir /opt/mercado-oauth-callback/runtime
```

## Caddy 约定
- 对外只暴露：
- `https://<domain>/healthz`
- `https://<domain>/callbacks/meli/{shop_key}`
- `Caddy` 负责自动申请和续签证书。
- 应用仅监听本机 `127.0.0.1:18080`。

## 为什么采用独立服务器
- 不改现有 `s-ui-deployer` 的端口和证书模型。
- 不与 `s-ui` 的 `80/443`、2095、2096、443/tcp、8443/udp 发生冲突。
- 降低代理面板和 OAuth 回调服务的安全耦合。
- 部署失败不会影响现有节点服务。

## 为什么参考 `s-ui-deployer`
- 它的 CLI 工作流已经验证过适合“单台 VPS 起步，再逐步扩展”的管理方式。
- 它的 `源码仓库 + 私密 workdir` 边界非常适合本项目。
- 它的 `check -> diagnose -> bootstrap -> apply` 节奏适合后续 agent 接入。

## 当前实现建议
- 服务本体继续保留在当前 `service-src/`。
- 新增独立 `deployer-src/`，实现类似 `s-ui-deployer` 的部署 CLI。
- `site.env` 只保留部署实例配置。
- 店铺级配置放入 `runtime/config/shops/*.json`，以支持单服务实例管理多个店铺。
- 首轮不做复杂模板引擎，优先标准库 + OpenSSH/scp + 少量远端 shell。

## 当前建议的下一步
1. 在本项目中补 `deployer-src/` 目录与 README。
2. 固定 `oauth-callback-deploy` 的命令集合和 `site.env` 字段。
3. 先实现 `check`、`diagnose`、`render` 三个低风险命令。
4. 再实现 `bootstrap`、`apply`、`status`，完成首轮一键部署闭环。
