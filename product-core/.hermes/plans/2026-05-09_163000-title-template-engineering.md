# 实现计划：标题模板工程化

> 对应设计文档：`product-core/design/15-标题模板工程化设计.md`

## 目标

用结构化模板替代 LLM 自由创作标题。将标题生成从"prompt 描述 → LLM 自由组合"转变为"模板定义 → 确定性槽位填充 → 优先级降级裁剪 → 可选 LLM 润色"。

## 当前状态分析

### 现有代码路径

```
infer.py::_build_copy_prompt()
  → 接收 normalized_facts
  → 拼接描述性 prompt（"title 必须尽量包含: ..."）
  → LLM 自由输出 title + short_description
  → 结果写入 inference["localized_text_suggestions"]

review.py::build_review()
  → 从 localized_text_suggestions 读取
  → 写入 localized_texts_pending_review

approve.py::approve_draft()
  → _build_localized_texts() 组装为 product["localized_texts"]
```

### 现有 copy_profile 结构

```json
{
  "title_must_include": ["likely_product_form", "target_gender", ...],
  "es_title_preferred_label": "chal",
  "es_title_should_include_if_present": [...],
  "es_title_avoid_terms": [...],
  "description_focus": [...]
}
```

这些字段全部是**软约束**（描述性指令），LLM 可遵循可不遵循。需要替换为**硬约束**（模板 + 槽位映射）。

### 字典结构

所有字典（materials, colors, genders 等）统一格式：
```json
{
  "code": "black",
  "labels": {"zh-CN": ["黑色"], "es-CL": ["negro", "negra"], "en": ["black"]},
  "aliases": ["black", "negro", "negra", "黑色"]
}
```

槽位填充可直接从 `normalized_code` 查字典取 `labels.es-CL[0]`。

## 实现步骤

### Step 1: 定义 title_template 和 slot_mapping 的 JSON Schema

**文件**: `product-core/tool-src/src/runtime/product_types/*.json`

在 `copy_profile` 中新增两个可选字段：

```json
{
  "copy_profile": {
    "title_template": ["P", "T", "K", "M", "Sz", "C", "D"],
    "title_slot_mapping": {
      "P": {"source": "product_type_label", "locale": "es-CL"},
      "T": {"source": "field", "field": "target_gender", "dictionary": "genders", "locale": "es-CL"},
      "K": {"source": "derived", "rules": [
        {"when_field": "thermal_hint", "when_value": true, "text": "Térmica"},
        {"when_field": "season_usage", "when_value": "winter", "text": "Invierno"}
      ]},
      "M": {"source": "field", "field": "main_material", "dictionary": "materials", "locale": "es-CL"},
      "Sz": {"source": "intake_text", "field": "size_display_text", "fallback_field": "size_scheme_hint"},
      "C": {"source": "field", "field": "color", "dictionary": "colors", "locale": "es-CL", "condition": "single_color_only"},
      "Pt": {"source": "field", "field": "pattern", "dictionary": "patterns", "locale": "es-CL", "condition": "not_solid"},
      "Q": {"source": "derived", "rules": [
        {"when_field": "units_per_pack", "when_gt": 1, "text_template": "({n} piezas)"}
      ]},
      "D": {"source": "derived", "rules": [
        {"when_field": "with_fringes", "when_value": true, "text": "Con Flecos"},
        {"when_field": "has_pockets", "when_value": true, "text": "Con Bolsillos"}
      ]}
    }
  }
}
```

**slot_mapping 的四种 source**:

| source | 含义 | 取值方式 |
|--------|------|---------|
| `product_type_label` | 品类标签 | 从 `product_type.labels[locale]` 取 |
| `field` | 从 normalized fact 查字典 | 从 `normalized[code]` 查字典取 `labels[locale][0]` |
| `derived` | 推导规则 | 匹配 when 条件，输出固定文本 |
| `intake_text` | 用户输入的显式文本 | 从 intake hard_facts 中的指定字段直接取原始文本，不查字典 |

**条件 condition**:

| condition | 含义 |
|-----------|------|
| `single_color_only` | 仅单色时填充，多色跳过 |
| `not_solid` | pattern 不是 solid 时才填充 |

**改动文件**:
- `product_types/shawl.json` — 加 title_template + title_slot_mapping
- `product_types/leggings.json` — 加 title_template + title_slot_mapping
- `product_types/toalla-y-toallon.json` — 加 title_template + title_slot_mapping

### Step 2: 实现槽位填充引擎

**新建文件**: `product-core/tool-src/src/core/title_engine.py`

核心函数：

```python
def fill_title_slots(
    template: list[str],
    slot_mapping: dict[str, dict],
    normalized_facts: dict[str, dict],
    product_type_config: dict,
    locale: str = "es-CL",
    max_length: int = 60,
) -> tuple[str, dict[str, str]]:
    """
    返回 (title, filled_slots)
    filled_slots: {"P": "Chal", "T": "Mujer", ...}  便于调试和 LLM 润色
    """
```

子函数：

1. `_resolve_slot(slot_id, mapping_entry, normalized_facts, product_type_config, locale) -> str | None`
   - 按 source 类型分支：product_type_label / field / derived
   - field 类型：从 normalized_facts 取 normalized_code → 查字典 labels[locale][0]
   - derived 类型：遍历 rules，匹配 when 条件 → 返回 text
   - 检查 condition：single_color_only / not_solid
   - 返回 None 表示空槽

2. `_trim_by_priority(template, filled_slots, max_length) -> str`
   - 优先级排序：Pt(P4) > Q(P3) > D(P3) > Sz(P2) > C(P2) > M(P1) > K(P1) > T(P0) > P(P0)
   - 从最低优先级开始，逐个移除空槽或低优先级槽位
   - 每移除一个重算长度，≤60 即停
   - 特殊：M 可缩写（取 labels[locale] 的第一个词）

3. `_lookup_dictionary_label(dictionary_name, code, locale) -> str | None`
   - 复用 `runtime.config_loader.load_dictionary`
   - 遍历字典找 code 匹配项，返回 `labels[locale][0]`

### Step 3: 改造 infer.py 的 copy 流程

**文件**: `product-core/tool-src/src/core/infer.py`

修改 `_build_copy_prompt` 和 `run_infer`：

当前流程：
```
normalized_facts → _build_copy_prompt(描述性指令) → LLM → copy_result → localized_text_suggestions
```

新流程：
```
if copy_profile has title_template:
    normalized_facts → title_engine.fill_title_slots() → filled_title
    → _build_copy_prompt_v2(filled_title, filled_slots) → LLM 仅润色 → copy_result
    → 用 filled_title 覆盖 copy_result["title"]["es-CL"]
else:
    走原流程（回退兼容）
```

新增函数：

```python
def _build_copy_prompt_v2(
    filled_title: str,
    filled_slots: dict[str, str],
    intake: dict,
    product_type_config: dict,
    normalized_facts: dict,
) -> str:
    """
    LLM 润色 prompt：
    - 输入已填充的标题和槽位明细
    - LLM 只做冠词/性数/连接词优化
    - 输出格式严格为 {"title": "...", "short_description": {"zh-CN": "...", "es-CL": "..."}}
    """
```

### Step 4: zh-CN 标题生成

es-CL 标题由模板引擎确定性生成。zh-CN 标题仍由 LLM 生成（中文标题不面向 Meli，不需要 60 字符约束，且中文语法组合方式更多样）。

在 `_build_copy_prompt_v2` 中：
- es-CL title = `filled_title`（模板引擎产出，LLM 可微调）
- zh-CN title = LLM 根据 normalized_facts + intake 信息自由生成
- short_description = LLM 生成（双语）

### Step 5: 更新三个品类的 title_template 配置

**shawl.json**:
```json
"title_template": ["P", "T", "M", "Sz", "C"],
"title_slot_mapping": {
  "P": {"source": "product_type_label", "locale": "es-CL"},
  "T": {"source": "field", "field": "target_gender", "dictionary": "genders", "locale": "es-CL"},
  "M": {"source": "field", "field": "main_material", "dictionary": "materials", "locale": "es-CL"},
  "Sz": {"source": "intake_text", "field": "size_display_text"},
  "C": {"source": "field", "field": "color", "dictionary": "colors", "locale": "es-CL", "condition": "single_color_only"}
}
```

**leggings.json**:
```json
"title_template": ["P", "T", "K", "D"],
"title_slot_mapping": {
  "P": {"source": "product_type_label", "locale": "es-CL"},
  "T": {"source": "field", "field": "target_gender", "dictionary": "genders", "locale": "es-CL"},
  "K": {"source": "derived", "rules": [
    {"when_field": "thermal_hint", "when_value": true, "text": "Térmica"}
  ]},
  "D": {"source": "derived", "rules": [
    {"when_field": "secondary_material", "when_value": "acrylic", "text": "Con Almohadillas Rodillas y Caderas"}
  ]}
}
```

**toalla-y-toallon.json**:
```json
"title_template": ["P", "M", "Q"],
"title_slot_mapping": {
  "P": {"source": "product_type_label", "locale": "es-CL"},
  "M": {"source": "field", "field": "main_material", "dictionary": "materials", "locale": "es-CL"},
  "Q": {"source": "derived", "rules": [
    {"when_field": "units_per_pack", "when_gt": 1, "text_template": "({n} piezas)"}
  ]}
}
```

### Step 6: 补充 size_label 和 thermal_hint 的字典 es-CL 标签

当前 `size_schemes.json` 中 es-CL 标签可能不够，需检查并补充：
- `one_size` → es-CL: "Única"
- `m_to_xxl` → es-CL: "M-XXL"

`thermal_hints.json` 需确认有 es-CL 标签：
- `true` → es-CL: "térmico" / "térmica"（性数由品类决定）

### Step 7: 写测试

**新建文件**: `product-core/tool-src/tests/test_title_engine.py`

测试用例：

1. **披肩全槽位填充**：normalized_facts 有 gender=female, material=acrylic, color=black, size=one_size → 验证输出 "Chal Mujer Acrílico 60x180 Negra" 或类似
2. **打底裤 derived 槽位**：thermal_hint=true → K="Térmica"
3. **多色跳过**：color 有多个值 → C 槽为空
4. **60 字符降级**：构造超长输入 → 验证 Pt 最先被裁剪，P 和 T 保留
5. **空模板回退**：copy_profile 无 title_template → 返回 None（由调用方走原流程）
6. **M 缩写**：超长时 M 取首词
7. **units_per_pack > 1**：Q 槽生成 "(2 piezas)"

### Step 8: 验证

用已有商品数据回放验证：

1. 用 `shawl-acrylic-black-001` 的 normalized_facts 填充模板 → 对比 Meli 实际标题
2. 用 `leggings-spandex-acrylic-pads-pink-purple-001` 的 normalized_facts 填充模板 → 对比 Meli 实际标题
3. 用 `toalla-y-toallon-cotton-set-002` 的 normalized_facts 填充模板 → 对比 Meli 实际标题

## 改动文件清单

| 文件 | 操作 | 说明 |
|------|------|------|
| `src/core/title_engine.py` | 新建 | 槽位填充引擎 + 优先级降级 |
| `src/core/infer.py` | 修改 | 有 title_template 时走模板流程，否则回退 |
| `src/runtime/product_types/shawl.json` | 修改 | 加 title_template + title_slot_mapping |
| `src/runtime/product_types/leggings.json` | 修改 | 加 title_template + title_slot_mapping |
| `src/runtime/product_types/toalla-y-toallon.json` | 修改 | 加 title_template + title_slot_mapping |
| `src/runtime/dictionaries/size_schemes.json` | 可能修改 | 补 es-CL 标签 |
| `src/runtime/dictionaries/thermal_hints.json` | 可能修改 | 补 es-CL 标签 |
| `tests/test_title_engine.py` | 新建 | 7 个测试用例 |

## 不改动的文件

| 文件 | 原因 |
|------|------|
| `review.py` | localized_texts 结构不变 |
| `approve.py` | 透传逻辑不变 |
| `export_channel_input.py` | 透传逻辑不变 |
| `normalize.py` | 已有字典查表能力，title_engine 复用 |
| `normalizer.py` | 无需修改 |

## 风险与开放问题

1. **Sz 槽位的取值来源**：✅ 已确认 — 尺寸信息由用户在 intake 阶段输入，如果用户没有输入就不填充 Sz 槽位。不依赖 size_schemes 字典的 es-CL 标签，而是从 intake hard_facts 中的显式尺寸文本直接取值。

2. **D 槽位的通用性**：✅ 已确认 — 品类特有描述放在 per product_type 的 derived rules 里，当前方案已支持。

3. **LLM 润色的必要性**：✅ 已确认 — Phase 1 不加 LLM 润色，直接输出模板填充结果，观察效果后再加。

4. **zh-CN 标题**：✅ 已确认 — 中文标题保持 LLM 生成，不走模板。
