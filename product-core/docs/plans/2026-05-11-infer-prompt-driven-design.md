# Infer Prompt 硬编码字段驱动化 — 实现计划

> **For Hermes:** Use subagent-driven-development skill to implement this plan task-by-task.

**Goal:** 将 `_build_text_prompt`、`_build_image_prompt`、`_build_value_constraints`、`_build_copy_prompt` 中的硬编码字段列表和品类特定规则改为从 `product_type.json` 配置动态读取。

**Architecture:** 三处字段列表改为从 `allowed_text_fields` / `allowed_image_fields` 读取；两处品类规则从新增 `image_prompt_rules` / `copy_prompt_rules` 数组追加。所有更改是纯字符串处理，不改变逻辑结构。

**Tech Stack:** Python 3.12, JSON config, unittest

**Design doc:** `product-core/design/20-infer-prompt硬编码字段驱动化设计.md`

---

### Task 1: 更新 4 个 product type 配置（新增规则字段）

**Objective:** 为 shawl 配置填入产品特化规则，为 leggings/toalla-y-toallon/alfombras 写入空数组保底。

**Files:**
- Modify: `src/runtime/product_types/shawl.json`
- Modify: `src/runtime/product_types/leggings.json`
- Modify: `src/runtime/product_types/toalla-y-toallon.json`
- Modify: `src/runtime/product_types/alfombras.json`

**Step 1: 更新 shawl.json**

在 `field_policies` 之后、文件末尾 `}` 之前插入：

```json
  "image_prompt_rules": [
    "如果是围巾、披肩、披巾等平面织物，shape 优先使用 rectangular 或 circular，不要输出 square"
  ],
  "copy_prompt_rules": [
    "必须严格尊重标准化事实中的商品形态，不要把披肩写成夹克、裤子、裙子等其他品类。",
    "如果 likely_product_form=shawl，则 es-CL 标题优先使用 chal，不要使用 chaqueta。"
  ]
```

注意：现有文件 `field_policies` 是最后一个字段（末尾无逗号）。新增字段前要在 `field_policies` 的 `}` 后加逗号。两个新字段之间用逗号分隔，最后一条 `copy_prompt_rules` 末尾**不加逗号**。

**Step 2: 更新 leggings.json**

在 `field_policies` 后插入：

```json
  "image_prompt_rules": [],
  "copy_prompt_rules": []
```

**Step 3: 更新 toalla-y-toallon.json**

同 Step 2 位置。

**Step 4: 更新 alfombras.json**

同 Step 2 位置。

**Verify:** 用 `python3.12 -c "import json; json.load(open('src/runtime/product_types/shawl.json'))"` 验证每个 JSON 语法正确。

**Commit:**
```bash
cd /Users/huangweiding/Documents/CodexProject/mercado-ops/product-core/tool-src
git add src/runtime/product_types/
git commit -m "chore: add image_prompt_rules and copy_prompt_rules to product type configs"
```

---

### Task 2: 编写单元测试 — text prompt 字段动态化

**Objective:** 在现有 `test_infer_helpers.py` 中新增测试，验证 `_build_text_prompt` 输出字段来自 `allowed_text_fields` 而非硬编码。

**Files:**
- Modify: `tests/test_infer_helpers.py`

**Step 1: 写测试**

在 `InferHelpersTest` 类中新增方法：

```python
    def _make_minimal_intake(self, product_type: str) -> dict:
        return {
            "product_type": product_type,
            "input_text": {"name": "Test", "user_description": "Test"},
            "hard_facts": {},
        }

    def _assert_text_prompt_includes_only(self, prompt: str, expected_fields: list[str]) -> None:
        """Assert the prompt contains the field list line with exactly expected_fields."""
        # Find the line that starts with "输出字段只保留"
        for line in prompt.split("\n"):
            if line.startswith("输出字段只保留"):
                fields_str = line.replace("输出字段只保留 ", "").rstrip("。")
                actual = [f.strip() for f in fields_str.split(",")]
                self.assertEqual(set(actual), set(expected_fields))
                return
        self.fail("output field list line not found in text prompt")

    def _load_product_type(self, pt: str) -> dict:
        from runtime.config_loader import load_product_type
        return load_product_type(pt)

    def test_text_prompt_leggings_includes_secondary_material(self) -> None:
        from core.infer import _build_text_prompt
        intake = self._make_minimal_intake("leggings")
        config = self._load_product_type("leggings")
        prompt = _build_text_prompt(intake, config)
        self.assertIn("secondary_material", prompt)
        self.assertNotIn("usage_hint", prompt)

    def test_text_prompt_toalla_no_thermal_hint(self) -> None:
        from core.infer import _build_text_prompt
        intake = self._make_minimal_intake("toalla-y-toallon")
        config = self._load_product_type("toalla-y-toallon")
        prompt = _build_text_prompt(intake, config)
        self.assertNotIn("thermal_hint", prompt)
        self.assertIn("usage_hint", prompt)

    def test_text_prompt_alfombras_no_target_gender(self) -> None:
        from core.infer import _build_text_prompt
        intake = self._make_minimal_intake("alfombras")
        config = self._load_product_type("alfombras")
        prompt = _build_text_prompt(intake, config)
        self.assertNotIn("target_gender", prompt)
        self.assertIn("usage_hint", prompt)
```

**Step 2: 运行确认测试失败（因为代码仍硬编码）**

Run: `cd /Users/huangweiding/Documents/CodexProject/mercado-ops/product-core/tool-src && python3.12 -m unittest tests.test_infer_helpers.InferHelpersTest.test_text_prompt_toalla_no_thermal_hint -v`
Expected: FAIL — prompt still includes thermal_hint

---

### Task 3: 实现 `_build_text_prompt` 字段列表动态化

**Objective:** 将 L58-59 的硬编码字符串改为从 `product_type_config["allowed_text_fields"]` 读取。

**Files:**
- Modify: `src/core/infer.py:49-61`

**Step 1: 修改代码**

将 `_build_text_prompt` 函数中 L58-59 替换为：

```python
    allowed_fields = product_type_config.get("allowed_text_fields", [])
    fields_clause = f"输出字段只保留 {', '.join(allowed_fields)}。\n"
```

然后将 `return (...)` 中的硬编码行替换为 `fields_clause`。

完整修改后的函数：

```python
def _build_text_prompt(intake: dict[str, Any], product_type_config: dict[str, Any]) -> str:
    facts_focus = ", ".join(product_type_config["llm_inference_focus"]["text"])
    allowed_fields = product_type_config.get("allowed_text_fields", [])
    fields_clause = f"输出字段只保留 {', '.join(allowed_fields)}。\n"
    return (
        "你是一个通用商品事实推断助手。只输出严格JSON，不要解释。\n"
        f"product_type: {intake['product_type']}\n"
        f"关注字段: {facts_focus}\n"
        f"商品名称: {intake['input_text']['name']}\n"
        f"用户描述: {intake['input_text']['user_description']}\n"
        f"已知硬事实: {intake['hard_facts']}\n"
        f"{fields_clause}"
        f"{_build_value_constraints(product_type_config)}"
    )
```

**Step 2: 运行测试确认通过**

Run: `cd /Users/huangweiding/Documents/CodexProject/mercado-ops/product-core/tool-src && python3.12 -m unittest tests.test_infer_helpers.InferHelpersTest.test_text_prompt_toalla_no_thermal_hint -v`
Expected: PASS

Run all 3 text prompt tests:
Expected: 3/3 PASS

**Step 3: Commit**
```bash
git add src/core/infer.py
git commit -m "feat: make _build_text_prompt field list dynamic from allowed_text_fields"
```

---

### Task 4: 编写单元测试 — image prompt 字段动态化 + 规则追加

**Objective:** 新增测试验证 `_build_image_prompt` 输出字段来自 `allowed_image_fields`，且品类规则按配置追加。

**Files:**
- Modify: `tests/test_infer_helpers.py`

**Step 1: 写测试**

```python
    def test_image_prompt_shawl_includes_with_fringes(self) -> None:
        from core.infer import _build_image_prompt
        intake = self._make_minimal_intake("shawl")
        config = self._load_product_type("shawl")
        prompt = _build_image_prompt(intake, config)
        self.assertIn("with_fringes", prompt)
        self.assertNotIn("has_pockets", prompt)
        self.assertNotIn("waist_rise", prompt)

    def test_image_prompt_leggings_includes_has_pockets(self) -> None:
        from core.infer import _build_image_prompt
        intake = self._make_minimal_intake("leggings")
        config = self._load_product_type("leggings")
        prompt = _build_image_prompt(intake, config)
        self.assertIn("has_pockets", prompt)
        self.assertNotIn("with_fringes", prompt)

    def test_image_prompt_toalla_includes_style(self) -> None:
        from core.infer import _build_image_prompt
        intake = self._make_minimal_intake("toalla-y-toallon")
        config = self._load_product_type("toalla-y-toallon")
        prompt = _build_image_prompt(intake, config)
        self.assertIn("style", prompt)
        self.assertNotIn("shape", prompt)
        self.assertNotIn("with_fringes", prompt)

    def test_image_prompt_shawl_has_shape_rule(self) -> None:
        from core.infer import _build_image_prompt
        intake = self._make_minimal_intake("shawl")
        config = self._load_product_type("shawl")
        prompt = _build_image_prompt(intake, config)
        self.assertIn("rectangular", prompt)

    def test_image_prompt_leggings_no_shape_rule(self) -> None:
        from core.infer import _build_image_prompt
        intake = self._make_minimal_intake("leggings")
        config = self._load_product_type("leggings")
        prompt = _build_image_prompt(intake, config)
        self.assertNotIn("rectangular", prompt)
```

**Step 2: 运行确认测试失败**

Run: `python3.12 -m unittest tests.test_infer_helpers.InferHelpersTest.test_image_prompt_shawl_includes_with_fringes -v`
Expected: FAIL — prompt still has hardcoded field list

---

### Task 5: 实现 `_build_image_prompt` 字段动态化 + 规则追加

**Objective:** 将 L110 字段列表改为从 `allowed_image_fields` 读取，L111 规则改为从 `image_prompt_rules` 追加。

**Files:**
- Modify: `src/core/infer.py:104-112`

**Step 1: 修改代码**

将整个 `_build_image_prompt` 函数替换为：

```python
def _build_image_prompt(intake: dict[str, Any], product_type_config: dict[str, Any]) -> str:
    image_focus = ", ".join(product_type_config["llm_inference_focus"]["image"])
    allowed_fields = product_type_config.get("allowed_image_fields", [])
    image_rules = product_type_config.get("image_prompt_rules", [])
    fields_clause = f"输出字段只保留 {', '.join(allowed_fields)}。\n"
    rules_clause = "\n".join(image_rules)
    if rules_clause:
        rules_clause += "\n"
    return (
        "你是一个商品图片事实推断助手。只输出严格JSON，不要解释。\n"
        f"product_type: {intake['product_type']}\n"
        f"关注字段: {image_focus}\n"
        f"{fields_clause}"
        f"{rules_clause}"
    )
```

**Step 2: 运行测试确认通过**

Run: `python3.12 -m unittest tests.test_infer_helpers.InferHelpersTest.test_image_prompt_shawl_includes_with_fringes -v`
Expected: PASS

Run all 5 image prompt tests:
Expected: 5/5 PASS

**Step 3: Commit**
```bash
git add src/core/infer.py
git commit -m "feat: make _build_image_prompt dynamic from allowed_image_fields + image_prompt_rules"
```

---

### Task 6: 编写单元测试 — value constraints 由 allowed_text_fields 驱动

**Objective:** 验证 `_build_value_constraints` 仅对 `allowed_text_fields` 中同时有字典映射的字段生成约束。

**Files:**
- Modify: `tests/test_infer_helpers.py`

**Step 1: 写测试**

```python
    def test_value_constraints_toalla_no_target_gender(self) -> None:
        from core.infer import _build_value_constraints
        config = self._load_product_type("toalla-y-toallon")
        constraints = _build_value_constraints(config)
        self.assertNotIn("target_gender", constraints)

    def test_value_constraints_shawl_has_thermal_hint(self) -> None:
        from core.infer import _build_value_constraints
        config = self._load_product_type("shawl")
        constraints = _build_value_constraints(config)
        self.assertIn("thermal_hint", constraints)
```

**Step 2: 运行确认测试失败**

Run: `python3.12 -m unittest tests.test_infer_helpers.InferHelpersTest.test_value_constraints_toalla_no_target_gender -v`
Expected: FAIL — constraints still include target_gender

---

### Task 7: 实现 `_build_value_constraints` 字段动态化

**Objective:** 将 L74-77 的硬编码 `output_fields` 改为从 `allowed_text_fields` + `FIELD_TO_DICTIONARY` 交集推导。

**Files:**
- Modify: `src/core/infer.py:64-77`

**Step 1: 修改代码**

将 `output_fields` 的定义从硬编码列表改为：

```python
    allowed_text_fields = product_type_config.get("allowed_text_fields", [])
    output_fields = [f for f in allowed_text_fields if f in FIELD_TO_DICTIONARY]
```

完整函数修改后：

```python
def _build_value_constraints(product_type_config: dict[str, Any]) -> str:
    from core.normalize import FIELD_TO_DICTIONARY
    from runtime.config_loader import load_dictionary

    field_policies = product_type_config.get("field_policies", {})
    allowed_text_fields = product_type_config.get("allowed_text_fields", [])
    output_fields = [f for f in allowed_text_fields if f in FIELD_TO_DICTIONARY]

    lines = []
    for field in output_fields:
        dict_name = FIELD_TO_DICTIONARY.get(field)
        if not dict_name:
            continue
        try:
            entries = load_dictionary(dict_name)
            codes = [e["code"] for e in entries]
        except Exception:
            continue

        policy = field_policies.get(field, {}).get("mode", "reference")
        if policy == "strict":
            lines.append(f"{field} → 只从以下值中选择: {', '.join(codes)}")
        else:
            lines.append(
                f"{field} → 优先从以下值中选择: {', '.join(codes)}。"
                "以上都不匹配时可自定义。"
            )

    if lines:
        return "\n字段值约束:\n" + "\n".join(lines) + "\n"
    return ""
```

**Step 2: 运行测试确认通过**

Run: `python3.12 -m unittest tests.test_infer_helpers.InferHelpersTest.test_value_constraints_toalla_no_target_gender -v`
Expected: PASS

Run both value constraint tests:
Expected: 2/2 PASS

**Step 3: Commit**
```bash
git add src/core/infer.py
git commit -m "feat: make _build_value_constraints field list dynamic from allowed_text_fields"
```

---

### Task 8: 编写单元测试 — copy prompt 规则追加

**Objective:** 验证 `_build_copy_prompt` 按配置追加 `copy_prompt_rules`。

**Files:**
- Modify: `tests/test_infer_helpers.py`

**Step 1: 写测试**

```python
    def _make_normalized_fields_leggings(self) -> dict:
        return {
            "sale_format": {"normalized_code": "unit", "normalization_status": "mapped"},
            "target_gender": {"normalized_code": "female", "normalization_status": "mapped"},
            "main_material": {"normalized_code": "spandex", "normalization_status": "mapped"},
        }

    def test_copy_rules_appended_for_shawl(self) -> None:
        from core.infer import _build_copy_prompt
        intake = self._make_minimal_intake("shawl")
        config = self._load_product_type("shawl")
        normalized = self._make_normalized_fields_leggings()
        prompt = _build_copy_prompt(intake, config, normalized)
        self.assertIn("chal", prompt)
        self.assertIn("chaqueta", prompt)

    def test_copy_rules_empty_for_leggings(self) -> None:
        from core.infer import _build_copy_prompt
        intake = self._make_minimal_intake("leggings")
        config = self._load_product_type("leggings")
        normalized = self._make_normalized_fields_leggings()
        prompt = _build_copy_prompt(intake, config, normalized)
        self.assertNotIn("chaqueta", prompt)
```

**Step 2: 运行确认测试失败**

Run: `python3.12 -m unittest tests.test_infer_helpers.InferHelpersTest.test_copy_rules_empty_for_leggings -v`
Expected: FAIL — prompt still has hardcoded "chaqueta" rule

---

### Task 9: 实现 `_build_copy_prompt` 规则追加

**Objective:** 将 L157-158 的硬编码 shawl 规则改为从 `copy_prompt_rules` 读取并融入 `extra_rules` 流程。

**Files:**
- Modify: `src/core/infer.py:115-169`

**Step 1: 修改代码**

在 `extra_rules` 构建阶段追加 `copy_prompt_rules`：

找到 L134：
```python
    extra_rules: list[str] = []
```

在其后（L134 之后、if 判断之前）插入：

```python
    copy_rules = product_type_config.get("copy_prompt_rules", [])
    extra_rules.extend(copy_rules)
```

然后**删除** L157-158（"必须严格尊重标准化事实中的商品形态..." 和 "如果 likely_product_form=shawl..." 这两行）。

**Step 2: 运行测试确认通过**

Run: `python3.12 -m unittest tests.test_infer_helpers.InferHelpersTest.test_copy_rules_empty_for_leggings -v`
Expected: PASS

Run all copy rule tests:
Expected: 2/2 PASS

**Step 3: Commit**
```bash
git add src/core/infer.py
git commit -m "feat: make _build_copy_prompt rules dynamic from copy_prompt_rules"
```

---

### Task 10: 写向后兼容测试

**Objective:** 验证不含新字段的旧配置（如手动构造的测试配置）不报错。

**Files:**
- Modify: `tests/test_infer_helpers.py`

**Step 1: 写测试**

```python
    def _make_legacy_config(self, pt: str) -> dict:
        """Simulate a product_type config without image_prompt_rules / copy_prompt_rules."""
        from runtime.config_loader import load_product_type
        config = dict(load_product_type(pt))
        config.pop("image_prompt_rules", None)
        config.pop("copy_prompt_rules", None)
        return config

    def test_backward_compat_no_image_rules(self) -> None:
        from core.infer import _build_image_prompt
        intake = self._make_minimal_intake("leggings")
        config = self._make_legacy_config("leggings")
        # Should not raise
        prompt = _build_image_prompt(intake, config)
        self.assertIsInstance(prompt, str)
        self.assertTrue(len(prompt) > 0)

    def test_backward_compat_no_copy_rules(self) -> None:
        from core.infer import _build_copy_prompt
        intake = self._make_minimal_intake("leggings")
        config = self._make_legacy_config("leggings")
        normalized = self._make_normalized_fields_leggings()
        # Should not raise
        prompt = _build_copy_prompt(intake, config, normalized)
        self.assertIsInstance(prompt, str)
        self.assertTrue(len(prompt) > 0)
```

**Step 2: 运行确认通过**

Run: `python3.12 -m unittest tests.test_infer_helpers.InferHelpersTest.test_backward_compat_no_image_rules -v`
Expected: PASS

---

### Task 11: 运行全量测试 + 评估回归

**Objective:** 确认所有现有测试 + 新增测试全部通过，评估用例回归正常。

**Files:** （无）

**Step 1: 运行全量单元测试**

Run:
```bash
cd /Users/huangweiding/Documents/CodexProject/mercado-ops/product-core/tool-src
python3.12 -m unittest discover -s tests -p "test_*.py" -v
```

Expected: 全部 PASS（至少包括 test_infer_helpers, test_merge_suggestions, test_field_policies, test_value_constraints, test_title_engine 等）

**Step 2: 运行 eval runner 验证回归**

Run: `product-core eval run --task infer-copy-from-normalized-facts --model e2b`

Expected: 52 个 case 全部 contract_success = true

**Step 3: 提交最终 commit**
```bash
git add tests/test_infer_helpers.py
git commit -m "test: add unit tests for dynamic prompt fields and config-driven rules"
```
