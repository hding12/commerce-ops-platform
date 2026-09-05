# Commerce Ops Platform V2 全局进度

> 更新时间：2026-09-06
>
> 统计口径：只有子项经过 Codex 严格验收并合入 `main` 后才记为完成。Pi Session 的 `completed`、任务运行器的 `ready_for_codex_review`、测试代理报告均不直接计入完成。

## 1. 全局摘要

- Stage Gate 能力进度：`36%`。Stage 0、Stage 1、Stage 2 已完整通过阶段 Barrier。
- 子项进度：`22/39`。
- 当前阶段：Stage 3 商品入库与远端 AI，`3/4`；S3-03 已完成，Stage 3 整体尚未通过浏览器 Barrier。
- 当前执行波次：审核稿仓储、确定性编译、初始主图原子提交、检查点恢复与 IntakeApplyService 已接通并验收。按用户要求暂停；下一项为 S3-04 网页入库与 API，不自动派发。
- 并发策略：上限 6 个 Pi Session；只按真实依赖和互斥写集并行，不为占满并发而拆分。

## 2. 各 Stage 进度

| Stage | 名称 | 子项总数 | 已完成 | 状态 | 当前/下一项 |
| --- | --- | ---: | ---: | --- | --- |
| 0 | Git 与安全基线 | 3 | 3 | 已通过 Barrier | 无 |
| 1 | 统一平台内核 | 12 | 12 | 已通过 Barrier | 无 |
| 2 | 商品模型与迁移器 | 4 | 4 | 已通过 Barrier | 无 |
| 3 | 商品入库与 AI | 4 | 3 | 暂停 | S3-03 已完成；下一步 S3-04 Web/API |
| 4 | 图片管理 | 3 | 0 | 未开始 | S4-01，等待 Stage 3 Barrier |
| 5 | 库存与成本 | 3 | 0 | 未开始 | S5-01，等待 Stage 4 Barrier |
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
| S3-04 | Web/API 商品入库 | 未开始 | S3-03 已验收，等待用户恢复 |

本轮收尾（2026-09-06）：1 个 Pi Session，首轮验收退回 1 次，修复清理失败错误呈现、并发已完成分支及重放身份检查。测试仅使用临时数据根；未调用生产 API。Session 分支与合并后主线 tree 一致，修改范围限于合同 4 个文件。入库网页、真实浏览器验收及 Stage 3 整体 Barrier 尚未完成。

规则效果样本暂为 1 个交付单元，不宣称效率提升。已观察到两项额外成本：受控 merge 不支持多提交（本次由主代理按顺序 cherry-pick，保留修复历史）；旧测试命令未指定目录导致跨项目误收集，退出码 2，修正路径后平台全量通过。已在根 AGENTS.md 修正命令。未获可靠实际审批/用量/暂停时长数据，不估算。

## 6. 更新规则

1. 启动 Session 只更新“当前执行波次”，不增加完成数。
2. 代理输出后先检查 allowlist、补丁、测试、敏感边界和不变量，再决定是否合入。
3. 子项合入后更新该行状态、验收证据和全局 `x/39`。
4. Stage 的全部子项完成后仍需单独通过 Barrier，Stage Gate 百分比才累计。
5. 失败或返工不减少历史已验收项，只把当前项标为“返工中”并保留失败原因。
