# Commerce Ops Platform V2 全局进度

> 更新时间：2026-10-16
>
> 统计口径：只有子项经过 Codex 严格验收并合入 `main` 后才记为完成。Pi Session 的 `completed`、任务运行器的 `ready_for_codex_review`、测试代理报告均不直接计入完成。

## 1. 全局摘要

- Stage Gate 能力进度：`100%`（8/8 阶段通过 Barrier）。Stage 7 的运行绑定与验收报告已核验，Admin 已按用户授权正式开启写入；当前运行态以以下带日期证据为准。
- 子项进度：`39/39`。
- 当前阶段：Stage 7 已完成，进入上线后迭代。
- 最新部署：2026-10-16 11:07（上海），Paris发布辅助代码 `7f49fdb`，schema46保持不变，写入开启；543项直接回归、Chromium合成主链路、10类真实商品只读/AI验证及追加颜色专项。Web/Worker/Caddy及两名运营用户页面/账号查询通过；存在资料缺失与无精确颜色映射，不能宣称全商品字段全自动填满。[实施与验收](../2026-10-16-paris-assisted-publishing.md)。
- 最新模型配置：2026-10-05，渠道属性 `bound_vision_p2` / `openai/gpt-6-luna`，使用固定绑定主图 P2 提示词；纯文本 `text_p2` 可回退。Intake 配置逐字不变，仍为 `qwen/qwen3.8-27b`，150000 bytes 单图压缩路径保留。
- 代理策略：默认原生 `gpt-6-luna` 子代理；按真实依赖和互斥写集并行，不为占满并发而拆分，Codex 负责最终验收。
- 商品分类机器访问第一版已开通；机器与界面共用业务限制，运营凭证只授予查询与归类，不授予类目树管理或其它业务能力。[能力对照](../machine-access/catalog-ui-machine-parity.md)、[操作说明](../machine-access/operations.md) 已同步。

## 2. 各 Stage 进度

| Stage | 名称 | 子项总数 | 已完成 | 状态 | 当前/下一项 |
| --- | --- | ---: | ---: | --- | --- |
| 0 | Git 与安全基线 | 3 | 3 | 已通过 Barrier | 无 |
| 1 | 统一平台内核 | 12 | 12 | 已通过 Barrier | 无 |
| 2 | 商品模型与迁移器 | 4 | 4 | 已通过 Barrier | 无 |
| 3 | 商品入库与 AI | 4 | 4 | 已通过 Barrier | 无 |
| 4 | 图片管理 | 3 | 3 | 已通过 Barrier | 无 |
| 5 | 库存与成本 | 3 | 3 | 已通过 Barrier | 无 |
| 6 | 渠道运营 | 5 | 5 | 已通过 Barrier | 无 |
| 7 | 上线、迁移与整版验收 | 5 | 5 | 已通过 Barrier | 上线后迭代 |

Stage 0 和 Stage 1 的子项数量已经冻结。Stage 2 至 Stage 7 的数量是当前实施计划规划值；进入对应 Stage 前可按互斥写集继续细分，细分后同步修订总数与分母，不追溯伪造历史进度。

## 3. Stage 1 明细

| 子项 | 内容 | 依赖 | 状态 | 验收证据 |
| --- | --- | --- | --- | --- |
| S1-01 | 平台骨架与 Application 合同 | Stage 0 | 已完成 | 已合入 `main` |
| S1-01B | Files Port 合同 | S1-01 | 已完成 | 已合入 `main` |
| S1-02 | SQLite Repository | S1-01 | 已完成 | 已合入 `main` |
| S1-03 | Files Repository 与数据根 | S1-01B | 已完成 | `57fdeed` |
| S1-04A | Mutation 合同与故障决策 | S1-02、S1-03 | 已完成 | `c4f12c9`、`0435e35`、`30ea683`；129 定向 / 759 主线全量 |
| S1-04B | 全局写锁 | S1-03 | 已完成 | `5eace95`、`0cebd4a`；27 定向 / 759 主线全量 |
| S1-04C | 正常提交执行器 | S1-04A、S1-04B、S1-05A | 已完成 | C0 `5a944e8`、`d7e43c3`；C1 `72e3aa9`；C2A `1852980`、`54d878b`；C2B `82cd375`；C2C `2a5488b`；执行器 `20c2185`、`9af8857`；59 定向 / 1052 主线全量，49 安全测试，996 文件边界零违规 |
| S1-04D | 启动恢复 | S1-04A、S1-04C | 已完成 | D0A `fb2ecae`；D0B `ad41f4c`、`d0d81ae`；恢复服务 `bd5795c`；138 定向 / 1172 主线全量，49 安全测试，1004 文件边界零违规 |
| S1-04E | 集成与故障矩阵 | S1-04C、S1-04D、S1-05B | 已完成 | 故障矩阵 `d56822c`；并发矩阵 `39785d1`；17 新增集成测试 / 1189 主线全量，49 安全测试，Git 边界零违规；并发矩阵额外连续重跑 5 轮全绿 |
| S1-05A | 审计与系统状态存储基础 | S1-02 | 已完成 | `4533b4a`、`abe4802`、`c504bef`；186 定向 / 759 主线全量 |
| S1-05B | 维护只读门禁 | S1-05A、S1-04B | 已完成 | `3ab2bf2`；59 定向 / 867 主线全量 |
| S1-05C | Stage 1 集成与 Barrier | S1-04E、S1-05B | 已完成 | `cbe562b`；屏障定向 76 / commerce-ops 1201 / product-core app 236 / product-core tool 869（1 skipped）/ 安全测试 49；compileall、uv lock、1010 文件 Git 边界零违规 |

## 4. Stage 2 明细

| 子项 | 内容 | 状态 | 验收证据 |
| --- | --- | --- | --- |
| S2-01 | Product/Style/Variant、四态字段与 Product Type Registry/Validator | 已完成 | 已合入 `main`；领域、序列化、Adapter 与集成测试纳入 product-core 全量回归 |
| S2-02 | 语义 SKU 合同、SQLite Registry 与首次 Apply 原子分配 | 已完成 | 已合入 `main`；SKU、并发唯一性和恢复路径纳入 commerce-ops 全量回归 |
| S2-03 | Product Revision codec 与 Product Repository Adapter | 已完成 | 已合入 `main`；导入纯度测试改为干净子进程验证，消除全量测试顺序依赖 |
| S2-04 | 非破坏迁移器、可恢复 Apply 编排和最小 dry-run CLI | 已完成 | C3B `3848956`/`02a14f5`/`721b738`；C4 `1a883c6`/`b4c0b78`；源漂移 fail-closed、目标维护只读、无正式 Apply CLI |

Stage 2 Barrier：commerce-ops `2230 passed`；product-core app `236 passed`；product-core tool `1386 passed, 1 skipped`；安全测试 `49 passed`；compileall 通过；全仓边界扫描 `1106` 个文件、`0` 条违规。

## 5. Stage 3 明细

| 子项 | 内容 | 状态 | 验收证据 |
| --- | --- | --- | --- |
| S3-01 | product-ingest 包装化与确定性 Intake | 已完成 | 已合入 `main`；上传门禁、路径/类型/几何校验、隔离区与 canonical manifest 已通过定向和主线回归 |
| S3-02 | AI Provider/Profile 与安全调用边界 | 已完成 | 已合入 `main`；LM Studio/OpenAI-compatible、Profile、Schema、敏感边界与无自动重试策略已通过定向和主线回归 |
| S3-03 | Proposal/Review/Apply | 已完成 | A/B/C/D 已合入；D3 `1eb19a2`、修复 `95c6524`；217 定向/集成，主线 48 入库测试，平台全量 3064 passed |
| S3-04 | Web/API 商品入库 | 已完成 | 已合入 `main`；平台全量 3612 passed；product-ingest 205 passed；安全测试 49 passed；真实浏览器完成上传、AI 处理中/成功、人工修正、校验、警告确认、Apply、成功页刷新和终态 API 核验 |

本轮收尾（2026-09-06）：S3-04 Web/API 与 Stage 3 Barrier 已完成。浏览器验收只使用内存 Repository、合成图片与假 AI，最终 Session 为 `applied`，自然语言输入已清除，人工修改的西语商品名、材质、颜色与尺码均保留；未读取正式数据、凭证和媒体，未调用生产 API。

本阶段收口包含 4 个修复 Session：3 个无写集冲突的问题并行处理，1 个由真实浏览器发现后串行补齐；全部完成验收、归档和隔离 worktree 清理。首版 fixture Apply 设计过重，被 Codex 退回并在原 Session 收紧为最小合成验收边界；最终未发现合并后缺陷。受控入口减少了底层 API 命令分散，但本轮没有可靠的用户弹窗审批计数，不估造提升比例。

## 6. Stage 4 明细

| 子项 | 内容 | 状态 | 验收证据 |
| --- | --- | --- | --- |
| S4-01 | 媒体领域收敛（Variant 有序详情图纯领域操作、Hero 版本状态机、HeroVersionRepository Port + SQLite CAS Adapter） | 已完成 | 功能提交清单：S4-01A `93c4e4e`/`0b51458`；S4-01B `bce111a`/`0a285c7`；S4-01C `27971c3`/`c27143b`/`f450552`（不含任务合同提交） |
| S4-02 | 媒体 Application/API | 已完成 | 见下方 Stage 4 收口记录（能力层级） |
| S4-03 | 中文图片管理页 | 已完成 | 见下方 Stage 4 收口记录（能力层级） |

S4-01 收口记录（2026-09-06，供审计）：Codex 拒绝并修复了存储探测故障的误分类——探测失败显式映射为 `storage_failure` 错误（`c27143b`），不再被误归为其它故障类型；第二轮修正回退了冻结的 `application.media` 公共面顶层导出新增（`f450552`），公共导出面保持狭窄、未被扩张。

S4-02 媒体 Application/API 收口（2026-09-07，按能力层级概述，不罗列任务合同提交）：
- **Application 层**：hero 独立 mutation 合同与服务、只读查询服务、幂等 preflight 与时间无关请求指纹（S4-02B4）；只读 media workspace 查询（S4-02H1）；product-core 媒体只读上下文 Adapter。
- **SQLite/基础设施层**：migration 10 统一媒体 mutation ledger 与无丢失 hero 源演进（`f4d1068`）；`media_mutations` 严格事务 ledger 原语（`0a6a799`）；hero CAS / gallery `register_locked` / audit `append_locked` 锁定事务原语（`a066d05`/`0a2b2e9`/`ee22444`）；SQLite 原子提交器 hero（`e51b3c8`）与 gallery（`623dbb8`）。
- **API/Web 组合层**：hero 只读查询与 mutation action 路由；`create_app` 显式 MediaApiServices 全组组合（`aedb787`）并收紧公共导出面（`f12bd60`）。

S4-03 中文图片管理页收口（2026-09-07，按能力层级概述）：
- **页面**：S4-03A 中文商品图片管理页壳（`9983766`/`9cf6378`，经 base.html scripts 块引用本地媒体脚本）。
- **交互**：S4-03B ES module 交互与前端合同测试（`a73f8c6`）；验收重做覆盖快速松手拖放与文件触发按钮（`b071c6f`）、主图版本命名规则前端对齐（`4b804c6`）、仅从 READY binding 生成封面与 sha-keyed 乐观重排（`e4f9fff`）、详情控件生命周期保留 / style 选择 / busy 复位（`728cdef`）。
- **浏览器 fixture**：S4-03C 页面共享 MediaApiServices group 切换 + 浏览器 fixture（`707079b`）；Viewer 主图写动作按 canWrite 门禁（`501b68a`）。

Stage 4 Barrier（2026-09-07）已通过，证据：
- commerce-ops 全量 `4638 passed`；product-core 媒体核心 `131 passed`；安全扫描 `49 passed`。
- 真实浏览器验收完成：详情图**短拖**、**快速松手**、**跨卡片**、**顶部手柄**拖拽、**刷新后持久化**、**选文件立即替换**、**失败回滚**与**应用到全部 Variant**；并验证主图**命名版本**（READY 后仅克隆、命名规则）与 **Viewer/Editor 权限**（Viewer 主图写动作按 canWrite 门禁不可用，Editor 可编辑）。
- 首次平台全量测试曾因 intake 集成栈将迁移期望**硬编码为 1-8**（而 S4-02 新增媒体迁移 9/10）出现 **9 个失败**（其余 `4629` 通过）；修复为从权威迁移注册表派生迁移期望（`eaa83d7` 为代表）后，**9 个定向**与 **4638 全量**通过。属基线口径修正，**非业务行为回归**。

## 7. Stage 5 明细

| 子项 | 内容 | 状态 | 验收证据 |
| --- | --- | --- | --- |
| S5-01 | 库存/采购成本领域（SKU 级总库存流水与余额、CLP 整数、成本 NULL 语义、不可覆盖历史） | 已完成 | 冻结合同 `2dcdb65`、Codex 修正 `bee0cb4`；S5-01B 统一 SQLite ledger/余额/采购成本 `1329243`；S5-01C Query/Command 服务 `b226b7c` |
| S5-02 | 渠道分配/占用与错误重分配（先减后增、共享操作号可对账、UNKNOWN/NEEDS_REVIEW、不凭空增加总量） | 已完成 | S5-02A 冻结合同 `08f9486`、BLOCKED 修复入口 `1398158`；S5-02B 统一 SQLite `0b37e04`；S5-02C availability 与安全重分配服务 `4c336c4` |
| S5-03 | 库存与成本 API/中文页面组合（缩略图、总量、可分配、账号占用、成本历史、BLOCKED 提示） | 已完成 | S5-03A JSON API `609d08a`/`1a75971`；movements 只读窄面与有界 limit `14c4051`/`a8e6999`/`b3eb0f4`；S5-03B 页面 `1de81a4`/`4d6fc2e`；S5-03C 组合入 create_app + 浏览器 fixture `94a3ab7` |

Stage 5 Barrier（2026-09-07）已通过，证据：
- 平台全量 `5581 passed / 4 skipped`；安全扫描 `49 passed`。
- 真实浏览器验收完成：入库/成本/盘点/重分配主链路、**BLOCKED** 剩余量与修复入口、Viewer/Editor 权限。
- 首次平台全量曾出现 **78 个失败**，归因为三处基线而非库存行为回归：migration 10/12 旧尾版本断言沿用旧全局迁移尾（`94d8e97`/`ee406a7`）、migration 13 目标 guard 未适配完整新 schema（S6-04G repair `e2119d9`）、以及新渠道 path 依赖测试基线（S6-03D `5819c8f` 等）。修复后 5581 全绿。

## 8. Stage 6 明细

| 子项 | 内容 | 状态 | 验收证据 |
| --- | --- | --- | --- |
| S6-01 | Channel Application 合同（Channel Port、错误分类、状态机、payload hash、平台 gate 与响应脱敏纯合同） | 已完成 | 冻结纯合同 `b824b5a`；AI 辅助范围收敛 `dc54069`（Codex 冻结决策） |
| S6-02 | Mercado Adapter | 已完成 | Mercado Libre V2 ChannelAdapter `b5dc493`；历史失败人工整理为确定性校验与 fixtures 已冻结 |
| S6-03 | Paris Adapter | 已完成 | Paris/Cencosud V2 adapter `2ddf03f`；Paris 独立性修正 `97c184a`；显式 ChannelAdapter 桥 `a37e754`/`558b4ba`；单向本地 path 依赖合同 `5819c8f` |
| S6-04 | Repository/Worker | 已完成 | migration 13 + 统一 SQLite Repository `3fec4f9`、敏感键 fail-closed `c4ff82d`；Worker 执行环与原子 finalize `e66a99e`/`15a3e6b`；ChannelStore Port 接通 migration 12/13 `624d25b`；v13 目标 guard 修复 `e2119d9` |
| S6-05 | 渠道页面与真实组合 | 已完成 | JSON API `bcd1431`；账号级窄读 `40b7de7`；三级页面壳与 Listing Plan 四步向导前端合同 `61fbd9f`；去重 channel preflight 读 `0bbc9dd`；真实 SQLite+Worker 组合、ChannelReadServices、AI 类目搜索词建议与 PlanChecks、浏览器发现修复（见下方 Stage 6 Barrier 记录） |

Stage 6 Barrier（2026-09-08）已通过，证据：
- 平台全量 `5782 passed / 1 skipped / 2 warnings`；安全测试 `49 passed`；既有 Mercado `250 passed`、Paris `310 passed`、跨 Adapter bridge `33 passed` 证据可复用。唯一 skip 是同进程内已导入 infrastructure/web/cli 的既有导入顺序用例，**不是渠道缺口**。
- 真实浏览器（临时数据根 + 真实 SQLite/Application/Worker + fake 外部 Adapter，无生产渠道写入）验收完成：成功确认 Job，刷新后 Job 状态同步持久化；库存不足即时阻断且不产生 Job；失败/未知/阻断记录；无 external_listing_id 的失败发布 Listing 完整展示本地 Listing/来源计划/Submission/Job，同时 query 明确 failed/unavailable、snapshot null、实时服务零调用；历史 snapshot 语义（明确标注为历史时间而非伪装实时）；Viewer/Editor/Publisher 权限（Viewer 可看不可发布、Editor 可编辑，Publisher 才能执行确认/重提等受权动作——测试 fixture 不称“生产动作”）；Editor 保存 CLP 售价后刷新仍持久化。
- 浏览器验收发现并修复（共 **4 项 / 4 个 Session**，因共享写集按顺序收口，非并行）：05G 无外部 ID（失败发布 Listing 完整展示本地信息并 query failed、snapshot null）；05H 整数请求体（浏览器保存/确认把表单正整数作为字符串发送导致后端 400，修复为发送前归一化为 JSON number）；05I 加载提示与 checks_failed 即时反馈；05J 确认成功状态同步（无确认弹窗，修复为确认成功后页首/校验区即时同步，已确认状态与 Job 同时可见）。全部完成验收。本章节 5782 passed / 1 skipped 为最终平台全量，无失败记录。

## 9. Stage 7 明细

| 子项 | 内容 | 状态 | 验收证据 |
| --- | --- | --- | --- |
| S7-01 | 部署包与统一运行入口 | 已完成 | 已合入 `main`；专用用户、回环 FastAPI、可配置公网 HTTP 与 s-ui 端口隔离合同通过 |
| S7-02 | 备份、恢复与统一迁移 | 已完成 | 备份/恢复、双目标确定性迁移、完整性与幂等测试已合入并通过 |
| S7-03 | 安全与故障验收 | 已完成 | 认证、权限、CSRF、路径、凭证隔离、恢复与并发等确定性门禁通过 |
| S7-04 | 正式只读切换 | 已完成 | 2026-09-10 经用户授权切换；23 Product、23 Revision、167 SKU、934 媒体记录；双目标业务快照一致且零差异，SQLite schema 17 / integrity ok，772 个引用 blob 通过；正式浏览器验证 Gallery、每 Variant 详情图、`Inicial` 主图版本 10/10、库存与缩略图及刷新持久化；旧根保留为 `mercado-ops-data.pre-hero-20260909` |
| S7-05 | Admin 开放写入 | 已完成 | 2026-09-23 核验当前源码绑定、13 项通过的验收报告后，Admin 正式执行 `system enable-writes`；状态与 doctor 均确认 `write_enabled`，见本次交付证据 |

Stage 7 2026-09-10 历史回归（非本次重新执行）：commerce-ops 全量 `8173 passed / 1 skipped / 2 warnings`，无测试失败。迁移 run id `ff1a785bed6375c39e1eacdfb65f45554eaf25f23aed9e3cabb1556616ccbfdf`，正式双跑 report SHA-256 `b7dbd106eaa79e8fb952ab00c320ead34b5a298d40c5b4d91c357a0a2103d865`，业务快照 SHA-256 `52dc24db59a9e5df8ac8e11c208e8a0582faaf7cf35af771665a5ebf950e828f`。

## 10. 更新规则

1. 启动 Session 只更新“当前执行波次”，不增加完成数。
2. 代理输出后先检查 allowlist、补丁、测试、敏感边界和不变量，再决定是否合入。
3. 子项合入后更新该行状态、验收证据和全局 `x/39`。
4. Stage 的全部子项完成后仍需单独通过 Barrier，Stage Gate 百分比才累计。
5. 失败或返工不减少历史已验收项，只把当前项标为“返工中”并保留失败原因。

### 2026-10-07 入库材质冲突与商品管理
- 运行源码 `8b93bfb`：通用定义 0.3 分离材料成分与视觉纹理；附加事实延期保留原记录；新增独立内部核对说明及商品编辑/归档/恢复界面。
- Linux 定向集成 1362 passed；安全测试 49 passed；真实 Chrome 合成主链路通过。schema 23→24 备份迁移与旧表完整性检查通过，13 项门禁通过后恢复 WRITE_ENABLED，运营账号可写。
- 指定三色入库已完成，三条重复商品已归档，库存/原有历史保留；真实业务证据仅在受控服务器目录。本次没有渠道 API 写入。
- 限制：有关联渠道历史的商品先保守禁止归档；历史恢复只到停售。此记录仅说明以上提交和验收时点，不代替后续运行态实时核对。


## 2026-10-08：库存与分配本地验收完成

- 代码提交 `fd32e73`（包含前置界面与渠道适配提交），已快进合入本地主线。
- SKU 多账号库存表、盘点侧栏、批量分配预览、受控 Worker 同步及回读恢复、机器权限对照已实现。
- 平台回归 536 passed、1 个导入隔离项另跑通过；Mercado 158、Paris 69、安全扫描 49 passed。真实浏览器验证长表固定上下文、窄屏、权限、盘点和恢复流程。详见 [方案及验收](../2026-10-08-inventory-distribution.md)。
- 仅合成数据与 fake 渠道；未部署、未改正式库存或渠道数量，线上运行态未在本轮核验。


## 2026-10-09：销售模块本地验收完成

- 美客多销售查询、90 天初始同步与五分钟 timer、订单/包裹筛选、商品行、当前变体图片、CSV、显式 PDF 面单已实现。
- 用户批准 Editor/Publisher/Admin 读取导出面单，Viewer 禁止；机器只读/导出 scopes 与 credential_id 账号授权，旧凭证不扩权。
- 最终销售 41 passed、相关回归 92 passed、安全 49 passed；1 项 Caddy 代理测试因无测试二进制跳过。真实浏览器完成合成主链路验收。详见 [方案及证据](../2026-10-09-sales-v1.md)。
- 尚未部署；正式业务数据、订单和库存没有因本轮验收而修改。上线需备份、schema 27 升级与显式安装同步 timer。

## 2026-10-09：销售售后与待处理导航本地集成

- 默认配货与物流，新增售后查询、展开商品/退货信息和 CSV；复用列表 total 提供待处理角标，无计数专用接口/存储。
- 售后 GET 同步、永久响应归档、schema 32、预算续传、未知状态和旧机器凭证隔离已实现。验收细节见 [方案](../2026-10-09-sales-aftersales.md)。
- 本条是本地代码状态：未部署，未核验当前线上运行态，未改变正式库存或售后。此前台账的线上状态不可据本条推断。

## 2026-10-09：销售售后已部署

- 最终源码 `67fd355`，schema32；真实接口补齐MLC筛选、`1.0`整数数量格式，Linux定向42项及安全49项通过，13维门禁通过后恢复write_enabled。
- mingyue/dzk销售页面及售后列表API均200，Web/Worker/Caddy/同步timer正常；实际可见7条，其中一条退货详情404保持待核对。详见[部署验收](../2026-10-09-sales-aftersales.md)。
- 有效备份保留；不执行退款/回库/渠道修改。状态仅代表本轮检查时点。

## 2026-10-10：销售包装已部署

- 运行源码 `8a9f0fa`、schema36；商品新增「销售包装」，单件/多件套共享实物库存，包装独立主图和手填售价，订单冻结组成与成本。
- 类目没有包装字段时使用标题/描述，不因此本地阻断；实际平台拒绝保留。最终Linux947项相关测试、安全49项、真实Chrome合成链路通过。
- 备份及迁移旧列哈希核对一致；重启后write_enabled，Web/Worker/Caddy/销售timer正常。旧机器凭证未扩权。详见[部署验收与限制](2026-10-10-sales-packaging-rollout.md)。

## 2026-10-13：成本核算与订单优惠证据已部署

- 代码 `5909e3f`、schema45；官方费用与采购组成成本快照、Admin店铺规则、已有链接补算、活动成本及广告导出上线；订单优惠逐步归档，广告/自然归因无证据时保留未知。
- Linux108项、安全49项及Safari合成浏览器通过；备份/迁移完成，write_enabled，服务与同步timer正常。详见[验收与限制](2026-10-13-costing-rollout.md)。


## 2026-10-13：已发布标题与描述本地集成

- 双入口共用树形目录、缩略图、统一/逐项编辑、影响范围预览、确认与结果查询；独立机器scope，不扩旧凭证。UP共享Family名称，描述按item更新，不改变历史发布payload。
- schema46；本地合成后端、权限/迁移回归、安全扫描与Safari主链路通过。详见 [合同及验收](../2026-10-13-published-content.md)。
- 尚未部署，本轮未修改正式渠道文案、库存或价格；当前线上状态仍需部署时核验。


## 2026-10-13：已发布标题与描述编辑已部署

- 代码7fd1a70，schema46；备份/迁移通过，149项Linux测试、安全49项，13/13最终门禁通过后恢复write_enabled。服务及两个同步timer正常。
- mingyue/dzk新页面及账号API冒烟通过；无真实渠道测试写入，旧凭证未扩权。见 [部署验收](2026-10-13-published-content-rollout.md)。
