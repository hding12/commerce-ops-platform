# OAuth Callback Deployer

本目录只存放 OAuth 回调服务的独立服务器部署与管理 CLI 源码。

## 这是什么
这是部署和管理工具，不是回调服务本体。

它的职责是把 `service-src/` 中的服务安装到独立服务器上，并维持一个可重复执行的部署闭环。

你可以把它理解为：
- `oauth-callback`：运行中的服务
- `oauth-callback-deploy`：把服务部署上去并持续管理它的工具

## 它解决什么问题
如果只有 `service-src/`，你还需要手工：
- 登录服务器
- 安装 Python
- 安装 `Caddy`
- 创建目录
- 配 `systemd`
- 配 HTTPS
- 推送店铺配置
- 检查服务状态

`oauth-callback-deploy` 把这些动作收敛成一组命令。

## 它的输入是什么
它依赖两类本地输入：

### 1. 部署实例配置
- 文件：`site.env`
- 位置：私密 workdir，例如：
- `$HOME/oauth-callback-work/sites/meli-oauth-prod-01/site.env`
- 内容：
- 服务器地址
- SSH 用户
- SSH 私钥路径
- 域名
- 公网 HTTPS 基地址
- 服务内部端口

### 2. 店铺配置
- 目录：`shops/`
- 位置：与 `site.env` 同级，例如：
- `$HOME/oauth-callback-work/sites/meli-oauth-prod-01/shops/`
- 内容：
- `longsee-mlc.json`
- `another-shop-mla.json`

这些店铺配置会在 `apply` 时自动推送到远端：
- `/opt/mercado-oauth-callback/runtime/config/shops/`

## 它不做什么
- 不运行 OAuth HTTP 服务本体
- 不替你在浏览器里完成 Mercado Libre 授权
- 不负责 token 交换
- 不负责业务 API 调用

## 它和运行态的关系
- 本地私密 workdir 由部署工具使用
- 远端 `runtime/` 由回调服务本体使用
- 两者不要混淆

简单说：
- 本地 `site.env` / `shops/*.json` 是“你准备给远端的输入”
- 远端 `runtime/config/shops/*.json` / `runtime/state/authorizations/*.json` 是“服务正在使用和产生的运行态”

## 目标
- 参考 `s-ui-deployer` 的工作区与命令模型。
- 实现独立服务器的一键部署、一键管理。
- 保持与 `service-src/` 和 `runtime/` 的职责边界清晰。

## 目录说明
- `src/oauth_callback_deployer/cli.py`：命令入口。
- `src/oauth_callback_deployer/config.py`：解析 `site.env`。
- `src/oauth_callback_deployer/validate.py`：本地配置校验。
- `src/oauth_callback_deployer/ssh.py`：封装 SSH 只读诊断。
- `src/oauth_callback_deployer/render.py`：渲染生成远端配置与部署清单。
- `src/oauth_callback_deployer/workflow/`：按命令拆分的 workflow。

## 当前命令
- `oauth-callback-deploy check`
- `oauth-callback-deploy diagnose`
- `oauth-callback-deploy render`
- `oauth-callback-deploy bootstrap`
- `oauth-callback-deploy apply`
- `oauth-callback-deploy status`

## 命令说明

### `oauth-callback-deploy check <site.env>`
- 只做本地校验
- 检查 `site.env`
- 检查 SSH 私钥路径
- 检查本地 `shops/` 配置是否合法

### `oauth-callback-deploy render <site.env>`
- 在本地生成部署产物
- 例如：
- `Caddyfile`
- `mercado-oauth-callback.service`
- `summary.json`
- `generated/shops/*.json`

### `oauth-callback-deploy diagnose <site.env>`
- 通过 SSH 做远端只读诊断
- 不修改远端

### `oauth-callback-deploy bootstrap <site.env>`
- 在远端安装基础依赖
- 创建目录
- 适合第一次部署前执行

### `oauth-callback-deploy apply <site.env>`
- 执行真正部署
- 上传服务源码
- 上传本地店铺配置
- 安装或更新 Python 虚拟环境
- 配置 `systemd`
- 配置 `Caddy`
- 重启并检查服务

### `oauth-callback-deploy status <site.env>`
- 查看远端当前状态
- 包括 `systemd`、端口监听和健康检查

## 一次完整部署的典型顺序
```text
准备 site.env 和 shops/*.json
-> oauth-callback-deploy check
-> oauth-callback-deploy render
-> oauth-callback-deploy diagnose
-> oauth-callback-deploy bootstrap
-> oauth-callback-deploy apply
-> oauth-callback-deploy status
```

## 当前原则
- 先实现低风险命令。
- 优先使用 Python 标准库与本机 OpenSSH。
- 不在首轮引入复杂模板引擎或容器编排。
