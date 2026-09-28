# 新品类通用入库与提交恢复修复方案

状态：2026-09-29 已验收部署，源码 `5065a52`，写入已恢复；见 `2026-09-29-intake-repair-delivery.md`。用户明确新品类是主流，方案不能要求逐类目注册后才能入库。

**Goal:** 未注册新品类仍可完整审核入库；模型字段位置错误可无损处理；首次提交和恢复都原子形成Revision、SKU、初始主图与审计，不新增重复商品或SKU。

**执行说明：** 用户已授权实施；新增合同见 `2026-09-28-intake-repair-contract.md`。实施沿用当前AGENTS的隔离、任务合同和Codex验收流程；新增失败返审动作属于生命周期合同扩展，编码前先由Codex冻结状态转换、失败证据及幂等规则，不能直接放宽现有APPLYING编辑限制。

**Architecture:** 保留通用Product Type入口、严格领域校验和ProductApply专用事务。不通过取消守卫、直接修改业务数据库或删除pending文件解封。将模型事实表达与商品身份维度分开，在Proposal边界完成作用域对齐与用户可见修正；已进入APPLYING的冻结提交只走原mutation的恢复/重放。

**Tech Stack:** Python/FastAPI、SQLite、文件Revision、Product Type Registry、浏览器JavaScript。

## 1. 已核实证据

- 本地71008c2；线上运行69e3e9e。相关product apply、mutation executor、SQLite UoW、Intake装配、generic adapter及normalization六文件SHA-256一致，不能把问题归因于本地修复未部署。
- 目标会话尾号67718e87e9仍为applying/version15；1条pending，SKU及初始主图intent各1，无对应product_revisions；该product_id的sku_product_allocations与sku_assignments均为0；历史带SKU intent的completed共有40条。统计为本次只读快照，不等于40次都来自Intake。
- 全部Intake状态：draft15/review14/applied17/applying1；另外两条review仍有missing_scope_policy。
- 当前目标Proposal两个Variant的color_dimension和size_dimension均为null，product_fields无color；review_name保留两个颜色名称。与提供记录中“保全color并设置维度”的叙述不一致，必须以冻结资料核对，不能据文字报告认定资料完整。
- 合成复现：同一ai-unclassified双颜色商品，color_dimension合法、variant.fields为空时errors为空；在variant.fields添加color，无论VALUE还是UNSET均报missing_scope_policy。脚本/private/tmp/intake-scope-repro.py，结果/private/tmp/intake-scope-repro.json，退出0；无生产数据写入。

## 2. 根因A：通用输入合同与可修正能力不完整

定位：generic_adapter.py:_generic_field仅声明PRODUCT scope；workflow_ai.py的STYLE/VARIANT fields复用泛化Field Schema，color/size维度又未显式声明在Schema properties（仅靠提示词与后续严格映射）。生产提示词虽要求product_fields并给出color/size例子，但未提供完整、按容器划分的可用字段合同。build_target_request也仅收紧product_fields的key enum，未完整区分每个字段的作用域和类型。

模型因此可能输出合法JSON、却违反领域作用域。normalization目前不修正该类作用域错误；校验器正确拒绝，但ValidationFindings主要压缩为代码，前端缺少该错误的字段位置及可执行修复动作。edit_field只改值，无法移除声明；清空也不能消除非法scope。让运营重建Variant既费事，也可能损失维度/证据/引用。

“多色+未知类目必然失败”不成立；上面的合成正例已反证。“技术层没有bug”也不准确：守卫本身正确，但生成合同、兼容处理、审核交互组成的入库链路有缺陷。新建shorts类型只能覆盖一类，不能解决主流新品类流程。

## 3. 推荐通用方案

### 3.1 新品类始终可用通用适配器

未知类型候选保留为商品分类建议，使用合法通用定义完成入库；正式Product Type作为后续可选增强，不作为运营前置。Product Type不是美客多类目；scripts/temporary/meli_size_chart.py增加MLC-SHORTS不等于新增Product Type，也不修复本错误。

### 3.2 字段、作用域、维度只有一份权威合同

从Registry生成每个容器的字段key、类型、允许scope及维度形状，同时用于Prompt/Schema、Proposal校验与编辑器。首次通用生成和正式类型二次生成均使用它，不能只依赖提示词说明。

推荐给通用事实定义引入有版本的作用域扩展：商品公共事实留PRODUCT，设计/款式事实允许STYLE，某个变体独有材质、尺寸、颜色说明等允许VARIANT。仅扩展经审核的现有通用字段及别名，不把任意AI键提升为正式字段。颜色说明可以保留为事实文本，但真正的可售颜色/尺码仍由color_dimension/size_dimension决定SKU身份，不存在两份身份权威。保存、读取、Revision与渠道消费必须覆盖这些作用域，不能只让校验放过却丢弃数据。

保留旧adapter_version的解释与反序列化；新草稿使用新版本。旧REVIEW通过明确Application审核动作迁移并保留原建议、证据、人工修改及版本审计；APPLYING/APPLIED不被升级器改写。已注册正式类型保持原有严格规则。

### 3.3 模型位置漂移可无损修正

- 已知别名或字段位于错误容器：只在目标唯一、值类型兼容、无冲突时确定性归位；记录“系统整理”及原位置/原值，不伪装成人工修改或新模型证据。
- color/size若已是受控code+label结构、维度为空，可迁入对应维度；已有相同值可合并来源；与已有维度冲突时保留两份证据并要求选择。
- 普通西语颜色长句、组合包颜色、数值尺码与测量范围不能靠字符串slug自动变成新SKU身份。无确证时保持为范围明确的事实说明，供用户确认。
- 未知字段不静默删除、不自动成为正式领域属性：保留在可查看的待整理事实，提供映射到通用字段/保留备注/忽略建议的明确动作。只有会改变可售身份、缺必要图片或违反安全约束的问题必须阻断；纯附加信息经可追溯处置后可继续。
- 新生成与旧稿修复复用同一规则，幂等运行不改变variant_id、媒体归属或已确认值，不调用AI重生成来解封。

### 3.4 错误必须指出位置和操作

扩展安全结构化诊断：问题码、作用域、style/variant稳定ID、字段名、中文说明、允许动作。前端直接定位到受影响变体；提供“归位/选择保留值/移除不适用建议”等审核动作，不能再让用户删变体重建。

sku_intent_present属于系统提交错误，不能统一提示“刷新后重试”；pending期间展示“资料已保存，入库尚未完成”，以服务端恢复状态决定能否重试。权限、CAS、幂等及审计同现有Application Mutation路径。

## 4. 根因B：持久SKU依据重复，且校验过晚

### 4.1 更直接的证据

线上SKU intent中两个Variant虽然ID/key不同，但basis完全相同：style_key=default；style_code/color/color_code/size/size_code全部null。application/product/sku.py:build_internal_sku对两者都会生成GNR-同一商品编号-STD。SQLite sku_repository.py:437–445在实际分配时明确拒绝重复，reason=duplicate_internal_sku。

用户提供的“sku_intent_present→走错generic executor”没有附真实异常body或调用栈，不能作为已证实根因。默认生产组合明确使用ProductApplyExecutor，并调用专用create_product_pending/finalize_product_success；通用MutationExecutor的create_pending不会写SKU intent。因此材料中的“同一次generic新提交先写SKU intent再被generic finalize拒绝”与当前源码不符。历史409的实际异常reason/堆栈未在材料中给出；应将“当时具体抛点未恢复”和“当前持久请求必定重复SKU”区分，不能伪造历史日志证据。

Intake注入Protocol只有execute的结构检查，确实可把错误executor注入，因此可补装配回归测试；但这只是加固项，不能代替本次重复basis问题的修复。

真实SQLite/Files合成复现补充：一个default Style、两个不同Variant key、相同空维度basis，经真实ProductApplyExecutor.execute得到ConflictError(reason=duplicate_internal_sku)，留下pending journal、1条SKU intent、0 allocation/assignment/Revision；stage/promote已成功。真实MutationRecoveryService恢复后为needs_review/recovery_processing_error，仍0 allocation/Revision。这与线上状态相符，证明正确专用提交路径也会产生该故障，不需要假设错误executor。历史HTTP409的异常reason仍未直接取回，不把复现冒充历史调用栈。

### 4.2 通用的身份预检

在REVIEW验证和纯compile阶段检查最终SKU特征组合是否唯一；不实际预占商品编号，可用固定示例编号计算，因为同一次Product Apply的编号相同。检查范围覆盖完整SKU生成规则：相同basis、不同事实被同一短码归一、Style默认码、颜色/尺码别名等，不能仅检查variant_key或显示名。任何重复必须在session进入APPLYING、create_pending、stage/promote之前返回定位到两变体的诊断；DB约束继续作为最后防线。

用户看到的是“两项规格无法区分”，同时显示已有颜色/尺码依据与可采纳建议。若模型已给出无冲突合法颜色维度，系统直接填入并保留证据；否则在结构页选择/确认，不能逼用户理解scope或SKU代码。不能用随机SKU后缀、自动新增Style或拆分“三件套”掩盖重复身份。无显式规格的单Variant合法；同一Style下多个完全相同身份则不合法，名称不同不能绕过V2身份合同。

### 4.3 重试与恢复

APPLYING按持久化mutation和冻结identity重建；IntakeApplyService遇pending_recovery_required时调用recover_one后再重放，不是“每次点击必然新建mutation”。已promote文件是恢复证据，不意味着必然要覆盖文件。

但本次冻结intent本身重复，机械重放不能修复事实。恢复服务对resume_success中的CommerceOpsError会尝试把pending标为NEEDS_REVIEW（recovery_processing_error），而非 magically 生成两个唯一SKU。应为该失败提供可识别原因及受控返审路径。

修复/恢复顺序：
1. 备份并核验冻结计划/哈希、staged/promoted文件、SKU/hero intent、引用完整性，确认没有allocation、Revision metadata、成功审计或渠道/库存副作用。
2. 保留原mutation及原Revision文件作为失败证据，按恢复合同收敛为NEEDS_REVIEW；不手工删journal或强制标completed。
3. 增加有权限/CAS/短写锁/审计的“修正失败入库”Application操作：只允许证明没有完成商品副作用的失败提交，把审核内容带回可编辑状态，保留失败尝试关联与原资料。原APPLYING检查点不得原地篡改。
4. 修正两项真实规格并运行新预检；新提交使用新的mutation/revision/hero身份，显式关联原失败尝试。不覆盖旧promoted目录，不重复分配SKU。旧会话复用还是关联新审核会话由合同冻结时选择，必须保留完整追溯。
5. 若发现已完成allocation或其它正式引用，禁止走返审快捷路径，改用既有恢复/正式Revision修正流程；不得回收或复用已分配SKU。

注意：原输入“三件套、12/14/16”与冻结2变体不等价，不能在恢复时擅自扩成6SKU或组合库存。本次仅恢复可审核能力，商品结构按证据和用户确认保存。

## 5. 实施拆分与验收

### T1 提交及恢复通路（高风险，优先）

目标：用真实SQLite UoW与ProductApply组合复现两个无维度Variant导致duplicate_internal_sku；把唯一性校验前移到REVIEW/纯compile，补齐失败返审恢复。禁止只用fake UoW证明通过。

文件：application/intake/compile.py、infrastructure/intake/production_ports.py、application/product/apply.py（按复现结果限定）、application/mutation/recovery_service.py及新增受控返审服务；tests/test_intake_compile.py、test_intake_apply_integration.py、test_product_apply_recovery.py。保留SQLite分配唯一性守卫。

测试：新通用商品、正式类型、初始Hero；stage后失败、promote后失败、finalize前后失败；同mutation重试、新HTTP请求幂等重试；SKU计数器/Revision/Audit/Hero全事务回滚；冻结内容不符进入NEEDS_REVIEW。通过后才部署并恢复线上目标。

### T2 通用作用域与AI合同（依赖合同冻结）

文件范围：application/intake/generic_adapter.py、workflow_ai.py、normalization.py、infrastructure/intake/production_ports.py、cli/intake_settings.py及直接测试；版本兼容如涉及Registry装配，显式纳入同一任务合同。

先加失败测试：未知品类多色/单色；variant.fields.color；合法维度；材质/测量在Product/Style/Variant；非法键；空值；相同值合并；冲突；正式类型不被放宽；旧0.1.0重放。再最小实现。禁止为每个新品类追加专用Definition作为验收替代。

### T3 旧稿修正与可操作诊断

文件范围：application/intake/contracts.py、review.py、codec.py及对应workflow；web/api/intake.py、static/js/intake.js、必要模板与对应测试。按真实接口依赖切分，不让代理并改共享文件。

先复现“清空仍阻断/找不到修复入口”；新增受控动作，不改变媒体/Variant ID；保留AI原始值和人工修改。新主要交互实施前按仓库要求使用ui-ux-pro-max/frontend-design审核。

真实浏览器验收：未知新品类生成→字段错位可见→一键可确定修正/冲突选择→刷新持久化→检查→入库→商品与SKU数量一致；旧REVIEW解封；APPLYING显示真实状态；Viewer不能修正，Editor/Publisher按现有权限可操作。HTML断言不代替浏览器。

### T4 生产恢复与交付

单独运维步骤：一致性备份/只读核验→经测试的恢复逻辑收敛原失败mutation→受控返审并修正→新尝试提交（仅当原事务无完成副作用）→检查唯一完成Revision、恰一次SKU分配、Hero/媒体/审计/库存无重复→处理另外两条旧REVIEW。所有变化走受控Application/恢复入口，不直接SQL写业务表。重新核对写入授权和mingyue/dzk可写。

### 门禁及成本控制

各实现任务先运行直接相关测试；一次集成屏障汇总ProductApply、Recovery、Intake/Registry/codec/API和安全授权受影响测试，不重复无关项目全量。所有自动测试使用显式临时COMMERCE_OPS_DATA_ROOT/COMMERCE_OPS_SECRETS_ROOT、合成媒体/凭证；PYTHONDONTWRITEBYTECODE=1，pytest -p no:cacheprovider。需要真实模型质量评估时使用合成/获授权开发样本，不消费封存盲测。

“编辑后为何未保存有效维度”的根因按用户要求排后，见 `../backlog/2026-09-28-intake-dimension-persistence.md`。

执行者按当前AGENTS：Codex冻结合同、复杂Debug与验收，Pi-web承担普通隔离实施；失败测试先行，每个任务明确allowlist和不变量。本计划不等于通过验收的代码补丁；实际测试和部署状态以交付证据为准。

## 6. 替代方案

- 只添加shorts类型：快但覆盖窄，仍阻塞其他新品类，不推荐作为主线。
- 放开所有字段/关闭scope校验或SKU守卫：隐藏契约问题，可能形成错误SKU与无审计商品，不采用。
- 推荐：有版本的通用scope合同 + 无损Proposal整理 + 可操作审核 + 修复事务恢复，统一解决新品类和旧稿。

## 7. 方案形成时的工作边界

只读分析生产会话、intent/计数及源码哈希；合成复现使用临时根。未修改生产数据库、session、文件Revision、模型配置或服务，未运行生产恢复、未发生产模型或渠道写请求。只新增本方案文档。研究/未跟踪锁文件保持不变。
