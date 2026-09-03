# 本地 LLM 模型分工与评估体系方案

## 1. 目标

本方案用于解决 `product-core` 在本地 LM Studio 运行时的三个核心问题：

1. **视觉模型被泛化使用**
   - 当前详情页文案生成之所以会“用到” `qwen3-vl-4b-instruct`
   - 不是因为详情页任务需要视觉能力
   - 而是因为当前 `infer` 只区分 `text / image / copy`，详情页阶段直接复用了 `copy` 模型

2. **西语文案任务缺少专门模型分工**
   - 标题润色、短描、详情页、FAQ、GEO 摘要本质上都是 `es-CL` 纯文本生成
   - 这些任务应优先由文本模型承担，而不是默认回退到视觉模型

3. **缺少完整评估体系**
   - 现在已经有结构正确性和 grounding 评估
   - 但还没有把“本地模型可用性、阶段耗时、任务分工效果、语言质量、SEO/GEO 效果”整合成统一体系

本方案的正式结论是：

- `qwen3-vl-4b-instruct` **不应成为描述工程化的默认生成模型**
- 它的正式职责应收缩为：**图片事实推断**
- `es-CL` 相关的 copy / detail / polish 任务，应由**文本模型**承担
- 是否选择 `gemma-4-2b` 或 `gemma-4-4b` 作为默认文本模型，不应凭记忆拍板，必须通过任务分层评估矩阵确定

---

## 2. 设计原则（钱学森工程控制论）

### 2.1 主状态保真

- 商品主状态仍然只有：
  - `normalized facts`
  - `title_full / title / title_debug`
  - `detail_content / detail_debug`
- 模型能力、模型分工、profile、bench 结果属于**运行控制层**
- 不能把某个本地模型选择结果回写为商品主数据事实

### 2.2 按任务本质分工

- 是否使用视觉模型，不应按“哪个模型目前能跑”决定
- 应按任务本质决定：
  - 看图片的任务 → 视觉模型
  - 写西语文本的任务 → 文本模型

### 2.3 控制链显式化

- 每个阶段都必须能回答：
  - 为什么选这个模型
  - 是否具备视觉能力
  - 该阶段耗时多少
  - 成功率多少
  - 输出质量如何

### 2.4 去重优先

- 先去掉无效重复生成
- 再优化模型质量
- 再扩展评估体系

### 2.5 评估闭环

- 模型分工不是一次性配置
- 必须有可持续的本地 benchmark、fixture、评估任务和结果记录

---

## 3. 当前问题的正式判断

### 3.1 详情页工程化是否“在用” `qwen3-vl-4b-instruct`

当前答案是：

- **实现上可能会用到**
- **架构上不应该依赖**

原因：

- 详情页文案阶段当前调用的是 `task_models["copy"]`
- `copy` 没有再细分成 `detail`
- 所以如果操作者把全局 `--model` 传成 `qwen3-vl-4b-instruct`
- 详情页阶段就会被动继承这个模型

这是一种**当前路由粒度不足导致的继承现象**，不是正确的职责设计。

### 3.2 为什么不该用 VL 模型做详情页主生成

详情页工程化的输入是：

- 已标准化 facts
- detail plan
- section / FAQ / SEO / GEO block skeleton

这个阶段：

- 不再读取图片
- 不再需要视觉理解
- 只是在已有 facts 之上做西语结构化表达

因此从工程职责看：

- **视觉能力在这个阶段没有必要**
- VL 模型在这里不是“必要能力”，只是“偶然被路由到了”

### 3.3 对 Gemma-4 系列的判断

如果你本地经验表明：

- `gemma-4-2b`
- `gemma-4-4b`

在 `es-CL` 上优于 `qwen3-vl-4b-instruct`

那么合理的工程结论不是“直接把全局默认改成 Gemma”，而是：

- 让 Gemma 成为 `copy / detail / polish / text-facts` 的首选候选
- 让 `qwen3-vl-4b-instruct` 只承担 `image-facts`
- 再通过模型分层评估验证该假设

---

## 4. 正式模型分工

建议把当前 `infer` 的三类任务：

- `text`
- `image`
- `copy`

升级为五类任务：

### 4.1 `text_facts_model`

用途：

- 文本事实推断
- 从名称、原始描述、hard facts 中抽取候选字段

首选候选：

- `gemma-4-4b`
- `gemma-4-2b`

### 4.2 `image_facts_model`

用途：

- 图片事实推断
- 从商品首图识别颜色、图案、形态等

首选候选：

- `qwen3-vl-4b-instruct`

### 4.3 `copy_model`

用途：

- `zh-CN title`
- `short_description.zh-CN/es-CL`
- 非模板兜底标题场景

首选候选：

- `gemma-4-4b`
- `gemma-4-2b`

### 4.4 `detail_model`

用途：

- `detail_content.es-CL`
- FAQ
- GEO 摘要
- GEO citation statements

首选候选：

- `gemma-4-4b`
- `gemma-4-2b`

### 4.5 `polish_model`

用途：

- 标题西语润色
- 后续可扩展到 meta description 的轻润色

首选候选：

- `gemma-4-2b`
- `gemma-4-4b`

---

## 5. 正式模型 profile

### 5.1 `local-default`

适用：

- 本地日常开发
- 平衡质量与稳定性

建议：

- `text_facts_model = gemma-4-4b`
- `image_facts_model = qwen3-vl-4b-instruct`
- `copy_model = gemma-4-4b`
- `detail_model = gemma-4-4b`
- `polish_model = gemma-4-2b`

### 5.2 `local-fast`

适用：

- 快速回归
- 合同验证
- 小批量 bench

建议：

- `text_facts_model = gemma-4-2b`
- `image_facts_model = qwen3-vl-4b-instruct`
- `copy_model = gemma-4-2b`
- `detail_model = gemma-4-2b`
- `polish_model = gemma-4-2b`

### 5.3 `local-quality`

适用：

- 高质量人工验收
- detail page 样本出稿

建议：

- `text_facts_model = gemma-4-4b`
- `image_facts_model = qwen3-vl-4b-instruct`
- `copy_model = gemma-4-4b`
- `detail_model = gemma-4-4b`
- `polish_model = gemma-4-4b`

---

## 6. 文件夹空间规划

在不新增顶层项目的前提下，建议把 `product-core/tool-src` 收成以下结构：

```text
product-core/tool-src/
├── src/
│   ├── core/
│   │   ├── infer.py
│   │   ├── title_engine.py
│   │   ├── detail_plan.py
│   │   ├── detail_copy.py
│   │   └── eval_runner.py
│   ├── runtime/
│   │   ├── llm_client.py
│   │   ├── local_model_policy.py
│   │   ├── model_capabilities.py
│   │   ├── model_profiles/
│   │   │   ├── local-default.json
│   │   │   ├── local-fast.json
│   │   │   └── local-quality.json
│   │   └── ...
│   └── cli/
│       └── main.py
├── tests/
│   ├── test_model_preflight.py
│   ├── test_model_profiles.py
│   ├── test_model_bench_policy.py
│   ├── test_detail_plan.py
│   ├── test_detail_copy.py
│   ├── test_eval_runner.py
│   └── fixtures/
│       ├── evals/
│       │   ├── facts/
│       │   │   ├── text/
│       │   │   └── image/
│       │   ├── copy/
│       │   │   ├── title/
│       │   │   └── short/
│       │   ├── detail/
│       │   │   ├── structure/
│       │   │   ├── grounding/
│       │   │   ├── seo/
│       │   │   └── geo/
│       │   └── model-matrix/
│       └── bench/
│           ├── latency/
│           └── quality/
└── workspace/
    └── model-evals/
```

### 6.1 `src/runtime/model_profiles/`

放运行时 profile：

- 模型候选顺序
- 视觉能力要求
- 阶段 timeout
- 是否允许 detail non-blocking

### 6.2 `tests/fixtures/evals/model-matrix/`

放**固定评估样本**，只用于比较模型，不混进业务 fixture：

- `text-facts`
- `image-facts`
- `short-copy`
- `detail-copy`
- `polish`

### 6.3 `workspace/model-evals/`

放**运行态 bench 结果**：

- 这台机器
- 这次模型加载状态
- 这次 latency
- 这次质量打分

不进入正式源码契约。

### 6.4 现有空间清理建议

以下内容不应被当成正式结构的一部分：

- `src/**/__pycache__`
- `src/product_core.egg-info`
- `tests/.DS_Store`
- `tests/fixtures/**/.DS_Store`

它们不阻塞功能，但会干扰目录认知。应通过：

- `.gitignore`
- 清理脚本
- 文档约束

统一收口。

---

## 7. 完整评估体系

评估必须分四层，不能只看“文案好不好”。

### 7.1 第一层：运行可用性评估

目标：

- 判断某模型在这台机器上能不能稳定跑

指标：

- `model_loaded_ok`
- `supports_vision_ok`
- `stage_success_rate`
- `timeout_rate`
- `p50_latency_ms`
- `p95_latency_ms`
- `cold_start_penalty_ms`

按任务分别统计：

- `text-facts`
- `image-facts`
- `copy`
- `detail`
- `polish`

### 7.2 第二层：结构合同评估

目标：

- 判断输出能不能进入系统

标题相关：

- `title_contract_ok`
- `title_locale_ok`
- `title_platform_trim_ready`

详情页相关：

- `detail_structure_ok`
- `required_sections_present`
- `unknown_section_id_absent`
- `unknown_faq_intent_absent`
- `projection_fields_complete`
- `source_facts_contract_ok`

### 7.3 第三层：事实与安全评估

目标：

- 判断是否胡写、是否可追溯

指标：

- `fact_grounding_ok`
- `unsupported_claims_found`
- `forbidden_claims_blocked`
- `faq_grounding_ok`
- `geo_citation_grounding_ok`

### 7.4 第四层：效果型评估

目标：

- 判断 SEO/GEO 是否真的更有效

#### SEO

- `focus_term_coverage_ok`
- `long_tail_term_coverage_ok`
- `section_semantic_depth_ok`
- `meta_description_signal_ok`
- `query_match_score`

#### GEO

- `answer_summary_directness_ok`
- `citation_density_ok`
- `faq_query_shape_ok`
- `quote_fact_pair_quality_ok`
- `ai_excerpt_readiness_ok`

#### 语言质量

- `es_cl_fluency_ok`
- `gender_agreement_ok`
- `term_naturalness_ok`
- `repetition_rate_ok`

---

## 8. 评估矩阵

不要只测“哪个模型总分最高”，而要按任务矩阵评估：

| 任务 | 主评估点 | 主候选模型 |
|------|---------|-----------|
| 文本事实推断 | facts usefulness / normalization helpfulness | gemma-4-2b, gemma-4-4b |
| 图片事实推断 | image fact accuracy | qwen3-vl-4b-instruct |
| 标题/短描 | `es-CL` fluency + contract | gemma-4-2b, gemma-4-4b |
| 标题润色 | brevity + agreement | gemma-4-2b, gemma-4-4b |
| 详情页正文 | grounding + semantic depth + GEO answer quality | gemma-4-2b, gemma-4-4b |
| 整链路 profile | latency + success rate + quality score | local-default / local-fast / local-quality |

---

## 9. 对当前问题的正式结论

### 9.1 描述工程化是否应使用 `qwen3-vl-4b-instruct`

结论：

- **不应作为详情页主生成模型**
- 只应承担 `image_facts_model`

### 9.2 为什么要用 VL 模型

结论：

- 只有图片事实推断需要 VL
- 标题、短描、详情页、FAQ、GEO 摘要都不需要 VL

### 9.3 Gemma-4 系列是否应进入主路径

结论：

- 应作为文本任务主候选
- 但不应凭主观记忆直接写死
- 应通过模型评估矩阵确认

### 9.4 当前最需要优化的不是单一模型，而是分工

优先顺序：

1. 把 `detail_model` 从 `copy_model` 中拆出来
2. 把 `polish_model` 拆出来
3. 把 VL 收缩到 image-only
4. 建立本地 profile
5. 建立 bench + eval 体系

