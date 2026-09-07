# V2 Stage 7 最终验收合同（S7-03：安全、故障、兼容与整版验收 + final-gate 机器门禁）

> 文档角色：Stage 7 整版验收的**可执行门禁合同**。把 V2 权威设计的最终验收矩阵（实施计划 §10.2）
> 转成分层门禁、专项安全/故障断言、机器可读 final-gate 报告 schema 与 enable-writes 前置校验，
> 供 S7-01/02 实现合入后直接执行。本文档不构成最终验收结论，严格验收只能由 Codex 主代理在正式树执行。
> 权威依据：`plans/2026-09-02-commerce-ops-platform-v2-design.md`（V2 设计合同，下称“设计”）、
> `plans/2026-09-02-commerce-ops-platform-v2-implementation.md`（实施计划，下称“计划”）§10、
> `plans/evidence/v2-global-progress.md`（进度台账）与根 `AGENTS.md` 分层门禁。
> 关联并行合同：`plans/2026-09-08-v2-s7-01-deployment-runtime-contract.md`（S7-01 部署/CLI 合同）、
> `plans/2026-09-08-v2-s7-02-backup-migration-contract.md`（S7-02 备份/迁移合同）。
> 冻结日：2026-09-08。本文件被 S7-03 实现与 Stage 7 Barrier 执行引用，不另行复制。

## 0. 定位与边界

### 0.1 本合同回答的问题

1. V2 最终验收矩阵 13 维（Git、数据、一致性、商品、AI、图片、库存、渠道、安全、部署、兼容、Web、回滚）各维必须**证明什么**、用**什么输入与命令/测试类型**、**通过条件**与**阻断原因**是什么。
2. 安全与故障高风险项（认证 Header 伪造、Caddy 覆盖 Header、CSRF、四角色越权、路径/符号链接逃逸、secrets 隔离、日志/错误脱敏、崩溃恢复、重复迁移/恢复、UNKNOWN 不自动重发、库存与价格确定性边界）逐项给出断言与代表性正反例。
3. final-gate 机器报告长什么样（schema）、证据如何与 commit/版本/数据根绑定、什么条件下证据**不可复用**、failed/unknown/missing/stale 如何阻断、服务重启为何不能绕过。
4. enable-writes 前置校验命令复验什么。
5. 真实浏览器只覆盖桌面主链路、错误可理解、刷新持久化的验收范围；代表性正反例与关键边界的测试纪律（不引入万级随机输入或 fuzz）。
6. 与 S7-01/02 的依赖屏障、S7-03 内部可并行拆分、以及 S7-04/05 的用户授权与人工动作边界。

### 0.2 本合同不做什么（执行边界）

- **不实现任何代码**；不把测试当生产 bootstrap；不读取、复制、哈希或修改正式 `workspace/state`、secrets、凭证、订单、买家信息、生产日志或原始媒体。
- **不执行** enable-writes；S7-03 全程只在显式临时数据根 + 合成/脱敏 fixture 上运行，默认 `MAINTENANCE_READ_ONLY`。
- **不调用生产 API**；正式渠道写只使用 fake server / recorded sanitized fixture。
- 正式数据全量迁移、正式只读切换、真实回滚演练与开放写入属于 S7-04/05，必须先由 Codex 单独向用户请求授权；本合同不构成授权。
- 不改变架构合同、认证/授权模型、生产写门禁、依赖版本或数据根语义；如本合同与 S7-01/02 合同冲突，先由 Codex 裁决，冲突裁决记录写入进度台账。

### 0.3 与 S7-01/02 的消费关系

- S7-01 交付部署包与统一 CLI（`commerce-ops web serve / worker run / system status / doctor / user / system enable-writes` 等，语义以 S7-01 合同冻结为准）；S7-03 对**成品**做安全与部署门禁（Caddy 配置、端口、身份 Header、首启只读等）。
- S7-02 交付备份/恢复/统一迁移组件与报告；S7-03 对**成品**做故障、幂等、确定性、恢复与重复执行门禁。
- S7-03 的机器门禁在两者合入 `main` 后于 S7-03 pre-gate（L2）执行；引用 S7-01/02 合入后存在的命令与 fixture。命令名如与 S7-01 合同最终冻结名不一致，以冻结名为准并在报告记录别名映射，不得静默改语义。

## 1. 分层门禁与测试纪律（总则）

### 1.1 层级

| 层 | 范围 | 责任方 | 与最终验收关系 |
| --- | --- | --- | --- |
| L0 定向 | 纯领域/只读查询/局部 UI/无副作用重构的直接相关测试 | 实现 Session | 证据可被上层复用（见 1.2） |
| L1 集成 | 同集成阶段相关全量测试、安全扫描、跨包回归，集中在串行屏障一次 | Codex 组织 | 每维度的集成证据 |
| L2 S7-03 pre-gate | S7-03 安全/故障/兼容与合成根机器门禁（synthetic_gate_root 报告） | Codex 执行 | 只算 pre-gate，不构成 Stage 7 Barrier（本合同第 2/3/4 章） |
| L3 正式切换与最终验收 | S7-04 迁移副本人工验收 + 真实回滚演练 + migration_replica 最终报告 | Codex 调度、用户授权 | 13 维证据齐备；最终报告 13 维全通过后 Stage 7 Barrier 成立 |
| L4 开放写入 | enable-writes 前置复验 + Admin 人工动作 | Admin + Codex | 本合同第 5 章 |

### 1.2 证据规则与不可复用条件

- 证据可按分层门禁**复用**，前提：补丁一致、依赖/配置/运行环境一致、无未解释失败，且证据自带 hash、版本与数据根绑定（第 4 章）。
- **不可复用**（任何一条即失效，计入 stale/missing 阻断，见 4.4）：基线漂移（不同 source commit / package version / uv.lock hash / migration head）；数据根漂移（realpath 或 data_root_id 或 schema 版本不同）；fixture 或配置 hash 不同；原 artifact 缺失或 hash 不符；证据产生时间早于相关基线变更；引用方无法说明运行环境；测试被跳过、替换或执行未完成（unknown）。
- final-gate 报告中**不允许**引用另一个数据根、另一个 commit 或另一份锁文件上产生的证据来顶替当前绑定（4.4）。

### 1.3 风险驱动确定性策略

- 测试采用**代表性正反例 + 关键边界值**：每个断言至少一个成功例、一个失败例，边界取 0/1/最小值/最大值/空/满/临界冲突/临界超时等，不生成万级随机输入，不默认 fuzz；只有 Codex 判断确有高风险、难穷举的解析/安全边界时才批准**有限**属性/模糊测试并单独写明范围。
- 故障注入只覆盖**明确列出的注入点与代表性中断相位**（第 3.7 节），不做随机故障轰炸。
- 新增业务行为与缺陷修复先写可复现失败测试；本合同验收项的执行证据必须来自与当前补丁一致的代码与临时数据根。

### 1.4 阻断语义

- 任何维度出现 failed/unknown/missing/stale 证据即该维度阻断；任何维度阻断即 final gate 阻断；final gate 阻断期间系统保持 `MAINTENANCE_READ_ONLY`，不得执行 enable-writes。
- 服务重启、重新安装、重新拉取镜像或重跑 doctor 都**不能**把阻断项自动变为通过；必须先产生新的、绑定一致的通过证据（4.5）。

## 2. 最终验收矩阵 → 可执行门禁

图例：输入（Input）→ 命令/测试类型（Method）→ 通过条件（Pass）→ 阻断原因（Block）。
命令以 S7-01/02 冻结后为准；尚未存在的命令标注“实现后”。正式执行需授权的项在“执行时机”列标 S7-04。

### 2.1 Git

| 项 | 内容 |
| --- | --- |
| 合同依据 | 设计 §4.3/§17.1；S0 基线 |
| 输入 | 仓库根；`git status --porcelain`；`git ls-files` 全清单；`scripts/security/git_boundary.py`；干净 clone 副本 |
| 命令/测试类型 | `git status --porcelain`；`git ls-files \| scripts/security/...`（或 git_boundary.py preview，危险 fixture 非零退出）；`git remote -v`；安全扫描 unittest；干净 clone 上 `uv sync` + 全量测试（既有各 Stage Barrier 已执行的全量证据，同绑定可复用） |
| 通过条件 | 禁止路径（任意 `workspace/`、state、secrets、`.env*`、SQLite、媒体、日志、缓存、备份、exports、experiments、agent-runs、.venv 等）**零跟踪**；唯一基线提交与各 Stage 提交存在且 HEAD 与证据绑定的 source_commit 一致；远端为私有仓库（S0 已确认，S7 复验 remote URL） |
| 阻断原因 | 任一被禁路径/大文件/凭据候选被跟踪；HEAD 漂移导致证据不可绑定；远端缺失或非私有；克隆后无法复现测试 |
| 执行时机 | S7-03 pre-gate（L2）；Git 证据复用进入 migration_replica 最终报告（§4.6） |

### 2.2 数据（迁移完整性）

| 项 | 内容 |
| --- | --- |
| 合同依据 | 设计 §17.2 强门禁；计划 §10.1 S7-02/04 |
| 输入 | S7-02 生成：源快照全量清单/大小/SHA-256、目标新空根、迁移报告（dry-run/apply/verify/report）；正式源只允许 S7-04 授权后读取 |
| 命令/测试类型 | S7-02 合同冻结的 migrate/verify/report 命令（实现后）；SQLite `PRAGMA integrity_check`/外键/唯一约束/账本余额重算；媒体哈希与引用校验；规范化业务快照逐项 diff |
| 通过条件 | 源 hash 迁移前后不变；全量实体/关系迁移且**零未解释差异**（解释差异须逐条列出原因并由 Codex 核签）；同一源快照重复迁移两次结果逐字节一致（确定性）；只迁入新空根；`legacy_key` 注册与 `internal_sku` 分配完整 |
| 阻断原因 | 任何源 hash 漂移、未迁移实体、未解释差异、未知状态、损坏媒体、校验失败、非空目标根、两次迁移结果不一致 |
| 执行时机 | 合成根演练 L2；正式迁移证据进入 S7-04 `migration_replica` 最终报告（§4.6，需授权） |

### 2.3 一致性（Files/SQLite/journal 故障与并发）

| 项 | 内容 |
| --- | --- |
| 合同依据 | 设计 §4.1/§6.2；计划 §4 Stage 1 故障矩阵 |
| 输入 | 临时数据根；Mutation Journal fixture；双进程并发矩阵 fixture |
| 命令/测试类型 | 既有 mutation 故障矩阵/恢复测试 + S7-03B 故障注入验收（3.7）；崩溃相位注入；SQLite 失败注入；全局写锁竞争与租约超时 |
| 通过条件 | 故障与并发下无半状态：journal pending/completed/needs_review 语义正确，启动恢复补齐或回滚且幂等；Files 侧 stage/promote 原子；锁在崩溃后按租约释放；审计追加不丢 |
| 阻断原因 | 出现半成品 Revision/SKU/媒体绑定、重复提交、journal 卡死、锁泄漏、恢复非幂等 |
| 执行时机 | L2（S7-01/02 合入后） |

### 2.4 商品（Product Type / Revision / SKU / 生命周期）

| 项 | 内容 |
| --- | --- |
| 合同依据 | 设计 §6.3/§7/§8.5/§10.3；product-core |
| 输入 | 合成商品 fixture；canonical JSON 用例（含坏 JSON/重复 key/NaN 形态） |
| 命令/测试类型 | product-core 领域/序列化/Adapter 测试；Apply 硬门槛测试；SKU 唯一性与生命周期测试；Revision codec roundtrip |
| 通过条件 | Product Type Validator 拒绝缺必填；Revision 完整 JSON 快照 + 媒体 manifest，sha256 由内容计算；internal_sku 语义唯一、活动 Variant 唯一；生命周期（停售/归档/恢复）保留 SKU、库存流水、成本历史与审计关系；无实际变化不产生 Revision |
| 阻断原因 | 生命周期不变量破坏、SKU 重复、快照损坏、media manifest 与内容不符、codec 非幂等 |
| 执行时机 | L2（证据主要复用既有通过基线 + 补 S7 相关回归） |

### 2.5 AI

| 项 | 内容 |
| --- | --- |
| 合同依据 | 设计 §9/§18.1/§18.2/§18.3 |
| 输入 | 假 AI Provider fixture；Profile 冻结集（约 30 Case 基线）；合成文本/图片 |
| 命令/测试类型 | AI Service/Profile 合同测试；结构化 Schema 通过率；边界断言：AI 输出不得包含价格/成本/库存/发布决定/删除意图；无凭据、无 shell、无任意文件访问；失败不自动重试、不切模型 |
| 通过条件 | 输出符合 Schema 且有证据链与人工审核门禁；AI 产物≠正式商品（必须人工 Apply）；Proposal 中无 price/cost/stock/publish；AI Run 审计保留最小集且不含 secret；原始响应只进受保护审计存储，索引/哈希进 SQLite |
| 阻断原因 | AI 可直接/间接修改成本/售价/库存、删除商品、执行平台写；拿到凭证；自动重试；Schema 漂移无审核 |
| 执行时机 | L2 |

### 2.6 图片（Gallery/详情图/主图版本）

| 项 | 内容 |
| --- | --- |
| 合同依据 | 设计 §10；S4 已验收能力 |
| 输入 | 合成图片 fixture（含方向/格式/尺寸边界）；临时媒体根 |
| 命令/测试类型 | 媒体领域/SQLite/API 定向测试；浏览器主链路（3/6 章）；主图 800×800 与角色门槛断言 |
| 通过条件 | 每个活动 Variant ≥1 主图 + ≥1 详情图且角色合法；主图尺寸/格式/方向规则通过；Hero Version `DRAFT→READY→ARCHIVED` 正确、READY 不可变（改动=克隆）、覆盖全部活动 Variant 才 READY；命名规则唯一且无空白；拖拽替换/应用到全部 Variant 刷新后持久化；blob 按 SHA-256 去重、仍有引用禁止物理清理 |
| 阻断原因 | 角色门槛缺失、READY 可被改写、绑定与 manifest 不一致、拖拽/刷新持久化失败、孤儿/重复绑定无法解释 |
| 执行时机 | L2（浏览器部分用真实浏览器，临时根） |

### 2.7 库存（流水守恒、成本历史、渠道分配）

| 项 | 内容 |
| --- | --- |
| 合同依据 | 设计 §11/§13.3；S5 已验收能力 |
| 输入 | SKU 库存流水 fixture；渠道占用 fixture；CLP 整数边界（0/1/大值） |
| 命令/测试类型 | 库存 ledger 守恒测试；余额重算；占用/重分配状态机测试；BLOCKED 计算页断言；成本历史不可覆盖测试 |
| 通过条件 | 流水汇总恒等于余额且不出现负余额（盘点除外按规则）；总库存 ≥ 已确认占用 + UNKNOWN 安全占用；重分配先减后增、不并行、减量 UNKNOWN 立即停止；成本为整数 CLP、历史不可覆盖、NULL 语义（不用 0 代替）；同 SKU 全部占用 ≤ 总库存 |
| 阻断原因 | 守恒被破坏、凭空增加总量、错误重分配、占用超过总库存、成本历史被改写、UNKNOWN 占用被释放 |
| 执行时机 | L2 |

### 2.8 渠道（双 Adapter、冻结计划、显式发布、UNKNOWN 对账）

| 项 | 内容 |
| --- | --- |
| 合同依据 | 设计 §3.2/§12/§13/§14；S6 已验收能力 |
| 输入 | Mercado/Paris fake Adapter；recorded sanitized fixture；Channel Port 合同用例 |
| 命令/测试类型 | 双 Adapter 合同测试 + 跨 Adapter bridge；Submission/Job 状态机测试；payload 冻结哈希测试；fake server 故障矩阵（4xx/5xx/超时/断连/响应丢失/重复点击/取消）；Worker 原子领取/租约/心跳测试 |
| 通过条件 | 确认即冻结 payload 与哈希，Worker 只发冻结载荷且发送前门禁只检查不修改；显式发布（Publisher/Admin 才能触发）；UNKNOWN 不自动重发、先只读对账再显式重试；错误范围确定性分类；响应脱敏后留存；两个渠道同一 Channel Port 合同通过；旧兼容 CLI 无非预期破坏 |
| 阻断原因 | 自动重发、payload 漂移、绕过 Capability 的生产动作、UNKNOWN 对账缺失、跨渠道合同不一致 |
| 执行时机 | L2（只用 fake/脱敏 fixture，无生产写） |

### 2.9 安全

| 项 | 内容 |
| --- | --- |
| 合同依据 | 设计 §5/§16.1/§18.4/§18.5 |
| 输入 | 见第 3 章专项门禁 |
| 命令/测试类型 | 见第 3 章专项门禁 |
| 通过条件 | 第 3 章全部专项通过；信任边界、CSRF、Capability、secret 边界与设计一致；错误码稳定 |
| 阻断原因 | 第 3 章任一断言失败 |
| 执行时机 | L2（S7-01 合入后含 Caddy/路由级） |

### 2.10 部署

| 项 | 内容 |
| --- | --- |
| 合同依据 | 设计 §16.1/§16.2；S7-01 合同 |
| 输入 | S7-01 部署包；临时 systemd/Caddy 配置（高位随机本地端口）；空临时数据根 |
| 命令/测试类型 | 配置静态断言（Caddyfile 只绑定独立端口、不触碰 80/443；FastAPI 仅 127.0.0.1；Worker 独立进程；专用用户；env 文件权限）；临时配置 dry-run：install/apply/status/restart/logs/update/doctor/uninstall 幂等重复执行与失败回滚；首启 `MAINTENANCE_READ_ONLY` 断言 |
| 通过条件 | 公网 HTTP 风险接受记录存在（安全决策记录 §8）；Basic Auth + Header 覆盖按 S7-01 合同；s-ui 80/443 不受影响（配置不含 80/443、不改 s-ui）；OAuth callback 独立 HTTPS 且 token 不经 Product Browser；systemd 专用用户；服务重启仍只读（无 writable 持久状态时） |
| 阻断原因 | 监听端口/权限/用户错误、身份 Header 未覆盖、首启非只读、重复执行非幂等、更新失败无回滚、风险记录缺失 |
| 执行时机 | L2（临时配置）；正式部署 S7-04（需授权） |

### 2.11 兼容（旧三 CLI 壳与关键既有测试）

| 项 | 内容 |
| --- | --- |
| 合同依据 | 设计 §16.4；计划 §10.2；根 AGENTS 分层门禁 |
| 输入 | product-core / mercado-ops / paris-ops 旧 CLI 壳；同一组合成输入；S0/S3 记录的行为基线 |
| 命令/测试类型 | 旧 CLI 壳 smoke（调用同一 Application Handler、打印弃用提示、退出码稳定）；与基线输出 diff；各项目全量测试（Mercado 250、Paris 310、product-core app 236/tool 1386、product-ingest 205 等既有通过证据可复用）；`uv run --project commerce-ops pytest -q commerce-ops/tests` 平台全量；错误码/公共导出面窄面测试 |
| 通过条件 | 同一输入输出与基线一致或差异全部显式解释；无静默语义变化；错误码与公共面未意外扩张/变化；全量测试通过（warning 可报告但不掩盖 failure） |
| 阻断原因 | 静默语义变化、CLI 退出码/错误码漂移、公共面意外扩张、任一未解释失败 |
| 执行时机 | L2 |

### 2.12 Web

| 项 | 内容 |
| --- | --- |
| 合同依据 | 设计 §15；计划 §10.2；根 AGENTS 浏览器纪律 |
| 输入 | 临时数据根 + 真实 SQLite/Application/Worker + fake 外部 Adapter/AI；真实桌面浏览器 |
| 命令/测试类型 | 真实浏览器主链路（第 6 章）；HTML 字符串断言只作低层测试 |
| 通过条件 | 桌面浏览器完成各模块主链路（商品浏览/编辑、入库、媒体管理、库存与成本、渠道计划/确认/状态）、错误路径可理解、刷新后状态持久化正确；Viewer/Editor/Publisher 可见性与后端 Capability 一致 |
| 阻断原因 | 用户无法完成任务、错误不可理解/泄露内部细节、刷新状态丢失、前端门禁与后端不一致 |
| 执行时机 | L2（合成根主链路）；S7-04 迁移副本全页人工验收（需授权），证据进入 `migration_replica` 最终报告（§4.6） |

### 2.13 回滚

| 项 | 内容 |
| --- | --- |
| 合同依据 | 设计 §16.3/§17.2/§17.3 |
| 输入 | 备份产物（manifest/SHA-256）；新旧两个临时空根；旧根只读模拟 |
| 命令/测试类型 | `commerce-ops backup / restore`（实现后）；恢复到新空根完整校验；重复 restore 幂等；数据根切换失败回切演练（临时根）；旧根保持只读断言；恢复演练两次结果一致 |
| 通过条件 | 恢复只到新空根、完整校验后切换；失败可切回旧数据根且旧根不被工具删除/覆盖；备份后自动可恢复性检查通过；两次恢复演练一致性 |
| 阻断原因 | 原地覆盖、非空根恢复、校验失败仍切换、旧根被改写、演练不一致 |
| 执行时机 | 合成根演练 L2；正式回滚演练 S7-04（需授权），证据进入 `migration_replica` 最终报告（§4.6） |

Stage 7 Barrier（V2 最终验收）成立条件：S7-04 `migration_replica` 最终报告（§4.6）覆盖 2.1–2.13 全部 13 维且零阻断；S7-03 synthetic pre-gate 全部通过只是前置，**不构成 Stage 7 Barrier**。任何一项不通过不执行 enable-writes，系统继续只读。

## 3. 安全与故障专项门禁（高风险项逐条断言）

以下专项属于 2.9/2.3 的展开，是 final-gate 的必选 evidence。每条给出：输入、命令/测试类型、代表性正反例、通过条件、阻断原因。测试 fixture 一律在显式临时数据根/临时目录内自建；`COMMERCE_OPS_SECRETS_ROOT` 只用无效占位/假凭据。

### 3.1 认证与身份信任边界（Header 伪造 / Caddy 覆盖 Header）

合同依据：设计 §5.1/§16.1。信任边界 = “Caddy 做 Basic Auth 并**先删除外部传入身份 Header 再重设**可信 `X-Authenticated-User`；FastAPI 只监听 127.0.0.1；SQLite 无有效用户时 FastAPI 拒绝”。

- 输入：临时 Caddyfile（S7-01 部署包）；临时 secrets 根中的假 Basic Auth 用户；SQLite 中预置 viewer/editor/publisher/admin 与不存在的用户名。
- 测试类型：
  1. **Caddy 层（临时配置真实进程或配置静态断言）**：客户端请求携带伪造 `X-Authenticated-User: admin` 经 Caddy 转发后，后端收到的 Header 是 Caddy 重设值而非伪造值；未带 Basic Auth 的请求被 Caddy 401 且不达后端。
  2. **FastAPI 层**：绕过 Caddy 直连 127.0.0.1 的请求携带伪造 `X-Authenticated-User: admin`——角色/能力必须取自 SQLite 用户记录，Header 只作为候选人名，任何 Header 声明本身不能授予能力；header 指向不存在/已禁用用户 → 401/拒绝；指向 viewer 用户 → 只具备 viewer 能力（读可以、写被拒），伪造 admin 不放大。
  3. CLI/Worker 身份：`actor/source/capabilities` 按设计 §2.2 注入，拒绝非法来源与控制字符。
- 通过条件：能力永不来自 Header/客户端声明；Caddy 删除并重设 Header；未认证 401；无有效用户拒绝；与 SQLite 角色绑定一致。
- 阻断原因：任一途径可凭伪造 Header 提升能力或以他人身份执行写操作；Caddy 配置允许外部 Header 透传。

### 3.2 CSRF / Origin / Host / Capability（请求安全）

合同依据：设计 §5.4；计划 §2.2 通用验收。

- 输入：FastAPI `/api/v1` 写请求集（含表单）；短期 CSRF Token fixture。
- 测试类型与断言：
  1. 写请求缺 Token / Token 错误 / Token 过期 → 稳定错误码拒绝，零写入。
  2. 跨站请求（伪造 Origin、缺失 Origin、Origin 与 Host 不匹配）→ 拒绝；同源合法请求通过。
  3. Host 校验：错误 Host 拒绝。
  4. CLI 不走 CSRF（不要求 Token），但能力检查照旧。
  5. 错误可理解：Web 层把稳定错误码映射为可读中文提示，不泄露内部细节。
- 通过条件：所有写请求经 CSRF+Origin/Host+Capability 三重门禁；正反例全部符合预期。
- 阻断原因：无 CSRF 保护、Origin/Host 校验缺失或可绕过、错误码不稳定、错误信息含路径/repr/秘密。

### 3.3 四角色越权（Capability 矩阵）

合同依据：设计 §5.2/§6.1；commerce-ops AGENTS §3.1 固定能力映射。

- 输入：4 角色 × 代表性写/读 Use Case 矩阵（商品创建/编辑/Apply、AI invoke、成本/售价录入、媒体写、库存入库/出库/盘点/重分配、渠道计划确认/发布/重提、用户管理/备份/恢复/Doctor/审计查看、只读浏览与同步）。
- 测试类型：Application Use Case 级（写前 Capability 检查、Viewer 尝试写 → `forbidden` 且**任何 IO 前**拒绝）+ Web 路由级（同一动作入口级拒绝/允许与 Use Case 一致）+ 最小 CLI/Worker 断言。
- 通过条件：`viewer={read,channel.sync}` 只读；`editor` 可 product/pricing/ai 写但不可 channel.publish；`publisher` 才可发布/重提；`admin` 独占用户/系统/维护操作；能力严格单调；UI 隐藏 ≠ 安全边界（直接调 API 也被后端拒绝）。
- 阻断原因：任一角色越权成功、入口间能力不一致、Viewer 可触发任何写副作用、admin 能力旁路。

### 3.4 路径与符号链接逃逸

合同依据：设计 §4.1/§6.2/§7；commerce-ops AGENTS §2（S1-03 DataPaths 边界）；计划 §2.2。

- 输入：危险 key/文件名 fixture（`../`、绝对路径、盘符、控制字符、`.`/`..`、嵌套与循环符号链接、`payload_ref` 越界形态）；tmp 自建符号链接目录。
- 测试类型与断言：
  1. 数据根/secrets 根解析 realpath 后相同或嵌套 → fail-closed；受管根与后代不得为符号链接；解析结果保持在真实 data_root 内。
  2. product_key/variant_key/上传文件名路径穿越 → 拒绝；`payload_ref` 不透明 token 拒绝 `/ \ :` 与目录遍历形态且应用层不得当路径解析。
  3. stage/discard 拒绝符号链接与未知条目；原子写 O_EXCL + fsync + replace；promote 幂等同内容/冲突拒绝。
  4. 媒体引用只按内容 SHA-256；manifest 不出现绝对路径或越权引用。
- 通过条件：全部逃逸形态在任何 IO 前失败且零写入；符号链接目标不被跟随出根；错误信息不回显路径。
- 阻断原因：任意路径逃逸/符号链接越界成功、临时区可被注入、hash 引用与内容不符。

### 3.5 secrets 隔离与凭证边界

合同依据：设计 §4.3/§5.3/§16.3/§17.2/§18.1/§18.3；根 AGENTS。

- 输入：假凭据/无效 `.env` fixture（仅临时 secrets 根）；git 边界扫描清单；备份与迁移产物。
- 测试类型与断言：
  1. git 跟踪清单零 secrets/`.env*`/状态/媒体（复跑安全扫描，危险 fixture 非零退出）。
  2. SQLite 只存 `credential_ref`；真实 secret 不在仓库与 SQLite。
  3. Browser 不接收/不回显密钥；只显示脱敏标识。
  4. 备份默认**不含** secrets、凭证、日志与生产原始响应；恢复不要求 secrets（引用在新 secrets 根单独配置并验证）。
  5. 迁移工具不复制 secrets；原始渠道响应写盘前强制移除敏感字段（token/cookie/签名/认证头），禁止项若出现订单/买家信息则脱敏或拒绝写入；原始响应仅 Admin 可查看。
- 通过条件：以上五条正反例全过；任何日志/报告/审计/错误不出现假凭据原文。
- 阻断原因：凭据入 git/SQLite/备份/日志/报告；Browser 接触 secret；原始响应留存敏感字段。

### 3.6 日志与错误脱敏

合同依据：设计 §18.3/§18.4；commerce-ops AGENTS §3.3 错误模型。

- 输入：触发带假凭据的操作、坏输入、内部异常；抓取日志/审计/API 错误体/CLI stderr。
- 测试类型与断言：
  1. 公开错误（`to_public()/str()/repr()`）只含安全 message + 结构化 details；**永不自动携带 repr、路径或秘密值**；`__cause__` 不进入公开输出。
  2. 错误码稳定字符串枚举不变（`internal_error/invalid_argument/unauthorized/forbidden/not_found/conflict/invalid_state/validation_failed/idempotency_conflict/configuration_error`）。
  3. 日志只追加、无凭据/Token/路径泄露；审计含 actor/source/request_id/动作/对象/变更摘要/结果/时间/原因，Web 与 CLI 同一合同。
  4. Web 错误页可理解（中文），不显示 traceback。
- 通过条件：构造全失败场景后扫描日志与响应，假凭据/真实路径/repr 零出现；错误码与消息稳定。
- 阻断原因：任何一处泄露凭据/路径/repr、错误码漂移、审计缺关键字段。

### 3.7 崩溃恢复与零半状态（故障注入）

合同依据：设计 §4.1/§6.2；计划 §4（S1-04 故障矩阵）与 §10.2 一致性维；S4/S6 相关恢复能力。

- 输入：临时数据根；Mutation intent/journal fixture；Product Apply + 初始 Hero + SKU、媒体 mutation、渠道 Submission/Job 的合成操作；双进程 fixture。
- 注入点（代表性，不必穷举）：journal pending 写入后、stage 后 promote 前、promote 后 finalize 前、finalize 事务中途、媒体 blob put 中断、Worker 领取 Job 后/执行中/心跳超时、迁移/恢复中途 kill。
- 测试类型与断言：
  1. kill/故障后重启 → 启动恢复按 journal 补齐或整体回滚，幂等重放不重复 Product/Revision/SKU/Hero/Audit/Submission。
  2. 无半状态：不存在“可见 Revision 但缺 metadata/SKU”、“session APPLIED 但无正式商品”、“Job 双重执行”。
  3. 全局写锁在崩溃后按租约释放；进程中断后新写入可继续。
  4. 媒体：中断最多留下不可见孤立 blob，不产生可读半状态；重试 put 幂等返回相同 SHA-256。
  5. Worker：原子领取/租约/心跳避免重复执行；重启后未完成 Job 重新可领或按规则标记。
- 通过条件：每个注入点恢复后状态机与数据一致、可继续操作、审计完整；两次恢复结果一致。
- 阻断原因：任一注入点出现半成品、重复正式数据、锁泄漏或恢复非幂等。

### 3.8 重复迁移/恢复的幂等与确定性

合同依据：设计 §17.2/§16.3；S7-02 合同。

- 输入：同一合成源快照；同一备份文件；新空根 ×2；非空根。
- 测试类型与断言：
  1. 同一源快照重复迁移两次 → 规范化业务快照逐字节一致、实体计数一致；第二次不重复创建（`already_migrated`/受控身份拒绝或 no-op）且不增加 Revision/SKU/Audit/计数器。
  2. 恢复：只允许新空根；同一备份恢复到两个新空根 → 校验结果一致；恢复中途失败 → 目标根不可用（fail-closed）且可清理后重试；源备份文件清单与 hash 恢复前后不变。
  3. 迁移中注入中断/磁盘失败/重复执行 → 无半成品。
- 通过条件：确定性、幂等、源不变、非空根拒绝全部成立。
- 阻断原因：两次结果不一致、重复执行产生新数据、源被改写、非空根被接受。

### 3.9 UNKNOWN 不自动重发与对账门禁

合同依据：设计 §13.1/§13.2/§13.5；S6 已验收行为。

- 输入：fake Adapter 故障矩阵（成功/4xx/5xx/超时/断连/响应丢失）；重复确认/双击；Worker 中途 kill。
- 测试类型与断言：
  1. 超时/断线/解析失败统一进 UNKNOWN；**无自动重发**（Submission Attempt 不自动增加、不自动重试、不切换模型/适配器后备）。
  2. 重试只允许在“只读查询渠道确认目标不存在”之后由用户显式发起（新 Attempt，保留完整链路）；对账仍无法确认 → NEEDS_REVIEW 由用户决定。
  3. UNKNOWN 记录不确定暴露量并阻止该部分库存再次发布；不可取消/释放不确定库存，须先对账。
  4. 库存重分配减量 UNKNOWN 立即停止，不执行增量；失败保留原占用。
  5. SENDING 不可取消；SUCCEEDED 不可取消（走新操作）；取消只阻止未发送请求并进入审计。
- 通过条件：全部状态迁移符合设计状态机；重发只在显式对账后发生一次；无自动重试路径。
- 阻断原因：任何自动重发/重试、UNKNOWN 占用被释放、对账前重试、取消语义越界。

### 3.10 库存与价格确定性边界

合同依据：设计 §11/§12.2/§13.1/§13.3。

- 输入：SKU 流水 fixture（含 0/1/边界数量、盘盈亏、重分类成对流水）；CLP 整数边界；售价变化场景。
- 测试类型与断言：
  1. 流水守恒：`SUM(delta) == 余额`，全量重算一致；余额不为负（规则内盘点除外）；`SKU_RECLASSIFY_OUT/IN` 数量相等、共享操作号。
  2. 硬约束：同一 SKU 待提交+有效 Listing 占用合计 ≤ 总库存；总库存 ≥ 已确认占用 + UNKNOWN 安全占用；BLOCKED 页数字自洽（总库存/已确认/不确定/剩余/需要/缺口）。
  3. 发布数量使用计划内用户确认值，不自动替换为最新总库存；确认后售价变化 → 旧计划 `BLOCKED_PRICE_CHANGED` 不执行、系统不改原计划；payload 哈希与确认记录一致。
  4. 成本：整数 CLP、历史不可覆盖、NULL 语义、AI 不生成成本。
- 通过条件：所有边界断言通过；页面展示与底层数值一致。
- 阻断原因：守恒破坏、占用超限、自动替换库存/价格、成本历史被改写。

### 3.11 幂等、并发与全局写锁

合同依据：设计 §6.2/§13.2；S1/S4 既有能力。

- 输入：同一幂等键重复请求；乐观并发冲突 fixture（source_revision 过期）；双进程写锁矩阵。
- 测试类型与断言：幂等重放零重复副作用；Revision 冲突拒绝并提示重载；全局写锁最终提交前重校验 Revision/库存；耗时工作（AI/上传/渠道/读取）不持锁；锁等待记录。
- 通过条件：并发与重复场景下无重复正式数据、无脏读窗口、冲突按合同拒绝。
- 阻断原因：幂等键可绕过、冲突被静默合并、持锁做耗时 IO、锁粒度放行半状态。

## 4. final-gate 机器报告 schema 与证据绑定

### 4.1 目的

S7-03 实现必须提供：报告 schema（本文档为准）+ 报告生成器/校验器（`commerce-ops/tests/acceptance/` 内支撑脚本或 S7-01 冻结 CLI 的 doctor/status 扩展，以 S7-01 合同为准）+ 每轮 pre-gate/S7-04 切换各一份落盘报告。报告分两类：`synthetic_gate_root`（S7-03 **合成环境 pre-gate**，不构成 Stage 7 Barrier）与 `migration_replica`（S7-04 授权后生成的最终报告），关系见 4.6。机器报告用于：S7-03 pre-gate 判定（synthetic）、S7-04 只读切换前置与 **Stage 7 Barrier 判定（只依据 migration_replica 最终报告）**、S7-05 enable-writes 复验（只接受 migration_replica 最终报告）。Stage 7 Barrier 只能由 S7-04 migration_replica 最终报告 13 维全通过后成立。

### 4.2 报告身份与结构（schema v1，canonical JSON）

```json
{
  "schema_version": 1,
  "gate": "s7-final",
  "report_id": "<uuid 或 Codex 给定的 run id>",
  "generated_at": "<ISO8601 UTC>",
  "generated_by": {"actor": "<codex|agent 名>", "source": "cli|codex_manual"},
  "target": {
    "kind": "synthetic_gate_root | migration_replica",
    "binding": {
      "source_commit": "<当前被测源码 commit sha>",
      "package_version": "<commerce_ops __version__>",
      "python_version": "<运行 Python 版本>",
      "deps_lock_sha": "<uv.lock 的 sha256>",
      "config_hash": "<运行配置输入 canonical hash>",
      "fixture_hash": "<本报告覆盖的验收 fixture manifest union canonical hash>",
      "data_root": {
        "realpath_hash": "<COMMERCE_OPS_DATA_ROOT realpath 的 sha256>",
        "data_root_id": "<数据根稳定标识，由迁移/初始化生成>",
        "db_schema_version": "<当前 DB schema 版本>",
        "migration_head": "<迁移头版本>"
      }
    },
    "runtime_mode": "maintenance_read_only"
  },
  "evidence": [],
  "summary": {
    "passed": 0, "failed": 0, "unknown": 0, "missing": 0, "stale": 0,
    "total": 0, "blocked": true, "blocking_reasons": []
  },
  "report_sha256": "<去掉本字段后的 canonical JSON 自哈希>"
}
```

- canonical JSON 规则沿用项目既有约定：key 排序、无重复 key、无 NaN/Infinity、UTF-8、无尾随空白；自哈希 sha256 小写 64 位十六进制。
- `binding` 是报告与 evidence 共用的**唯一绑定对象**，字段定义见 4.2.1；校验器只依赖该定义中的字段，禁止引入表外字段。
- `target.runtime_mode` 在报告生成时**必须**为 `maintenance_read_only`；报告不声称可写状态。
- 报告类别：`synthetic_gate_root` 报告在 S7-03 合成根生成；`migration_replica` 最终报告在 S7-04 授权后生成并纳入 S7-04 正式迁移/Web/回滚证据；synthetic 报告不得替代正式迁移证据（4.6）。

### 4.2.1 binding 对象字段定义（target.binding 与 evidence.bound 共用）

| 字段 | 含义 | 说明 |
| --- | --- | --- |
| `source_commit` | 被测源码 commit sha | 报告与 evidence 必须同源 |
| `package_version` | `commerce_ops __version__` | 被测包版本 |
| `python_version` | 运行 Python 版本 | 运行时基线 |
| `deps_lock_sha` | `uv.lock` 的 sha256 | 依赖基线 |
| `config_hash` | 运行配置输入 canonical hash | 数据根之外影响行为的配置（环境/部署参数） |
| `fixture_hash` | 本报告覆盖的验收输入/证据 manifest（union）canonical hash | synthetic_gate_root：合成数据/媒体/浏览器 fixture 清单；migration_replica：该轮 S7-04 验收输入与证据工件清单（含迁移副本来源指纹与人工验收工件），**不是合成 fixture**；保留字段名仅为 schema 一致 |
| `data_root.realpath_hash` | `COMMERCE_OPS_DATA_ROOT` realpath 的 sha256 | 数据根位置指纹 |
| `data_root.data_root_id` | 数据根稳定标识（迁移/初始化生成） | 同一根多次运行不变 |
| `data_root.db_schema_version` | 当前 DB schema 版本 | 与迁移注册表一致 |
| `data_root.migration_head` | 迁移头版本 | 与 db_schema_version 一致 |

规则：

- `binding` 是证据 hash/版本/数据根绑定的唯一事实源；校验器逐字段校验并**拒绝未定义字段**（防止 schema 与规则漂移）。
- `evidence.bound` 缺省继承报告 `target.binding`；显式给出时必须是同一 `binding` 结构且与 `target.binding` 逐字段一致，任何字段不一致 → 该项 `stale`。同一报告内的 evidence 不允许携带不同于报告绑定的绑定。

### 4.3 evidence 项 schema

```json
{
  "evidence_id": "s7.<维度>.<序号>",
  "dimension": "git|data|consistency|product|ai|media|inventory|channel|security|deploy|compat|web|rollback",
  "contract_ref": "§2.x / §3.x / 第 6 章 条目",
  "test_type": "unit|integration|cli|config_parse|static_scan|fault_injection|browser|report",
  "command": ["<argv>", "..."],
  "exit_code": 0,
  "status": "passed | failed | unknown | missing | stale",
  "artifacts": [{"path": "<报告内相对路径>", "sha256": "<...>", "kind": "log|capture|report|fixture"}],
  "bound": {"<可选；同一 binding 结构（4.2.1），缺省继承 target.binding；显式给出必须逐字段一致>"},
  "reused_from": {"report_id": "...", "evidence_id": "..."},
  "note": "<中文说明；不含秘密>",
  "duration_ms": 0
}
```

- `status` 闭集为上述 5 值。要求项**未产出**记录 = `missing`；执行中断/未终止/结果无法判定 = `unknown`；产出但绑定漂移或早于基线 = `stale`。
- `bound` 语义：缺省继承报告 `target.binding`；显式给出必须是同一 `binding` 结构（4.2.1）且逐字段一致，不一致 → 该项 `stale`；校验器只依赖 4.2.1 已定义字段。
- 不属于当前报告类别的项**不进入**本报告：S7-03 synthetic 报告不含 S7-04 正式迁移/全页 Web/回滚项；这些项在 S7-04 `migration_replica` 最终报告中记录（4.6）。
- `reused_from` 仅当 §1.2 复用条件全部成立且原 evidence 为 passed 时可填；复用仍计入当前报告并通过校验器核对原 artifact hash。

### 4.4 绑定、不可复用与阻断

- **绑定**：报告绑定 = `target.binding`（4.2.1：`source_commit / package_version / python_version / deps_lock_sha / config_hash / fixture_hash / data_root{realpath_hash, data_root_id, db_schema_version, migration_head}`）。每项 `evidence.bound` 必须等于报告绑定（缺省继承，显式给出须逐字段一致）；不一致 → 该项 `stale`。不再使用独立的 `data_root_fingerprint` 字段名。
- **不可复用条件**（命中任一条即 stale/missing 阻断）：不同 commit/版本/锁文件；不同数据根或 root 标识；不同 migration head/schema 版本；fixture/config hash 不同；原 artifact 缺失或 hash 不符；产生时间早于证据所依赖的最近一次基线变更；运行环境无法说明。
- **阻断**：summary 中 `failed + unknown + missing + stale > 0` → `blocked=true`，阻断原因逐条列出；任何维度阻断 → final gate 阻断。`passed` 的 evidence 若其 artifact 之后被修改/删除 → 复核时降级为 missing/stale。
- 阶段内没触及的项目不重复回归，但其 final-gate evidence 必须复用**同绑定**既有通过证据并显式 `reused_from`；无法绑定的一律重跑。

### 4.5 服务重启与授权生命周期（fail-closed：重启不绕过，普通重启也不重复授权）

- 系统启动始终解析持久化 runtime mode；没有任何环境变量能把系统置为可写（commerce-ops AGENTS §3.6）。持久 writable 授权 = “此前 enable-writes 复验通过后持久化的授权记录 + 其绑定的 migration_replica 最终报告”。
- **每次启动自动执行 fail-closed 复验**（无需 Admin 手工操作）：重算报告 `report_sha256`，核对授权绑定（4.2.1 全字段：source_commit / package_version / python_version / deps_lock_sha / config_hash / fixture_hash / data_root 指纹与 schema/migration）与报告证据有效性（无 failed/unknown/missing/stale）。
  - 从未授权 → 以 `MAINTENANCE_READ_ONLY` 启动。
  - 已授权且绑定**完全一致**、证据有效 → 保持 writable；**普通服务重启（源码/版本/migration/data root/config 均未变化）不得再次要求 Admin 手工 enable-writes**。
  - 任何漂移（commit/package/migration/data root/config/fixture/report hash）或证据 failed/unknown/missing/stale → **自动降级 `MAINTENANCE_READ_ONLY`** 并阻断业务写入，直到重新完成全部门禁并由 Admin 显式执行 enable-writes（第 5 章复验）。
- 启动复验结论与任何降级原因写入审计（可追溯）。
- 因此“重启绕过门禁”不可行：漂移不会因重启被放行（自动降级），普通重启也不会被要求重复授权（自动复验）；两条路径都无需人工干预且都可审计。

### 4.6 报告类别、生成与保存

- **S7-03 `synthetic_gate_root` 报告**：S7-03 收口时在合成临时根生成的 **pre-gate 报告（不构成 Stage 7 Barrier）**，覆盖可在合成根证明的全部机器证据（Git/安全/故障/一致性/商品/AI/图片/库存/渠道/部署/兼容等，含 Web 主链路）；通过只代表 pre-gate 通过。
- **S7-04 `migration_replica` 最终报告**：由 Codex 在用户授权 S7-04 后于正式迁移副本上生成，**必须覆盖全部 13 维**，并把 S7-04 正式迁移证据（源 hash 不变、全量实体/关系迁移、两次确定性比对、零未解释差异）、迁移副本 Web 全页人工验收证据与真实回滚演练证据纳入。S7-03 synthetic 报告只能作为其中**同绑定**可复用的机器证据来源（`reused_from`），**不得替代**正式迁移、Web 全页与回滚证据。**Stage 7 Barrier 只能由该最终报告 13 维全通过后成立**；synthetic pre-gate 通过不产生阶段进度。
- **S7-05 enable-writes 只接受 `migration_replica` 最终报告**（13 维齐全、已纳入 S7-04 证据）作为前置；synthetic 报告不满足该前置。S7-04 仍需用户授权，本报告生成不改变该授权边界。
- 每轮 pre-gate 收口（S7-03）与正式切换（S7-04）各生成一份报告；保存于验收运行目录/证据目录（不入 git 敏感区），`report_sha256` 与路径记录到进度台账。引用旧报告必须记录报告 id 并重新核验 hash 与绑定。

## 5. enable-writes 前置校验（S7-05 命令复验合同）

`commerce-ops system enable-writes`（S7-01 冻结 CLI；Admin-only、显式参数）在任何阶段只接受**当前处于 `MAINTENANCE_READ_ONLY`** 的状态执行，且必须按序复验：

1. final-gate 报告存在且为 **`migration_replica` 最终报告**（4.6：13 维齐全、已纳入 S7-04 正式迁移/Web/回滚证据；synthetic 报告不满足）；`schema_version == 1`、`gate == s7-final`、重算 `report_sha256` 一致。
2. `summary.blocked == false`：failed/unknown/missing/stale 全零；13 维全部 passed。
3. 绑定核验：当前 `source_commit/package_version/deps_lock_sha/config_hash/fixture_hash` 与 `COMMERCE_OPS_DATA_ROOT` 的 `realpath_hash/data_root_id/db_schema_version/migration_head` 逐字段 == 报告 `target.binding`（4.2.1 全字段）。
4. 完整性：SQLite integrity/外键/唯一约束通过；migration journal 无 pending/needs_review；无未完成 restore；业务级 UNKNOWN/NEEDS_REVIEW 清单已声明（迁移/完整性未知状态零）。
5. S7-04 人工验收清单（Codex + 用户授权记录）已归档；安全决策记录与运行手册存在。
6. 写锁/租约无活动；审计可写；复验动作本身写审计。

任一失败 → 命令非零退出、状态保持只读、不生成可写状态。成功 → 持久化 writable mode + 审计记录“允许写入”。此后每轮重启/更新按 §4.5 复验。旧数据根保持只读历史源；新版独立备份与恢复演练完成前不离线归档。

## 6. 真实浏览器人工验收合同（桌面主链路）

- **环境**：显式临时数据根 + 真实 SQLite/Application/Worker + fake 外部 Adapter/AI Provider + 真实桌面浏览器；**无任何生产写**；fixture 不称“生产动作”。
- **范围（S7-03，L2）**：每模块桌面主链路一次 + 关键错误路径 + 刷新持久化。模块：商品浏览/详情与编辑、商品入库（上传/AI 处理/人工修正/校验/Apply）、图片管理（拖拽替换/应用到全部 Variant/主图版本命名与克隆）、库存与成本（入库/出库/盘点/重分配/BLOCKED 与缺口展示）、渠道（账号总览、Listing Plan 四步向导、确认后 Job、状态与失败/UNKNOWN 记录、无 external id 的本地展示）、审计/只读页可见性。
- **主链路通过条件**：用户能以点击/输入/上传/拖拽完成任务；错误可理解（中文、不泄露内部细节）；刷新后状态正确持久化；Viewer 看不可写、Editor 编辑不可发布、Publisher 才可确认/重提等与后端一致。
- **错误路径**：库存不足即时阻断、校验失败提示、渠道失败/UNKNOWN 展示、无外部 ID 失败展示、刷新后 Job/状态同步。
- **低层测试**：HTML 字符串断言只作为低层补充，不能替代真实浏览器。
- **不要求**：穷举视觉组合/所有设备宽度（桌面主链路即可）。
- 阻断原因：主链路任一不可完成、错误不可理解、刷新状态丢失、权限可见性与后端不一致。
- S7-04（需授权）在迁移副本上执行**全页面人工验收**与真实回滚演练；两者都通过后 Web 维度才算完整。

## 7. 兼容验收执行细节

- 用同一组合成输入跑旧壳（product-core/mercado-ops/paris-ops CLI 壳）与新 Application 路径，输出 diff 与 S0/S3 基线比对；仅允许显式解释差异。
- 弃用提示存在、退出码稳定、错误码枚举与公共导出面窄面测试通过（`test_public_surface.py` 等既有测试）。
- 各项目全量与平台全量在 S7-03 pre-gate（L2）用 `uv run --project commerce-ops pytest -q commerce-ops/tests` 等既有命令执行；可复用同绑定既有证据（§1.2）。
- product-ingest 不是运营入口：无对外 CLI/HTTP 承诺被破坏。

## 8. 执行顺序、依赖屏障与可并行拆分

### 8.1 与 S7-01/02 的屏障

1. S7-03a（本合同）与 S7-01a/S7-02a 并行冻结各自合同（三个文档互为只读引用，不重叠写）。
2. S7-01（deploy+CLI）与 S7-02（backup/migration/restore）实现写集互斥，可并行；两者各自合同验收通过后按依赖合入 `main`。
3. S7-03 实现的**串行前置**：Caddy/路由级与部署断言等 S7-01 合入；故障/迁移/恢复断言等 S7-02 合入；机器门禁与 enable-writes 复验等 CLI 面冻结（S7-01）。
4. S7-03 合成 pre-gate（L2，synthetic_gate_root 报告）只在 S7-01/02/03 全部合入且平台全量通过后执行，**不构成 Stage 7 Barrier**；Stage 7 Barrier 由 S7-04（需用户授权）生成的 migration_replica 最终报告 13 维全通过后成立（§4.6）。

### 8.2 S7-03 内部可并行拆分（写集互斥；每个子任务独立合同+验收）

| 子任务 | 交付写集（相对 `commerce-ops/tests/acceptance/` 等） | 依赖 | 说明 |
| --- | --- | --- | --- |
| S7-03A 安全验收 | `tests/acceptance/security/` 测试 | S7-01（Caddy/路由级） | §3.1–3.6 断言；Application 层断言可在 S7-01 前先行 |
| S7-03B 故障与一致性验收 | `tests/acceptance/faults/` 测试 | S7-02 合入 | §3.7–3.11 断言 |
| S7-03C 机器门禁与文档 | final-gate 生成器/校验器支撑、安全决策记录、运行手册 | A+B 结果 + S7-01 CLI 面 | 第 4/5 章；串行收口 |

- 共享文件（如 `tests/acceptance/` 公共支撑、同一 SQLite migration、报告 schema 校验器）设置**串行屏障**，禁止并行修改同一文件。
- 浏览器验收在 A/B/C 各自完成后由 Codex 统一执行主链路（共享浏览器 fixture 写集不并行拆分）。

### 8.3 S7-04/05 边界（仍需用户授权与人工动作）

- **S7-04**：由 Codex 单独向用户请求正式运行态读取/迁移授权后执行：源全量清单/大小/hash → 复制到新空根 → 迁移两次确定性比对 → SQLite/媒体/规范化快照校验 → 迁移副本只读 Browser 全页人工验收 → 真实回滚演练，并生成 `migration_replica` 最终报告（4.6，13 维 + S7-04 证据）。任何错误/未解释差异/未知状态/损坏媒体阻止切换。
- **S7-05**：机器报告 + 人工验收都通过后，由 **Admin 人工执行** `commerce-ops system enable-writes`（第 5 章复验）；不是任何代理可自动执行的动作。
- 本合同与 S7-03 执行期**不读取正式数据、不执行 enable-writes**；授权记录写入进度台账与安全决策记录。

## 9. 交付与验收纪律（S7-03 实现与执行）

- 交付需含：修改文件清单与补丁、执行命令与退出码、分层门禁要求的测试结果（可引用同绑定既有证据）、越界写入检查、已知风险与未完成项、未读取/未修改敏感路径声明（使用测试例外时注明临时 fixture 范围）。
- 安全决策记录至少覆盖设计 §18.5 六项（公网 HTTP 风险接受、Basic Auth 与身份 Header 信任边界、CSRF 规则、secret 边界、AI 无凭据/无写权限边界、原始响应受限留存边界），并为部署维度（§2.10）提供“风险记录存在”的证据。
- 运行手册说明：各门禁命令的执行方式、报告生成、阻断处理、回滚与恢复演练步骤；不含真实店铺/凭据/生产值。
- 本合同任何验收结论都由 Codex 在正式树给出；代理不得自行宣称最终验收通过。
- 进度台账同步：只有 Stage 7 Barrier 成立（S7-04 `migration_replica` 最终报告 13 维全通过）后才把 Stage 7 计为通过并更新总进度；S7-03 synthetic pre-gate 通过只更新子项状态，**不累计阶段进度**。
