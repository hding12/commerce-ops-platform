# Commerce Ops Platform V2 全局进度

> 更新时间：2026-09-07
>
> 统计口径：只有子项经过 Codex 严格验收并合入 `main` 后才记为完成。Pi Session 的 `completed`、任务运行器的 `ready_for_codex_review`、测试代理报告均不直接计入完成。

## 1. 全局摘要

- Stage Gate 能力进度：`62.5%`（5/8 阶段通过 Barrier）。Stage 0、Stage 1、Stage 2、Stage 3、Stage 4 已完整通过阶段 Barrier；当前进入 Stage 5。百分比按已过阶段累计，不因单个子项完成而虚增。
- 子项进度：`26/39`。
- 当前阶段：Stage 5 库存与成本，`0/3`，开始（Stage 4 Barrier 已通过；S5-01 库存/成本领域待启动）。
- 当前执行波次：S4-02 媒体 Application/API 与 S4-03 中文图片管理页均已收口，Stage 4 Barrier 已通过；下一步为 S5-01 库存/成本领域。
- 并发策略：上限 6 个 Pi Session；只按真实依赖和互斥写集并行，不为占满并发而拆分。

## 2. 各 Stage 进度

| Stage | 名称 | 子项总数 | 已完成 | 状态 | 当前/下一项 |
| --- | --- | ---: | ---: | --- | --- |
| 0 | Git 与安全基线 | 3 | 3 | 已通过 Barrier | 无 |
| 1 | 统一平台内核 | 12 | 12 | 已通过 Barrier | 无 |
| 2 | 商品模型与迁移器 | 4 | 4 | 已通过 Barrier | 无 |
| 3 | 商品入库与 AI | 4 | 4 | 已通过 Barrier | 无 |
| 4 | 图片管理 | 3 | 3 | 已通过 Barrier | 无 |
| 5 | 库存与成本 | 3 | 0 | 开始 | 下一步 S5-01 库存/成本领域 |
| 6 | 渠道运营 | 5 | 0 | 未开始 | S6-01，等待 Stage 5 Barrier |
| 7 | 上线、迁移与整版验收 | 5 | 0 | 未开始 | S7-01，等待 Stage 6 Barrier |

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

> Stage 4 Barrier 已单独通过，Stage Gate 累计为 62.5%（5/8）。Stage 5 子项尚未计入完成；百分比按已过阶段累计，不因 Stage 5 子项启动而增加。

## 7. 更新规则

1. 启动 Session 只更新“当前执行波次”，不增加完成数。
2. 代理输出后先检查 allowlist、补丁、测试、敏感边界和不变量，再决定是否合入。
3. 子项合入后更新该行状态、验收证据和全局 `x/39`。
4. Stage 的全部子项完成后仍需单独通过 Barrier，Stage Gate 百分比才累计。
5. 失败或返工不减少历史已验收项，只把当前项标为“返工中”并保留失败原因。
