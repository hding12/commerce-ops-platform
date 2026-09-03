# Catalog Model 校验与诊断指引

## 1. 适用场景

当需要确认某个正式商品的 canonical 层级是否稳定时，使用本指引。

这里的 `catalog_model` 是正式结构真相源，负责表达：

- `style -> color -> size`
- listing / color / size 级资产绑定
- `variant_key` 的正式归属

当前公开给运营/开发的能力是 **校验与诊断**，不是直接写入：

- `product model validate`
- `product model doctor`

当前没有：

- `product model rebuild`
- `product patch` 直接改 `catalog_model`
- 页面内编辑 `catalog_model`

---

## 2. 命令总览

在 `product-core` 工作区根目录执行：

```bash
cd /path/to/mercado-ops/product-core
```

### 2.1 校验单个商品

```bash
uv run --package product-core product-core product model validate --product-key <product_key>
```

### 2.2 批量校验全部商品

```bash
uv run --package product-core product-core product model validate --all
```

### 2.3 诊断单个商品

```bash
uv run --package product-core product-core product model doctor --product-key <product_key>
```

### 2.4 批量诊断全部商品

```bash
uv run --package product-core product-core product model doctor --all
```

返回码规则：

- `exit 0`：本次检查全部通过
- `exit 2`：至少一个商品失败，需继续处理

---

## 3. `validate` 和 `doctor` 的区别

### 3.1 `validate`

`validate` 只回答一件事：

`catalog_model` 作为正式结构真相，是否是自洽且可稳定投影的。

它会检查：

1. `catalog_model` 是否存在
2. `catalog_model` schema 是否合法
3. `catalog_model.product_key / category_key` 是否和商品主字段一致
4. 当前持久化的 `catalog_structure` 是否仍合法
5. `catalog_model` 是否能重新编译出合法 `catalog_structure`
6. 重新编译后的结构，是否与当前 `catalog_structure` 语义一致

适合：

- 发布前确认
- 大批量回填后的验收
- 开发修复后做回归校验

### 3.2 `doctor`

`doctor` 在 `validate` 基础上，再检查媒体控制面的运行状态。

额外会看：

1. `media_assets` 指向的文件是否真实存在
2. `catalog_model` 是否真的绑定了所有已注册资产
3. orphan media file 数量
4. 资产总量

适合：

- 页面有图不显示
- 结构看起来对，但资源丢失
- 做媒体改动后的完整健康检查

---

## 4. 输出结构说明

`validate` 的输出是 JSON，核心字段如下：

```json
{
  "product_key": "boxer-nino-001",
  "ok": true,
  "issues": [],
  "warnings": [],
  "model_report": {"ok": true, "errors": []},
  "current_structure_report": {"ok": true, "mapping_status": "ready"},
  "compiled_structure_report": {"ok": true, "mapping_status": "ready"},
  "roundtrip_report": {"ok": true, "errors": []},
  "summary": {
    "style_count": 5,
    "color_count": 29,
    "size_count": 29
  }
}
```

`doctor` 会再多两个块：

```json
{
  "validate_report": {...},
  "media_control_report": {
    "ok": true,
    "issues": [],
    "warnings": [],
    "orphan_file_count": 0,
    "asset_count": 145
  }
}
```

---

## 5. 常见失败类型与处理方式

### 5.1 `missing_catalog_model`

含义：

- 该商品还没有正式 `catalog_model`

处理：

- 这是写入缺口，不是浏览器问题
- 不要手工 patch `catalog_structure` 代替
- 交给开发使用 backfill / intake / approve 正式链补齐

### 5.2 `model: schema_version must be '2'`

含义：

- `catalog_model` 版本不对，或结构不是当前正式 schema

处理：

- 停止人工修改
- 交给开发迁移或重新生成

### 5.3 `model: Duplicate variant_key ...`

含义：

- 不同 style / color / size 路径里出现重复 `variant_key`

处理：

- 这是正式结构冲突
- 必须先做 key 去歧义，再允许继续编译/展示

### 5.4 `current_structure: ...`

含义：

- 当前落盘的 `catalog_structure` 已坏，和正式商品主字段或资产引用不一致

处理：

- 若 `compiled_structure_report.ok=true`，说明 `catalog_model` 仍是好的，问题在当前投影
- 若两者都坏，说明源模型本身也有问题

### 5.5 `roundtrip: ...`

含义：

- 从 `catalog_model` 重新编译出的结构，和当前落盘结构语义不一致

处理：

- 这通常说明当前结构是旧投影、手工残留，或历史脏数据
- 需要开发重新编译并回写，而不是继续人工读旧结构

### 5.6 `media_control: missing_media_file`

含义：

- `media_assets[].source_path` 已登记，但文件不存在

处理：

- 先恢复文件或重新上传替换
- 仅修页面兼容不算完成

### 5.7 `media_control: unbound_registered_asset`

含义：

- 某个 asset 已注册进 `media_assets`，但没有挂到 `catalog_model` 的任何 bucket

处理：

- 需要开发通过正式 media control 写接口重新绑定
- 不要只改磁盘文件名

---

## 6. 推荐操作顺序

### 6.1 单商品

```bash
uv run --package product-core product-core product model validate --product-key <product_key>
uv run --package product-core product-core product model doctor --product-key <product_key>
```

判断规则：

- `validate` 通过 + `doctor` 通过：可视为结构与媒体都健康
- `validate` 通过 + `doctor` 失败：结构对，但媒体资源或绑定异常
- `validate` 失败：先修结构真相，不要继续做页面排查

### 6.2 批量巡检

```bash
uv run --package product-core product-core product model validate --all
uv run --package product-core product-core product model doctor --all
```

适合：

- 大批量 backfill 后验收
- 新版编译器上线后回归
- 商品库巡检

---

## 7. 当前边界

当前命令只做“读与判定”，不做“写与修复”。

这样做是有意的：

- 避免运营把 `catalog_model` 当成可随意 patch 的数据块
- 保持 `catalog_model` 仍通过正式写链生成
- 把“验证”和“变更”明确分开

如果 `validate/doctor` 发现异常，下一步应根据异常类型决定：

- 走正式 media control 写链修复媒体绑定
- 走开发 backfill / approve 链修复 `catalog_model`
- 而不是临时 patch 浏览器读逻辑
