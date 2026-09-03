# 文案工程化 — 状态索引

本文档记录当前正式文案状态，包括标题双层模型与详情页文本工程化，供后续线程快速了解边界，避免重复踩坑。

---

## 1. 标题字段定义

| 字段 | 所在层 | 语义 | 状态 |
|------|--------|------|------|
| `localized_texts.title_full.es-CL` | product-core | **信息完整标题**。槽位模板填充后全部保留，不按平台长度限制裁剪 | ✅ 正式主状态 |
| `localized_texts.title.es-CL` | product-core | **兼容标题**。60 字裁剪后的旧版标题，仅供未适配双层模型的旧链路回退 | ⏳ 兼容字段（逐步退役中） |
| `localized_texts.title_platform.es-CL` | mercado-ops | **渠道层发布标题**。按 Meli 60 字规则从 title_full 派生，写入最终 Meli payload | ✅ 正式执行状态 |
| `title_debug.es-CL` | product-core → export → mercado-ops | **标题诊断信息**。模板 + 槽位填充值 + 润色状态。用于渠道层裁剪决策 | ✅ 诊断状态 |
| `title_trim_trace` | mercado-ops | **渠道裁剪证据**。记录被删槽位、策略、原始长度。用于复盘 | ✅ 验收证据 |

## 2. 详情页字段定义

| 字段 | 所在层 | 语义 | 状态 |
|------|--------|------|------|
|| `detail_content.es-CL.pdp_summary` | product-core | **详情页顶部摘要**。面向 PDP 首屏的短摘要，不等于 short_description | ✅ 已实现（Batch 3） |
|| `detail_content.es-CL.feature_bullets` | product-core | **卖点条目**。面向站点和渠道选段复用 | ✅ 已实现（Batch 3） |
|| `detail_content.es-CL.sections[]` | product-core | **详情页正文块**。按 section 组织，每块绑定 source_facts | ✅ 已实现（Batch 3） |
|| `detail_content.es-CL.faq[]` | product-core | **FAQ 资产**。面向站点 FAQ 和 AI 搜索可引用内容 | ✅ 已实现（Batch 3） |
|| `detail_content.es-CL.seo` | product-core | **SEO 包**。至少包含 meta_description / focus_terms / canonical_topic | ✅ 已实现（Batch 3） |
|| `detail_content.es-CL.geo` | product-core | **GEO 包**。至少包含 answer_summary / citation_facts | ✅ 已实现（Batch 3） |
|| `detail_debug.es-CL` | product-core | **详情页诊断信息**。profile / used_facts / missing_facts / blocked_claims / section_trace | ✅ 已实现（Batch 3） |

## 3. 标题 Batch 完成状态

| Batch | 内容 | 状态 |
|-------|------|------|
| Batch 1 | title_full + title_debug 建立；`fill_title_slots_full()` + `trim_title_for_channel()` | ✅ 完成 |
| Batch 2 | 导出层契约：product.json → export channel-input 含 title_full + title_debug | ✅ 完成 |
| Batch 3 | Meli 标题裁剪下沉：mercado-ops/title_policy.py；publish_create 优先用 title_platform | ✅ 完成 |
| Batch 4 | 评估口径双层化：`_assess_case` 按 `has_title_template` 切换 pass 逻辑 | ✅ 完成 |
| Batch 5 | 配置驱动剪裁：slot_priority_asc、protected_slots、abbreviation_strategies 从代码常量提升为 product type JSON 配置 | ✅ 完成 |

## 4. 详情页工程化状态

| 文档 | 路径 | 状态 |
|------|------|------|
| 设计方案 | `design/23-详情页文本工程化方案.md` | ✅ 已建立 |
| 二期增强方案 | `design/24-详情页文本工程化二期方案-既有事实层SEO-GEO增强.md` | ✅ 已建立 |
| 三期增强方案 | `design/27-详情页文本工程化三期方案-本地化映射与事实权限控制.md` | ✅ 已建立 |
| 控制内核与品类适配器方案 | `design/28-详情页控制内核与品类适配器方案.md` | ✅ 已建立 |
| 实施计划 | `tool-src/docs/plans/2026-05-24-详情页文本工程化实施计划.md` | ✅ 已建立 |
| 二期实施计划 | `tool-src/docs/plans/2026-05-25-详情页文本工程化二期实施计划.md` | ✅ 已建立 |
| 三期实施计划 | `tool-src/docs/plans/2026-05-25-详情页文本工程化三期实施计划.md` | ✅ 已建立 |
| 控制内核与品类适配器实施计划 | `tool-src/docs/plans/2026-05-26-详情页控制内核与品类适配器实施计划.md` | ✅ 已建立 |
| 代码实现 | detail_content / detail_debug / detail plan / detail copy / export / eval | ✅ 已完成 |

## 5. 详情页 Batch 完成状态

| Batch | 内容 | 状态 |
|-------|------|------|
| Batch 1 | 主数据字段与契约扩展：product.json 新增 detail_content / detail_debug；不影响 title_full / title / short_description | ✅ 完成 |
| Batch 2 | detail_page_profile 配置（cortina_bano, shawl, toalla-y-toallon）+ detail_plan.py 计划生成器 | ✅ 完成 |
| Batch 3 | detail_copy.py prompt builder + 验证器 + infer 流程集成；detail_content / detail_debug 组装 | ✅ 完成 |
| Batch 4 | review 含 detail_content_pending_review、detail_blocked_claims、detail_missing_facts；approve 支持 block 级 --set | ✅ 完成 |
| Batch 5 | export channel-input 输出 detail_content.es-CL / detail_debug.es-CL | ✅ 完成 |
| Batch 6 | eval_runner 新增 infer-detail-page-from-normalized-facts；3 个 fixture；fact_grounding_ok / missing_required_sections / faq_quality_ok / geo_answer_summary_ok / unsupported_claims_found | ✅ 完成 |

## 6. 详情页工程化二期（Batch 7）完成状态

二期在**不扩展 facts schema**的前提下，提升详情页文本系统的 SEO / GEO 表达颗粒度。

| 二期 Batch | 内容 | 状态 |
|-----------|------|------|
| 二期 Batch 1 | semantic_cluster 派生层：3 product type 各配 material_positioning / season_scene_cluster / visual_style_cluster / bundle_value_cluster；确定性派生，不落 product.json | ✅ 完成 |
| 二期 Batch 2 | section taxonomy 细化：shawl 使用 material_texture_positioning/size_and_drape/season_layering_scene/visual_pattern_signal；cortina_bano 使用 material_and_water_use/size_and_coverage/bathroom_fit_scene/structure_feature；toalla-y-toallon 使用 cotton_touch_and_absorbency/set_composition/size_and_daily_use/bath_use_scene | ✅ 完成 |
| 二期 Batch 3 | FAQ query intent 细化：shawl 使用 season_fit/warmth_usage/size_and_drape/style_match；cortina 使用 bathroom_fit/water_use/size_fit/minimal_style_match；toalla 使用 daily_bath_use/set_usage/touch_absorbency/washing_frequency。unknown intent 仍被结构合同拒绝 | ✅ 完成 |
| 二期 Batch 4 | SEO/GEO projection 层：seo_projection_rules（focus_term_pairs / long_tail_terms）+ geo_projection_rules（quote_fact_pairs）。所有派生仍追溯到 source facts | ✅ 完成 |
| 二期 Batch 5 | V2 section IDs 和 FAQ intents 通过 review/approve/export 链路不丢失 | ✅ 完成 |
| 二期 Batch 6 | 新增 cluster / projection / round-trip 测试；198 测试全通过（3 预存除外） | ✅ 完成 |

## 7. 本地 LLM 运行优化状态

| 文档 | 路径 | 状态 |
|------|------|------|
| 设计方案 | `design/25-本地LLM模型选择与去重优化方案.md` | ✅ 已建立 |
| 实施计划 | `tool-src/docs/plans/2026-05-25-本地LLM模型选择与去重优化实施计划.md` | ✅ 已建立 |
| 模型分工与评估方案 | `design/26-本地LLM模型分工与评估体系方案.md` | ✅ 已建立 |
| 模型分工与评估实施计划 | `tool-src/docs/plans/2026-05-25-本地LLM模型分工与评估体系实施计划.md` | ✅ 已建立 |

### 已实施（Batch 4）

| 模块 | 状态 | 说明 |
|------|------|------|
| `local_model_policy.py` | ✅ 已完成 | 模型预检、loaded model 发现、任务模型解析、fail-fast |
| `model_profiles/*.json` (3 个) | ✅ 已完成 | local-default/fast/quality：5 类任务候选 + 分阶段 timeout |
| `model_capabilities.py` | ✅ 已完成 | 视觉能力检测工具 |
| 5 类任务模型拆分 | ✅ 已完成 | text_facts/image_facts/copy/detail/polish，各有独立 CLI override 和 timeout |
| template-backed `es-CL title` 去重 | ✅ 已完成 | copy LLM 不再生成；title engine 唯一来源；`dedup_trace` 落盘 |
| `test_model_profiles.py` | ✅ 已完成 | 13 个 profile/selection/preflight 直测 |
| `workspace/model-evals/` | ✅ 已创建 | 运行态 bench 输出目录 |

### 正式结论

- 对当前本地 LM Studio 工作流，`qwen3-vl-4b-instruct` 可以作为 **local-default profile** 的首选模型
- 但它不应被写死为 `product-core` 的业务代码默认值
- 当前 LLM 链路中的明确无效重叠是：template-backed 商品的 `es-CL title` 先由 copy LLM 生成、再被 title engine 覆盖
- `short_description` 与 `detail_content.pdp_summary` 的表达级重叠当前保留，不在本轮强制合并
- 视觉模型的正式职责应收缩到 `image_facts_model`；`copy / detail / polish` 应优先走文本模型
- `gemma-4-2b / 4b` 是否优于 `qwen3-vl-4b-instruct`，应通过任务矩阵评估确认，而不是靠主观记忆直接写死

## 8. 二期增强状态

| 项目 | 目标 | 状态 |
|------|------|------|
| semantic cluster | 在既有 facts 上先做语义组合，再驱动 section / FAQ / SEO / GEO | ✅ 已完成（见第 6 章） |
| finer section taxonomy | 把 `material_use / scene` 细化为更贴近品类语义的 block | ✅ 已完成（见第 6 章） |
| query-shaped FAQ intents | 从 `usage/size/care` 升级为更贴近真实查询的问题意图 | ✅ 已完成（见第 6 章） |
| SEO / GEO projection | 从完整 detail blocks 投影更强的搜索/AI 可引用资产 | ✅ 已完成（见第 6 章） |

## 9. 详情页工程化三期（Batch 8）实施状态

三期在**不扩展 facts schema** 的前提下，引入本地化映射、事实权限控制、跨段去重与生成后审核。

| 三期 Batch | 内容 | 状态 |
|-----------|------|------|
| 三期 Batch 1 | localized phrase layer：把 normalized facts 派生为 `es-CL` 可控表达单元（display/detail/seo/allowed_phrases/forbidden_phrases） | ✅ 已完成 |
| 三期 Batch 2 | fact permission / claim strength：区分 hard_fact / spec_hint / soft_hint / missing；code-level forbidden phrase 验证 | ✅ 已完成 |
| 三期 Batch 3 | block responsibility + cross-block dedup：3 product type 配置 block_responsibility_map；新增 `detail_dedup.py` 去重检查器 | ✅ 已完成 |
| 三期 Batch 4 | buyer-question mapping：3 product type 配置 buyer_question_patterns；注入 prompt | ✅ 已完成 |
| 三期 Batch 5 | post-generation audit：英文残留/未授权 claims/重复短语/SEO缺词/FAQ gap；集成到 infer→detail_debug 流程 | ✅ 已完成 |
| 三期 Batch 6 | 新增三期评估指标（localized_phrase_ok / claim_strength_respected / english_leakage_absent / care_hallucination_absent / cross_block_repetition_ok / buyer_question_coverage_ok / post_generation_audit_complete）+ 文档同步 | ✅ 已完成 |

硬约束遵守：
- 不扩 facts schema ✅（所有新增为运行时非持久化对象）
- 不新增长期主数据字段 ✅
- size_exact / care_instruction_source 仅作为运行时信号或 profile 规则 ✅
- thermal_hint / season_usage 仅弱表达 ✅（allowed_phrases + forbidden_phrases + code-level 验证）
- 无 care facts 时不得写具体护理方式 ✅（phrase layer 标记为 missing + audit 检测）
- 去重/audit 有规则层和测试，不只在 prompt 里 ✅（detail_dedup.py + detail_audit.py 独立模块）

## 10. 仍属过渡口径的内容

以下字段/机制当前仍处于"正式名称 + 近似实现"的过渡阶段：

| 项目 | 当前实现 | 期望的最终实现 | 依赖 Batch |
|------|---------|---------------|-----------|
| `required_term_coverage` | 基于 `title_must_include` 词条的近似覆盖率 | 真正的**模板槽位覆盖评估**（按 template 结构检查每个 slot 是否在标题中被覆盖） | Batch 5 后半段 |
| `title` 兼容字段 | 仍从 product-core 导出，仍是 publish_create 回退值 | 应逐步退役，所有消费方改用 `title_full` + `title_platform` | 消费方全量适配 |
| `title_must_include` | 仍保留在 eval fixture 的 `expected_rules` 中 | 应有 template 的品类不再依赖此字段 | Batch 5 后半段 |

详情页侧当前正式主状态已经落地，一期（结构闭环）、二期（既有 facts 的 SEO/GEO 表达增强）、三期（本地化映射与事实权限控制）均已完成。

## 11. 下一阶段架构方案

为解决“详情页工程化不能自动泛化到所有品类”的问题，现已新增下一阶段正式方案：

|| 项目 | 目标 | 状态 |
||------|------|------|
|| 通用控制内核 | 固化 pack orchestration / validator / audit / 降级状态机，不再随品类扩散改动 | ✅ 已实现 |
|| 品类适配器 | 把 section/FAQ/channel semantics/SEO-GEO 下沉到 product type adapter | ✅ 已实现 |
|| 准入等级 | 引入 `L0/L1/L2/L3` readiness level，未完成建模的品类自动降级 | ✅ 已实现 |
|| adapter-first 迁移 | `detail_plan` 优先读 per-category adapter，legacy 全局映射仅保留回退 | ✅ 已实现 |
|| channel conflict rules | `color_variants` 品类禁止生成渠道冲突文案 | ✅ 已实现 |
|| runtime derived objects | `available_variants` / `variant_selection_mode` / `bundle_components` 进入 plan | ✅ 已实现 |

该阶段的正式文档：

- `design/28-详情页控制内核与品类适配器方案.md`
- `tool-src/docs/plans/2026-05-26-详情页控制内核与品类适配器实施计划.md`

## 12. 关键测试入口

### product-core

```bash
cd product-core
uv sync --all-packages
# tool-src 完整测试
uv run --package product-core pytest tool-src/tests
# app-src 完整测试
uv run --package product-core-app pytest app-src/tests
```

两个项目的测试配置和 `pythonpath` 由各自项目配置加载；从 workspace 根目录运行时，测试路径显式限定到对应成员目录。

### mercado-ops

```bash
cd mercado-ops/tool-src
# 标题裁剪策略测试
make test-title-policy
# publish prepare 测试
make test-prepare
# publish create 测试
make test-create
# 全部标题相关测试
make test-title-all
```

不需要 `PYTHONPATH=src`（pytest.ini 已配置 `pythonpath = src`）。

## 13. 跨项目数据流

```
product-core                          mercado-ops
┌──────────────┐     channel-input     ┌──────────────────┐
│ product.json │ ──────────────────→  │ publish prepare  │
│ ├ title_full │   ├ title_full       │ ├ title_full      │
│ ├ title      │   ├ title            │ ├ title           │
│ └ title_debug│   ├ title_debug      │ ├ title_debug     │
│               │   └ title_policy    │ ├ title_platform  │
│ export        │                     │ └ title_trim_trace│
│ channel-input │                     │         ↓         │
└──────────────┘                     │ publish create    │
                                      │ payload.title ←   │
                                      │   title_platform  │
                                      └──────────────────┘
```

详情页文本工程化落地后，将补充：

```
product-core
┌──────────────┐
│ product.json │
│ ├ detail_content │
│ └ detail_debug   │
└──────┬───────┘
       │ export channel-input
       ▼
  渠道工具 / 站点消费层
  ├── 站点 PDP 渲染
  └── 渠道 description 选段压平
```
