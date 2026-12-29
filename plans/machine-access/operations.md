# 商品分类、渠道与库存机器访问操作

[商品入库到各渠道刊登总指南](product-to-listing.md)

## 2026-11-27：公网HTTPS机器入口（用户授权扩展）

用户明确授权直接开放公网API。正式HTTPS站点的`/machine/v1/*`现可直接使用Bearer Token访问；本文后续“公网返回404/仅隧道”描述是初版边界，对本次批准的HTTPS站点不再适用。HTTP 8080保持404、8081保持回环监听，SSH限制不变，浏览器入口仍使用原登录认证。不新增scope，不签发或扩大旧凭证。

外层系统Caddy（`/etc/caddy/Caddyfile`）在应用站点内使用以下结构，应用自己的Caddy模板不变；不得把机器路由转发到不带机器认证代理的FastAPI端口：

```caddyfile
@machine_api path /machine/v1/*
handle @machine_api {
    reverse_proxy 127.0.0.1:8081 {
        header_up Host 127.0.0.1:8081
        header_up -X-Authenticated-User
        header_up -X-Commerce-Machine-Transport
    }
}
handle {
    reverse_proxy 127.0.0.1:8080
}
```

内部8081代理再次覆盖Host/transport并清除身份头，后端仍拒绝缺失/无效Bearer以及Cookie/Origin混入。只reload外层Caddy，不重启应用、不更改数据。变更前保存配置并运行caddy validate；回退移除上述机器分支，恢复原站点的`reverse_proxy 127.0.0.1:8080`，validate后reload。

验收：正式HTTPS有效既有Token的capabilities成功；无Token和伪造身份头均401，有效Token混入Cookie返回403，浏览器页面未登录401。未发送商品或渠道写入。旧Token仍缺新写scope，这是权限状态，不是网络故障。现有ops客户端仅支持回环URL，公网直接使用curl/HTTP客户端；旧隧道继续可用。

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

分类 v1 凭证仅提供分类能力。新增渠道/库存入口的合同见下节；能否使用以已部署版本和 `discover` 为准，旧凭证不会自动扩权。

## 渠道与库存扩展（2026-10-06 已部署）

完整范围见 [界面/机器对照](channel-inventory-ui-machine-parity.md)。命令仅接受注册的操作名，路径参数、查询参数和请求体均为 JSON 文件；不接受任意 URL。先运行 `discover` 获取当前凭证的操作、参数 schema 和分支权限。读取商品、主图和库存后，查询官方类目/属性，等待 AI 返回并核对，再保存草稿；图片准备、确认发布和结果查询是独立步骤。

管理员按需选择最少 scope。Viewer 可获 `channel.read`、`channel.sync`、`inventory.read`；Editor 另可获 `channel.ai`、`channel.draft`、`channel.price`；Publisher 另可获 `channel.publish`。角色和 scope 同时校验；克隆还需要 draft，重新提交还需要 sync。保持旧分类凭证不变，单独签发新凭证。

以下文件名及商品均为合成示例。`product-params.json` 内容为 `{"product_key":"synthetic-bag"}`；写请求须先按最新 schema 生成文件并经事实核对。

```sh
commerce-ops ops --token-file /secure-private-dir/channel.token invoke inventory.workspace --params /private/tmp/product-params.json
commerce-ops ops --token-file /secure-private-dir/channel.token invoke channel.ai_optional_attributes --input /private/tmp/reviewed-ai-input.json --idempotency-key attribute-review-01
```

AI 默认最多等待 180 秒，其他操作默认 20 秒，可通过 `--timeout` 设置 1–600 秒。客户端不自动重试。超时、截断或无法解析的写响应视为结果未知：保留原 body/key，先查询结果，不能换 key 盲目重发。媒体读取使用 `media.gallery_read --params <JSON文件> --output <新文件>`，只保存该商品授权读取的 JPEG/PNG/WebP，拒绝覆盖已有文件。

可售量以各店铺渠道库存为准。写入前核实账号、刊登、变体、原数量与目标绝对数量，写后回读。结果不确定时只对账，禁止自动重发。授权和参数见 [MCP 刊登维护与核算](mlc-operations-mcp.md)。

模型建议不能自动覆盖人工属性，原始描述短证据须明确选中；未选证据默认不发送。更换商品 Revision、类目或主图后重新获取辅助。上传渠道图片可能产生外部写入；确认发布前核对商品、店铺、SKU、价格、数量和媒体 READY。UNKNOWN 只读对账后再决策，不能自动重新发布。

## 跨线程共同入口（2026-10-10）

不分线程目录。所有已获用户业务授权的线程使用同一套 non-editable 客户端；不需要回到特定线程申请凭证。

```sh
~/.local/share/commerce-ops/machine-access/ops discover
~/.local/share/commerce-ops/machine-access/ops catalog-list --limit 1
~/.local/share/commerce-ops/machine-access/product-ops discover
```

- `ops`：Publisher，商品分类查询/归类、渠道查询/同步/辅助/草稿/售价/发布、库存查询、尺码结构读取/配置和尺码表管理。
- `product-ops`：受限 Admin scopes，商品事实/内部来源读取、手工入库、结构/媒体维护、归档、成本维护、渠道库存、类目管理及已有渠道链接预览/关联。Admin 角色不等于拥有全部 API，凭证不能签发凭证或管理系统。
- 兼容入口 `catalog-ops`、`channel-ops`、`product-sizes-ops` 现在指向新的 ops 配置；旧凭证本身未扩权。商品维护使用独立新凭证。
- 未开放销售个人信息等无关权限。每项操作仍检查角色、scope、账号范围、业务门禁、CAS、幂等及审计。凭证授权不代替商品/数量/价格等业务事实授权。

入口源代码在 `scripts/machine-access/entry.py`。本机私有目录 `~/.local/share/commerce-ops/machine-access/` 为 0700，配置、凭证为 0600；不读取或输出凭证明文。自动加锁建立/复用 SSH 隧道，严格校验主机密钥，只转发至服务器 8081。业务请求只执行一次，不自动重试或提权。配置 host 使用服务域名，主机密钥别名保留已验证身份。

凭证最长 30 天，到期由已有管理员连接按上文 machine-identity CLI 轮换，保留相同明确 scope，先安全安装新文件、只读验证，再撤销旧凭证。到期状态见本机 `access-status.json`。这不是自动续期；任务结束不撤销共享凭证、不关闭共享隧道。轮换、泄露撤销由运维负责，不绑定某个 thread。

客户端更新：在已验收代码上用 `uv pip install --python <私有目录>/client-venv/bin/python --no-deps ./product-core/tool-src ./product-ingest ./mercado-ops/tool-src ./paris-ops/tool-src ./commerce-ops` 安装固定本地包；不使用开发 venv 或 editable 临时 worktree。

执行前 discover，按返回 schema 组合原子能力；写后回读。错误区分凭证到期、scope 不足、维护只读、业务校验失败和 UNKNOWN。不得为消除错误自行扩大权限、重复提交或直接改库。共享凭证审计显示共同身份，任务应记录请求幂等键及操作结果以便追溯；暂未实现逐线程身份隔离。

## 商品文本维护（2026-10-29 能力扩展）

合同见 [商品文本维护](2026-10-29-product-text-write.md)。独立 `product-text-ops` 客户端使用新凭证 `product-text.token`，只授予 Admin 的 `product.facts.read`、`product.source.read`、`product.text.write`、`product.source.write`；原 `ops` / `product-ops` 凭证保持不变。安装及显式签发后，以 `~/.local/share/commerce-ops/machine-access/product-text-ops discover` 核对实际能力。

先读取当前正式事实与来源描述；`products.text_fields_update` 只修改已存在且 Product Type 定义允许的 Product 层 TEXT 字段，`products.source_description_update` 单独修改内部多语来源。每次均携带当前 `expected_revision_id`、原因和唯一幂等键。连续修改需使用上一次成功返回的新 Revision；写后分别回读，两次操作不宣称整体原子性。超时先核对，不换 key 盲目重发。历史 Revision 和渠道内容不随此次修正改写。

## 主图更新（2026-11-25）

独立 `hero-ops` 入口使用 Publisher 的 `channel.hero.read/draft/execute`，旧共享凭证不扩权。操作、权限及界面对照见 [主图更新机机接口](2026-11-25-hero-shop-update.md)。先 discover，再按商品与主图版本查询可更新店铺、preview、明确 confirm；只读 reconcile 不重发。

## 自营机器授权

持续授权的 CLI、轮换及撤销见[持续授权合同](continuous-identity.md)。当前仅用于隔离验收，原凭证和正式操作入口保持不变。

## 原生 OAuth 接入（2026-12-22 已发布验收）

已切换原生 OAuth 版本 `62366e55`，健康、可写及真实 MCP SDK 验收通过。固定原 MCP URL，无额外网关转发。Auth0 负责登录与续期，平台按 issuer + subject 的显式映射复查原应用授权。OAuth 仅开放 MCP，不给其它机器 API 增加认证方式，不改变网页 Basic Auth 或旧凭证。配置示例见 [Agent 对接指导](agent-mcp-oauth.md)，配置维护与边界见 [OAuth 合同](oauth-component-review.md)，结果见 [发布证据](../evidence/2026-12-22-mcp-native-oauth.md)。

## 2026-12-22 S1.3 和 S1.4 指定能力上线

生产 bd8fcde9 已启用 39–47、55–57、61–62。原 Auth0 身份替换为同一所有者、原店铺范围及原到期上限的持续授权，新增 catalog.read、catalog.classify、catalog.manage、product.structure.read、product.structure.write、product.sizes.write。旧绑定对应的授权已撤销。后续如回退代码，保留当前有效身份映射，不恢复已撤销授权。

79 项定向测试通过。13 维报告 s14-bd8fcde9，部署耗时 341 秒，维护至健康恢复 335 秒。重启后 write_enabled、健康检查、deploy doctor 和调度恢复通过。真实 OAuth 续期与公网 SDK 验收发现 15 项工具，验证原权限、分类与结构权限、分类归属、建议和结构选项。商品写入只使用合成数据测试。用法见 [Agent 对接](agent-mcp-oauth.md)。

### 2026-12-22 S1.5–S1.8 统一发布验收

生产版本 `10d702a5` 按 C 类切换，无数据迁移。范围为 78–98、108–110、114–121、125–137。图片沿用平台存储，MCP 鉴权分块传输。手工入库可确认写入正式库，排除 138–145、追加图片和 AI。root OAuth 增加已批准的七项 scope，旧授权已撤销。

定向测试 309 项通过。13 维证据和发布后 doctor 通过，切换 337 秒，维护 308 秒，重启后可写，维护已解除。生产 OAuth 刷新和 SDK 验收通过，共 31 个工具，其中手工入库 6 个。线上仅验证权限与只读业务调用，写入和原图往返使用隔离合成数据验证。

## 2026-12-29 刊登维护、渠道库存与核算

生产版本 `06e6fef8`，沿用渠道库存。已开放 01、02、04–20、22–24，详见 [MLC 操作表](mlc-operations-mcp.md)。请客户端刷新 `tools/list`，调用 `product_help` 查看实际权限。成本和历史流水按商品 SKU 共享，店铺操作另按当前 OAuth 主体和绑定账号校验。旧凭证不会自动增加权限。

网页、机器、Worker 和应用统一采用渠道可售量。订单保存组成与成本快照。历史流水、占用、审计和迁移结构继续用于核对，UNKNOWN 不自动释放。不调整历史数据。

发布证据为 13 维报告 `mcpops-06e6fef8`，已核对 41 个后端模块、重启、健康、可写状态和部署诊断。合成 MCP 客户端验证工具发现与写入边界。生产核验包括 OAuth 授权回读与未登录拒绝，不作为真实运营写入验收。
