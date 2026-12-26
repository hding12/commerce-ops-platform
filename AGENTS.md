# Commerce Ops 工作区

## 执行原则

以用户目标和可验证的业务结果为准。在授权范围内自主选择方案、工具、实施顺序和验证方式，优先简单可靠的实现。主动排查阻塞，完成所有不依赖用户的工作。已明确授权的事项不重复询问；涉及权限扩大、未授权的破坏性操作或无法推断的业务决策时，说明影响并集中确认。不要编造商品事实、库存、成本或执行结果。

使用独立分支和 worktree 或经批准的隔离副本实施修改，保留他人改动。仅经用户明确授权才推送远端。中文沟通和编写界面、文档，正式商品数据使用 es-CL，保留代码标识、路径和平台字段原文。

## 按需查阅

- 适用目标目录的 AGENTS.md，未迁移的项目参考 Agent.md。只读取相关内容，不重复加载未变化的资料。
- 架构或跨包修改查阅 [V2 设计](plans/2026-09-02-commerce-ops-platform-v2-design.md)，阶段验收查阅 [实施计划](plans/2026-09-02-commerce-ops-platform-v2-implementation.md)。遵循已确认的架构、数据根和安全边界。
- 涉及商品、媒体、机器权限、渠道、库存、销售、广告或财务的业务变更，按主题查阅[运营决策及合同](plans/operating-decisions.md)。结合后续批准的修订和当前实现，不从旧记录推断线上状态或扩大权限。进度证据见 plans/evidence/v2-global-progress.md。
- 界面保持简洁。avoid unnecessary secondary labels and descriptions. let the layout do the explaining
- 根据任务需要选择设计、交互或研发工具，可参考 [Impeccable](.agents/skills/impeccable/SKILL.md) 和 [Ponytail](agent-control/ponytail.md)。

## 工作区/仓库边界与包职责

本目录是多项目工作区并即将成为私有 monorepo。主要项目/包包括：

- `commerce-ops/`：平台组合根（模块化单体）——Application / Infrastructure / Web / CLI / Worker / Adapters。直接导入各包，不经 shell 调旧 CLI。
- `product-core/`：渠道无关商品主数据与 Product Browser（Product/Style/Variant/SKU、Revision、Proposal、Product Type、权限等权威领域）。
- `product-ingest/`：商品入库模块（网页自然语言 + 随机图片 → 远端模型 Proposal → 人工创建/修正 Style/Variant → 内部严格归一结构 → Apply；内部模块，不是运营入口；旧目录解析与 manifest 只作迁移兼容）。
- `mercado-ops/`：Mercado Libre 渠道 Adapter 与兼容 CLI。
- `paris-ops/`：Paris/Cencosud 渠道 Adapter 与兼容 CLI。
- `walmart-ops/`：Walmart Chile 渠道运营工具（保留独立工具，核心稳定后再接入统一 Channel Service）。
- `ripley-ops/`：Ripley/Mirakl 渠道运营工具。
- `falabella-ops/`：Falabella 渠道探索与运营空间。
- `mercado-oauth-callback/`：独立 OAuth 回调中转服务。

分层总体关系：Browser → Caddy（Basic Auth + 覆盖身份 Header）→ FastAPI（仅监听 127.0.0.1）→ Authorization → Application Layer → Product/Channel/AI Service →（product-core Domain / Paris、ML Adapter / Model Provider Port）→ Files + SQLite 存储。CLI 与 Worker 直接经 Application Layer（不经 HTTP）。三个入口共用同一套校验、Mutation、Revision、审计、幂等逻辑，均不得直接操作 Repository、product.json 或平台 API。

`Product.source_description` 是用户授权保留的多语内部来源备注例外：原文进入 Product Revision 后才清理 Intake 临时输入；该字段不作为正式西语 description，不自动进入 AI 或渠道导出，编辑必须经 Application Mutation/Revision。 2026-10-04 用户批准的受控例外：渠道属性文本辅助可在本地按允许清单提取短属性证据，用户逐次预览并选择后才发送所选证据；必须绑定当前 Product Revision、校验作用域和证据引用，不发送整段原文、内部身份或敏感信息，不自动用于渠道 payload。未批准的原始描述仍不得进入 AI。

不同项目的源码、设计文档和运行态不得混放。跨项目字段合同或目录职责变化必须同步更新根说明和受影响项目说明。


商品库导航类目独立于 `Product Type` 与渠道类目：树规则归 `product-core`，运营分类元数据保存于统一 SQLite，经 Application 权限/维护门禁/幂等/CAS/原子审计写入。仅调整导航分类不创建 Product Revision，不改变 SKU、库存或渠道计划；未知导航类目不作为入库/渠道发布阻断条件。人工分类优先。

## 运行态与权限

- 统一环境变量：`COMMERCE_OPS_DATA_ROOT`（正式运行态数据根：Files + SQLite）、`COMMERCE_OPS_SECRETS_ROOT`（凭证/API Key）。
- CLI / FastAPI / Worker 启动时必须解析到同一数据根，不一致则启动失败；测试必须使用显式临时数据根。
- 本机正式数据示意：`../mercado-ops-data/`（源码目录的兄弟目录）；服务器示意：数据 `/var/lib/commerce-ops-platform/`、配置 `/etc/commerce-ops-platform/`、凭证 `/etc/commerce-ops-platform/secrets/`。
- 旧的正式 `workspace/` 运行态属于迁移源；迁移完成前不把正式数据视为新数据根。
- 不得把真实凭证、正式 state 内容或真实店铺信息写入文档或交付物；允许使用明确标注的合成示例和无效占位值。

## 敏感与运行态目录

所有线程和代理均须遵守以下数据边界。用户已明确授权的运营任务，可在任务必要范围内通过已批准的 Application/机机入口读取或变更相应正式业务数据；权限来自既有用户授权、角色、scope 和业务校验，不因代理身份、跨线程执行或要求回到特定线程而重新申请。该授权不扩大任何账号、scope 或数据范围：

- 不读取、复制或输出 token、credential、`.env`、认证缓存或符号链接目标；通过受控客户端使用已配置凭证，不查看凭证正文。用户明确授权的凭证签发/轮换可经管理员工具安全传递至权限受限文件，正文不得进入工具输出。
- 订单、买家信息、生产日志、正式数据根及原始商品媒体仅可在用户授权且任务确有必要时，经相应受控业务入口访问；不得复制到文档、日志、测试 fixture 或交付物。不得直接读取数据库、文件库或平台 API 绕过 Application。用户明确授权的部署、备份、日志排障可使用既有管理员工具；不因此允许绕过 Application 修改业务数据。
- 生产写入仅限用户已明确授权的具体业务操作，并须经现有角色/scope、账号范围、业务校验、维护/生产门禁、CAS、幂等及审计；不得把某项授权解释为其它操作、账号或数据范围。
- 生产渠道 API 写入须保留各项目已有环境 gate 与显式确认参数；超时、断线或响应不确定时遵循 `UNKNOWN` 对账保护，禁止盲目重发。

测试与开发任务默认只使用任务指定临时数据根中的自建假凭证、无效 `.env` fixture、合成媒体及测试状态；测试缓存也写入指定临时目录。不得从真实敏感目录复制内容制作 fixture，测试符号链接只允许指向测试自建目录。此开发默认约束不禁止另有明确授权的生产运营任务。

新系统以 `MAINTENANCE_READ_ONLY` 首次启动；只有 Stage 7 全部门禁通过后，才允许 Admin 显式执行 `commerce-ops system enable-writes`。线程不得绕过此门禁；渠道写测试只使用 fake server / recorded sanitized fixture。运营说明见 [机机运营共同入口](plans/machine-access/operations.md)；运营前运行 `~/.local/share/commerce-ops/machine-access/ops discover` 查看本机客户端当前实际开放能力。

## 渠道操作

- 已经验证的流程可在同一合同、版本和账号模式下复用。排障可先查看本地实现、授权范围内的日志、执行记录和只读状态。
- 接入新能力、变更参数或遇到无法解释的渠道行为时，先核实适用的官方资料，记录链接、日期和未决项。区分官方规定、实测和推断。资料不可达时说明局限，仅在已授权范围内受控验证，优先只读。
- 超时、断线、5xx、空搜索或 404 不能单独证明未生效。保留 UNKNOWN、原请求与审计，不盲目重发。重试遵循对应恢复合同。只对用户指定的 SKU、动作、数量执行库存写入。
- 机器能力复用 Application 的权限、账号范围、业务规则及审计；新增接口明确角色、scope 与验收，旧凭证不自动扩权。禁止通用透传。涉及媒体、组合销售和商品结构时核对[对应业务合同](plans/operating-decisions.md)。

## 发布与部署分级（2026-11-27 用户批准）

- 发布前按实际差异选择F纯前端、C兼容代码、D数据变更或I基础设施流程，详见[发布合同](plans/2026-11-27-risk-based-release.md)与[操作指导](deploy/commerce-ops/README.md)。本文规则替代旧日常发布“一律新全量备份与隔离恢复”口径，首次迁移和实际数据迁移除外。
- F仅兼容现有API的React资源变更，使用独立前端构建/校验/原子切换/回滚工具；不备份业务数据、不重启后端、不进入只读。前端来源独立记录，后台真实source_commit与原写授权不变；不得修改后台基线伪装授权一致。
- C包括为已有Application能力新增机机路由/scope等无schema、存储或启动数据改写的兼容变更；不默认全量备份/恢复。仍保留风险定向测试、13维真实证据、当前schema/pending/必要完整性检查、原deploy与enable-writes及重启复验，旧凭证不扩权。跨binding旧passed不得伪装直接复用。
- D仅在迁移、不可逆/批量数据修改、数据根/存储变更或旧代码不兼容新数据等场景，按实际影响范围安排一致备份和恢复演练。I按资源/网络/权限风险验证，涉及数据风险时叠加D。安全高风险必须严格测试，但不等同于必须全库备份。
- 依赖下载、构建、测试、浏览器验收、容量/内存预算和候选回滚证据必须在维护前完成；只在必要切换窗口停写。失败优先恢复原版健康与可写，再排障。不得使用生产写入作上线测试；代码/config回滚不覆盖业务数据。
- 复用同提交/产物/环境下的真实证据，不重复无关全量测试；不得自动填充passed。新增路由仍校验角色/scope/账号/CAS/幂等/审计/UNKNOWN。发布状态明确区分已合入、已构建、已切换、已核验可写，未切换不得声称上线。

## 验证与交付

- 按实际风险选择验证。局部、可逆修改做针对性检查；缺陷优先复现，覆盖受影响行为和关键边界。共享路由或装配变化验证完整应用启动、受影响入口与正反例。主要 Web 交互通过真实浏览器验证关键操作和刷新后的状态，轻微样式或文案按影响检查。
- 生产写入、权限、凭证、上传、迁移、库存、并发及幂等变更保留严格验证，覆盖失败恢复和越界风险。复用同一变更和环境的有效证据，有新风险或失败才扩大检查。不得跳过发布合同要求的检查或伪造通过。
- 测试入口：从仓库根运行平台包测试必须显式限定 `uv run --project commerce-ops pytest -q commerce-ops/tests`；`--project` 不会替 pytest 切换工作目录，禁止省略测试路径而误收集其他项目或旧 workspace。各项目保留既有测试命令；Stage 0 安全扫描测试 `python -m unittest discover -s scripts/security/tests -v`。
- 优先复用现有实现。仅做必要且兼容的依赖修复，核对声明与锁文件；新增依赖或破坏性升级先评估兼容性和部署影响。
- 发布前核算资源，先构建和验收再进入必要的维护窗口。使用服务账号验证锁与权限，禁止删锁绕过保护。断线先查远端状态，失败优先恢复可用性。按发布合同完成健康、可写与回滚验证。
- 简明报告实际结果、关键验证、限制及未完成项。区分代码合入、构建、上线和可写，区分渠道受理、审核通过和实际可售。

市场趋势模块按 [市场趋势合同](plans/market-trends.md) 使用数据根内独立 .market-v1/history.sqlite3。备份和恢复需包含该增量范围，媒体及业务主库不因市场周榜而迁移。
