# Mercado Ops 协作说明

## 工作区定位
- 当前目录是 Mercado Ops 主项目目录。
- 当前目录位于多项目工作区内，根目录包含独立的全局 `Agent.md`。
- 当前目录本身不是 Git 仓库。
- `tool-src/` 是唯一源码区，后续单独初始化 Git。

## 目录规则
- `design/` 只放方案文档，不放可执行代码。
- `tool-src/` 只放工具源码与测试。
- `workspace/` 只放运行时文件，例如 token、日志、缓存、导出文件，不作为源码目录使用。
- `workspace/state/<store_key>/` 根目录只放稳定状态文件。
- 商品上架、图片上传、属性试验、更新请求等实验性快照，默认进入 `workspace/state/<store_key>/listing-tests/`，不要继续堆在店铺根目录。

## 文档语言
- 所有方案文档必须使用中文编写。
- 设计说明、架构文档、接入文档、运行说明统一使用中文。
- 源码中的目录名、模块名、命令名可以保留英文。

## 工作方式
- 任何接入 Mercado Libre 的新增工作，先补 `design/`，再进入 `tool-src/`。
- 当前阶段只做框架，不提前展开数据库、消息队列、部署平台等实现细节。
- 当前产品定位为内部自用运营工具，不考虑 SaaS 化或第三方卖家服务。
- OAuth 授权回调中转服务已拆分到同级独立项目 `../mercado-oauth-callback/`。
- 通用商品主数据已拆分到同级独立项目 `../product-core/`。
- 原始商品素材归一已拆分到同级独立项目 `../product-ingest/`。
- 平台标题限制属于 `mercado-ops` 职责。若 `product-core` 输出完整标题，`mercado-ops` 负责按 Mercado Libre 规则派生最终发布标题，不应反向把平台长度限制回灌为通用主标题规则。

## CLI 命令

### 商品管线

```bash
# 从 product-core export 生成 publish 工作稿
mercado-ops publish prepare --store-key jingjing-mlc --input <channel-input-path>

# 查询品类信息
mercado-ops publish category-info --store-key jingjing-mlc --category-id MLC6428

# 创建尺码表
mercado-ops publish create-size-chart --store-key jingjing-mlc --category-id MLC6428 ...

# 创建/更新 listing
mercado-ops publish create --store-key jingjing-mlc --product-key girls-briefs-001 \
  --target-net 2000 --with-pause --description "..." \
  --color-map 'variant_key=MeliColorName' \
  --dry-run --workspace-dir <path>

# 关闭 listing
mercado-ops publish close --store-key jingjing-mlc --item-id MLC3969xxxxxx

# 更新描述（可选同步回 product-core store）
mercado-ops publish description --store-key jingjing-mlc --item-id MLC3969xxxxxx \
  --product-key <pk> --text "..."
```

### publish create 参数
- `--color-map`：variant_key → Meli COLOR 名称映射。可重复传。如果不传，variant_key 会被 `.capitalize()` 处理（首字母大写其余小写），非标准 COLOR 值会被 Meli 接受为自定义值
- `--with-pause`：创建后暂停商品（默认 active）
- `--dry-run`：预览 payload 不上传不 POST
- `--amend`：更新已有 listing（PUT 模式）。自动从 `listing-tests/<product_key>/create/create-response.json` 读取 item_id（兼容旧路径）
- `--workspace-dir`：指定 workspace 路径（默认为 ../workspace）

### publish create 证据路径
从 v2026-05 开始，CREATE API 的响应证据写入统一路径：
```
workspace/state/<store>/listing-tests/<product_key>/create/create-response.json
```
旧格式 `listing-tests/<topic>/create-response.json` 在 amend 读取时自动兼容回退。

### publish prepare 合并式更新
重复运行 `publish prepare` 不会清空已收敛的中间状态。
以下字段来自渠道输入，被覆盖更新：
- `channel_input_path`、`prepared_at`、`site_id`、`product_type`
- `category_path_hint`、`localized_texts`、`facts`、`media_assets`、`variant_candidates`

以下字段被保留（不因重新 prepare 而丢失）：
- `category_id`、`listing_type_id`、`price_strategy`、`shipping_strategy`
- `attribute_cache`、`picture_uploads`、`size_chart`、`meli_payload_draft`

### 运营命令

```bash
mercado-ops insights --store-key jingjing-mlc --period day
mercado-ops orders shipments --store-key jingjing-mlc
mercado-ops auth prepare --store-key jingjing-mlc
```

## 已知边界与陷阱

### warranty 字段
Meli API 已废弃 `warranty` 字段。`PUT /items/{id} {"warranty": "..."}` 返回 400 `"item.warranty.not_updatable"`。保修信息只能写在 description 文本中。
CLI 的 `--warranty` 参数保留不做前置校验（兼容旧脚本），但该字段**不进入最终 Meli payload**。
`publish create` 构建 payload 时不包含 warranty 字段。如需设置保修说明，请使用 `--description` 参数或后续 `publish description` 命令。

### 图片限制
- `max_pictures_per_item` = 12（listing 级）
- `max_pictures_per_item_var` = 10（变体级）
- publish_create.py 已自动 capped picture_ids 到 10

### 变体图片分配
带 `variant_key` 的图片只进变体级 `picture_ids`，不进 listing 级 `pictures` 数组。如果所有图片都有 variant_key，listing 级自动 fallback 为每组选一张代表图。因此 listing-level `pictures` 的数量等于唯一 variant group 数量，不是总图片数。

### size_chart 标准格式
`publish-draft` 中的 `size_chart` 字段使用以下规范格式：
```json
{"grid_id": "5682895", "rows": {"M": {"row_id": "5682895:1"}}}
```
- `grid_id`：Meli SIZE_GRID ID
- `rows`：字典，key 为尺寸名称（如 M、L、XL），value 包含 `row_id`
- `row_id`：Meli SIZE_GRID_ROW ID，格式 `${grid_id}:${row_index}`

旧格式 `{grid_id, row_id}`（pre-2026-05）在运行时自动转换为规范格式，默认尺寸名 "M"。
`create-size-chart` 命令现已按规范格式输出，`row_id` 不再作为顶层字段。


MLC6428（Calzón Niña）要求 GENDER="Niñas"。不要设 `target_gender=female`（会映射为 "Mujer"）。正确做法是删除 target_gender fact，让代码走 `"niña" in model` 分支。

### 发布后操作
publish create 完成后自动执行 sync-back：从 Meli API 读取实际值（COLOR、title、item_id）写回 product-core store。但通过 `publish description` 或 `publish close` 做的修改，只在传 `--product-key` 时回写。

### COLOR 值可以自定义
Meli COLOR 不限于预定义值列表，可以传任意自定义字符串。常用于在 COLOR 字段中包含购买说明文字。发布时会有 warning "not in Meli COLOR values"，不影响创建。

### 图片上传进度
publish create 的 upload 阶段会输出进度日志：
```
[upload] 67 media assets — 0 already uploaded, 67 to upload
[upload] [3/67] 2.5s  id=xxx  hero.png (variant_group)
[upload] done: 67/67 uploaded in 198s
```

## 与 product-ingest 的桥接

从 `product-ingest` 的 `output/metadata.manifest.json` 到 product-core intake 之间有一个适配器 `../product-ingest/product_core_adapter.py`。当前正式路径是：

```python
from product_core_adapter import prepare_intake, ExportConfig
from core.intake import create_intake

# 从 product-ingest 运行态 output/ 读取稳定输入
req = prepare_intake(output_dir, ExportConfig(product_type="girls_briefs"))
draft_id, path = create_intake(req)
```

正式边界：
- `product-ingest` 负责原始目录扫描、文档候选归一、图片整理和 `metadata.manifest.json` 产出。
- `product-core` 负责 intake、推断、审核和通用主数据。
- `mercado-ops` 只消费下游稳定输入，不再直接理解原始脏目录。

兼容说明：
- 历史文档里出现的 `image-prep/export_adapter.py`、`image_prep.py`、`workspace/batches/` 都属于旧路径，只供回溯，不再作为当前实现依据。
