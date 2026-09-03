# Catalog Structure 补结构操作指引

## 1. 适用场景

当正式商品在浏览器中出现以下现象时，通常需要补结构：

- 商品详情页显示 `Catalog Structure Not Available`
- 商品详情接口返回 `409`
- 商品在目录中显示为 `structure_error`
- 新入库商品未按 `品类 -> 商品 -> style -> 颜色变体` 正常展示

根因通常是该商品的 `product.json` 缺少或携带了无效的 `catalog_structure`。

---

## 2. 当前是否有“补结构接口”

有，但当前只有 **CLI 接口**，没有 Web 页面内编辑，也没有 HTTP 写接口。

当前可用：

- `product structure validate|doctor|rebuild`
- `product model validate|doctor|reconcile`
- `product media inspect|tree|doctor|orphans`

当前不可用：

- 页面按钮补结构
- `product patch` 直接改 `catalog_structure`
- API `POST /...` 方式补结构

### 2.1 `--products-root` 的位置和目录含义

`--products-root` 是 CLI 根解析器参数。它必须放在可执行入口
`product-core` 后、首个业务子命令（例如 `product`）前：

```bash
product-core --products-root /tmp/catalog-doctor/products product structure doctor --all
```

这里的 `DIR` 指 **`products` 目录本身**，不是它的父目录，也不是整个
`workspace` 或 `workspace/state`。例如正式目录通常是：

```text
/Users/huangweiding/Documents/CodexProject/mercado-ops/product-core/workspace/state/products
```

下面两种写法都不正确，会被参数解析器拒绝并退出 `2`：

```bash
product-core product --products-root /tmp/catalog-doctor/products structure doctor --all
product-core product structure --products-root /tmp/catalog-doctor/products doctor --all
```

省略 `--products-root` 时，CLI 保留旧行为并访问默认正式商品目录。临时目录、
快照或恢复目录必须显式传入该参数；不要通过省略参数来代替目录切换。

说明：

- `catalog_structure` 是正式 canonical 结构，按设计不允许人工零散 patch
- 正确做法是通过 `rebuild` 由系统根据现有 `product.json`、`media_assets`、`variant_key` 自动重建

---

## 3. 推荐操作顺序

对单个商品，按下面顺序操作：

1. 先校验
2. 再重建
3. 再校验一次
4. 最后刷新浏览器

命令如下：

```bash
cd /path/to/mercado-ops/product-core

uv run --package product-core product-core product structure validate --product-key <product_key>
uv run --package product-core product-core product structure rebuild --product-key <product_key>
uv run --package product-core product-core product structure validate --product-key <product_key>
```

如果需要批量回填历史商品：

```bash
cd /path/to/mercado-ops/product-core

uv run --package product-core product-core product structure rebuild --all
```

针对临时商品目录，必须把参数放在 `product` 前：

```bash
cd /path/to/mercado-ops/product-core

uv run --package product-core product-core \
  --products-root /tmp/catalog-doctor/products \
  product structure doctor --all
```

上例只读取 `/tmp/catalog-doctor/products`，不会访问默认正式目录，也不会写入商品数据。
临时目录必须已经存在，并且目录内容应是商品目录本身。

---

## 4. `--products-root` 命令矩阵

以下是当前实现允许显式切换商品根目录的完整矩阵。`单个`表示必须传
`--product-key`；`全部`表示可传 `--all`。

| 模块 | 命令 | 操作性质 | 商品范围 |
|---|---|---|---|
| `structure` | `validate` | 只读校验 | 单个 / 全部 |
| `structure` | `doctor` | 只读诊断 | 单个 / 全部 |
| `structure` | `rebuild` | 修复并写回结构 | 单个 / 全部 |
| `model` | `validate` | 只读校验 | 单个 / 全部 |
| `model` | `doctor` | 只读诊断 | 单个 / 全部 |
| `model` | `reconcile` | 默认只读；显式 apply 时安全迁移 | 重复单个 / 全部 |
| `media` | `inspect` | 只读检查 | 单个 |
| `media` | `tree` | 只读检查 | 单个 |
| `media` | `doctor` | 只读诊断 | 单个 |
| `media` | `orphans` | 只读检查 | 单个 |

当前没有 `--products-root` 支持的 `media` 修复命令。以下命令即使本身具有
写入或修复含义，也不允许与 `--products-root` 组合：

```text
product media normalize
product media replace
product media set-role
product media reorder
product media remove
product media gc
product patch
```

`draft`、`runtime`、`export`、`eval`、`bench`、`dictionary`、`paris` 及其它
未列入上表的命令同样不支持该参数。

### 4.1 Model reconcile 安全迁移

当 model Doctor 仅报告 `roundtrip_mismatch`，且差异来自已接受结构中的标签或
dimensions 时，先执行 dry-run：

```bash
product-core --products-root /path/to/state/products \
  product model reconcile --product-key <key>
```

只有结果为 `safe_dry_run` 才允许正式执行：

```bash
product-core --products-root /path/to/state/products \
  product model reconcile --product-key <key> \
  --apply \
  --backup-root /path/to/workspace/backups/product-catalog/<batch> \
  --reconciled-by <operator>
```

该命令只同步 `size_label`、`axes` 和安全的单尺寸 `color_label`。图片、层级、键或
排序存在差异时返回 `blocked`。每个已应用商品都会生成 before/attempted/after 快照、
SHA 和迁移记录；写后 Doctor 失败则自动恢复迁移前原始字节。

只要显式传入了 `--products-root`，命令路径不在上表时，CLI 会在业务处理前
明确报错并返回退出码 `2`；它不会静默回退到默认正式商品目录。这个保护也适用于
上述不支持的写命令。未传该参数时则仍保留原有默认目录行为。

## 5. 命令说明

### 5.1 校验结构

```bash
uv run --package product-core product-core product structure validate --product-key <product_key>
```

返回规则：

- `exit 0`：结构可读，状态为 `ready` 或 `degraded`
- `exit 2`：结构缺失或无效

常见输出：

```text
Catalog structure for cortina-bano-regular: ready
```

```text
Catalog structure for boxer-nino-A4120-001: invalid
  error: catalog_structure is missing
```

### 5.2 重建单个商品结构

```bash
uv run --package product-core product-core product structure rebuild --product-key <product_key>
```

常见输出：

```text
Catalog structure rebuilt for boxer-nino-A4120-001
  status: degraded
  styles: 1
```

### 5.3 批量重建全部商品结构

```bash
uv run --package product-core product-core product structure rebuild --all
```

用途：

- 历史商品批量补结构
- 新版本上线后统一回填
- 排查一批商品都出现 `structure_error` 时使用

---

## 6. 补结构后的结果如何判断

看 `validate` 输出即可：

- `ready`：结构完整，style/variant/asset 引用都齐
- `degraded`：结构可用，但部分信息只能降级推导
- `invalid`：结构仍不可用，浏览器/API 会继续报错

运营侧判断标准：

- `ready` / `degraded` 都可以继续浏览
- `invalid` 需要继续排查原始商品数据

---

## 7. 当前系统如何生成结构

`rebuild` 会基于已有商品数据自动生成 `catalog_structure`，主要规则如下：

- `category_key = product_type`
- `product_key = product_key`
- `style_key` 只认图片路径中的 `style-<N>`
- 没有 style 时回退到 `default-style`
- `variant_key` 优先读 `media_assets[].variant_key`
- 没有 variant 时回退到 `default-variant`
- `hero/detail` 由 `sub_role` / `roles` 判定
- `catalog_structure` 通过 `asset_key` 引用 `media_assets`

所以补结构前，至少要保证这些基础数据存在：

- `product_type`
- `product_key`
- `media_assets`
- `media_assets[].source_path`

更理想的数据：

- `media_assets[].variant_key`
- `media_assets[].sub_role`
- 图片路径中包含 `style-1`、`style-2` 这类标准 style 段

---

## 8. 常见问题

### 8.1 为什么补完结构后状态是 `degraded`，不是 `ready`

这是正常情况，通常表示：

- 图片路径里没有标准 `style-<N>` 段
- 变体信息不完整，只能回退到默认值
- 某些资产只能按保守规则归类

`degraded` 不等于失败，只表示结构可读但不是高质量映射。

### 8.2 为什么重建后页面里还是看不到

先看两件事：

1. `validate` 是否已经变成 `ready` 或 `degraded`
2. 浏览器目录缓存是否还是旧的

当前缓存文件位置：

`/Users/huangweiding/Documents/CodexProject/mercado-ops/product-core/workspace/apps/product-browser/cache/catalog-index.json`

如果已经重建成功，但首页仍未刷新出新商品，可删除该缓存文件后刷新页面。

```bash
rm /Users/huangweiding/Documents/CodexProject/mercado-ops/product-core/workspace/apps/product-browser/cache/catalog-index.json
```

注意：

- 只删除 `catalog-index.json`
- 不要删除整个 `workspace/state/products`

### 8.3 为什么不能直接 patch `catalog_structure`

因为它是正式 canonical 结构，必须整体一致：

- `product_key`
- `category_key`
- `styles`
- `variants`
- `hero_asset_keys/detail_asset_keys`
- `media_assets` 引用关系

人工 patch 某一个局部字段很容易把结构改坏，所以当前系统显式禁止。

### 8.4 页面/API 什么时候会报 `409`

当以下任一情况成立时：

- `catalog_structure` 缺失
- `mapping_status = invalid`
- `category_key != product_type`
- `product_key != product.product_key`
- `catalog_structure` 引用了不存在的 `asset_key`

---

## 9. 运营标准处理流程

建议按这个固定流程执行：

1. 在浏览器发现 `Catalog Structure Not Available` 或目录中出现 `structure_error`
2. 在 `tool-src` 运行 `validate`
3. 若结果为 `invalid`，运行 `rebuild --product-key`
4. 再次运行 `validate`
5. 若结果为 `ready` / `degraded`，刷新浏览器
6. 若仍异常，记录 `product_key` 和 `validate` 输出，转交开发排查

---

## 10. 示例：补 `boxer-nino-A4120-001`

```bash
cd /path/to/mercado-ops/product-core

uv run --package product-core product-core product structure validate --product-key boxer-nino-A4120-001
uv run --package product-core product-core product structure rebuild --product-key boxer-nino-A4120-001
uv run --package product-core product-core product structure validate --product-key boxer-nino-A4120-001
```

如果页面仍未出现，再清目录缓存：

```bash
rm /Users/huangweiding/Documents/CodexProject/mercado-ops/product-core/workspace/apps/product-browser/cache/catalog-index.json
```

然后刷新浏览器首页。

---

## 11. 当前验收记录

- `tool-src`：`544 passed / 1 skipped`。
- 本次文档修订没有重新运行测试，因此沿用当前已核验结果；如果后续代码或测试结果变化，
  以实际运行输出更新本节。
- 商品库 SHA256 基线本次未写入本指南：当前仅确认到历史基线记录，未找到并运行可复核的
  专用只读核验脚本。待既有核验流程安全执行后，再记录文件数量和 SHA 结果。

## 12. 核对来源

本指南的参数位置、目录语义、支持矩阵和退出码以以下实现为准：

- `tool-src/src/cli/main.py`：`_PRODUCTS_ROOT_SUPPORTED_COMMANDS`、根解析器中的
  `--products-root`、`_reject_unsupported_products_root`。
- `tool-src/src/cli/main.py`：`main()` 在业务处理前执行不支持组合拦截。
