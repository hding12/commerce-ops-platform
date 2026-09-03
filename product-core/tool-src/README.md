# product-core tool-src

本目录是通用商品管理项目的源码区。

## 目录说明
- `src/cli/`：命令行入口。
- `src/core/`：通用商品主数据逻辑。
- `src/adapters/`：渠道或外部格式适配层。
- `src/runtime/`：运行时支撑逻辑。
- `tests/`：测试目录。

## 当前原则
- 先保留最小源码骨架。
- 不直接写入 Mercado Libre 专属运营逻辑。

## 当前已落的样例资产
- `src/runtime/product_types/`
  - 首批 `leggings.json`
  - 首批 `shawl.json`
  - `toalla-y-toallon.json`
- `src/runtime/dictionaries/`
  - 颜色、图案、形状、材质、售卖形式、商品形态、性别、季节用途、保暖提示、尺码方案最小字典
- `tests/fixtures/evals/`
  - `leggings/` 与 `shawl/` 的首批评估样例

## 当前已落的最小代码骨架
- `pyproject.toml`
- `src/cli/main.py`
- `src/core/intake.py`
- `src/core/infer.py`
- `src/core/normalize.py`
- `src/core/review.py`
- `src/core/approve.py`
- `src/core/title_engine.py`
- `src/core/product_patch.py`
- `src/runtime/config_loader.py`
- `src/runtime/draft_store.py`
- `src/runtime/llm_client.py`
- `src/runtime/normalizer.py`
- `src/runtime/paths.py`
- `src/runtime/product_store.py`
- `tests/test_runtime_config.py`
- `tests/test_intake.py`
- `tests/test_normalize.py`
- `tests/test_review.py`
- `tests/test_infer_helpers.py`
- `tests/test_review_copy.py`
- `tests/test_infer_models.py`
- `tests/test_llm_client.py`
- `tests/test_approve.py`
- `tests/test_title_engine.py`

## 当前可用命令
- `product-core runtime list-product-types`
- `product-core runtime list-dictionaries`
- `product-core draft intake`
- `product-core draft infer`
- `product-core draft review`
- `product-core draft approve`
- `product-core export channel-input`
- `product-core product patch`
- `product-core eval dataset-summary`
- `product-core eval run-task`

## `--products-root` 临时/备份商品根目录

`--products-root DIR` 是根级参数，必须放在根命令后、`product` 前。`DIR` 指向
`state/products` 目录本身（或其结构一致的备份/临时副本），不是 `workspace`，也不是
`workspace/state`。目录布局必须是：

```text
DIR/
  <product-key>/
    product.json
```

正确示例：

```bash
product-core --products-root /tmp/products product model doctor --all
```

使用 workspace 的启动方式时，参数位置仍然不变：

```bash
uv run --package product-core product-core --products-root /tmp/products product model doctor --all
```

当前支持显式商品根目录的命令：

- `product structure validate|doctor|rebuild`：单商品 `--product-key <key>` 或全部商品 `--all`
- `product model validate|doctor`：单商品 `--product-key <key>` 或全部商品 `--all`
- `product model reconcile`：重复 `--product-key <key>` 组成显式批次，或使用 `--all`；
  默认 dry-run，`--apply` 时必须提供备份目录和执行者
- `product media inspect|tree|doctor|orphans`：单商品 `--product-key <key>`，可加 `--json`

其中 `validate`、`doctor`、`media inspect/tree/orphans` 是只读巡检；`structure rebuild` 会写入
选定的 `DIR`。`model reconcile` 默认只读，只有显式传入 `--apply --backup-root ...
--reconciled-by ...` 才会写入，并在写前自动备份、写后 Doctor 失败时自动回滚。媒体写操作（包括
`media normalize/replace/set-role/reorder/remove/gc`）、`product patch`、Paris 相关命令、
`draft approve` 和 `export channel-input` 仍不支持临时根目录。任何不支持的命令带上
`--products-root` 都会明确返回 `2`，并拒绝访问默认商品库。

只读 Doctor 应针对备份或临时副本执行，不要把正式库作为临时诊断根目录，也不要用诊断结果
直接覆盖正式库：

```bash
BACKUP_PRODUCTS=/path/to/backup/products

product-core --products-root "$BACKUP_PRODUCTS" product structure doctor --all
product-core --products-root "$BACKUP_PRODUCTS" product model doctor --all
product-core --products-root "$BACKUP_PRODUCTS" product media doctor --product-key <key> --json
```

`BACKUP_PRODUCTS` 的最后一层必须就是商品根目录；例如备份布局为
`.../workspace/backups/product-catalog/<timestamp>/products` 时，参数应指向最后的
`products` 目录。

## 当前验收记录（2026-08-25）

- `tool-src`：`552 passed / 1 skipped`
- `app-src`：`119 passed`
- 正式商品 structure Doctor：`23 / 23 OK`，0 issues，0 orphan
- 正式商品 model Doctor：`23 / 23 OK`

## uv 工作区运行

在 `product-core` 根目录执行：

```bash
uv sync --all-packages
uv run --package product-core product-core runtime list-product-types
uv run --package product-core pytest tool-src/tests
uv run --package product-core-app pytest app-src/tests
```

`tool-src` 与 `app-src` 共用根目录的 `uv.lock`；测试工具只通过各自的 `dev` dependency group 安装，不进入 CLI 的正式运行依赖。

### Canonical Catalog Structure

`product-core` 现在内置正式商品层级结构 `catalog_structure`，作为 `product.json` 中 `品类 -> 商品 -> style -> 颜色变体` 的唯一正式表达。

**命令：**
- `product-core product structure rebuild --product-key <key>` — 为单个商品重建结构
- `product-core product structure rebuild --all` — 批量重建所有商品
- `product-core product structure validate --product-key <key>` — 校验结构，就绪/退化返回 0，失效/缺失返回 2
- `product-core product structure validate --all` — 批量校验所有商品
- `product-core product structure doctor --product-key <key>` / `--all` — 诊断结构问题
- `product-core product model validate|doctor --product-key <key>` / `--all` — 校验或诊断 canonical `catalog_model`
- `product-core product model reconcile --product-key <key>` — 只读预演历史标签对账；
  使用 `--apply --backup-root <dir> --reconciled-by <actor>` 才正式写入
- `product-core product media inspect|tree|doctor|orphans --product-key <key>` — 单商品媒体只读巡检

**行为规则：**
- 读侧默认只读 `catalog_structure`，不再从 `media_assets` 推断层级
- `export channel-input` 要求结构存在且合法，否则直接报错
- `product patch` 禁止直接修改 `catalog_structure` 顶级
- 旧字段（`media_assets`、`variants`）保留为兼容层，不删除

**三阶段迁移：**
1. 回填：`rebuild --all` 给所有商品补 `asset_key` + `catalog_structure`
2. 切换：CLI / export / API / Web 统一切到 `catalog_structure`
3. 收紧：结构缺失时 fail-fast，不允许静默回退

## `draft infer` 当前支持
- `--model`：全局默认模型
- `--text-model`：覆盖文本事实推断模型
- `--image-model`：覆盖图片事实推断模型
- `--copy-model`：覆盖文案生成模型

## TODO

### 主数据与草稿能力
- 补 `product show`：读取正式 `product.json` 并输出摘要。
- 补 `draft show`：快速查看 `intake / inference / review / approval` 当前状态。
- 补 `draft list`：列出已有草稿及其阶段状态。
- 补 `draft approve` 的版本升级策略：当前始终写 `version = 1`，后续要支持商品二次审核后的版本递增。

### LLM 推断与标准化
- 继续扩充 `product_types/`：当前只覆盖 `leggings` 和 `shawl`，后续需支持更多商品原型。
- 继续扩充标准化字典：当前仅覆盖首批颜色、图案、形状、材质、性别、售卖形式等，后续需增加更多内部码与别名。
- 增加 `product_type` 级文案约束：按商品原型细化标题禁用词、文案风格和重点字段。
- 增加评估命令：把现有 `tests/fixtures/evals/` 变成可运行的模型对照评估 CLI。
- **【高优】改进 infer prompt**：copy prompt 加严格 JSON 格式示例防平铺字符串；文本事实 prompt 收紧输出值域减少变种；动态从 product type 配置生成 prompt 输出字段约束，不再硬编码。详见 `design/14-推断流程改进提案.md`。
- **【中优】改进 merge 逻辑**：`_merge_suggestions` 不应让 LLM 覆盖 intake 顶层传入的字段（sale_format, units_per_pack 等）。详见 `design/14`。
- **【低优】考虑将部分字段改为 intake 硬事实**：thermal_hint、size_scheme_hint 等字段每次 infer 值都不稳定，改为 intake `--fact` 传入更可靠。详见 `design/14`。
- **【高优】标题模板工程化**：✅ 已实现。`title_engine.py` 提供确定性槽位填充 + 优先级降级裁剪 + LLM 润色（性数配合修正）+ 安全校验。三个品类（shawl/leggings/toalla-y-toallon）已配置 title_template。详见 `design/15-标题模板工程化设计.md`。

### 导出层
- 补 `export channel-input` 的更多渠道支持：当前只支持 `mercado-libre`。
- 为导出层补稳定测试用例：增加基于真实 `product.json` 的回归快照。
- 增加 `channel_hints` 生成能力：当前只输出最小 `category_path_hint`，后续可补更多通用提示字段。

### 运行时修正（Product Patch）
- ✅ **Product Patch 已完成**：`product-core product patch` 提供了 approve 后受控、可审计的局部更新能力。
  - 白名单路径：`localized_texts.*`、`detail_content.*`、`attributes.*.value`
  - 禁止路径：product_key / version / status / origin / media_assets / variants / sale_format / units_per_pack / product_type / title_debug / detail_debug
  - 支持 dry-run：校验路径 + 输出 diff，不下盘
  - 每次 patch 自动 version += 1
  - patch log 写入 `workspace/products/<key>/patches/<timestamp>.json`
  - 复合字段（feature_bullets/sections/faq）要求 JSON 值

### 变体与媒体
- 设计并实现正式 `variants` 入库链路：当前两个真实案例都以 `variants = []` 收敛，还没进入通用多变体主数据。
- 增加媒体资产更细的角色与关系：当前只保留 `hero/detail`，后续要支持正面、背面、细节图、颜色图等角色。
- 增加同一商品多图片、多颜色候选的 intake 与审核流程。
