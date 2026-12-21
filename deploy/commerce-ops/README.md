# Commerce Ops Platform 一键部署资产（deploy/commerce-ops）

> 文档角色：S7-01 可安装部署资产与纯静态渲染/preflight 内核的最小运维说明。冻结接口以
> `plans/2026-09-08-v2-s7-01-deployment-runtime-contract.md` 为基础；2026-11-27日常发布分级以
> [按风险分级发布合同](../../plans/2026-11-27-risk-based-release.md)为准。生命周期管理由`commerce-ops deploy`实现，纯React资源发布使用独立工具。


## 0. 先选择发布路径（2026-11-27）

| 本次实际变更 | 使用入口 | 是否全量数据备份 | 是否停写 |
| --- | --- | --- | --- |
| React页面、样式、交互，兼容现有API | `frontend-release.py` | 否；仅前端版本回滚记录 | 否 |
| 后端兼容修复、为已有Application开放机机路由 | 完整release + `release-evidence.py` + 原`deploy update/enable-writes` | 不默认；无迁移/数据改写时不做全量恢复 | 仅切换所需的短窗口 |
| schema、存储布局、批量不可逆历史数据修改 | 对应迁移方案 + 原发布入口 | 按受影响范围做一致备份与恢复验证 | 按迁移方案 |
| 代理、证书、端口、机器规格等 | 对应运维入口 | 不自动；涉及数据迁移才叠加数据流程 | 按影响范围 |

“后端”“机机接口”“安全敏感”不等同于“备份整库”。权限、scope、账号范围、CAS、幂等、审计及UNKNOWN测试继续保留，旧凭证不扩权。首次迁移和真实数据迁移不能走轻量路径。

### 所有发布共同要求

- 在隔离、干净的固定Git提交构建，记录来源、依赖锁、产物hash。先完成下载、构建、定向测试、浏览器验收及容量检查，最后才需要维护。
- 同产物证据可以复用，不重复安装/测试已验收的相同内容。不能把失败测试、未执行检查或旧跨binding证据写成新passed。
- 失败首先恢复原版健康与写入，再排查。不要让用户在维护窗口等待依赖下载或长时间开发。
- 明确区分“代码合入”“产物构建”“正式切换”“健康与可写核验”。只有后两项完成才报告上线。

### F：纯前端发布与回滚

前端manifest由现有后端按请求读取；先安装校验后的哈希资源，再原子切换manifest即可生效，不重启Web或Worker，不触发数据根、schema或写授权变化。独立版本记录保存frontend source commit；`.git/HEAD`与`ui-release.json.source_commit`保持真实后台基线，禁止伪装后端提交。

1. 从当前运行版本取得后台commit及前端manifest SHA（独立工具`status`）；确认本次API兼容性。
2. 使用独立`build`构建；已具备经过验证的完整候选时可用`pack`提取，无需重建。工具检查Git变更白名单、资源/清单hash，不接受任意自称来源的目录。
3. 跑受影响测试与真实浏览器主链路。上传整个artifact目录到受限发布目录，用相同工具执行默认dry-run；检查预期backend与当前manifest。
4. 显式`--execute`切换。仅root发布；有跨进程锁、当前manifest CAS、pending journal，拒绝不安全路径、symlink、资源同名不同内容及未恢复中断。
5. 验证前端版本和资源清单hash、healthz、后台PID、system status中的write_enabled。后台PID/commit及写入模式应保持不变。
6. 异常时按本次deployment id回滚，仍需当前manifest CAS。中断出现pending时先执行recover恢复原清单；不能删除journal后盲目重发。

旧哈希资源保留给已经打开的页面，不能部署新版本时直接清空assets；本轮不自动清理。后续完整后端release可重新装配React，但回滚目标必须包含当时实际生效的前端，不仅依赖旧版本标签。

### 前端工具命令示例

工具在受检源码的`deploy/commerce-ops/`目录；运行服务器可独立安装到`/opt/commerce-ops-release-tools/<工具提交>/`（root所有、不可被服务用户写入），同目录携带`verify-ui-release.py`。它们是管理工具，不需要改已安装后端代码或重启服务。以下变量须替换成实际固定提交与绝对路径，hash取工具输出，不手填猜测。

```bash
# 构建机：只安装前端依赖、类型检查、构建，不构建Python包
python3 "$TOOLS/frontend-release.py" build --repo "$REPO" \
  --source "$FRONTEND_COMMIT" --backend-base "$BACKEND_COMMIT" --output "$ARTIFACT"

# 也可复用已经verify的完整候选中的前端，仍检查Git差异范围
python3 "$TOOLS/frontend-release.py" pack --candidate "$CANDIDATE" --repo "$REPO" \
  --backend-base "$BACKEND_COMMIT" --output "$ARTIFACT"

# 服务器：读取当前版本；校验传输后的完整artifact
python3 "$TOOLS/frontend-release.py" status --root /opt/commerce-ops
python3 "$TOOLS/frontend-release.py" inspect --artifact "$ARTIFACT"

# dry-run不改文件；ARTIFACT_SHA取构建输出，CURRENT_MANIFEST_SHA取status
python3 "$TOOLS/frontend-release.py" apply --root /opt/commerce-ops \
  --artifact "$ARTIFACT" --artifact-sha "$ARTIFACT_SHA" \
  --expected-manifest-sha "$CURRENT_MANIFEST_SHA"

# 上传后artifact应由root持有且不可被其他用户写；确认上步通过后执行
sudo python3 "$TOOLS/frontend-release.py" apply --root /opt/commerce-ops \
  --artifact "$ARTIFACT" --artifact-sha "$ARTIFACT_SHA" \
  --expected-manifest-sha "$CURRENT_MANIFEST_SHA" --execute

# 回滚指定本次deployment_id，SHA必须对应当前版本；先不加--execute预览
sudo python3 "$TOOLS/frontend-release.py" rollback --root /opt/commerce-ops \
  --deployment-id "$DEPLOYMENT_ID" --expected-manifest-sha "$CURRENT_MANIFEST_SHA" --execute

# 若进程中断留下pending：先只读检查，再显式恢复到中断前状态
python3 "$TOOLS/frontend-release.py" recover --root /opt/commerce-ops
sudo python3 "$TOOLS/frontend-release.py" recover --root /opt/commerce-ops --execute
```

前端/后端发布禁止并发。前端工具持有安装目录旁的共享锁（正式路径`/opt/.commerce-ops-release.lock`）；后台切换窗口也必须持有同一锁，例如用`sudo flock -n /opt/.commerce-ops-release.lock bash <已审查切换脚本>`包住deploy、enable-writes和核验全过程。不要在另一个终端直接运行不持锁的完整发布。

若execute报告`unsafe installed ownership`，先核对安装根、frontend目录及ui-release.json的所有者和权限；旧安装可能保留775/664。仅对已确认root所有的代码目录/清单移除组及其他用户写位，勿递归修改数据根或secrets；重新核对status后按原CAS执行。拒绝发生在切换前，不代表发布成功。

共享锁与`.frontend-deploy`中的pending/history仅记录代码发布，不含业务凭证。正常发布会保留旧资源；恢复只回滚清单和UI元数据。看到pending不可手工删除文件强行重试。

### C：兼容后端/机机接口发布

**准入**：确认无schema/migration/data root变化、无启动数据改写、无不可逆历史转换；当前与回滚代码均兼容数据。增加写接口须按真实业务风险测权限与幂等等，不能用整库备份代替这些测试。

**在线准备阶段（保持生产可写）**：

1. `build-release.sh --ui react <候选绝对路径>`构建一次完整包；不要重复构建已验收的同一产物。
2. 执行风险定向测试、安全测试及需要的真实浏览器验收；未改项目只核对依赖/差异和既有证据，按AGENTS分层门禁复用。
3. 通过现有Admin入口采集当前`system status --json`和必要的`system doctor --json`，检查schema/migration head、pending与SQLite完整性。只保存状态/计数/哈希，禁止复制正式业务数据作为fixture。
4. 准备13维审查证据和回滚包。data维使用当前只读检查+本次无数据行为变化审查；不自动新建全量backup/restore。生成绑定**候选**的报告，不能直接套用旧commit的写授权。
5. `deploy doctor`和候选`deploy update --release-dir ... --release-id ... --dry-run`先通过。保留当前实际安装包（包含独立前端更新）及原证据，核对空间足以容纳候选/回滚。配置快照继续由deploy内核自动保存，它不是全量业务备份。

**短时切换阶段**：

1. 停止会写入的定时调度；等待正在执行的业务任务安全结束，不能取消UNKNOWN或强杀渠道请求。需要时进入原维护入口。
2. 执行原`commerce-ops deploy update --release-dir <候选> --release-id <新ID>`。该入口负责代码/配置切换与失败回滚。
3. 经原`commerce-ops system enable-writes --bundle <新证据目录> --source-root /opt/commerce-ops --reason <本次发布原因>`恢复写入。不得直接修改模式/授权表、伪造source_commit。
4. 验证healthz、deploy doctor、system status；按风险进行启动授权复验，恢复Worker、广告和销售等原先启用的任务。
5. 任一步失败，优先恢复原实际release、原证据及服务状态；不恢复旧数据库覆盖新订单/库存。恢复正常后再排查。

Linux 上同时启动 Web 和 Worker 时，同一服务账号可在两次完整性检查重叠期间共用一次成功的 SQLite 完整性扫描。只有主库文件身份与修改信息一致且未检测到 WAL 或回滚日志时才共用。通过本机抽象 Unix 套接字通知，检查结束后不留可供下次启动使用的结果。通信失败、扫描异常或文件变化会回到独立检查。外键、授权绑定、锁和待处理记录仍逐进程核验。

部署预检和恢复写入之间存在业务写入及模式切换，仍分别检查。复测维护时间时分别记录恢复写入和服务启动的耗时，不能将并发减少一次扫描直接换算为节省一次完整扫描的墙钟时间。

**SQLite锁竞争处理**：维护审计或授权遇到`database is locked`时，先暂停调度、等待业务任务安全结束，再停止占锁的Web/Worker，经原维护/授权入口重试。deploy自动启动进程可能与授权检查竞争，必要时暂停这些启动进程，完成enable-writes后再启动。不得删除journal/WAL、修改数据库模式或跳过门禁。systemd显示active不代表HTTP就绪，必须等healthz成功，并核对启动后的write_enabled；完整性检查期间可能尚未监听端口。

`release-evidence.py`仅组装和验证操作者提供的真实13维材料，不跑测试、不自行填passed、不切换服务、不直接启用写入；旧bundle永不覆盖。命令输入与例子见该工具`--help`及下方证据说明。

### 候选发布证据命令

使用候选包的Python（不是旧版本解释器），通过既有管理员环境加载方式提供正式数据根配置；工具只经既有binding probe读取绑定信息，不读取凭证正文。

```bash
"$CANDIDATE/venv/bin/python" "$TOOLS/release-evidence.py" \
  --review "$REVIEW_JSON" --artifact-root "$REVIEW_ARTIFACTS" \
  --release-root "$CANDIDATE" --output "$NEW_BUNDLE"
```

`review.json`顶层严格为`report_id`、`actor`、`evidence`。每项必须包含真实审查的`evidence_id`、`dimension`、`contract_ref`、`test_type`、`command`、`exit_code`、`status`、`duration_ms`、`note`及`artifacts`（每个文件的相对`path`、`sha256`、`kind`）。完整格式可看工具文件开头的合成示例。必须覆盖git、data、consistency、product、ai、media、inventory、channel、security、deploy、compat、web、rollback全部13维；不得把一个示例机械复制成13项通过。

证据可引用一致补丁和环境的已有测试，但本次要明确审查适用性并绑定候选；工具不接受旧报告的`reused_from`跨绑定捷径。文件只放脱敏命令结果和审查说明，不含订单、凭证或正式数据副本。失败、未知、hash不一致、路径越界或已有输出目录均拒绝；该命令不自动启用写入。纯前端F路径无需重新生成这份后端报告。

### D/I：数据与基础设施

- D按实际受影响数据设计一致备份、恢复及不可逆风险控制；若需要正式全量备份，沿用原Admin backup/verify/restore，不直接复制运行中SQLite。
- 容量和内存预算覆盖**backup create内置校验、独立verify、restore**，不能只在恢复前补资源。先预算再维护；不满足则不开始停机。
- 首次迁移和具体迁移合同继续生效。恢复演练只在隔离根，不启Worker、不调用渠道。
- I仅修改代理/域名/端口时做配置验证和回滚；主机/数据盘迁移有数据风险时按D。不因基础设施标签强制每次备份全库。

## 1. 目录与安装形态

部署资产随包安装到 `/opt/commerce-ops/share/deploy/`，源码树对应本目录：

```text
deploy/commerce-ops/
  README.md                      # 本文件（安装/升级/回滚/风险最小运维说明）
  build-release.sh               # 完整后端release构建器（见 §9）
  frontend-release.py            # 独立前端构建/提取/切换/回滚/中断恢复
  release-evidence.py            # 从已审查真实材料组装候选13维报告
  install.sh                     # 唯一 shell bootstrap（前置校验后交棒 deploy install；
                                 #   S7-01ag：--release-dir 伪 release/旧式绝对 shebang 受控拒绝）
  env/commerce-ops.env.template  # 环境文件模板：冻结键集 + 占位符，不含真实值
  units/commerce-ops-web.service     # systemd 模板（web，回环）
  units/commerce-ops-worker.service  # systemd 模板（worker，单实例）
  units/commerce-ops-caddy.service   # systemd 模板（caddy，HTTP 反代 + basic auth）
  caddy/Caddyfile.template       # Caddy 主配置模板（渲染 3 个标记；不含 secret/用户行）
  tests/README.md                # 部署合同定向测试位置说明
```

release 目录（build-release.sh 产物，安装目标 /opt/commerce-ops）布局：

```text
<release>/
  venv/                          # uv frozen/no-dev/no-editable 安装（本地路径依赖实体装入）
  venv/bin/commerce-ops          # 位置无关 POSIX shell wrapper（自解析 venv/bin/python）
  venv/bin/python                # venv 解释器（uv venv 形态；可指向系统 python 的符号链接）
  share/deploy/                  # 随包部署资产副本（install.sh/README/env/units/caddy）
  .git/HEAD                      # 最小只读基线：detached 当前 commit（RuntimeBindingProbe 复算 source_commit）
  commerce-ops/uv.lock           # 源码锁副本（只读；复算 deps_lock_sha）
```

统一数据根：`COMMERCE_OPS_DATA_ROOT=/var/lib/commerce-ops-platform`、
`COMMERCE_OPS_SECRETS_ROOT=/etc/commerce-ops-platform/secrets`（二者相同/嵌套一律 fail-closed）。
`env`/`units`/`caddy` 内的模板**只含安全默认值与占位符，不含凭证、密码或哈希**；真实值只在
安装/用户命令运行时由管理员输入或由 CLI 原子写入。

## 2. 目录、用户与权限（冻结矩阵摘要）

| 路径 | 用途 | owner:group | 权限 |
| --- | --- | --- | --- |
| `/var/lib/commerce-ops-platform` | 数据根 | commerce-ops:commerce-ops | 0750 |
| `/etc/commerce-ops-platform` | 配置根 | root:commerce-ops | 0750 |
| `/etc/commerce-ops-platform/commerce-ops.env` | 环境文件（非敏感） | root:commerce-ops | 0640 |
| `/etc/commerce-ops-platform/secrets` | 凭证根 | root:commerce-ops | 0750（root 管理写；组只读遍历） |
| `/etc/commerce-ops-platform/secrets/web/` | CSRF secret 目录（S7-01v） | root:commerce-ops | 0750（root 管理写；组只读遍历） |
| `/etc/commerce-ops-platform/secrets/web/csrf.secret` | CSRF secret（S7-01v；install/apply 幂等原子 ensure，绝不读取/输出内容） | root:commerce-ops | 0640 |
| `/etc/commerce-ops-platform/secrets/credentials/` | 凭证文件目录（`credential` CLI 以 root 创建；部署规则兜底校正） | root:commerce-ops | 0750（凭证文件 0640：仅 owner 写、组只读、other 零权限） |
| `/etc/commerce-ops-platform/caddy/users.caddy` | Basic Auth 用户行（受管 snippet） | root:commerce-ops | 0640 |
| `/etc/commerce-ops-platform/caddy/Caddyfile` | 渲染后的 Caddy 配置 | root:commerce-ops | 0440 |
| `/etc/commerce-ops-platform/units/` | 渲染后的 systemd 单元 | root:root | 0644 |
| `/etc/commerce-ops-platform/deployed-version.json` | 版本/资产哈希/回滚指针 | root:root | 0644 |
| `/etc/commerce-ops-platform/backups/` | 生命周期自动备份 | root:root | 0750 |
| `/opt/commerce-ops/venv/` | release 虚拟环境 | root:root | 0755 |
| `/opt/commerce-ops/share/deploy/` | 随包安装的部署资产副本 | root:root | 0755 |

商品列表与缩略图在服务账号首次读取时按需生成，位于数据根下的 `.read-cache-v1/`（目录 0700，文件 0600）。`catalog.sqlite3` 按商品保存列表摘要，`thumbs.sqlite3` 最多使用 128 MiB，接近上限时分批淘汰旧图。业务库表结构、商品版本和原图均保持原样。

发布后通过已登录的商品库读取首页即可预热。首次生成和更换主图后的首次读取仍有处理成本。缓存不可用时自动从原始数据读取。若缓存库整体损坏，停止使用该目录的服务后可仅移走此缓存目录，再由服务账号重新生成。恢复或回滚不依赖这些文件。修改商品摘要的计算规则时需要更新缓存目录版本，调整缩略图生成规则时需要更新 `PRESET`。

专用用户 `commerce-ops`：system account、nologin、无密码；web/worker/caddy 三个 systemd
单元均以该用户运行（Caddy 绑定高位端口无需特权）。测试注入：`COMMERCE_OPS_DEPLOY_PREFIX`、
`COMMERCE_OPS_SYSTEMCTL`、`COMMERCE_OPS_CADDY_BIN`（生产路径下缺失即按冻结默认）。

**凭证写/读分离（S7-01l 修订）**：`credential put/rotate` 以 root 执行（先过 OS 授权），
写入后目录与文件 group=commerce-ops 且模式符合矩阵；web/worker（commerce-ops 专用用户）
只经无写入口的只读解析面（`ServiceCredentialReader`）读取凭证——OS 组位只有只读、类型面
无写方法，不能借组权限改写。单用户本地开发（非 root 或非冻结部署凭证根）保持严格私有
0700/0600（owner==当前用户）。早于本修订的 root:root 布局：`credentials/` 目录由
`deploy apply` 自动校正；既有凭证文件由 root 一次性执行
`chgrp commerce-ops /etc/commerce-ops-platform/secrets/credentials/*.json &&
chmod 0640 /etc/commerce-ops-platform/secrets/credentials/*.json` 校正（此后 CLI 写入自动
维持矩阵）。

## 3. 首次部署 runbook（防鸡生蛋）

0. 构建 release（见 §9）：在干净 Git 基线执行
   `deploy/commerce-ops/build-release.sh [--ui react|legacy] <绝对输出目录>`，产出可整体复制到
   `/opt/commerce-ops` 后仍可运行的 release（位置无关 wrapper + venv python +
   share/deploy + 最小 .git/HEAD + commerce-ops/uv.lock）。

1. `install.sh --release-dir <DIR>`（root；创建专用用户/目录与权限、原子安装 release、
   落盘 env（仅当不存在）、初始化数据根与 schema（只读模式）、渲染候选配置、
   幂等生成 CSRF secret（`<secrets_root>/web/csrf.secret`，root:commerce-ops 0640；
   已存在且安全绝不轮换）；不 enable/start）；
   已安装 CLI 时 install.sh 交棒 `commerce-ops deploy install`，语义唯一在 Python 侧。
   S7-01ag：`<DIR>` 必须是 build-release.sh 产物（或同构基线）；旧式绝对 shebang /
   缺基线的伪 release 在 install.sh 与 `deploy install/update` 的任何复制/系统动作前
   受控拒绝（exit 3 / configuration_error）。
2. 在 env 中填写 `WEB_ALLOWED_HOSTS`：公网经 Caddy 访问的实际 Host——HTTP 8080
   形态须同时包含裸域名与带端口两种（示例 `WEB_ALLOWED_HOSTS=example.com,
   example.com:8080`）；`WEB_BIND` 定制值即 systemd web serve 实际监听的回环地址。
   留空/缺失时 web serve 启动即 fail-closed（`deploy apply` 后 web 单元会以
   configuration_error 退出，属预期安全行为——补齐 env 后 `deploy apply` 生效）。
   同时填写商品入库三项非敏感配置 `INTAKE_AI_BASE_URL` / `INTAKE_AI_MODEL` /
   `INTAKE_AI_CREDENTIAL_REF`（见 §8；模板默认值为 example.invalid 占位，正式部署
   必须替换；API key 另经 `credential put` 写入 secrets 根，不落 env）。
3. `commerce-ops user add <username> --role <role>`：创建首个启用用户，生成 users.caddy，
   对候选组合 `caddy validate`；Caddy 未 active ⇒ 不 reload，记录 pending_apply。
4. `commerce-ops deploy apply`：preflight 要求 ≥1 启用用户且 users.caddy 有对应条目，
   通过后幂等 ensure CSRF secret 并落盘生效配置 enable+start，postflight 冒烟。

任何阶段都不生成绕过 Basic Auth 的临时站点配置；`users.caddy` 不是模板产物，只由
`commerce-ops user` 命令维护。

## 4. Caddy 与网络边界

- Caddy 公网只监听 `CADDY_PUBLIC_ADDR`（默认 `:8080`，可配置；禁止 80/443）；另设机器专用 `127.0.0.1:8081`，只允许 SSH 隧道访问，不提供公网机器认证入口。操作见 [机器访问运行说明](../../plans/machine-access/operations.md)。
- Web(FastAPI) 只监听回环（`WEB_BIND`，默认 `127.0.0.1:8000`；只允许回环地址+合法
  端口），公网唯一入口为 Caddy。S7-01v 起 `web serve` 在**实际分派时**从同一 environ
  解析 `WEB_BIND` 生效（显式 CLI `--host`/`--port` 可逐字段覆盖），因此 systemd 声明的
  `WEB_BIND` 定制值即 web 进程实际监听地址；同时从同一 environ 读取
  `WEB_ALLOWED_HOSTS` Host allowlist（缺失/非法 → 启动 fail-closed）——必须在 env 中
  填写公网域名/IP 及带端口 Host（HTTP 8080 示例：`example.com,example.com:8080`）。
- Basic Auth 在 `reverse_proxy` 之外（未认证返回 401 不进上游）；`reverse_proxy` 内以
  `header_up X-Authenticated-User {http.auth.user.id}` 覆盖入站伪造身份头；FastAPI 只信回环来源。
- CSRF secret 由 `deploy install/apply` 幂等原子 ensure 于
  `<secrets_root>/web/csrf.secret`（root:commerce-ops 0640；Python `secrets` 高熵生成、
  同目录临时文件+fsync+rename；已存在且安全绝不轮换；符号链接/目录/弱权限/过短
  fail-closed）；`web serve` 生产缺省只读该受控文件（显式注入 seam 时优先且不读文件）。
- 本部署包不修改、不接管系统内其它既有服务；OAuth 回调保持独立 HTTPS 服务（互不经过）。
- 渲染产物在 apply/doctor/验收中一律先 `caddy validate` 再 enable，任何不存在语法都在
  enable 前被拦截。

## 5. 已接受风险记录（安全决策锚点，S7-01 合同 §5.4）

公网明文 HTTP 面下，Basic Auth 口令、身份头与业务数据可被监听/篡改/重放（无加密传输，
明文信道承载 Cookie/CSRF 与表单）。缓解边界不消除该风险：凭证永不进入浏览器/8080 链路；
Web 只信回环；公开错误不泄漏秘密或路径；审计与角色门禁是真正的安全边界。产品面在取得
HTTPS 前不得声称"安全部署"。本记录供 S7-03 安全决策归档引用。

## 6. 渲染/preflight 内核与测试

模板渲染、确定性路径/env 校验、内容哈希、静态 preflight 与安全文件写辅助的唯一实现位于
`commerce-ops/src/commerce_ops/cli/deploy_assets.py`（stdlib + 平台错误模型，不读取环境隐式
默认、不调用 systemctl/caddy、不创建系统用户）。生命周期与 release 可迁移性预检（S7-01ag）
位于 `commerce-ops/src/commerce_ops/cli/deploy.py`。部署合同定向测试（仓库根执行
`uv run --project commerce-ops pytest -q commerce-ops/tests/test_deploy_assets.py commerce-ops/tests/test_cli_deploy.py`）；
release 构建器定向测试：`commerce-ops/tests/test_release_builder.py`（fake uv + 临时 Git 仓库，
不联网）。shell 语法门禁：`bash -n deploy/commerce-ops/build-release.sh deploy/commerce-ops/install.sh`。

## 7. 当前边界与已知状态（诚实声明）

本仓库交付的是可安装资产、纯静态渲染/preflight 内核、`commerce-ops deploy` 生命周期命令族
（install/apply/status/restart/logs/update/doctor/uninstall；系统动作经注入 runner，生产
CommandRunner 不在此执行）与 S7-01ag 可迁移 release 构建/部署前置校验。模板/单元渲染后的
最终语法（如 `header_up` 覆盖写法与可选加固行）须在真实部署机对应 Caddy 版本上经
`caddy validate` + 伪造头实测收口（S7-01 合同 §7 核对项 8）；本仓库提交不包含真实部署机的
二进制实测证据。真实安装、生产端口、生产 API 写与正式运行态不在本仓库交付范围触碰。

## 9. 可迁移 release 构建与部署前置（S7-01ag）

### 9.1 build-release.sh（唯一 release 构建器）

```
build-release.sh [--ui react|legacy] <绝对输出目录>
```

Linux 生产构建使用系统 Python，并禁用构建缓存，避免服务用户无法访问构建用户家目录中的解释器，或本地路径依赖复用旧 wheel：

```sh
UV_PYTHON_PREFERENCE=only-system UV_NO_CACHE=1 deploy/commerce-ops/build-release.sh /tmp/<唯一产物目录>
```

UI 类型在构建时固定，默认 `legacy`。React 与 legacy release 是独立完整包；回退时重新部署旧包，不回滚业务数据库。React 包清单 `ui-release.json` 记录 `source_commit`、固定 Python marker 与 React manifest 的 SHA-256。部署前从 release 根校验：

```sh
python3 /opt/commerce-ops/share/deploy/verify-ui-release.py /opt/commerce-ops --expected-ui react
```

该清单用于部署时识别和校验 UI 包，不改变 `enable-writes` 的 RuntimeBindingProbe 绑定合同。

两份包必须使用不同的部署 `--release-id`，例如 `<提交短号>-react` 与 `<提交短号>-legacy`。`deploy update` 的无变化判断包含源码/依赖基线，但不包含 UI 类型；切换同一提交的两份包时不能省略此参数。回退前先对保留的完整包运行上述校验（`--expected-ui legacy`），再经原有 Admin 部署入口执行 `deploy update --release-dir <legacy包绝对路径> --release-id <提交短号>-legacy`；先使用同参数加 `--dry-run` 检查。完成后核验已安装包类型、服务健康和写入门禁，按既有验收报告及 `system enable-writes` 流程恢复可写。此操作只替换应用发布，不执行业务数据 restore。

部署前检查 `venv/bin/python` 最终指向系统 Python 3.12，并以服务用户执行产物的 `commerce-ops --version`。核对本轮变更的已安装源码/静态资源与 Git 源文件校验和；仅 `.git/HEAD` 一致不足以证明打包正确。同一提交重新构建时使用新的 release ID，避免部署指纹判定为无变化。重启后等待 HTTP 就绪再验收，systemd active 不等于已经监听端口。这是操作规程，构建脚本尚未自动强制上述环境变量。

- 前置：仓库根含 `.git` 与 `commerce-ops/uv.lock`；**Git 工作树干净**（拒绝 tracked
  修改/未跟踪文件，release 只从干净基线构建）；构建机可用 `git` / `uv` / python 3.12。
- 只接受**绝对输出目录**；拒绝符号链接目标、已存在非空目标（空目录目标允许并原子替换）。
- 构建：`uv venv`（python 3.12）+ `VIRTUAL_ENV=… uv sync --project commerce-ops
  --active --frozen --no-dev --no-editable`——以 `commerce-ops/uv.lock` frozen 安装，
  dev 组排除，项目与全部本地路径依赖（product-core / product-ingest / mercado-ops /
  paris-ops）以 non-editable 实体装入 `release/venv`（运行期不依赖源码树）。
  frozen 安装/构建 wheel 需要构建机访问包索引（与生产数据/写门禁无关）。
- **位置无关 wrapper**：uv 生成的 venv 控制台脚本带构建机绝对 shebang（staging 路径），
  构建器将其改写为 POSIX shell wrapper——运行时从自身位置解析 `venv/bin/python` 并执行
  `python -m commerce_ops.cli.main`；构建在**同父目录隐藏 staging** 完成后**原子 rename**，
  随后实际执行 `--version` 冒烟证明移动后可运行（禁止依赖构建机绝对 shebang）。
- **最小只读基线**：release 根写入 `.git/HEAD`（detached 当前 commit，0444）与
  `commerce-ops/uv.lock`（源码锁副本，0444），保证 RuntimeBindingProbe 以 release 根为
  repo_root 时可复算 `source_commit` / `deps_lock_sha`（S7-05A 启动授权复验）。
- 部署资产（install.sh/README/env/units/caddy）复制到 `release/share/deploy`。
- 失败自动清理 staging 与半成品；绝不读取 workspace/secrets/state/.env。
- 退出码：0 成功 / 1 前置、构建或冒烟失败 / 2 用法错误 / 3 目标目录配置错误。

### 9.2 部署入口前置校验（install.sh 与 deploy install/update/doctor）

在任何复制/系统动作之前，部署入口要求 release 满足（受控拒绝，配置错误）：

1. `venv/bin/commerce-ops`：普通文件、可执行、非符号链接；首行 shebang 必须为位置无关
   启动器（`/usr/bin/env` / `sh` / `bash` / `dash` 等白名单）；其他**绝对解释器 shebang**
   （pip/uv 旧式 console script 形态）判为旧式绝对 shebang（reason `release_legacy_shebang`）；
2. `venv/bin/python` 存在且可执行（uv venv 形态：允许指向真实解释器的符号链接；
   reason `release_venv_invalid`）；
3. `share/deploy` 必需部署资产齐全；
4. 最小基线 `.git/HEAD`（真实目录内普通文件；内容为 40/64 位 hex detached commit 或
   `ref:` 引用）与 `commerce-ops/uv.lock`（普通文件、非符号链接、非空）——缺任一即伪
   release（reason `release_baseline_missing`）。

`install.sh --release-dir` 在 shell 侧做同样只读预检（exit 3）；`commerce-ops
install/update --release-dir` 在任何复制/服务账号/CSRF/目录动作前预检（dry-run 同样拒绝），
复制仍以同目录 staging + 原子 rename + 失败回滚执行；`deploy doctor` 报告已安装 release
的 `release_layout` 检查项。

## 8. 商品入库（Intake）远端模型配置（非敏感；S7-01ac）

`commerce-ops.env` 新增三项**非敏感**运行配置，`web serve` 在**实际分派时**从同一 environ
解析并装配真实 Intake 服务（缺少任何一项或配置非法 → 启动即 `configuration_error`，不降级）：

| 环境键 | 含义 | 说明 |
| --- | --- | --- |
| `INTAKE_AI_BASE_URL` | 远端 OpenAI-compatible 端点根地址 | 只允许 **HTTPS 且非本地回环**（拒绝 HTTP remote / 127.0.0.1 / localhost） |
| `INTAKE_AI_MODEL` | 远端模型标识 | 只允许字母数字与 `. _ : / + -`；非敏感，不含账号口令 |
| `INTAKE_AI_CREDENTIAL_REF` | secrets 根中凭证的**引用名** | 只保存引用、永不写 key 本身 |

约束与运维要点：

- env 模板默认值只用 `example.invalid` 保留域名与占位形态（
  `INTAKE_AI_BASE_URL=https://intake-models.example.invalid/v1` 等），**不含真实域名、
  模型账号或任何 secret**；正式部署前必须替换为真实模型网关与模型标识。
- **API key 不落 env**：由 root 执行
  `commerce-ops credential put <INTAKE_AI_CREDENTIAL_REF 值> --kind ai_api_key` 写入
  secrets 根（`/etc/commerce-ops-platform/secrets/credentials/`）；web/worker 只在实际
  推理时经只读凭证解析面按该引用读取，任何阶段都不把 key 放进 env、文档或交付物。
- 受控 prompt、模型 Profile/provider/capabilities、prompt·schema 版本与超时均来自代码内
  受控常量（`commerce_ops.cli.intake_settings`），**env 不能注入任意 prompt 或 secret**。
- 变更 env 后执行 `commerce-ops deploy apply` 生效；`web serve` 缺三项、base URL 非
  HTTPS/回环、坏 model/ref 或内置商品类型目录为空时，都会在引导/业务写之前稳定失败。

## 8.1 渠道属性辅助模型覆盖（可选）

部署 env 可选成对配置 `CHANNEL_ATTRIBUTE_AI_MODE=text_p2` 与
`CHANNEL_ATTRIBUTE_AI_MODEL=openai/gpt-6-luna`。模板中只注释示范这对设置，新安装默认沿用
既有 profile；需要启用时应在 env 文件中取消注释并保留成对值。两项规则由
`commerce_ops.cli.channel_attribute_settings.resolve_channel_attribute_settings` 校验；
缺少两键时保留既有渠道属性 profile，半配或空值会 fail-closed，未知键仍拒绝。旧 env
缺少这两项时，`deploy update` 不会补写键，成功更新与失败
回滚都会保留当前解析结果。该设置只影响渠道属性辅助，不改变 Intake 模型配置。

`CHANNEL_ATTRIBUTE_AI_MODE=bound_vision_p2` 启用商品资料＋已确认短证据＋对应变体主图。
图片仅支持颜色/图案；未获取有效绑定图时可降级文本，身份/版本错误仍拒绝。
主图只读，不修改 SKU 或绑定。目的地与凭证引用继承已配置 AI 服务。
该模式自动选择 `channel_attributes_bound_p2_v1`；部署 env 不需要添加 prompt 键。
回退只需将 mode 改回 `text_p2` 并通过既有部署流程应用，model 保持不变。
