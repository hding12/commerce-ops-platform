# Product Core 协作说明

## 工作区定位
- 当前目录是渠道无关的通用商品管理项目。
- 该项目用于沉淀商品主数据、标准属性、商品素材与跨渠道商品定义。
- 当前目录位于多项目工作区内，开始工作前应先阅读根目录 `../Agent.md`。

## 职责范围
- 维护通用商品主数据的结构定义。
- 维护与渠道无关的商品属性、图片、文案和组合信息。
- 为渠道工具提供可映射的商品基础数据。

## 非职责范围
- 不承接 Mercado Libre OAuth、回调和 token 处理。
- 不直接承接 Mercado Libre 店铺运营动作。
- 不承接订单、销售、履约等平台运营功能。
- 当前阶段不建设复杂后台、数据库、消息队列或任务调度。

## 目录规则
- `design/` 只放中文方案文档。
- `tool-src/` 只放本项目源码与测试。
- `workspace/` 只放运行态文件，不放正式方案或源码。

## 工作方式
- 先定义通用商品结构，再让渠道工具按需消费或映射。
- 若某项能力已经证明是渠道特有规则，应回归对应渠道项目维护，而不是继续留在本项目。
- 若目录结构或职责边界变化，必须同步更新本文件与 `design/` 文档。

## 标题职责边界
- 通用商品层负责生成信息尽可能完整、尽可能多维度的商品标题，不提前按单一渠道长度限制裁剪。
- 渠道特有标题限制，例如 Mercado Libre 60 字符、渠道禁词、站点词序偏好，属于渠道工具职责，不应回写为通用主标题规则。
- 若标题字段契约、导出结构或渠道消费方式变化，必须同步更新 `design/`、导出层文档和对应渠道项目文档。

## 详情页文本职责边界
- `product-core` 负责生成和维护通用详情页文本资产，包括正文块、FAQ、SEO 包和 GEO 包。
- 详情页文本的第一正式落点在主数据层，不直接放在渠道工具项目中维护。
- `short_description` 继续保留，但只作为短摘要/兼容字段；长描述与详情页正文进入 `detail_content`。
- 详情页文案必须基于已审核标准化 facts 生成，不直接消费 raw 备注、脏目录或未审核推断字段。
- `product-core` 不直接生成最终 HTML、JSON-LD、canonical、robots 或 Mercado Libre payload；这些属于站点层或渠道消费层职责。
- 渠道工具只能消费导出层中的详情页文本资产，不应直接耦合 `product.json` 内部结构。
- 详情页文本已实现（Batch 1-6）：`detail_content`（pdp_summary / feature_bullets / sections / faq / seo / geo）和 `detail_debug`（profile / used_facts / missing_facts / blocked_claims / section_trace）已进入正式主数据。
- 详情页文本工程化三期已落地 Batch 1-6（localized phrase layer / claim strength / block responsibility + dedup / buyer-question mapping / post-generation audit / phase-3 eval metrics），在**不扩展 facts schema** 的前提下通过运行时控制层提升本地化与稳定性。
- 三期中的 `size_exact`、`care_instruction_source` 等能力如需控制表达，只能作为运行时派生信号或 profile 规则，不应直接扩展成正式 facts 字段。
- 无护理事实时，不应在正文中补写具体洗护方式；soft hint（如 `thermal_hint`）也不应升级成强性能承诺。
|- 后续扩品不应继续扩大通用内核中的全局 section / FAQ 映射表；应逐步转向\u201c通用控制内核 + per-category adapter + readiness level\u201d的方式扩展。
|- 该方案已落地。核心改动：
  - `detail_plan.py` 改为 adapter-first 模式：section/FAQ 映射优先读 `section_fact_map` / `faq_intent_fact_map`，无时 fallback 到 legacy 全局表
  - `plan_mode` 字段标记当前模式：`adapter-first` / `legacy-fallback` / `mixed-adapter-faq-legacy`
  - 首批迁移品类：`cubre_wc`（readiness_level=L1）、`shawl`（L2）、`cortina_bano`（L2）
  - 新增 `detail_completeness.py` readiness gate，自动检测各品类 5 项合约完整性，输出 `effective_readiness_level`
  - 新增 `channel_conflict_rules`：`color_variants` 品类禁止生成"备注款式/随机发送"等渠道冲突文案
  - 运行时派生对象 `available_variants`、`variant_selection_mode`、`bundle_components` 进入 plan 但不写回 facts schema
  - 不扩 facts schema、不改 `detail_content` 顶层 schema、不破坏 pack-based orchestrator
|- 已迁移品类：`cubre_wc`、`shawl`、`cortina_bano`（均走 adapter-first，effective_readiness_level=L3）
|- legacy fallback 品类：其余 product type（走 legacy 全局 `_SECTION_FACT_MAP` / `_FAQ_INTENT_TO_FACTS`）
|- readiness gate 已启用，结果写入 `detail_debug` 与 `detail_plan`
|- 未完成 section/FAQ/channel semantics 建模的品类，不应启用 full detail engineering；应按 `L0/L1/L2/L3` readiness level 自动降级。

## 本地 LLM 运行策略边界
- 本地模型选择属于运行时控制层，不属于商品主数据契约。
- `qwen3-vl-4b-instruct` 可以作为本地运行 profile 的首选模型，但不应被写死为 `product-core` 的业务代码默认值。
- 模型选择顺序应固定为：CLI 显式 override > 本地运行 profile > 已加载模型自动选择 > fail-fast。
- preflight 阶段查询 LM Studio `/v1/models`，未加载时直接报错退出。
- 5 类任务模型已分离：`text_facts`、`image_facts`、`copy`、`detail`、`polish`。
- VL 模型职责收缩到 `image_facts_model`；copy/detail/polish 优先走文本模型。
- 分阶段 timeout 从 profile 配置（local-default/fast/quality）。
- 有 `title_template` 的 product type：`es-CL title` 由 title engine 全权负责，copy LLM 不再生成。
- 去重决策记录在 inference 输出的 `dedup_trace` 中。
- infer 模型选择记录在 `selection_trace` 中。
- `short_description` 与 `detail_content.pdp_summary` 当前允许并存；两者属于不同消费层。
- `gemma-4-2b / 4b` 是否作为文本主路径的首选，应以本地评估矩阵结果为准，而不是直接写死在业务逻辑中。

## 与 product-ingest 的桥接

从 `product-ingest` 的 `output/metadata.manifest.json` 到 product-core intake 通过 `product-ingest/product_core_adapter.py` 适配，不直接修改 product-core 代码。适配器调用 `core.intake.create_intake(IntakeRequest(...))`，使用标准的 IntakeRequest 接口。

关键点：
- `product-ingest` 负责原始目录扫描、作用域识别、文本归一和 manifest 产出，product-core 不直接解析原始脏目录
- `variant_keys` dict 仍由调用方（上游）决定映射策略，product-core 不感知
- `media` 参数中带 `variant_key` 的图片会被 publish_create 分组为不同的 COLOR 变体
- `--media` 格式：`path|variant_key|sub_role`，variant_key 为 None 时图片归属 listing 级别

## 正式变体维度纠正
2026-11-27 用户批准同一实物商品在保留 variant_id、variant_key、internal_sku 和首次 SKU basis 快照的情况下更新当前 color/size。旧 Revision 不改，当前维度与历史basis允许不同，style_key一致性及活动维度唯一性继续校验。仅经平台窄Mutation入口执行，不直接写存储；见 [合同](../plans/machine-access/2026-11-27-product-facts-dimensions-write.md)。
