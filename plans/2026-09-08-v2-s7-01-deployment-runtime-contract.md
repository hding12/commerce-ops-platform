# S7-01 部署运行态与统一 CLI / 一键部署包合同

> 文档角色：Stage 7 S7-01（部署包）的**冻结接口与验收边界**。本文件只定义 S7-01 实现的无歧义接口、语义、退出码、目录/权限、幂等与回滚合同，不改变任何既有 V2 架构决策。
>
> 权威依据（冲突以它们为准）：
> - `plans/2026-09-02-commerce-ops-platform-v2-design.md`（V2 权威设计：§2.1/2.2 架构与入口、§5.1/5.3 认证与用户、§16.1-16.4 网络拓扑/CLI、§17.3 enable-writes、§18.5 安全决策记录、§20 OAuth 对齐待办）
> - `plans/2026-09-02-commerce-ops-platform-v2-implementation.md`（§10.1 S7-01：写入 `deploy/commerce-ops/`、`commerce-ops/src/commerce_ops/cli/`、部署 tests/docs）
> - 根 `AGENTS.md` 与 `commerce-ops/AGENTS.md`、`plans/evidence/v2-global-progress.md`（现状与证据台账）
>
> 本文档不构成最终验收；严格验收由 Codex 在正式树执行。本文档写入路径仅 `plans/` 下本文件；本任务未读取 `commerce-ops/src/**`、`commerce-ops/tests/**`、`deploy/**`、正式运行态与 secrets（§7 列出实现首日须在正式树核对的基线）。

## 0. 冻结范围与关键边界

S7-01 交付物 = 生产组合 bootstrap + 统一 `commerce-ops` CLI（web serve / worker run / system status+doctor / user add+update+disable）+ 一键部署包（systemd 单元、Caddy 配置、生命周期命令、env/权限模板）+ 对应测试与最小运维文档。边界：

- **冻结**：命令树与退出码；数据根三入口一致性；部署目录/用户/权限/单元；生命周期动词语义与幂等/回滚；Caddy 监听与可信身份 Header 合同；OAuth/渠道凭证边界；并行实现拆分与验收方式。
- **不实现（本阶段）**：`backup/restore/db migrate` 正式命令（S7-02 合同）；`system enable-writes`（S7-05 Admin 人工动作）；S7-03 验收测试套件本身；正式数据迁移读取与安装（S7-04，需用户授权）。
- **禁止**：读取/写入任何 secrets、token、`.env`、正式 `workspace/state`、订单/日志/媒体；执行任何真实安装、`systemctl` 真实变更、Caddy 真实变更、生产 API 调用；修改 s-ui 80/443/VPN；把测试 fixture/fake adapter/内存 Repository 当作生产默认装配。
- CLI 只暴露已在本合同冻结的公共面；**公共导出面保持狭窄**（对齐既有 create_app 收紧导出面惯例），不把内部组合物/协议扩散为公共 API。

## 1. 现状盘点：已存在组件与 S7-01 必须新增的生产 composition

> 来源：`commerce-ops/AGENTS.md`（源码形态与冻结合同）、`plans/evidence/v2-global-progress.md` §3-§8（各 Stage 能力与组合方式）、`commerce-ops/pyproject.toml`（依赖与脚本面）、`agent-control/` 阶段任务记录（create_app 注入组与 worker 执行环合同）。本文档编制时受写/读边界限制未直接读 `commerce-ops/src`；带 ⚠ 项为必须由实现首日在正式树核对的符号/位置（§7）。

### 1.1 已存在（复用，不重写）

| 层 | 已存在能力 | 证据/角色 |
| --- | --- | --- |
| 合同 | 纯合同层：Capability/Role、ExecutionContext（source=web/cli/worker）、稳定 ErrorCode、Mutation/Revision/文件侧 Port、Repository Port | AGENTS.md §3 |
| 配置 | `RuntimeConfig.from_env()`：只解析两个数据根 env、词法 fail-closed、默认 `MAINTENANCE_READ_ONLY`、不建目录/不触符号链接 | AGENTS.md §3.6 |
| 存储 | Files 侧 `DataPaths`（真实布局/符号链接防护/原子写）、Revision/MediaBlob 实现；SQLite（迁移/事务、SKU 注册、库存 ledger、渠道 store、审计、系统状态与持久运行模式、用户相关存储 ⚠）；全局跨进程写锁；启动恢复（只完成既有 pending intent） | AGENTS.md §2/§3.7；台账 §3-§8 |
| 写门禁 | `require_write_allowed(context, operation)` fail-closed + 显式 allowlist；`MAINTENANCE_READ_ONLY` 持久、重启不可绕过 | S1-05 合同、Stage 1 计划 |
| Application | mutation/system/media/inventory(+allocation)/channel/intake/ai 服务与仓库服务；AI Provider/Profile（S3-02）、Proposal/Apply（S3-03）；渠道只读服务 `ChannelReadServices`、`ChannelAiSuggestionService`、`ChannelPlanChecksService` 已作为 concrete 服务接入 Web Protocol | 台账 §3-§8 |
| Web | `create_app` 应用工厂：显式依赖注入、导入/构造零 env/数据根/网络/线程副作用、`GET /healthz`、单一安全中间件门禁（可信回环代理身份 + `X-Authenticated-User`、CSRF/Origin/Host、稳定错误 JSON）；可选服务组整组开关：Intake(API+页面+scheduler)、Media(六字段组)、Inventory、Channel(仓库/服务/API/页面+可注入 Worker factory)；缺省整组关闭、非法组合 fail-closed、页面与 API 同组同挂载 | S3-04a/S4-02g1/S4-03c/S5-03c/S6-05c 任务记录与台账 |
| Worker | 单 Worker 渠道执行环：Submission/Update/Sync/Reconcile、冻结 payload、原子领取/租约/心跳、每 SKU 串行、不自动重试、崩溃 fail-safe 为 UNKNOWN、仅查平台对账后重试 | S6-04b 记录与台账 §8 |
| Adapter | `adapters/channel` 桥把组合根 → mercado/paris 本地路径包显式接线（不经 shell/HTTP）；combo 依赖已入 pyproject | pyproject S6-03D 注释；台账 §8 |
| 兼容入口 | 旧 console scripts：`product-core`、`mercado-ops`、`paris-ops`（另有 `oauth-callback`/`oauth-callback-deploy`，独立 HTTPS OAuth 服务）；`commerce-ops` 尚无 console script | 各 pyproject |
| 既有 CLI 物 | `commerce_ops.cli` 包内已有 `product_v1_migration`（`python -m commerce_ops.cli.product_v1_migration` dry-run 入口，未注册 console script；S2-04C4）与 `cli/__init__.py`（内容需实现首日核对）；`commerce-ops` 尚无 console script | S2-04C4 任务记录 |

### 1.2 S7-01 必须新增（缺口）

1. **生产 composition（bootstrap）**：把既有 concrete 实现按生产默认装配为 web/worker 启动可用的服务图（语义见 §3.1/§3.2）。当前不存在"生产 bootstrap"——浏览器/测试的"真实 SQLite+Worker"组合属于 fixture 装配，`create_app` 只接受显式注入。**不得把测试 fixture、fake Adapter、内存/测试专用 composer（如测试 PlanPayloadComposer）引入生产默认装配**；生产默认装配只允许导入真实实现与渠道 Adapter 桥。
2. **统一 `commerce-ops` CLI**：console script、命令树、退出码、env/数据根一致性解析（§3）。
3. **web serve / worker run 进程入口**：长期进程、信号、单 Worker 约束、只读模式行为（§3.1/§3.2）。
4. **system status / doctor**（只读，见 §3.3）与 **user add/update/disable**（见 §3.4；若用户写入存储当前缺 SQLite 表，写集需 Codex 先行批准新增 migration——§7 核对项 1）。
5. **一键部署包**：目录/用户/权限、systemd 单元、Caddyfile 模板与渲染、env 模板、生命周期命令、回滚/幂等合同（§4/§5）。
6. 相应测试与最小运维文档（含部署形态说明与风险记录锚点）。

### 1.3 现状形态约束（不变量，实现必须保持）

- `create_app` 的"显式注入 + 构造零副作用 + 缺省整组关闭 + 单一安全中间件门禁"不变；S7-01 新增的是**调用方**（bootstrap），不改 create_app 既有签名语义（如需扩展签名，必须走 Codex 审核并保持 None 缺省兼容）。
- CLI/Web/Worker 共用同一套校验、Mutation、Revision、审计、幂等；CLI 不绕过 Application Layer、不直接操作 Repository/product.json/平台 API。
- 公共导出面不扩张；web 层已收紧的根导出不变（仅既有 MediaApiServices 等公共组）。
- 迁移器 `product_v1_migration` 的 `python -m` dry-run 入口保持可用（S7-02 依赖），S7-01 不得删除/改名/改其参数。

## 2. 统一 CLI 合同

### 2.1 入口与全局行为

- console script：`commerce-ops = "commerce_ops.cli.main:main"`（在 `commerce-ops/pyproject.toml` 的 `[project.scripts]` 注册；该改动是 S7-01 对 pyproject 的唯一修改，与 uv.lock 一起由 CLI 骨架任务独占）。
- 版本：`commerce-ops --version` 输出包版本；`-h/--help` 输出中文用法，退出码 0。
- 交互输出语言：中文（人读文本走 stdout；诊断/错误走 stderr）。错误信息遵循既有公开错误模型：只含安全 message，不回显路径值、异常 repr、secret 样式内容。
- 所有命令在启动时按需解析数据根（§2.3）。非部署环境（开发机）下 `deploy` 组命令给出明确中文错误并退出 1（未安装/非 root 不静默降级）。
- CLI 是 Admin-only 维护入口：写操作审计 `actor=当前 OS/SSH 用户`、`source=cli`；不要求登录口令，身份信任基于 OS 用户 + 命令自带能力门槛（user/system/deploy 仅限 root 或显式授权用户，由实现按部署形态冻结检查，非 root 拒绝并退出 1）。

### 2.2 命令树冻结

S7-01 冻结下列树。`[S7-01]`=本阶段实现；`[预留]`=命名空间保留、本阶段不注册叶命令（避免出现"半实现"的可执行入口）；`[S7-02/05]`=由对应阶段在既有命名空间下新增叶命令（本阶段不得创建同名叶）。

```text
commerce-ops
├── web serve                 [S7-01]  启动 FastAPI 生产服务（仅 127.0.0.1）
├── worker run                [S7-01]  启动单 Worker 长驻进程
├── system
│   ├── status                [S7-01]  平台只读状态（模式/数据根/db/服务）
│   ├── doctor                [S7-01]  平台只读诊断（check id 清单见 §3.3）
│   └── enable-writes         [S7-05]  预留：本阶段不创建叶命令（S7-05 Admin 动作）
├── user
│   ├── add                   [S7-01]  新增用户（Caddy 认证 + SQLite 角色原子双写）
│   ├── update                [S7-01]  改角色/密码/启用态
│   └── disable               [S7-01]  禁用登录（保留 SQLite 记录与 Caddy users 条目）
├── deploy                    [S7-01]  一键部署/管理组（见 §4）
│   ├── install / apply / status / restart / logs
│   ├── update / doctor / uninstall
│   └──（每组动词支持 --dry-run，见 §4.7）
├── backup / restore / db migrate    [S7-02] 预留命名空间（S7-02 合同新增叶命令）
└── product / intake / inventory / channel …  [预留]  运营型 Admin CLI 面，
     当前运营主入口为 Web；本阶段不注册叶命令，避免与页面/既有兼容壳重复
```

- 说明：设计 §16.4 的统一 CLI 面（product/intake/inventory/channel account/channel listing/channel submission/backup/restore/db/doctor/worker/user/system）为覆盖意图；S7-01 按任务范围实现上表 `[S7-01]` 叶。`doctor`、`worker` 按设计为顶级子命令，但**本阶段冻结为 `system status/doctor` 与 `worker run` 的显式路径**（与 Codex 任务合同一致）；如后续需要顶级 `commerce-ops doctor/worker` 别名，走 Codex 审核，不在本阶段发明双路径。
- `web` 与 `deploy` 组是 S7-01 相对设计 §16.4 列表的新增叶（web serve 供 systemd 与运维直启；deploy 供一键生命周期），与设计 §2.1/§16.1/实施计划 §10.1 一致，属 Codex 已授权 S7-01 范围；实现不得再新增任何其它顶层命令。

### 2.3 退出码与输出约定（冻结）

| 退出码 | 含义 | 适用 |
| --- | --- | --- |
| 0 | 成功 / 健康 / 无问题 | 全部命令；doctor/status 全绿 |
| 1 | 运行态失败：业务失败、不健康、操作失败、Doctor 发现问题、单 Worker 约束冲突、非 root 执行特权命令 | 全部命令 |
| 2 | 用法错误：未知命令/参数/非法选项值（argparse 标准） | 全部命令 |
| 3 | 配置错误：env 缺失/非法/不一致、数据根路径防护违规、`PUBLIC_ADDR` 撞 80/443、部署 env 键不完整等导致命令无法运行 | 全部命令 |
| 130/143 | SIGINT/SIGTERM（systemd 正常停止路径，不算错误） | web serve / worker run |

补充约定：

- 输出约定：正常结果 stdout；错误/诊断 stderr；`system status`、`system doctor`、`deploy status`、`deploy doctor` 支持 `--json`（schema 见 §3.3/§4.4），无 `--json` 时输出中文摘要。所有输出不包含：路径值（公开错误面）、secret 值/token、payload 正文、原始渠道响应敏感字段。
- 退出码是机器合同，输出文本只作人读；监控只依赖退出码与 `--json`。
- 未冻结的错误码含义不得新增；确有需要时由 Codex 在正式树统一修订本表后再实现。

### 2.4 环境与数据根一致性

- 沿用 `COMMERCE_OPS_DATA_ROOT` / `COMMERCE_OPS_SECRETS_ROOT`；任何需要数据根的命令先经 `RuntimeConfig.from_env()` 解析（缺失/空/非绝对/相同/嵌套/控制字符 → `configuration_error` → 退出 3，错误不含路径值）。
- 三入口一致性：同机部署下 web 与 worker 的 systemd 单元共享同一 `EnvironmentFile`（§4.3），因此天然同一数据根/secrets 根；CLI 手工执行使用当前 shell env。`system doctor` 校验"web/worker 生效 env 与配置期望一致"（见 §3.3 check id `runtime_consistency`）。
- 只读命令（status/doctor）不创建目录；`web serve`/`worker run` 首次启动允许幂等初始化数据根布局（显式 `DataPaths.initialize()`，不创建/写入 secrets 根）。

## 3. 命令语义（S7-01 叶命令）

### 3.1 web serve

```
commerce-ops web serve [--host 127.0.0.1] [--port 8000]
```

- 冻结语义：生产 Web 进程入口。绑定默认 `127.0.0.1:8000`；**只允许回环地址**（`127.0.0.1`/`::1`），其它 host 一律用法错误退出 2（公网面只由 Caddy 承担，Web 永不直接对外）。
- 启动序列（按序，任一步失败即退出并给出对应退出码）：
  1. 解析数据根（失败退出 3）；`DataPaths` 初始化幂等（失败退出 1）；
  2. 打开 SQLite、按权威迁移注册表检查 schema 版本：版本落后 → 进入"待迁移"状态：**拒绝业务写入**（healthz 与只读维持可用），记录日志与 `system status` 标记；不自动迁移（迁移属 S7-02 命令）；
  3. 执行启动恢复：只完成既有 pending mutation intent（journal 驱动），**不创建任何新业务写入**；恢复语义复用既有 S1-04D 服务；
  4. 读取持久运行模式（默认 `MAINTENANCE_READ_ONLY`）；在只读模式下 Web 写接口经 `require_write_allowed` 拒绝（`forbidden`/稳定错误），审计记录拒绝；
  5. 生产 bootstrap 装配（§1.2）：真实 Repository/Service 全组注入 `create_app`（含 intake/media/inventory/channel 组、Worker factory 缺省接线真实 Adapter 桥、身份/角色解析、CSRF secret 注入）；
  6. 以 uvicorn 单进程提供 ASGI 服务（本阶段冻结为单进程，不提供多 worker 参数）。`GET /healthz` 免数据根副作用返回存活；SIGTERM 优雅退出 0/143。
- 日志：boot 事实（模式、schema 状态、恢复结果摘要、监听地址）走 stdout/stderr（systemd journald）；禁止记录 secret/token/payload/原始响应敏感字段（沿用 S6-04 脱敏边界）。
- 验收正反例（代表性）：`--port 8000` 成功且 `127.0.0.1:8000/healthz` 200；`--host 0.0.0.0` 退出 2；env 缺失退出 3；只读模式下 POST 写接口返回稳定 `forbidden` 且审计可查；`COMMERCE_OPS_DATA_ROOT` 指向坏符号链接退出 3 且 stderr 无路径值；db 待迁移时健康检查 200、写接口仍拒绝。

### 3.2 worker run

```
commerce-ops worker run [--poll-seconds N] [--once]   # --once 供定向测试
```

- 冻结语义：单 Worker 长驻进程。复用既有 S6-04B 渠道执行环（Submission/Update/Sync/Reconcile 与库存重分配类 Job，按现有 Job 类型清单核对，§7 核对项 4），本阶段只做**进程化入口与生命周期封装**，不重写执行环、不改变幂等/租约/心跳/UNKNOWN 语义。
- 约束：
  - **同一数据根只允许一个 Worker**：启动时经数据根下既有跨进程锁/租约机制领取单实例；第二个 `worker run` 拒绝启动退出 1（防双 Worker 违反设计 §13.5 单 Worker）。
  - `MAINTENANCE_READ_ONLY` 下**不领取/执行任何渠道写类 Job**（发布/更新/重提/重分配），只做心跳与状态上报，避免"只读期伪成功"；只读查询类（sync 只读对账）行为按既有执行环分类执行。
  - 崩溃/重启对未确认发送 fail-safe 为 `UNKNOWN`（沿用既有执行环），**绝不重放不确定写**；不自动重试。
  - 停止：SIGTERM 停止领取新 Job、完成当前项后退出 0；SIGTERM 恰逢 SENDING 时按既有 fail-safe 语义落 UNKNOWN。
  - 心跳/租约默认值对齐既有实现常量；如实现缺进程级默认，冻结：poll 2s、心跳 5s、租约 30s（实现须在正式树核对后把最终值写入本表对应注释并由 Codex 复核，避免双份常量）。
- 验收正反例：正常启动后 status 显示心跳新鲜；`worker run` 二次启动退出 1；只读模式写 Job 保持 QUEUED 不被领取；fake Adapter 下成功/FAILED/UNKNOWN 流程与既有 S6-04B 一致；SIGTERM 优雅退出；坏 env 退出 3。

### 3.3 system status / system doctor

```
commerce-ops system status [--json]
commerce-ops system doctor [--json]
```

- 两者**绝对只读**：不修改任何数据/模式/审计/锁定；不调用渠道 API；不读取 secret 值（只允许 stat 存在性与权限、校验 `credential_ref` 引用的文件存在）。
- `system status` 输出：数据根解析状态、运行模式（`MAINTENANCE_READ_ONLY` 等，**只读本身不是故障**）、DB schema 当前/期望与"待迁移"标记、遗留 pending/recovery 计数、web/worker 服务与心跳（部署环境经本机回环探测 + systemd 状态；本地开发显示"未部署"）、用户一致性摘要。退出 0=关键项全 ok，1=任一关键项非 ok。
- `system doctor`：按 check id 输出问题（对齐 V2 §15.3 诊断合同：问题代码、严重程度、影响对象、当前事实、原因、建议修复入口、检查时间）。冻结 check id 起始集（`reserved` 项由后续阶段启用）：

| check id | 内容 | severity 上限 |
| --- | --- | --- |
| `runtime_consistency` | 数据根/secrets 解析、realpath/符号链接/嵌套防护、web-worker env 一致 | error |
| `sqlite_integrity` | `PRAGMA integrity_check`、外键（只读） | error |
| `schema_version` | 当前 vs 权威迁移注册表尾号（从注册表派生，不硬编码） | error（待迁移=error） |
| `pending_recovery` | 遗留 pending journal/恢复可处理性 | error/warning |
| `lock_state` | 无异常残留写锁/单 Worker 租约 | warning |
| `users_consistency` | SQLite 用户 ↔ Caddy users.caddy 条目/内容一致性（见 §3.4）：孤儿/禁用残留条目或两侧字节哈希与最近命令结果不符 → warning；SQLite 启用用户缺失条目或补偿失败遗留的不一致 → error | warning/error |
| `credential_refs` | channel/AI credential_ref 引用文件存在与权限（不读内容） | warning |
| `channel_accounts` | 账号启用状态一致性（本地只读） | warning |
| `web_service` / `worker_service` | 部署环境：unit active、healthz 回环探测、心跳新鲜 | error |
| `caddy_config` | 部署环境：`caddy validate`（只读）、监听面与 s-ui 边界（见 §5） | error |
| `deploy_version` | 部署版本标记与当前 release 一致 | warning |
| `backup_pending` | reserved（S7-02 启用） | – |
| `audit_recent` | 最近审计可读性与连续性（只读） | info |

- `--json` 顶层稳定 schema（冻结）：`{"schema_version":1,"command":"system doctor|system status","exit":<0|1>,"generated_at":"<UTC ISO8601>","mode":"...","summary":{"checks":<n>,"errors":<n>,"warnings":<n>},"checks":[{"id":"...","status":"ok|error|warning|info","severity":"...","subject":"...","current":"...","impact":"...","remediation":"..."}]}`；未知/新增 check id 由 status 字段表达，不破坏消费者。
- 验收正反例：健康临时根 + 全迁移 db → 0 全绿；构造坏符号链接/嵌套数据根 → error 且退出 1、stderr 无路径值；手动把 db 尾号落后 → `schema_version` error；`--json` 可被 jq 解析且字段稳定；doctor 运行前后数据根文件清单与 mtime 不变（只读证明）。

### 3.4 user add / update / disable

```
commerce-ops user add <username> --role viewer|editor|publisher|admin [--password-file <f>]
commerce-ops user update <username> [--role <r>] [--password-file <f>] [--enabled true|false]
commerce-ops user disable <username>
```

- 存储与双写合同（对齐设计 §5.3）：
  - 角色（有效/禁用态）存 SQLite 用户记录（与 Web `UserAccessResolver` 同一存储，§7 核对项 1）；Caddy Basic Auth 密码哈希存**受管的 Caddy users snippet**（`users.caddy`）。
  - Caddy 官方 `basic_auth` 仅支持 Caddyfile 内联 `username hashed_password` 的用户行语法（哈希由 `caddy hash-password` 生成），不支持外部密码文件格式；因此用户行存放在独立 snippet 文件 `users.caddy` 中，由主 Caddyfile 在 `basic_auth { import ... }` 处引入（§5.2 结构）。
  - users.caddy 默认路径来自 env `COMMERCE_OPS_CADDY_USERS_FILE`（部署默认 `/etc/commerce-ops-platform/caddy/users.caddy`；开发/测试用临时 env 覆盖）。**代码不硬编码路径**（对齐设计 §16.2）。
  - `add`/`update` 采用**可恢复事务**（任一侧失败必须两侧回到旧状态，不留半配置）：① 变更前快照：读受影响用户的旧 SQLite 状态与旧 users.caddy 字节（含 SHA-256，原缺失记为 empty）→ ② SQLite 事务写新角色记录 → ③ 原子重写 users.caddy（同目录临时文件+fsync+rename，0640）→ ④ 基于 env+模板渲染**候选主 Caddyfile**（含 `basic_auth import users.caddy`）并对候选组合跑 `caddy validate` → ⑤ 通过后按 Caddy 运行态二选一：生效配置存在且单元 active ⇒ 受管 `caddy reload`；否则（首次 apply 前）⇒ **不 reload**，记录 `pending_apply`（`deploy status` 提示待 apply）。任一步失败（②/③/④/⑤）⇒ **补偿恢复**：原子恢复旧 users.caddy（写回旧字节；原缺失则删回缺失）→ 补偿回滚 SQLite 到旧状态 → 复验两侧与旧态一致（字节/SHA-256 与记录比对）并对恢复后的候选组合再次 `caddy validate` → 命令以 exit 1 明确失败，审计记录失败原因与补偿结果，不记 `pending_apply`、**绝不声称成功**。
  - **reload 失败语义（合同选定补偿恢复分支）**：reload 失败时 Caddy 已加载配置仍是旧配置，持久化两侧按上一条补偿恢复回旧态并复验旧配置、exit 1 明确失败——**不得**停留在“snippet/DB 已是新态、仅 reload 未生效”的中间态宣称生效。
  - **补偿失败与进程崩溃**：补偿恢复本身失败 ⇒ 命令 exit 1 且不得声称成功；两侧不一致已持久化，由 `system doctor` 的 `users_consistency` 报 error；此后所有 `user`/`apply` 命令执行前做一致性自检（SQLite enabled 用户 ↔ users.caddy 条目/哈希），不一致即 fail-closed 拒绝（exit 1），直至人工修复或幂等重跑收敛。进程在②③之间崩溃 ⇒ 同样由 doctor 检出，重跑该命令（快照→执行）幂等收敛。
  - `disable`：只把 SQLite 记录置 `enabled=false`（**不删 users.caddy 条目**，保留哈希供日后启用）。Caddy 认证对禁用用户仍成功，但 FastAPI 因 SQLite 无有效用户拒绝（对齐设计 §5.3）——这是安全边界，不是可绕过路径。
  - 一致性不变量：users.caddy 用户名集合 ⊆ SQLite 用户集合；孤儿条目（SQLite 不存在）/缺失条目（SQLite 存在但 snippet 缺）→ doctor warning（缺失条目的启用用户无法登录，为 error 级）。
  - 密码来源：交互式 getpass 提示（不回显）或 `--password-file`（必须普通文件：拒绝 symlink、>4KB、非 UTF-8、多行；读后立即丢弃，不进 argv/日志/审计）。**禁止**命令行明文密码。
  - username 规则：`[A-Za-z0-9._-]{1,64}`、大小写敏感、唯一；角色必须属于四角色枚举。
  - 哈希统一用 `caddy hash-password` 生成（其 bcrypt 输出与 Caddy `basic_auth` 兼容；如需库实现须产出等价可验证哈希）：不写明文、不落日志、写入 users.caddy 的只有 `username hash` 行；`hash-password` 交互提示输入，明文不经 argv。
  - 生效机制（不依赖 Caddy 对文件的读取缓存假设）：每次 add/update（涉 snippet 时）原子重写后对候选组合跑 `caddy validate`；生效 Caddy 已 active ⇒ 受管 `caddy reload`（reload 失败按上条补偿恢复+复验、exit 1 明确失败），尚未 active ⇒ 记录 `pending_apply` 交由 `deploy apply` 统一加载；角色变更无需重启 FastAPI（每次请求现读 SQLite）。验收断言：首次 user add（Caddy 未 active）后 `deploy status` 显示 pending_apply 且 apply 后即可认证、运行中改密 reload 后生效、reload/validate 注入失败自动补偿回旧态、disable 后 Web 拒绝（§6.3 临时 Caddy 实测）。
- 审计：每次 add/update/disable 写审计（actor=OS 用户、source=cli、动作、对象 username、变更摘要、结果、原因字段可为“CLI 用户管理”）；成功路径在补偿确认后记录成功；失败/补偿路径记录失败原因与补偿结果（或遗留不一致警告），**不伪称成功**；用户命令要求 Application DB 可用（用户存储本身在 SQLite），DB 不可用则命令失败退出 1。
- 验收正反例：add 后 users.caddy 与 SQLite 同时出现、候选组合 `caddy validate` 通过；重复 add 同名退出 1 且两侧无半状态；**注入 snippet 原子替换后 validate 失败 ⇒ 旧 snippet 字节恢复 + SQLite 补偿回旧角色、字节/记录 hash 复验与旧态一致、exit 1、未记 pending_apply**；**注入 reload 失败 ⇒ 补偿恢复并复验旧配置、exit 1 明确失败、不称生效**；**注入补偿恢复失败 ⇒ exit 1 + doctor `users_consistency` error + 后续 user/apply 一致性自检 fail-closed 拒绝**；首次 user add（Caddy 未 active）→ 不 reload、记 pending_apply、deploy status 提示待 apply；apply 后新增用户可认证；disable 后 Caddy 认证通过但 Web 拒绝（audit 有拒绝记录）；update --enabled true 恢复可用且无需重新设密；`--password-file` 指向符号链接退出 1；argv/日志不残留明文密码（进程列表与日志检查）。
- 权限门槛：user 命令仅限 root 或部署授权用户执行（非 root 退出 1），本地开发以临时数据根 + 临时 users.caddy 路径（`COMMERCE_OPS_CADDY_USERS_FILE`）跑测试。

### 3.5 旧兼容入口与内部调用边界

- `commerce-ops` 内部代码（bootstrap/CLI）直接 import 渠道 Adapter 包（经 `adapters/channel` 桥）与各包，**不经 shell 调** `product-core`/`paris-ops`/`mercado-ops` 可执行文件；旧 console script 仅供人工终端使用，作为迁移期兼容壳保留并提示弃用（设计 §5.3/实施计划 §1.2）。
- 兼容性：旧 CLI 的行为/错误码不变（S7-03 兼容门禁回归既有命令）；`commerce_ops.cli.product_v1_migration` 的 `python -m` dry-run 入口不变（S7-02 依赖）。
- `product-ingest` 是内部模块，不是运营入口；本 CLI 不为其提供运营子命令。

### 3.6 AI 决定权边界（价格/库存/发布不得交给 AI）

- 冻结：CLI 全命令面（web serve/worker run/system/user/deploy）**不包含任何 AI 调用**；Worker 只执行已冻结的 payload，不重编译、不咨询模型。
- 平台内 AI 仅限既有白名单场景：intake Proposal、翻译/解释/诊断说明、渠道**类目搜索词**建议（`ChannelAiSuggestionService`，复用统一 AiService）；AI 永不直接修改/生成采购成本、售价、库存、units_per_sale，永不执行 Publish/Resubmit/Update/重分配决定（设计 §18.2、实施计划 §1.3；S3-02 确定性过滤与 S6-01 冻结延续）。
- 实现必须保持该边界不被新入口放宽；S7-03 验收矩阵将断言"任何可改变价格/库存/发布状态的代码路径不含 AI 调用"（引用本小节）。

## 4. 一键部署包与生命周期

### 4.1 部署形态与前置

- 目标形态：**单机本地部署**（与 s-ui 同机共存），systemd 托管 web/worker/caddy 三个单元；Caddy 只监听可配置公网 HTTP 端口（默认 `:8080`）；**不修改、不接管、不依赖 s-ui 的 80/443/VPN**；不修改系统既有 Caddy/其它服务配置。
- 前置（由 install/doctor 校验，**不自动下载**）：root；python3.12 与 uv 可用（离线/私有源策略按既有实际环境）；caddy 二进制存在（路径可配置）；80/443 未被本包绑定。
- 生命周期命令统一为 `commerce-ops deploy <verb>`（Python 实现，复用统一 CLI 退出码/错误面/审计）；`deploy/commerce-ops/install.sh` 是**唯一 shell bootstrap**（在 `commerce-ops` 尚未安装时完成系统置备后交棒给 `commerce-ops deploy apply`）。不再提供其它零散运维脚本，避免多事实来源。
- **首次部署顺序（runbook，防鸡生蛋）**：`deploy install`（系统置备 + 数据根/SQLite schema 初始化 + 落盘 env + 渲染候选配置）→ `commerce-ops user add`（创建首个启用用户：写 SQLite → 生成含该用户的 users.caddy → 对基于 env+模板渲染的**候选主 Caddyfile**（含 `basic_auth import users.caddy`）跑 `caddy validate`；Caddy 尚未 active ⇒ **不 reload**，记录 `pending_apply`）→ `deploy apply`（preflight 要求 ≥1 启用用户且 users.caddy 有对应条目、候选组合 validate 通过，然后落盘生效配置并 enable+start，postflight 冒烟）。首次 user add 发生在 apply 之前且不依赖生效 Caddy；apply 不再面对缺失/空 users.caddy。
- 上述顺序**不得**用“先启动无认证站点再补认证”的方式替代——任何阶段都不得生成绕过 Basic Auth 的临时站点配置（`basic_auth` 始终在生效与候选配置中）。

### 4.2 目录、用户与权限（冻结；前缀均可用测试注入替换，见 §4.7）

| 路径 | 用途 | owner:group | 权限 |
| --- | --- | --- | --- |
| `/var/lib/commerce-ops-platform` | 数据根 `COMMERCE_OPS_DATA_ROOT` | commerce-ops:commerce-ops | 0750 |
| `/etc/commerce-ops-platform` | 配置根 | root:commerce-ops | 0750 |
| `/etc/commerce-ops-platform/commerce-ops.env` | 环境文件（非敏感配置 + secrets 根引用） | root:commerce-ops | 0640 |
| `/etc/commerce-ops-platform/secrets` | 凭证根 `COMMERCE_OPS_SECRETS_ROOT` | root:commerce-ops | 0750（root 管理写；组只读遍历；S7-01l 修订） |
| `/etc/commerce-ops-platform/secrets/credentials/` | 凭证文件目录（由 `credential` CLI 以 root 创建；OWNERSHIP_RULES 兜底校正） | root:commerce-ops | 0750（凭证文件 0640：仅 owner 写、组只读、other 零权限） |
| `/etc/commerce-ops-platform/caddy/users.caddy` | Caddy Basic Auth 用户行（`username hashed_password`，哈希由 `caddy hash-password` 生成；受管 snippet，主 Caddyfile `basic_auth { import ... }`） | root:commerce-ops | 0640 |
| `/etc/commerce-ops-platform/caddy/Caddyfile` | 渲染后的 Caddy 配置 | root:commerce-ops | 0440 |
| `/etc/commerce-ops-platform/units/` | 渲染后的 systemd 单元 | root:root | 0644 |
| `/etc/commerce-ops-platform/deployed-version.json` | 版本/资产哈希/回滚指针/部署状态（含 `pending_apply` 标记） | root:root | 0644 |
| `/etc/commerce-ops-platform/backups/` | apply/update/uninstall 自动备份 | root:root | 0750 |
| `/opt/commerce-ops/venv/` | 安装的 release 虚拟环境（含 `bin/commerce-ops`） | root:root | 0755 |
| `/opt/commerce-ops/share/deploy/` | 随包安装的部署资产副本（模板来源） | root:root | 0755 |

- 专用用户：`commerce-ops`（system account、`nologin`、无密码、无 home 或受限 home）；三个 systemd 单元均以该用户运行（Caddy 绑定 ≥1024 端口无需特权）。
- **凭证写/读分离（S7-01l 修订）**：`credential` 写命令（`put`/`rotate`/`inspect` 以 root 执行，先过 OS 授权）按**服务组安全矩阵**写入（上述 `credentials/` 0750、凭证文件 0640）；`CredentialStore` 保证每次写入后目录与文件 group=commerce-ops 且模式符合矩阵（`initialize` 校正目录、原子提交先落组再 replace）。web/worker（commerce-ops 用户）只经 `infrastructure.credentials.ServiceCredentialReader`（无 initialize/put/rotate 写入口）解析凭证；OS 层组位只有只读（无组写位）——不能借组权限改写凭证。单用户本地开发（非 root 或非冻结部署凭证根）保持严格私有 0700/0600（owner==当前用户）。
- **既有凭证升级（S7-01l）**：早于本修订的 root:root 0700/0600 布局中，`credentials/` 目录由 `deploy apply` 的 OWNERSHIP_RULES 自动校正为 root:commerce-ops 0750；**既有凭证文件**由 root 一次性执行 `chgrp commerce-ops /etc/commerce-ops-platform/secrets/credentials/*.json && chmod 0640 …`（此后 CLI put/rotate 自动维持矩阵；rotate 会把漂移旧文件整体替换回矩阵）。
- 部署根目录定义：`DEPLOY_CONFIG_ROOT=/etc/commerce-ops-platform`、`DEPLOY_DATA_ROOT=/var/lib/commerce-ops-platform`、`DEPLOY_SECRETS_ROOT=/etc/commerce-ops-platform/secrets`、`DEPLOY_RELEASE_ROOT=/opt/commerce-ops`——这四个默认值**只出现在部署 env/模板与 install 默认值中，代码内引用一律经 env 注入**。
- 环境文件内容（冻结键集，全部非敏感；模板占位符不允许真实值入库）：`COMMERCE_OPS_DATA_ROOT`、`COMMERCE_OPS_SECRETS_ROOT`、`COMMERCE_OPS_CADDY_USERS_FILE`（默认 `/etc/commerce-ops-platform/caddy/users.caddy`）、`WEB_BIND=127.0.0.1:8000`、`CADDY_PUBLIC_ADDR=:8080`、`CADDY_UPSTREAM=127.0.0.1:8000`、`CADDY_BIN=/usr/bin/caddy`、`RELEASE_ID`、`APP_VERSION`。env 文件不含任何明文 secret；渠道/AI 凭证由 CLI 写入 secrets 根，运行态只保存 `credential_ref`；users.caddy 由 `commerce-ops user` 命令维护，不经 env/模板渲染。

- 2026-10-04 渠道文本属性研究集成扩展（Codex 审核）：受管 env 可选成对提供 `CHANNEL_ATTRIBUTE_AI_MODE=text_p2` 与 `CHANNEL_ATTRIBUTE_AI_MODEL`。两项均缺失时保持既有视觉属性模式；只给一项、空值或未知模式均拒绝。更新、规范化落盘与失败回滚必须保留合法配置；模板只给注释示例，不默认启用。协议版本固定于代码，不增加秘密、服务权限或写门禁开关。商品入库的既有 `INTAKE_AI_*` 配置不受影响。

### 4.3 systemd 单元合同

三个单元模板/文件：`commerce-ops-web.service`、`commerce-ops-worker.service`、`commerce-ops-caddy.service`（部署资产随包安装并在 apply 时渲染）。冻结要点：

| 属性 | web / worker | caddy |
| --- | --- | --- |
| User/Group | commerce-ops:commerce-ops | commerce-ops:commerce-ops |
| EnvironmentFile | `/etc/commerce-ops-platform/commerce-ops.env` | 同左（经 env 传 `CADDY_*`） |
| ExecStart | venv 内 `commerce-ops web serve` / `commerce-ops worker run`（绝对路径） | `$CADDY_BIN run --config /etc/commerce-ops-platform/caddy/Caddyfile` |
| 网络 | 仅监听 127.0.0.1（web） | 仅 `CADDY_PUBLIC_ADDR`（默认 `:8080`） |
| Restart / RestartSec | on-failure / 3 | on-failure / 3 |
| KillSignal / TimeoutStopSec | SIGTERM / 30 | SIGTERM / 30 |
| 加固 | NoNewPrivileges=true；ProtectHome=true；PrivateTmp=true；ProtectSystem=full + `ReadWritePaths=/var/lib/commerce-ops-platform`；CapabilityBoundingSet 清空 | NoNewPrivileges=true；ProtectSystem=full + ReadOnlyPaths=…（caddy 只读配置文件）；CapabilityBoundingSet 清空 |
| 依赖 | web/worker 不互相依赖；三者 After=network.target | — |

- 一致性：web 与 worker 共享同一 EnvironmentFile ⇒ 同一数据/secrets 根；`deploy doctor` 校验生效 env 与配置期望一致（`runtime_consistency`）。
- web/worker/caddy 各自独立进程：Worker 绝不内嵌于 web 进程，web 进程内 `create_app` 构造不启动 Worker/线程/网络（沿用既有 create_app 零副作用约束）；AI scheduler 线程只在实际任务开始后由既有服务创建。

### 4.4 生命周期动词语义（冻结）

统一前缀 `commerce-ops deploy`（root 执行）；`--dry-run` 支持见 §4.7。动词表：

| 动词 | 语义与动作 | 幂等 / 回滚 | 退出码关注 |
| --- | --- | --- | --- |
| `install` | bootstrap（也可是 `install.sh`）：校验 root/前置 → 创建 `commerce-ops` 用户（已存在则跳过）→ 创建目录与权限 → 从 `--release-dir` 安装 release 到 `/opt/commerce-ops`（venv 原子：先 `venv.next` 再切换）→ 落盘 env（仅当不存在；**不覆盖既有 env/secrets/users.caddy**）→ **以 commerce-ops 身份初始化数据根与 SQLite schema**（迁移到尾版本、零业务数据、`MAINTENANCE_READ_ONLY`；复用内部 bootstrap 初始化能力，不暴露公共 db migrate 叶命令；DB 已初始化则幂等跳过）→ 渲染**候选** units/Caddyfile 到候选位置（暂不要求 basic_auth validate——此时尚无用户，validate 由首次 `user add` 在生成 users.caddy 后执行）→ 安装部署资产。不 enable/start（交棒 `apply`）。install 全程以部署报告/journald 为事实源、**不追溯写 Application audit**（schema 初始化后 DB 即对后续 user/apply/update 的 audit 可用，见下方事实源） | 重复执行：已就绪项 no-op 成功 0（输出"已就绪"）；中途失败可安全重跑（剩余动作补齐），已写文件不损坏 | 3=env 键缺失/端口撞 80/443；1=前置失败/安装失败 |
| `apply` | **preflight（静态）**：源资产存在、env 键完整、**至少一个 SQLite enabled 用户且 users.caddy 含对应条目**（缺失/空 users.caddy ⇒ error 阻断，提示先 `commerce-ops user add`）、渲染产物可生成、对候选/渲染组合（主 Caddyfile + import users.caddy）跑 `systemd-analyze verify` 与 `caddy validate`、端口边界与权限——不检查服务运行态，服务未运行/首次尚无生效配置**不阻断** → 从部署资产+env 渲染 units/Caddyfile → 备份当前生效文件到 `backups/<ts>/` → 原子落盘（temp+rename）→ daemon-reload → enable+start 缺失单元 → **postflight**：healthz/心跳/单元 active 冒烟。内容与生效一致 ⇒ no-op（不重启）。 | 相同内容 no-op；失败恢复备份并 reload 回旧配置，已运行服务不停止；postflight 失败也触发回滚并报告 | 1=preflight/校验/落盘/postflight 失败；3=配置非法 |
| `status` | 三单元 active/enabled、web `127.0.0.1:8000/healthz`、worker 心跳、caddy 监听、模式、版本；`--json` 同 §3.3 schema（command=deploy status） | 只读 | 0=全 ok；1=任一关键非 ok |
| `restart` | `[web\|worker\|caddy\|all]`（默认 all）：systemctl restart 对应单元。restart 用于修复停机/配置生效：动作前只做静态 preflight（生效配置存在且 validate 通过，否则明确提示），**不因服务当前未运行而阻断**；动作后返回 health/status 结果（postflight 报告，失败 exit 1 但已尽力拉起） | 无副作用可重复 | 1=单元重启失败/postflight 不健康 |
| `logs` | `[--service web\|worker\|caddy] [--lines N] [--follow]`：journalctl 只读跟随 | 只读 | 按 journalctl |
| `update` | `--release-dir <新发布>`：preflight（静态，同 apply）→ 自动备份当前（units/env/Caddyfile/users.caddy/`deployed-version.json`/venv 版本清单+hash；**不含 secrets 根与数据根业务数据**）→ 校验新发布（版本号、pyproject、资产完整性、模板可渲染可 validate）→ 同版本 ⇒ no-op → 安装新 release（原子 venv 切换）→ apply 新配置 → postflight 冒烟（healthz/心跳/status）→ 写 `deployed-version.json`。**不执行数据迁移**（S7-02 独立命令）；存在待迁移 db 时 update 允许，但服务保持只读、`enable-writes` 不可用。 | 幂等（版本相同 no-op 0）；任一步失败：停新起旧（若已切换）+恢复备份+reload+doctor 复验+报告；update 前后各跑一次 doctor 并在报告附前后 hash | 1=失败（已回滚仍 1）；3=配置/发布非法 |
| `doctor` | 部署层全检，拆两种模式（§4.4 后置 bullet）：**preflight**（静态：源资产、env 键、渲染+`caddy validate`、unit 语法、users.caddy 存在性（§5.3：缺失/空或对应启用用户缺失为 error）、端口/权限/s-ui 边界）与 **postflight**（运行态：单元 active、healthz、心跳、监听）；默认全量=preflight+postflight，`--preflight`/`--postflight` 单跑；`doctor --quick` 只跑 preflight 供 apply/update 动作前调用 | 只读 | 0=健康；1=存在问题 |
| `uninstall` | **固定保留数据**：停止+禁用三单元 → 备份配置资产（units/Caddyfile/users.caddy/env/版本标记，**不含 secrets 根与数据根业务数据**）→ 移除 units/Caddyfile/env/部署资产与 venv → 输出保留位置（数据根/secrets/backups）。**S7-01 不提供破坏性删除**（无 `--purge-all`）；未来数据/secrets 清理属独立 Admin 命令，需再次明确授权（对齐设计 §16.3 与生产写门禁） | 幂等（已卸载 no-op 0）；数据/secrets/备份全部保留、可恢复 | 1=失败 |

- 自动审计与事实源：user 命令与任何 Application DB 已可用的生命周期命令（apply/update/restart/uninstall 及其 postflight）写 Application audit（source=cli；不含 secret/路径敏感面）。**install/apply/update 的事实源 = 部署报告（journald 与 `deployed-version.json`）**：首次安装或 DB 不可用/审计写入失败时**不得伪称已写成功记录**，在部署报告中明确标注"Application audit 未写入（原因）"；审计不可用不使首次安装/升级死锁（命令照常完成并如实报告）。
- 前置纪律（preflight / postflight 拆分）：**apply/update 动作前只跑静态 preflight**（`deploy doctor --preflight` 或 --quick），任一 error 级 check 阻断（exit 1）；**不检查服务运行态**——首次 apply（尚无生效配置/服务未运行）与用于修复停机的 restart 不被"服务未运行/未生成生效配置"类检查阻断；**动作后跑 postflight**（healthz/心跳/单元 active）作为冒烟，apply/update 的 postflight 失败触发回滚并报告，restart 的 postflight 失败报告但已尽力拉起。不提供跳过 preflight 的开关。
- 与 s-ui 边界检查（doctor/apply 前置）：只读确认本包配置未绑定 80/443；`CADDY_PUBLIC_ADDR` 若落在 80/443 ⇒ 配置错误 exit 3；从不修改 s-ui 部署/面板/VPN 配置。

### 4.5 env 模板与渲染

- `deploy/commerce-ops/env/commerce-ops.env.template`：冻结键集 + 占位符（§4.2）；正式值由管理员在安装时经 `install --env-file` 提供，或由 apply 从既有 env 读取；env 写入 /etc 时校验键完整与端口边界。
- 渲染器唯一（部署资产内一份 Python 模板渲染逻辑，install.sh 不重复实现）；输出 diff 可由 `--dry-run` 展示。
- 部署资产布局（随包安装到 `/opt/commerce-ops/share/deploy/`，源码树对应 `deploy/commerce-ops/`）：

```text
deploy/commerce-ops/
  README.md                       # 安装/升级/回滚/风险最小运维说明
  install.sh                      # 唯一 shell bootstrap（幂等，§4.4 install）
  env/commerce-ops.env.template
  units/commerce-ops-web.service      # 模板（如需变量则 .template；无变量则静态）
  units/commerce-ops-worker.service
  units/commerce-ops-caddy.service
  caddy/Caddyfile.template            # 只含 :8080 监听、basic_auth(import users.caddy) 与可信 Header 覆盖（§5）；users.caddy 不是模板，由 user 命令维护
  tests/                              # 部署合同定向测试（§6）
```

### 4.6 幂等与失败回滚合同（汇总）

- **幂等重复执行**：install/apply/update/uninstall 均可安全重复；判定基准 = 内容/版本/状态比较（env 内容相同、渲染结果相同、版本相同、单元已卸载），相同则 no-op 成功 0；不得因重复执行产生重复备份堆积（每次变更前只保留上一份 + 本次两份轮换）或重复审计噪音。
- **失败回滚**：apply/update 在改动前把"将被替换的生效文件"完整备份（含 hash）到 `backups/<ts>/`；备份范围只含配置资产（units/Caddyfile/users.caddy/env/版本标记），**不含 secrets 根内容与数据根业务数据**；失败按 §4.4 恢复；恢复本身失败时输出人工修复指引并保持 exit 1。uninstall 前同样自动备份配置资产（见 §4.4）。
- **数据与 secrets 不变量**：任何生命周期命令都不得修改/删除数据根业务数据与 secrets，也不得把它们卷入备份；S7-01 **不存在任何破坏性删除动词**（uninstall 固定保留 data/secrets/backups）；未来数据/secrets 清理由独立 Admin 命令 + 再次明确授权执行；回滚永不触碰数据根业务数据。

### 4.7 dry-run 与测试注入面

- 所有写动词支持 `--dry-run`：只打印将执行动作/渲染 diff，不落盘、不 systemctl、不创建用户。
- 测试注入（只用于测试/验收，不改变生产默认）：`COMMERCE_OPS_DEPLOY_PREFIX=<tmp>`（替换 `/etc/commerce-ops-platform`、`/var/lib/commerce-ops-platform`、`/opt/commerce-ops` 前缀）、`COMMERCE_OPS_SYSTEMCTL=<fake|real path>`（systemctl 调用重定向）、`COMMERCE_OPS_CADDY_BIN`。生产路径下注入变量缺失即按冻结默认。
- 定向测试覆盖：渲染 diff、幂等 no-op、备份/回滚注入失败（fake systemctl 返回非零、caddy validate 失败）、端口撞 80/443 拒绝、权限矩阵、env 键缺失 exit 3。

## 5. Caddy 与网络边界合同

### 5.1 监听与共存

- Caddy（自管单元）**只监听** `CADDY_PUBLIC_ADDR`（默认 `:8080`，可配置；必须非 80/443）；不提供 TLS/HTTP→HTTPS 跳转（公网 HTTP 风险已接受，§5.4）；不监听、不修改 s-ui 的 80/443 与 VPN；不依赖 VPN 可达性。
- Web(FastAPI) 只监听 `127.0.0.1`（`WEB_BIND`），防火墙/绑定双保险；公网唯一入口 = Caddy `:8080`。
- s-ui/VPN 数据面不变更；部署 doctor 每次核验本包未绑定 80/443。

### 5.2 Basic Auth 与可信身份 Header 结构（冻结；须通过 `caddy validate`）

Caddy 官方 `basic_auth` 仅支持 Caddyfile 内联 `username hashed_password` 的用户行语法（哈希来自 `caddy hash-password`）；用户行由 `commerce-ops user` 命令维护在受管 snippet `users.caddy`，主 Caddyfile 用 `import` 引入。站点结构骨架（**位置关系冻结**，渲染后必须在 apply/doctor/验收中通过 `caddy validate`）：

```caddy
# __X__ 为模板占位符（渲染后被 env 值替换），不是 Caddy 语法
__CADDY_PUBLIC_ADDR__ {        # 渲染为监听地址，例：:8080；绝不出现 80/443
    handle {
        # 认证处理器位于 reverse_proxy 之外：未认证/失败返回 401，不进入上游
        basic_auth {
            import __CADDY_USERS_FILE__   # 渲染为 users.caddy 绝对路径
        }
        # 反代：发往上游请求头的任何改写（header_up）只能出现在本 block 内
        reverse_proxy __CADDY_UPSTREAM__ {
            # 以认证用户重设可信身份头（{http.auth.user.id} 是 basic_auth 内置占位）
            header_up X-Authenticated-User {http.auth.user.id}
        }
    }
}
```

> 说明：站点块内 `basic_auth` 的 `import` 会内联 `users.caddy` 中的 `username hashed_password` 行（每行一个用户）。**缺失或空 users.caddy 不得被宣称可通过含 `basic_auth` 的 `caddy validate` 放行**：语法上 import 缺失文件即 validate 失败；空文件虽可过语法，但语义上等于无认证可登录用户，apply preflight 一律视为 error 阻断（见 §5.3/§4.4）。`handle` 保证同站点内处理器顺序确定；其它可选加固（如全局 `admin off`）由实现决定，但必须通过 `caddy validate` 才能保留。

冻结的语义与顺序（不允许改变）：

1. **认证先于反代**：`basic_auth` 是独立处理器，位于 `reverse_proxy` 之外；认证失败返回 401，请求不进入上游。
2. **入站身份头不得影响上游身份**：客户端可伪造 `X-Authenticated-User`，因此上游请求头中该字段只能来自认证结果。实现必须保证伪造值被丢弃/覆盖（header_up 删除或覆盖的确切写法随所用 Caddy 版本的 `header_up` 语义而定——见下条收口），再以 `{http.auth.user.id}` 重设可信值；**删除与重设都只能发生在 `reverse_proxy` block 内的 `header_up`**。
3. **语法收口**：渲染骨架中除上表列出的确定 token 外，不写死任何可能不存在的指令。`header_up` 的删除/覆盖写法、`admin off` 等加固行是否保留，以本机实际 Caddy 版本执行 `caddy validate` + 伪造头实测为准（§7 核对项 8）；apply/doctor/验收对渲染产物跑 `caddy validate`，任何不存在的语法都会在 enable 前被拦截。
4. **回环信任双保险**：FastAPI 只信任回环来源的身份头（S3-04a 已冻结）且只监听 127.0.0.1，外部不可能直连 8000；即使入站伪造头到达 Caddy，也只能经认证+覆盖后的值进入上游。Caddy 认证成功但 SQLite 无有效用户时 FastAPI 拒绝（设计 §5.3）。`X-Authenticated-User` 是 Web 身份唯一事实来源。
5. `X-Forwarded-*` 由 Caddy 自己的反向代理机制管理，本包不在模板中手写删除或伪造。

### 5.3 模板内容契约与校验

- `Caddyfile.template` 只渲染 `CADDY_PUBLIC_ADDR`/`CADDY_UPSTREAM`/`CADDY_USERS_FILE`（import 路径）三个变量；不含任何 secret、不含用户行、不含 s-ui/其它站点片段、不 import 系统 Caddyfile。
- **`users.caddy` 不是模板产物**：只由 `commerce-ops user` 命令原子生成/重写（§3.4），模板/install/apply 均不写入其内容。首次部署顺序见 §4.1 runbook：install 只渲染候选配置；首个 `user add` 生成含该用户的 users.caddy 并对候选组合 validate；**apply preflight 要求至少一个 SQLite enabled 用户且 users.caddy 含对应条目、候选组合 validate 通过**——users.caddy 缺失或为空 ⇒ error 阻断（提示先 `user add`），不存在“缺失/空可 warning 放行”的状态。
- apply 与 deploy doctor 必须对**渲染后的主 Caddyfile（含 import 的 users.caddy 组合）**执行 `caddy validate`（失败阻止 apply，doctor 报告 error）。
- 新增用户/改密后按 §3.4 生效合同：对候选组合 `caddy validate`；生效 Caddy active 才受管 `caddy reload`，否则记录 `pending_apply`（§4.1 runbook；不依赖 Caddy 对文件的读取缓存假设）；§6.3 临时 Caddy 实测断言认证在 apply/ reload 后即时生效。

### 5.4 公网 HTTP 已接受风险与信任边界（安全决策记录锚点）

- **已接受风险**（设计 §5.1/§16.1，本文件固化）：公网 HTTP 下 Basic Auth 密码、身份头、业务数据可被监听/篡改/重放；无 TLS 加密；Cookie/CSRF 与表单同明文信道。缓解边界（不消除风险）：凭证永不进 Browser/8080 链路（§5.5）；Web 只信回环；错误不泄漏秘密/路径；审计与角色门禁为真正安全边界。
- 该风险记录必须随 S7-03 安全决策记录/运行手册归档（`deploy/commerce-ops/README.md` 与 S7-03 合同引用本小节）；产品面在取得 HTTPS 前不得声称"安全部署"。
- 信任边界声明（供 S7-03 断言）：认证=Basic Auth 于 Caddy；授权=FastAPI Capability；身份事实=覆盖后的 `X-Authenticated-User`；攻击面=公网 HTTP 明文（已接受）。

### 5.5 OAuth 回调与渠道凭证边界

- **OAuth callback 保持独立 HTTPS 服务**（既有 `mercado-oauth-callback` 服务与独立部署/域名/证书），V2 部署包**不代理其回调**、不修改其 HTTPS 入口与证书、不把回调 code/token 引入 `:8080` Caddy 或 Browser 链路；对齐设计 §20：V2 多 Channel Account 凭证模型对齐为后续待办，本阶段只冻结"互不经过"边界。
- 渠道凭证：Web 进程不解析渠道 token（只保存/传递 `credential_ref`）；Worker 在出站调用前于 secrets 根按 `credential_ref` 解析（脱敏日志）；Admin CLI（user/credential 命令）是唯一写 secrets 入口；token 永不经过 Browser/8080/审计明文。

## 6. 验收与实现拆分

### 6.1 分层门禁与本阶段测试定位

- 本阶段属"平台内核已有、新增生产组合/运维面"，测试重点 = 定向单测（CLI 解析/退出码/渲染/幂等/回滚/权限注入）+ 服务级集成（web serve/worker run 在临时根真 SQLite 下启动、healthz、只读拒绝、单 Worker）+ 旧兼容与既有全量回归（Codex 在合并后跑 `uv run --project commerce-ops pytest -q commerce-ops/tests` 平台全量与 S7-03 引用门禁）；不引入万级随机输入。
- 真实浏览器与 API 行为回归复用既有 S3-S6 fixture 链（本阶段无新页面）；浏览器主链路在 Stage 7 收尾 Barrier 再做整版验收（S7-03 合同）。

### 6.2 并行实现工作包（每项最小写集）

| 包 | 内容 | 写集（最小） | 依赖 | 屏障 |
| --- | --- | --- | --- | --- |
| A1（串行先） | CLI 骨架：console script、argparse 根、命令树注册表、全局退出码/错误面/帮助；pyproject+uv.lock | `commerce-ops/src/commerce_ops/cli/main.py`、`cli/__init__.py`（必要时）、`cli/_errors.py`（退出码映射）、`commerce-ops/pyproject.toml`、`commerce-ops/uv.lock`、CLI 定向测试 | 无 | **唯一可写 main.py/pyproject/锁文件的包** |
| A2 | 生产 bootstrap（真实装配，§1.2）：数据根解析/初始化、SQLite+恢复、模式、服务图、身份/CSRF 来源 | `commerce-ops/src/commerce_ops/cli/bootstrap.py`（或同目录私有模块）+ 定向测试 | A1 | 独占 bootstrap 模块 |
| A3 | `web serve`（含只回环校验、待迁移只读行为、uvicorn 生命周期） | `commerce-ops/src/commerce_ops/cli/web.py` + 测试 | A2 | 只在 main.py 追加 1-3 行注册 |
| A4 | `worker run`（单实例、只读不领写 Job、信号、对齐既有执行环） | `commerce-ops/src/commerce_ops/cli/worker.py` + 测试 | A2 | 同上 |
| A5 | `system status/doctor`（check id 集与 --json） | `commerce-ops/src/commerce_ops/cli/system.py` + 测试 | A2 | 同上 |
| A6 | `user add/update/disable`（用户存储接线 ⚠§7-1、users.caddy 原子重写 + 候选组合 `caddy validate`/受管 reload（未 active 记 pending_apply）、审计） | `commerce-ops/src/commerce_ops/cli/user.py` + （如需）Codex 批准的新增 users migration 写集 + 测试 | A2 | 同上；新增 migration 需 Codex 先行批准（串行屏障） |
| A7 | 部署资产与生命周期：模板/单元/env、渲染、备份/回滚、`deploy.py`、install.sh、README、部署测试 | `deploy/commerce-ops/**`、`commerce-ops/src/commerce_ops/cli/deploy.py`、相关测试 | A1（注册）；A5 的 check id 复用 | 与 A3-A6 并行（写集不重叠）；真实安装类测试只走注入面 |

- 执行次序建议：A1 → A2 → 并行组 {A3, A4, A5, A6, A7}；`cli/main.py`/`pyproject.toml`/`bootstrap.py` 为串行屏障文件；A3-A7 每包在 main.py 的注册追加 ≤5 行、由 Codex 逐批合并（避免并行冲突）。
- 每个包的验收正反例取自对应 §3/§4 小节；测试只用临时数据根/注入前缀/fake systemctl，不触碰正式运行态。

### 6.3 真实部署验收方式（不触碰正式环境）

1. **dry-run 全链**：每个写动词在真实默认路径下 `--dry-run` 打印动作与渲染 diff，Codex 核对无越界动作。
2. **临时前缀验收**：`COMMERCE_OPS_DEPLOY_PREFIX=<tmp>` + `COMMERCE_OPS_SYSTEMCTL=<本机 systemctl 或 fake>` + 高位端口（如 `127.0.0.1:18080`）按 runbook 顺序跑 install → user add（≥1 启用用户；断言首次 user add 不 reload、记 pending_apply）→ apply（断言缺失/空 users.caddy 或无启用用户时 preflight error 阻断）→ status → restart → update(同/新版本) → doctor → uninstall 全生命周期，验证幂等、备份、注入失败回滚；不创建系统真实服务。
3. **临时 systemd+Caddy 真实配置验收（Codex 执行）**：在隔离容器/VM（或本机临时前缀 + 独立 caddy 二进制副本，绑定高位端口）用真实 systemd unit 与渲染 Caddyfile 启动三服务：按 §4.1 runbook——install（schema 初始化 + 候选渲染）→ user add（首次：候选组合 validate 通过、Caddy 未 active 不 reload、`deploy status` 显示 pending_apply）→ apply（≥1 用户前置通过后 enable 启动）；渲染产物先 `caddy validate` 再 enable；真实 `caddy run` + `basic_auth(import users.caddy)` 验证 §5.2 头覆盖（带 Basic Auth 伪造 `X-Authenticated-User` 请求，上游必须只见认证用户值）、运行中 user add/改密经受管 reload 即时生效（注入 reload/validate 失败须自动补偿回旧 snippet+旧 SQLite 且 exit 1，补偿失败则 doctor error 并阻断后续 user/apply）、disable 后 FastAPI 拒绝、healthz/心跳、SIGTERM 优雅退出、s-ui 边界检查通过；数据根一律用临时合成根。
4. 上述验收全部通过且 S7-03 门禁引用证据就绪前，**不执行正式安装、不触碰 80/443/8080 生产端口、不读取正式数据**；正式上线动作属 S7-04/05 且需用户授权。

### 6.4 敏感边界与不变量（实现与验收共同遵守）

- 不读取/不复制/不输出：secrets、token、`.env`、密码明文与 users.caddy 哈希内容、原始渠道响应、订单/买家/生产日志/正式 state；doctor 对凭证只 stat。
- 公开错误/日志不含：路径值、secret 样式内容、payload 正文、异常 repr。
- 生产默认装配不含测试 fixture/fake/内存实现（A2 验收含"bootstrap 导入扫描"测试：bootstrap 可达模块集合不得引用 tests/fixtures/fake adapter/composer）。
- 单 Worker、只读模式不领写 Job、enable-writes 不出现在 S7-01 命令面、CLI 不经 shell 调旧命令、user 变更任一侧失败后两侧回到旧状态（补偿失败进入 doctor error 阻断态且绝不声称成功）——均为门禁式不变量。

### 6.5 范围外与本波合同引用

- S7-02（`plans/2026-09-08-v2-s7-02-backup-migration-contract.md`）：backup/restore/db migrate 命令、数据迁移编排——本文件只预留命名空间并冻结"待迁移=只读"联动。
- 破坏性数据/secrets 清理：S7-01 不提供（uninstall 固定保留，无 `--purge-all`）；未来由独立 Admin 命令 + 再次明确授权执行（§4.4/§4.6）。
- S7-03（`plans/2026-09-08-v2-s7-03-final-acceptance-contract.md`）：最终验收矩阵/门禁报告，消费本文件 check id、退出码与风险记录。
- S7-04/S7-05：正式只读切换与 `enable-writes`（用户授权与 Admin 人工动作）。

## 7. 实现首日必须在正式树核对的基线（本任务读源码受限，特此列明）

1. ⚠ Web 用户/角色当前存储与 `UserAccessResolver` 实现位置；是否存在可写的 SQLite users 记录与迁移；决定 A6 写集是否需新增 migration（新增必须 Codex 批准，独立串行写集）。
2. ⚠ `create_app` 当前实参与全部已接服务组的构造器符号清单（A2 据此写 bootstrap；Codex 在正式树读取后把"符号"列补全到本表对应小节，不改语义）。
3. ✅ `credential_ref` 在 secrets 根的布局、文件合同与解析边界已由
   `plans/2026-09-08-v2-s7-01-production-closure-contract.md` §2 冻结；渠道图片上传与
   最终 payload 之间的既有缺口由该合同 §4 显式保持 fail-closed，在媒体准备合同和
   实现完成前不得移除 `channel` bootstrap blocker。
4. ⚠ Worker 执行环公开入口、Job 类型清单与租约/心跳/领取既有常量（A4 对齐；防双份常量）。
5. ⚠ 权威迁移注册表尾号（evidence 台账显示 S6 为 13；`schema_version` 从注册表派生，不硬编码）。
6. ⚠ `healthz` 当前路径与响应内容、CSRF secret 当前注入来源（生产默认来源 = env/secrets 根）。
7. ⚠ 现有测试启动 web/worker 的确切命令（uvicorn 参数等），保证 `web serve` 与既有 fixture 链兼容（fixture 与生产 bootstrap 并存互斥，不互相引用）。
8. ⚠ 部署机实际 Caddy 版本与 `header_up` 删除/覆盖语义：§5.2 骨架中“丢弃入站伪造 X-Authenticated-User”的确定写法与可选加固行，须在本机该版本上 `caddy validate` + 伪造头实测后冻结（骨架只冻结位置与顺序，不写死未经 validate 的 token）；`caddy hash-password` 交互用法一并核对。

## 8. 交付自查与本文件已知风险

- 自查：命令树/退出码与 Codex 任务合同一致；部署动词与 s-ui/8080/OAuth/MAINTENANCE_READ_ONLY 边界已冻结；正反例与验收方式落到可执行粒度；未新增公共导出面；未改变架构合同/认证/写门禁/依赖/数据根。
- 已知风险与处理：用户存储位置不确定（§7-1）可能扩大 A6 写集 → 先 Codex 批准再实现；Caddy 版本相关：`header_up` 删除/覆盖写法与加固行的最终 token 以本机版本 `caddy validate` + 伪造头实测收口（§7 核对项 8），apply/doctor 的 validate 门禁保证不存在的语法不会 enable 生效；bootstrap 装配面依赖 create_app 实参清单（§7-2）→ A2 以核对清单为前置；本文档基于文档证据的现状盘点若有出入，以 §7 核对与 Codex 正式树审查为准修正（不静默改本合同语义）。
- 敏感声明：本任务未读取/修改任何 workspace、secrets、state、`.env`、正式运行态、`commerce-ops/src`、`commerce-ops/tests` 与 `deploy/` 内容；未执行安装、未调用生产 API、未触碰 80/443/8080；全部改动仅限 allowlist 单文件（初始提交 + 本修复提交）。
