# 文本推理字段值稳定性 — 实施计划

> **执行方式：** 直接实现，逐任务执行

**目标：** 文本事实字段输出值稳定，strict 字段输出只从字典选择，reference 字段接受自定义值

**前置：** 设计文档 `design/18-文本推理字段值稳定性设计.md`

---

### Task 1: 各 product type 追加 field_policies

**Files:**
- Modify: `src/runtime/product_types/leggings.json`
- Modify: `src/runtime/product_types/shawl.json`
- Modify: `src/runtime/product_types/toalla-y-toallon.json`
- Modify: `src/runtime/product_types/alfombras.json`

为每个 product type 追加 `field_policies` 字段：

```json
"field_policies": {
  "sale_format": {"mode": "strict"},
  "target_gender": {"mode": "strict"},
  "thermal_hint": {"mode": "strict"},
  "main_material": {"mode": "reference"},
  "likely_product_form": {"mode": "reference"},
  "season_usage": {"mode": "reference"},
  "size_scheme_hint": {"mode": "reference"},
  "color": {"mode": "reference"},
  "pattern": {"mode": "reference"}
}
```

legings 额外加 secondary_material, shape 为 reference。

**Verify:**
```bash
cd /Users/huangweiding/Documents/CodexProject/mercado-ops/product-core/tool-src
python3.12 -m src.cli.main runtime list-product-types
# 确认所有 4 个类型都能正常加载
```

---

### Task 2: 实现 `_build_value_constraints()` + 注入 prompt

**Files:**
- Modify: `src/core/infer.py` — 新增 `_build_value_constraints()` + 修改 `_build_text_prompt`

**Step 1: 新增函数**

```python
def _build_value_constraints(product_type_config: dict[str, Any]) -> str:
    """根据字段策略和字典内容，生成值约束文本注入 prompt。"""
    from core.normalize import FIELD_TO_DICTIONARY
    from runtime.config_loader import load_dictionary
    
    field_policies = product_type_config.get("field_policies", {})
    output_fields = [
        "sale_format", "units_per_pack", "target_gender", "main_material",
        "season_usage", "size_scheme_hint", "thermal_hint", "likely_product_form",
    ]
    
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
            lines.append(f"{field} → 优先从以下值中选择: {', '.join(codes)}。以上都不匹配时可自定义。")
    
    if lines:
        return "\n字段值约束:\n" + "\n".join(lines) + "\n"
    return ""
```

**Step 2: 改 `_build_text_prompt`**

在返回值末尾追加 `_build_value_constraints(product_type_config)`。

**Step 3: 验证**

```python
prompt = _build_text_prompt(...)
assert "字段值约束" in prompt
assert "只从以下值中选择" in prompt
assert "优先从以下值中选择" in prompt
```

---

### Task 3: 修改 review.py 按 field_policies 处理 unmapped

**Files:**
- Modify: `src/core/review.py` — blocking_missing_fields 按策略过滤

**Step 1: 读取 field_policies**

在 `build_review` 函数中，加载 product_type_config 后读取 field_policies。

**Step 2: 修改 blocking_missing_fields 生成逻辑**

当前（第 60 行）：
```python
blocking_missing_fields = sorted(unmapped_fields.keys())
```

改为：
```python
field_policies = config.get("field_policies", {})
blocking_missing_fields = sorted(
    field_name
    for field_name in unmapped_fields
    if field_policies.get(field_name, {}).get("mode") == "strict"
)
```

reference 字段的 unmapped → 不加入 blocking，但保留在 unmapped_fields 中供人工检查。

**Step 3: 修改 `normalized_passed` 的构建**

当前 reference 字段 unmapped 时不在 `normalized_passed` 中。需要加入 passthrough：

```python
# 在 normalized_passed 构建后，补充 reference 字段的 passthrough
for field_name, payload in unmapped_fields.items():
    if field_policies.get(field_name, {}).get("mode") != "strict":
        normalized_passed[field_name] = {
            "value": payload.get("raw_value"),
            "source": payload.get("source"),
            "confidence": payload.get("confidence"),
            "field_name": field_name,
            "raw_value": payload.get("raw_value"),
            "normalized_code": payload.get("raw_value"),
            "normalization_status": "passthrough",
        }
```

**Verify:**
```bash
cd /Users/huangweiding/Documents/CodexProject/mercado-ops/product-core/tool-src
python3.12 -m src.cli.main draft review --draft-id <existing-draft>
# 确认 blocking_missing_fields 中不再包含 reference 字段
```

---

### Task 4: dictionary add CLI

**Files:**
- Create: `src/core/dictionary_cli.py`
- Modify: `src/cli/main.py` — 新增 `dictionary` 子命令组

**Step 1: 创建 `dictionary_cli.py`**

```python
"""Dictionary CLI: list, show, add, remove dictionary entries."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from runtime.config_loader import load_dictionary, list_dictionaries
from runtime.paths import dictionaries_root


def cmd_list() -> None:
    names = list_dictionaries()
    for name in names:
        entries = load_dictionary(name)
        print(f"{name}: {len(entries)} entries")


def cmd_show(name: str) -> None:
    entries = load_dictionary(name)
    for e in entries:
        code = e["code"]
        labels = ", ".join(f"{k}: {v}" for k, v in e.get("labels", {}).items())
        aliases = ", ".join(e.get("aliases", [])[:5])
        print(f"  {code}")
        print(f"    labels: {labels}")
        print(f"    aliases: {aliases}")
        print()


def cmd_add(name: str, code: str, labels: dict[str, list[str]], aliases: list[str]) -> None:
    path = dictionaries_root() / f"{name}.json"
    entries = json.loads(path.read_text(encoding="utf-8"))
    
    # Check duplicate
    if any(e["code"] == code for e in entries):
        print(f"ERROR: code '{code}' already exists in dictionary '{name}'", file=sys.stderr)
        sys.exit(1)
    
    entry: dict[str, Any] = {"code": code}
    if labels:
        entry["labels"] = labels
    if aliases:
        entry["aliases"] = aliases
    
    entries.append(entry)
    path.write_text(
        json.dumps(entries, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"Added '{code}' to dictionary '{name}'")


def cmd_remove(name: str, code: str) -> None:
    path = dictionaries_root() / f"{name}.json"
    entries = json.loads(path.read_text(encoding="utf-8"))
    before = len(entries)
    entries = [e for e in entries if e["code"] != code]
    if len(entries) == before:
        print(f"ERROR: code '{code}' not found in dictionary '{name}'", file=sys.stderr)
        sys.exit(1)
    path.write_text(
        json.dumps(entries, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"Removed '{code}' from dictionary '{name}'")
```

**Step 2: 注册 CLI 子命令**

在 `cli/main.py` 的 `build_parser()` 中添加 `dictionary` 子命令组。

**Verify:**
```bash
cd /Users/huangweiding/Documents/CodexProject/mercado-ops/product-core/tool-src
python3.12 -m src.cli.main dictionary list
python3.12 -m src.cli.main dictionary show sale_formats
python3.12 -m src.cli.main dictionary add sale_formats --code half_dozen
python3.12 -m src.cli.main dictionary remove sale_formats --code half_dozen
```

---

### Execution

按 Task 1 → 2 → 3 → 4 顺序直接实现。
