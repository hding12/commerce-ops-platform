# 商品分类机器访问操作

## 能力边界

详见 [界面与机器能力对照](catalog-ui-machine-parity.md)。本页示例名称、路径和地址均为无效占位或合成数据，不含真实凭证。客户端不读取生产数据根，不需要维护 CLI 的服务器权限。

## 管理员开通

服务器先部署并完成当前版本验收、恢复正式写门禁。维护 CLI 签发机器凭证；默认使用 Editor，只授予查询与归类。确实需要管理类目树时，另行签发 Admin 且增加 `catalog.manage`，不会因此开放其它业务 API。

本版新增 SQLite migration 21（机器凭证及生命周期审计，不改商品分类数据）。部署前按既有流程备份、进入维护模式并验证迁移；回退须遵循数据/代码配套恢复流程，不能只切回仅支持 schema 20 的旧程序。首次签发与撤销属于管理员维护动作，可在维护模式执行；凭证有效不代表业务写门禁已开放。

```sh
commerce-ops machine-identity issue --name catalog-operator --role editor \
  --scope catalog.read --scope catalog.classify \
  --expires-in-seconds 604800 --reason '商品分类运营' \
  --token-file /secure-private-dir/catalog.token
commerce-ops machine-identity list
commerce-ops machine-identity revoke --credential-id CREDENTIAL_ID --reason '结束任务'
```

输出文件必须不存在，父目录受限；通过加密通道送到操作者独占的 0600 文件，服务器不保留明文副本。密钥不贴到聊天、文档、参数或环境变量中。过期或吊销后立即拒绝，轮换创建新文件并撤销旧凭证。

SSH 使用独立无 sudo 的账户及专用公钥。`sshd` 的该账户 Match 配置至少如下，先 `sshd -t` 验证，再 reload；`authorized_keys` 由管理员维护，不能允许该账户改写。

```text
Match User commerce-machine
    AuthenticationMethods publickey
    PasswordAuthentication no
    KbdInteractiveAuthentication no
    AllowTcpForwarding local
    PermitOpen 127.0.0.1:8081
    PermitListen none
    AllowStreamLocalForwarding no
    GatewayPorts no
    AllowAgentForwarding no
    X11Forwarding no
    PermitTTY no
    MaxSessions 0
    ForceCommand /usr/bin/false
    AuthorizedKeysFile /etc/ssh/authorized_keys/%u
Match all
```

不能把 `PermitOpen` 改为 `any` 或 FastAPI 的 8000 端口。机器只经 8081 的代理认证分支；浏览器的 Basic Auth、CSRF 和其它页面不向隧道开放。服务器 8081 必须只监听回环。公网机器路径返回 404，伪造内部 header 不能绕过。

Caddy 站点地址本身不足以限制 socket；模板显式设置 `bind 127.0.0.1`，见 [Caddy bind 文档](https://caddyserver.com/docs/caddyfile/directives/bind)。身份头覆盖/移除依据 [reverse_proxy 文档](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)，SSH 转发边界依据 [sshd_config](https://man.openbsd.org/sshd_config#PermitOpen)。部署必须验证实际监听与未授权转发拒绝，不能只检查配置文字。

## 运营闭环

先建立本机回环隧道，保留 SSH 主机密钥验证，不使用 `StrictHostKeyChecking=no`：

```sh
ssh -N -T -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 \
  -i /secure-private-dir/machine.key \
  -L 127.0.0.1:18081:127.0.0.1:8081 commerce-machine@SERVER
```

在另一终端查询能力、未分类商品、可选类目及当前版本：

```sh
commerce-ops ops --base-url http://127.0.0.1:18081 --token-file /secure-private-dir/catalog.token discover
commerce-ops ops --base-url http://127.0.0.1:18081 --token-file /secure-private-dir/catalog.token catalog-list --category-id __unclassified__ --limit 100 --offset 0
commerce-ops ops --base-url http://127.0.0.1:18081 --token-file /secure-private-dir/catalog.token classifications
```

根据返回结果建立请求文件（以下商品为合成示例，不能直接用于生产）：

```json
{"updates":[{"product_key":"synthetic-socks","category_id":"baby-socks","expected_version":0}],"change_reason":"人工核对商品内容后分类"}
```

```sh
commerce-ops ops --base-url http://127.0.0.1:18081 --token-file /secure-private-dir/catalog.token assign --input /private/tmp/assign.json --idempotency-key review-20261004-01
commerce-ops ops --base-url http://127.0.0.1:18081 --token-file /secure-private-dir/catalog.token catalog-list --q synthetic-socks
```

界面刷新后应显示相同类目。每批最多 100 条；更多商品明确分批，每批独立 key，不能宣称跨批事务。名称搜索与界面一样忽略大小写；选父类目包括子类目。分页过程中其他人可能修改商品；写时仍按每条版本检查。

## 错误处理

- 网络超时：结果可能已经提交。重读核对，或用**原请求文件和原 key**重试；不自动换 key。
- 版本冲突：整批未写入。重新查询、核对他人的改动，再决定新请求；不能自动覆盖。
- 幂等冲突：同 key 请求内容或身份不同。核查调用记录，不通过换 key 盲目重试。
- 401：凭证无效、过期、吊销或传输入口错误；不退回浏览器身份。
- 403：角色/scope 不足或维护门禁关闭。不得绕过，按既有管理员流程处理。
- 参数错误：修正字段、合法类目、层级或批次规模；规则与界面共用。

当前图片查看仍通过商品库界面，机器摘要只提供主图摘要标识，不提供图片字节。机器没有库存、SKU、入库或渠道发布能力。服务端发现接口仅列出当前凭证可调用操作；新增能力必须同步对照文档及限制测试。

## 已安装的本机运营入口

本机已部署独立、non-editable 客户端，固定使用本次 release 对应依赖，不依赖临时 worktree，也不改已有开发虚拟环境。默认私有目录为 `~/.local/share/commerce-ops/machine-access/`；目录 0700，私钥和 token 0600，不纳入 Git。连接和客户端脚本在此目录，不含凭证正文。

```sh
~/.local/share/commerce-ops/machine-access/connect
~/.local/share/commerce-ops/machine-access/catalog-ops discover
~/.local/share/commerce-ops/machine-access/catalog-ops catalog-list --limit 100 --offset 0
~/.local/share/commerce-ops/machine-access/catalog-ops classifications
```

`catalog-ops assign --input <绝对JSON路径> --idempotency-key <唯一键>` 沿用上文请求格式和错误处理。脚本不自动重试写入。当前七天凭证为 Editor + 查询/归类，类目树管理仍需 Admin；过期通过管理员 CLI 重新签发。后续运营任务先运行 `discover` 确认实际能力，不读取服务器数据根或借用管理员 SSH 密钥。连接信息及关闭隧道命令见本机私有目录内 README，凭证正文不复制到任务记录。
