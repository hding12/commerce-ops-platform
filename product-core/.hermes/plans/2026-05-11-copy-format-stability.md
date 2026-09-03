# 文案输出格式稳定性 — 实施计划

> **执行方式：** 使用 subagent-driven-development 逐任务实现，每个任务含两阶段审查（spec 合规性 + 代码质量）。

**目标：** 修复文案输出格式不稳定问题，确保所有 LLM 模型稳定输出结构化 `{"locale": "text"}` 字典而非平铺字符串。

**技术栈：** Python 3.12, product-core CLI, LMStudio LLM backend

---

### Task 1: 修改 copy prompt 追加 JSON schema 示例

**Objective:** 在 `_build_copy_prompt()` 返回值末尾追加格式正例+反例

**Files:**
- Modify: `src/core/infer.py:101-116`（`_build_copy_prompt` 返回值）

**Step 1: 修改 `_build_copy_prompt`**

打开 `src/core/infer.py`，找到 `_build_copy_prompt` 函数（第 72-116 行）。在 return 语句的 f-string 末尾，`"如果 likely_product_form=shawl..."` 之后，追加以内容：

```
\n\n你必须严格按照以下 JSON 结构输出，不得更改字段名或层级：\n
{\n
  \"title\": {\"zh-CN\": \"中文标题\", \"es-CL\": \"Spanish title\"},\n
  \"short_description\": {\"zh-CN\": \"中文描述\", \"es-CL\": \"Spanish description\"}\n
}\n\n
禁止输出平铺字符串格式。错误示例——以下格式不允许：\n
{\"title\": \"中文标题 | Spanish title\"}         ← 错误：平铺字符串\n
{\"title\": \"中文标题 / Spanish title\"}         ← 错误：平铺字符串\n\n
每个字段必须是 {\"locale\": \"text\"} 字典，每个语言单独一个条目。\nes-CL 必须用西班牙语，zh-CN 必须用中文，不要混写。
```

**Step 2: 验证 prompt 生成**

Run:
```bash
cd /Users/huangweiding/Documents/CodexProject/mercado-ops/product-core/tool-src
python3.12 -c "
from src.core.infer import _build_copy_prompt
prompt = _build_copy_prompt(
    {'product_type': 'leggings', 'input_text': {'name': '打底裤', 'user_description': '标准款'}},
    {'copy_profile': {'description_focus': ['material'], 'title_must_include': ['product_type'], 'es_title_preferred_label': 'calza', 'es_title_should_include_if_present': ['color'], 'es_title_avoid_terms': []}},
    {'target_gender': {'normalized_code': 'female', 'normalization_status': 'mapped'}, 'color': {'normalized_code': 'black', 'normalization_status': 'mapped'}}
)
assert '你必须严格按照以下 JSON 结构输出' in prompt
assert '禁止输出平铺字符串格式' in prompt
print('✅ Prompt contains schema examples')
"
```

Expected: `✅ Prompt contains schema examples`

**Step 3: Commit**

```bash
cd /Users/huangweiding/Documents/CodexProject/mercado-ops/product-core/tool-src
git add src/core/infer.py 2>/dev/null || true
```

---

### Task 2: 新增 `_validate_copy_format` 后处理校验函数

**Objective:** 新增函数检测并修复平铺字符串格式，在 copy LLM 返回后立即调用

**Files:**
- Modify: `src/core/infer.py` — 新增函数 + 调用点

**Step 1: 新增 `_validate_copy_format` 函数**

在 `_build_copy_prompt` 函数之后（第 117 行附近），`_extract_field_suggestions` 之前，插入：

```python
import logging
import re

logger = logging.getLogger(__name__)


def _validate_copy_format(copy_result: dict) -> dict:
    """校验并修复 localized_text_suggestions 的格式。

    期望格式：每个字段（title, short_description）的值必须是
    {"zh-CN": "...", "es-CL": "..."} 字典。
    如果 LLM 返回平铺字符串，记录警告并尝试恢复。
    """
    for field in ["title", "short_description"]:
        value = copy_result.get(field)
        if value is None:
            continue
        if isinstance(value, dict):
            # 已是正确的字典格式
            continue

        if isinstance(value, str):
            # 平铺字符串——记录结构化日志
            logger.warning(
                "copy_format_fix field=%s raw=%s",
                field, value[:200],
            )
            # 尝试按常见分隔符拆分
            parts = re.split(r"\s*[|｜—–/-]\s*", value, maxsplit=1)
            if len(parts) == 2 and parts[0].strip() and parts[1].strip():
                copy_result[field] = {
                    "zh-CN": parts[0].strip(),
                    "es-CL": parts[1].strip(),
                }
            else:
                # 无法拆分——全量保留在 zh-CN
                copy_result[field] = {
                    "zh-CN": value.strip(),
                    "es-CL": "",
                }
        # 其他类型（list 等）保持原样，由下游处理
    return copy_result
```

**Step 2: 在 `run_infer` 中插入调用**

找到 `run_infer` 函数中调用 `client.chat_json()` 并拿到 `copy_result` 的位置（约第 238-248 行）。在 `except LLMError` 之前插入：

```python
copy_result = _validate_copy_format(copy_result)
```

整段变为：

```python
    copy_result = client.chat_json(
        model=task_models["copy"],
        ...
    )
    copy_result = _validate_copy_format(copy_result)  # ← 新增
except LLMError as exc:
```

**Step 3: 验证函数行为**

```bash
cd /Users/huangweiding/Documents/CodexProject/mercado-ops/product-core/tool-src
python3.12 -c "
from src.core.infer import _validate_copy_format
import json

# Test 1: correct dict format (pass-through)
r1 = _validate_copy_format({'title': {'zh-CN': '中文', 'es-CL': 'Span'}, 'short_description': {'zh-CN': '中文', 'es-CL': 'Span'}})
assert r1['title'] == {'zh-CN': '中文', 'es-CL': 'Span'}
print('✅ Test 1: dict format preserved')

# Test 2: flat string with pipe
r2 = _validate_copy_format({'title': '中文 | Spanish', 'short_description': '中文 | Spanish'})
assert r2['title'] == {'zh-CN': '中文', 'es-CL': 'Spanish'}
print('✅ Test 2: pipe delimiter split')

# Test 3: flat string with slash
r3 = _validate_copy_format({'title': '中文/Spanish', 'short_description': '中文/Spanish'})
assert 'zh-CN' in r3['title']
print('✅ Test 3: slash delimiter split')

# Test 4: flat string with no delimiter (fallback)
r4 = _validate_copy_format({'title': 'JustOneString', 'short_description': 'JustOneString'})
assert r4['title']['zh-CN'] == 'JustOneString'
assert r4['title']['es-CL'] == ''
print('✅ Test 4: fallback keeps full text')

# Test 5: None value (skip)
r5 = _validate_copy_format({'title': None, 'short_description': None})
assert r5['title'] is None
print('✅ Test 5: None preserved')

print('\n✅ All format validation tests passed')
"
```

**Step 4: Commit**

```bash
cd /Users/huangweiding/Documents/CodexProject/mercado-ops/product-core/tool-src
git add src/core/infer.py
```

---

### Task 3: 扩展 eval_runner 支持 stress task

**Objective:** 使 `eval_runner.py` 能处理 `infer-copy-format-stress` task_id

**Files:**
- Modify: `src/core/eval_runner.py:192-208`

**Step 1: 扩展 `_run_case` — 添加 stress 分支**

在 `elif request.task_id == "infer-copy-from-normalized-facts":` 分支之后，`else:` 之前，添加：

```python
        elif request.task_id == "infer-copy-format-stress":
            # Same logic as infer-copy-from-normalized-facts, but dedicated
            # task for format stability regression testing
            normalized = {
                key: {
                    "normalized_code": value,
                    "normalization_status": "mapped",
                }
                for key, value in case["input"]["normalized_facts"].items()
            }
            prompt = _build_copy_prompt(intake, product_type_config, normalized)
            output = client.chat_json(
                model=request.model,
                temperature=request.temperature,
                messages=[
                    ChatMessage(role="system", content="你是一个商品多语言文案生成助手，只输出JSON。"),
                    ChatMessage(role="user", content=prompt),
                ],
            )
            output = _validate_copy_format(output)
            output_copy = output
```

**Step 2: 核实 `_run_case` 的 `_assess_case` 流程**

确保 `_assess_case` 函数（第 230 行）的 `expected_rules` 分支对 stress task 正常工作。现有的第 242 行检查 `case["expected_rules"]`，stress 的 case 文件包含此字段，所以无需修改。

**Step 3: 验证加载**

Run:
```bash
cd /Users/huangweiding/Documents/CodexProject/mercado-ops/product-core/tool-src
python3.12 -m src.cli.main eval dataset-summary
```

Expected: `stress` 下有 `infer-copy-format-stress: 8` 条目

**Step 4: Commit**

---

### Task 4: 验证 52 个 eval fixture 完整性

**Objective:** 确认所有 fixture JSON 文件有效且能被 eval runner 加载

**Files:**
- 已生成（由 gen_52_eval_cases.py 创建）

**Step 1: 校验 JSON 合法性**

Run:
```bash
cd /Users/huangweiding/Documents/CodexProject/mercado-ops/product-core/tool-src
python3.12 -c "
import json, glob, os

cases = glob.glob('tests/fixtures/evals/**/case-*.json', recursive=True)
errors = 0
for path in cases:
    with open(path) as f:
        try:
            data = json.load(f)
            assert 'case_id' in data
            assert 'task_id' in data
            assert 'input' in data
        except (json.JSONDecodeError, AssertionError) as e:
            print(f'❌ {path}: {e}')
            errors += 1

copy_cases = [p for p in cases if 'infer-copy' in p or 'format-stress' in p]
print(f'Total cases: {len(cases)}')
print(f'Copy-related cases: {len(copy_cases)}')
print(f'Errors: {errors}')
"
```

Expected: `Errors: 0`, `Copy-related cases: 52`

**Step 2: 验证数据集总量**

Run:
```bash
cd /Users/huangweiding/Documents/CodexProject/mercado-ops/product-core/tool-src
python3.12 -m src.cli.main eval dataset-summary
```

Expected: 汇总包含 leggings(12), shawl(12), toalla(12), alfombras(8) 的 copy cases + stress(8)

---
