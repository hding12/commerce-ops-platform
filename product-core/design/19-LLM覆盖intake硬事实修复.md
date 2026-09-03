# LLM 覆盖 intake 硬事实 — 修复设计

## 问题

`_merge_suggestions()` 只保护 `hard_facts`（来自 `--fact` CLI 参数）不被 LLM 覆盖，但 `--sale-format` 和 `--units-per-pack` 是独立 CLI 参数，不在 `hard_facts` 中，因此 LLM 可以覆盖用户显式传入的值。

## 根因

数据通道分裂：
- `--fact brand=Genérica` → `intake["hard_facts"]["brand"]` → 受保护 ✅
- `--sale-format unit` → `intake["sale_format"]` → 不受保护 ❌

## 修复

### 方案

在 `_merge_suggestions` 中增加 `intake_fields` 参数，保护 `_CLI_PROVIDED_FIELDS` 列表中的字段。

### 优先级

```
hard_facts (--fact) > CLI fields (--sale-format) > LLM text > LLM image
```

`--fact` 优先级高于 `--sale-format`，当两者冲突时 `--fact` 胜出。

### 文件变更

| 文件 | 变更 |
|------|------|
| `src/core/infer.py` | `_merge_suggestions` 增加 `intake_fields` 参数；调用点传入 `intake_fields=intake` |
| `tests/test_merge_suggestions.py` | 新增 12 个测试 |

### 测试覆盖

12 个用例，覆盖：
- sale_format 受保护、units_per_pack 受保护
- 非 CLI 字段仍由 LLM 填充
- 图片推断字段同样受保护
- `--fact` 优先级高于 CLI 字段
- 不传 `intake_fields` 时向后兼容
- LLM 仍填充自由字段
