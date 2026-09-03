# paris-ops: Paris Marketplace 运营 CLI 工具

`paris-ops` 是 Paris Marketplace 渠道的运营 CLI 工具，提供店铺探测、订单查询、库存管理、图片修复、审核排查、前台链接导出等能力。

## 目录结构

```
tool-src/
├── pyproject.toml          # 项目配置
├── README.md               # 本文件
├── src/paris_ops/
│   ├── __init__.py         # 版本信息
│   ├── __main__.py         # 入口
│   ├── cli.py              # 参数解析与子命令注册
│   ├── runtime/            # 运行时层
│   │   ├── paths.py        # 项目路径解析
│   │   ├── stores.py       # 店铺验证
│   │   ├── env.py          # .env 文件加载
│   │   └── output.py       # 输出格式与 state 写入
│   ├── clients/            # HTTP 客户端
│   │   ├── http.py         # 统一 HTTP 客户端（含 Paris 错误处理）
│   │   ├── public_api.py   # Public Developers API 客户端
│   │   ├── pim_bff.py      # PIM BFF 客户端
│   │   └── registry.py     # 注册表缓存层（families, attributes, options）
│   ├── models/             # 数据模型
│   │   └── result.py       # StoreStatus, OpsStatus, ReviewSummary 等
│   ├── commands/           # 命令实现
│   │   ├── store.py        # store probe
│   │   ├── ops.py          # ops probe
│   │   ├── review.py       # review pull
│   │   ├── orders.py       # orders simple, orders list
│   │   ├── storefront.py   # storefront export-approved
│   │   ├── stock.py        # stock set, stock verify
│   │   ├── media.py        # media upload-temp, patch-product, verify
│   │   ├── catalog.py      # catalog compare-product-core, build-create, validate-create, create
│   │   └── diagnostics.py  # diagnostics analyze-colors, read-bundle
│   └── bridges/            # 外部系统桥接
│       └── product_core_bridge.py  # product-core 读取
└── tests/                  # 测试
    ├── test_cli_smoke.py
    ├── test_runtime_paths.py
    ├── test_result_parsing.py
    ├── test_stock_payloads.py
    ├── test_media_payloads.py
    ├── test_color_mapping.py
    └── test_store_probe_fixtures.py
```

## 前置要求

- Python 3.11+
- 店铺凭据文件：`workspace/secrets/<store>/credentials.production.env`

凭据文件格式：
```
PARIS_API_KEY=your_api_key_here
PARIS_BASE_URL=https://api-developers.ecomm.cencosud.com
```

## 安装

```bash
cd tool-src
pip install -e .
```

或者直接通过 `python3 -m` 运行：

```bash
cd tool-src
PYTHONPATH=src python3 -m paris_ops --help
```

## 通用选项

所有命令共享以下参数：

| 参数 | 说明 |
|------|------|
| `--store {mingzhao,longsee}` | **必选**。店铺标识 |
| `--format {json,table,md}` | 输出格式，默认 `table` |
| `--save` | 将结果保存到 `workspace/state/<store>/...` |
| `--save-raw` | 保存原始请求/响应到 state |

## 命令参考

### 只读命令

#### 1. `store probe` — 店铺基础探测

对指定店铺运行多维度探针，验证 API 可用性。

```bash
paris-ops --store mingzhao store probe
paris-ops --store mingzhao --format json store probe --save
```

探测维度：鉴权、Families、商品、库存、订单、PIM 商品。

支持 `--known-product-id` 和 `--known-seller-sku` 参数用于探测单个商品可读性，生成能力矩阵与判定结论。

```bash
# 基础探测
paris-ops --store mingzhao store probe

# 带已知商品 ID 探测
paris-ops --store mingzhao store probe --known-product-id 12345

# 带已知 Seller SKU 探测（自动解析为 product ID）
paris-ops --store mingzhao store probe --known-seller-sku MK12PC8DBO-1

# JSON 格式输出
paris-ops --store mingzhao --format json store probe --save
```

输出包含：
- 基础探测数据（counts 等）
- **capabilities**：逐能力探测结果字典
- **verdict**：综合判定（all_ok / public_ok_bff_issues / auth_failed / mixed）
- **notes**：逐能力的详细记录与关键发现

#### 2. `ops probe` — 运营层探测

探测订单/发货 API 可用性。

```bash
paris-ops --store mingzhao ops probe
paris-ops --store mingzhao ops probe --save
```

探测维度：orders、orders/simple、sub-orders、shipments。

#### 3. `review pull` — 审核态拉取

拉取拒审/待审商品列表与摘要。

```bash
paris-ops --store mingzhao review pull
paris-ops --store mingzhao review pull --save
```

输出：总商品数、拒审商品数、待审商品数、拒审码分布。

#### 4. `orders simple` — 轻量订单游标

```bash
paris-ops --store mingzhao orders simple --limit 50
paris-ops --store mingzhao orders simple --save
```

只返回 `originOrderNumber`、`originOrderDate`、`updatedAt`。

#### 5. `orders list` — 订单列表

```bash
paris-ops --store mingzhao orders list --limit 50
paris-ops --store mingzhao orders list --save
```

返回完整订单列表，包含子订单号和状态。

#### 6. `storefront export-approved` — 导出已审核商品前台链接

```bash
paris-ops --store mingzhao storefront export-approved
paris-ops --store mingzhao storefront export-approved --save
```

生成 txt、json、manual-review 三份产物保存在 `state/<store>/pdp-links/`。

### 写命令（默认 dry-run，需 --apply）

#### 7. `stock set` — 设置库存

```bash
# Dry-run（只显示 payload）
paris-ops --store mingzhao stock set MK12PC8DBO-1=10 MK12PC8DBO-2=5

# 真实执行
paris-ops --store mingzhao stock set MK12PC8DBO-1=10 --apply
```

格式：`SKU=quantity` 多个 SKU 以空格分隔。

注意：新建 SKU 初次写库存可能短暂返回 `Sku not found`（已知传播延迟）。
工具会自动最多重试 3 次（间隔 5s / 15s），重试成功即返回成功。
判断最终结果请查看逐 SKU 状态图标（✅ / ❌），不要只看 HTTP 状态码。

#### 8. `stock verify` — 验证库存

```bash
# 列出全部库存
paris-ops --store mingzhao stock verify

# 查询具体 SKU
paris-ops --store mingzhao stock verify MK12PC8DBO-1
```

#### 9. `media upload-temp` — 临时上传图片（支持单张 / 批量）

```bash
# Dry-run（单图）
paris-ops --store mingzhao media upload-temp /path/to/image.jpg

# 真实上传（单张）
paris-ops --store mingzhao media upload-temp /path/to/image.jpg --apply

# 多张图片（位置参数）
paris-ops --store mingzhao media upload-temp image1.jpg image2.jpg image3.jpg --apply

# 从 manifest 文件读取（每行一个路径或 JSON 数组）
paris-ops --store mingzhao media upload-temp --manifest manifest.txt --apply

# 上传目录中所有图片
paris-ops --store mingzhao media upload-temp --dir /path/to/images --apply

# 上传目录中匹配 glob 的图片
paris-ops --store mingzhao media upload-temp --dir /path/to/images --glob "*.jpg" --apply

# 指定批次大小和最大字节数
paris-ops --store mingzhao media upload-temp --dir images --batch-size 10 --max-total-bytes 10485760 --apply

# 从上次结果中恢复（跳过已上传文件）
paris-ops --store mingzhao media upload-temp --dir images --resume-from state/mingzhao/pim/uploads/upload.batch-summary.20260711T120000Z.json --apply

# 只重试上次失败的图片
paris-ops --store mingzhao media upload-temp --dir images --only-failed-from state/mingzhao/pim/uploads/upload.batch-summary.20260711T120000Z.json --apply

# 失败时立即中止
paris-ops --store mingzhao media upload-temp --dir images --fail-fast --apply

# 自定义 HTTP 超时（默认 30s，适合大文件上传）
paris-ops --store mingzhao media upload-temp --dir images --http-timeout 120 --apply
```

**批量上传特性：**

- **输入源**：位置参数、`--manifest`、`--dir`（三者可混用，自动去重）
- **分批**：按 `--batch-size`（默认 10）和 `--max-total-bytes`（默认 10MB）自动切分
- **MIME 类型**：自动检测扩展名 — `.jpg`/`.jpeg` → `image/jpeg`，`.png` → `image/png`，`.gif` → `image/gif`，`.webp` → `image/webp`
- **恢复**：`--resume-from` 跳过已上传文件；`--only-failed-from` 只重试失败文件
- **容错**：默认 `--keep-going` 继续上传；`--fail-fast` 立即中止
- **自动重试**：每批次失败后自动重试最多 2 次（间隔 2s / 5s）

  | 重试场景 | 行为 |
  |----------|------|
  | 网络错误（连接超时、DNS 失败） | 自动重试 |
  | HTTP 408/429/500/502/503/504 | 自动重试 |
  | HTTP 400/401/403 | 不重试，立即报错 |
  | 部分成功（返回的 URL 数少于文件数） | 仅重试未成功的文件，已有 URL 保留 |

- **`--http-timeout`**：HTTP 请求超时秒数（默认 30）。上传大文件时可适当提高，如 `--http-timeout 120`
- **输出结构**：JSON 输出包含 `batches[].attempts[]` 记录每次重试的详情（attempt_number、success、error、retried_file_count）
- **单图向后兼容**：单文件输入时仍保留 `temp_url` 和 `filename` 字段

**50 张图片示例：**

```bash
paris-ops --store mingzhao media upload-temp \
  --dir /path/to/50-images \
  --glob "*.jpg" \
  --batch-size 10 \
  --max-total-bytes 10485760 \
  --apply \
  --save
```

上传目录中所有 JPG 图片（最多 50 张），按每批最多 10 张或 5MB 自动切分，自动检测 MIME 类型，完成后保存批次摘要到 state。

成功响应兼容以下形状：`list[str]`、`{"results":[...]}`、`{"url":"..."}`、`{"tempUrl":"..."}`。
CLI 统一归一化为 `temp_urls` 数组输出；单图时 `temp_url = temp_urls[0]`。
验证上传结果时请检查 `temp_url` 或 `temp_urls` 非空，不要只依赖 `success: true`。

#### 10. `media patch-product` — PATCH 更新商品图片（支持 serial per-SKU 模式）

```bash
# Dry-run（显示 payload、SKU 变化检测、serial 模式规划）
paris-ops --store mingzhao media patch-product 12345 --payload payload.json

# 真实执行（单 SKU 直接修改）
paris-ops --store mingzhao media patch-product 12345 --payload payload.json --apply

# 串行逐 SKU 修图（multi-SKU 安全模式）
paris-ops --store mingzhao media patch-product 12345 --payload payload.json \
  --target-sku SKU-0 --target-sku SKU-1 --apply

# 指定 verify 等待时间（默认 2s）
paris-ops --store mingzhao media patch-product 12345 --payload payload.json \
  --target-sku SKU-0 --verify-delay 5 --apply
```

**安全特性：**

- **Changed-media 检测**：工具自动对比 payload 和线上每个 SKU 的 medias 差异，输出 `changed_media_skus`
- **Multi-SKU 批量阻断**：如果 payload 中有 >1 个 SKU 的 media 发生变化且未指定 `--target-sku`，工具会阻止执行并提示使用 serial 模式
- **Single / Serial 都做写后验证**：
  - `single`：单次 PATCH 后自动重新读取线上商品，校验本次 changed SKU 是否真正落位
  - `serial`：通过 `--target-sku` 指定一个或多个目标 SKU，逐个 SKU 执行 refetch → build payload → PATCH → wait → verify
- **Serial per-SKU 模式**：通过 `--target-sku` 指定一个或多个目标 SKU，每个目标 SKU 依次：
  1. 重新读取最新 product 数据（GET /v2/products/{id}）
  2. 构建安全 payload：仅目标 SKU 的 medias 来自原始 payload，其他 SKU 的 medias 填充为线上最新值
  3. PATCH 调用
  4. 等待 `--verify-delay` 秒（默认 2s）
  5. 重新读取 product 验证目标 SKU 的 medias
  6. 检查 media 数量和 position 是否与预期一致
  7. 任一 SKU 验证失败则停止后续尝试，返回非零退出码
- **Write-after verification**：每次 PATCH 后自动验证目标 SKU 的 medias 是否真正落地，重点输出 `missing_positions`、`extra_positions`
- **`src` 比较仅做诊断**：PATCH payload 常使用 `temp/product-medias/...`，成功后 Public API 常返回 `product-medias/...` 永久 CDN URL；因此 **不能** 用 `expected_src == actual_src` 当成成败判据
- **Per-target 状态保存**：`--save` 时每个 SKU 的 before、attempt_payload、patch_response、after、verify_result 分别保存

**Dry-run 输出新增字段：**
- `changed_media_skus`：检测到 media 发生变化的 SKU 列表
- `target_skus`：实际目标 SKU 列表（来自 `--target-sku` 或自动推导）
- `planned_attempts`：serial 模式的计划尝试次数
- `mode`：当前模式（`single`/`serial`）

注意：

- 执行时会自动记录 before/after 快照
- 通用 SOP 见 [2026-07-11-Paris-BFF-PATCH-标准流程.md](/Users/huangweiding/Documents/CodexProject/mercado-ops/paris-ops/design/03-上架流程/2026-07-11-Paris-BFF-PATCH-标准流程.md)
- 当前默认安全形状应为：**full-context `product` + 全量 `variants[]`**
- `minimal` / 单变体 payload 仅适用于已有生产案例验证过的实验场景，不是通用模板
- BFF `sellerid` 的标准值是 public auth 返回的 `jwtPayload.seller_id`（UUID），不是 `sellerSapClient`
- 当前命令已默认执行 full-context 完整性校验：

  - `product` 必填字段：`id`/`name`/`sellerSku`/`familyId`/`category`（非空字符串）、`attributes`（非空 list）
  - 每个 `variant` 必填字段：`id`、`sku`/`skuSeller`（非空）、`attributes`（list）、`medias`（list）
  - 所有字段要求非空有效值；变体集合必须匹配线上 SKU 集合
  - 缺失项默认阻断（`--allow-incomplete-product` 可放行 incomplete product，incomplete variant 不可绕过）

#### 11. `media verify` — 验证商品图片状态

```bash
paris-ops --store mingzhao media verify 12345
```

查看每个变体的图片数量、`positions`、`missing_positions`、`statusApproval` 和 hero URL。

#### 12. `catalog compare-product-core` — 对比 product-core 数据

```bash
paris-ops --store mingzhao catalog compare-product-core cortina-bano-doble-capa
paris-ops --store mingzhao catalog compare-product-core cortina-bano-doble-capa --product-id 12345 --save
```

对比字段：名称、描述、图片数、变体数、属性。

#### 15. `catalog create` — 创建商品 (with provenance check)

通过 Public Developers API 创建商品（POST /v2/products），**默认 dry-run**，需 `--apply` 才真正执行。

默认只接受由 `catalog build-create` 构建的 payload（包含 `_provenance` 元数据）。
`--allow-raw-payload` 可以绕过此检查，用于调试或手动编辑的 payload。

```bash
# Dry-run（只显示摘要，不调 API）
paris-ops --store mingzhao catalog create --payload builds/build.test-product-1.json

# 查看 JSON 格式的 dry-run 摘要
paris-ops --store mingzhao --format json catalog create --payload builds/build.test-product-1.json

# 真实执行
paris-ops --store mingzhao catalog create --payload builds/build.test-product-1.json --apply

# 绕过 provenance 检查
paris-ops --store mingzhao catalog create --payload manual-payload.json --allow-raw-payload

# 执行并保存结果
paris-ops --store mingzhao catalog create --payload builds/build.test-product-1.json --apply --save

# 保存原始请求/响应
paris-ops --store mingzhao catalog create --payload builds/build.test-product-1.json --apply --save-raw
```

Payload 文件格式（JSON，三部分结构）：
```json
{
  "product": {
    "name": "产品名称",
    "sellerSku": "SKU-001",
    "familyId": "family_abc123",
    "category": "品类ID",
    "description": "商品描述"
  },
  "variants": [
    {
      "sellerSku": "SKU-001-V1",
      "name": "变体名称",
      "ean": "1234567890123",
      "price": 19990
    }
  ],
  "prices": [
    {
      "sellerSku": "SKU-001",
      "price": 19990,
      "currency": "CLP"
    }
  ]
}
```

- `product` 为必填对象
- `variants` 为必填非空数组
- `prices` 为必填非空数组
- 验证失败或缺少任一字段时命令退出码非零

输出字段：name、sellerSku、familyId、category、variant_count、price_count、dry_run/apply、status_code、created_product_id。

| 状态保存：`--save` 写入 `workspace/state/<store>/catalog-create/`

| `--allow-raw-payload` | 默认 false，只接受 `build-create` 的内置 payload；设为 true 可绕过 |

#### 16. `catalog build-create` — 从渠道输入构建建品 payload

将 product-core 导出的 Paris 渠道输入编译为 `{product, variants, prices}` 三部分 payload，
保存到 `workspace/state/<store>/catalog-create/builds/`。

```bash
# 从 product-key（从 product-core exports 目录读取）
paris-ops --store mingzhao catalog build-create --product-key test-product-1

# 从渠道输入 JSON 文件
paris-ops --store mingzhao catalog build-create --channel-input exports/test-product-1.json

# 保存构建结果
paris-ops --store mingzhao catalog build-create --product-key test-product-1 --save

# JSON 格式查看完整 payload
paris-ops --store mingzhao --format json catalog build-create --channel-input input.json
```

**执行流程：**
1. 加载渠道输入（`--product-key` 或 `--channel-input`）
2. 验证 channel 为 paris、包含 catalog_model、channel_mappings.paris
3. 通过 Public API 认证
4. 从 `channel_mappings.paris.classification` 读取 familyId 和 category（不再猜测或调 registry 解析）
5. 通过 PIM BFF 加载 registry（attributes、color options）—— 仅用于属性 UUID 解析和颜色选项校验
6. 从 `channel_mappings.paris.styles[].colors[].paris_color_mapping.selected.option_id` 填充颜色 option ID
7. 按 `catalog_model.styles[].colors[].sizes[]` 生成 variants
8. 添加 `_provenance` 元数据供 `catalog create` 验证

**无硬编码：** 颜色 option ID 完全来自 `channel_mappings.paris`，不硬编码 COLOR_UUIDS 或 PRODUCT_ATTRS。

#### 17. `catalog validate-create` — 校验建品 payload

对已有的 `{product, variants, prices}` payload 执行注册表校验：

```bash
# 校验 build-create 的产物
paris-ops --store mingzhao catalog validate-create --payload builds/build.test-product-1.json

# 校验外部 payload
paris-ops --store mingzhao catalog validate-create --payload manual-payload.json

# 保存校验报告
paris-ops --store mingzhao catalog validate-create --payload payload.json --save
```

**校验项：**
1. `familyId` 是否解析到已知 Paris 家族
2. `category` 是否属于该家族
3. `product.attributes[].id` 是否属于该家族的属性
4. list-type 属性的值是否为有效的 option ID
5. COLOR 属性的 option ID 是否在颜色注册表中
6. `prices` 是否配置且值 > 0
7. SKU 是否唯一
8. Provenance 检查（payload 来源）

### 诊断命令

#### 13. `diagnostics analyze-colors` — 颜色 option 映射分析

```bash
paris-ops --store mingzhao diagnostics analyze-colors
paris-ops --store mingzhao diagnostics analyze-colors --attribute-id 72 --query Ro
```

#### 14. `diagnostics read-bundle` — 读取前端 bundle 缓存

```bash
paris-ops --store mingzhao diagnostics read-bundle
```

自动查找 `archive/frontend-bundle/` 或 `workspace/tmp/pim-bundle-cache/`。

## 运行测试

```bash
cd tool-src
PYTHONPATH=src python3 -m pytest tests/ -q
```

## 安全规则

1. **所有写命令默认 dry-run**，必须 `--apply` 才真正执行
2. `--store` 为必选参数，不允许默认猜店铺
3. 凭据只从 `workspace/secrets/<store>/credentials.production.env` 读取
4. 状态输出只写入 `workspace/state/<store>/...`，不写到 `tool-src/` 内
5. 旧脚本保留在 `workspace/tmp/`，新命令对齐前不删除

## 已知限制

- `GET /v2/shipments` 当前生产状态不稳定，可能返回 503/400/500
- Storefront PDP 反查受 WAF 影响，`storefront export-approved` 生成的链接需要人工验证
- `storePrice` 为 null 的商品在 BFF PATCH 时需要用 `""` 替代
- `media patch-product` 已支持 serial per-SKU 模式，通过 `--target-sku` 安全执行逐 SKU 修图
- `media verify` 已支持显示每个变体的 position、missing_positions、statusApproval

## Misjudgment Prevention（防止误判）

使用 store probe 时需注意以下常见误判场景：

### 1. media verify 使用 Public API，不是 BFF

`media verify` 命令走的是 Public API 的 `GET /v2/products/{id}`，不是 PIM BFF 的路径。这是因为：

- Public API 的 `GET /v2/products/{id}` 稳定且直接返回商品数据
- BFF 不稳定，不适合用作图片存在性的确定性判断
- 即使 `bff_products_search_ok: false`，`media verify` 依然可以正常工作

**不要**因为 BFF 状态异常就怀疑 media verify 的结果。

### 2. store probe 200+empty ≠ 权限失败

BFF 搜索返回 `200 + total=0` 或 `200 + results=[]` 时，**不代表 BFF 不可用或权限不足**。

| 能力标记 | 含义 |
|----------|------|
| `bff_products_search_ok: true` | BFF 搜索端点可访问 |
| `bff_products_search_empty: true` | 搜索结果为空（可能真的没有商品） |
| `bff_products_search_forbidden: true` | 权限不足（硬错误） |

**empty 和 forbidden 是两个完全不同的信号**。前者只是结果为空，后者才是权限问题。

### 3. 如何读取 capability verdict

输出中的 `capabilities` 字典和 `verdict` 字段提供了快速判断依据：

```json
{
  "capabilities": {
    "public_auth_ok": true,
    "public_products_search_ok": true,
    "public_product_read_ok": true,
    "bff_auth_ok": true,
    "bff_products_search_ok": true,
    "bff_products_search_empty": true,
    "bff_products_search_forbidden": false,
    "upload_temp_capable": true
  },
  "verdict": "all_ok",
  "notes": [...]
}
```

- `verdict: all_ok` → 一切正常
- `verdict: public_ok_bff_issues` → 公共 API 没问题，BFF 有问题
- `verdict: auth_failed` → 认证失败
- 当 `bff_products_search_empty: true` 但 `bff_products_search_forbidden: false` 且 `upload_temp_capable: true` 时，verdict 仍为 `all_ok`

### 4. longsee 不应被描述为 "BFF 完全不可用"

longsee 店铺的 BFF 可能出现搜索返回 empty 的情况，但这**并不意味着整个 BFF 视图不可用**。

- BFF 搜索 empty 但 upload-temp 可能正常工作
- BFF 搜索 empty 但 PATCH product 可能正常工作
- 区分 "BFF 端点可访问" 和 "搜索结果有数据" 是两个不同维度

使用 `upload_temp_capable` 能力标记来判断 BFF 是否真正可用，而不是依赖搜索结果是否非空。

### 5. BFF PATCH 的默认安全模式是 full-context

对于已有 listing 的修图 / 补图 / 重审：

- 默认使用 full-context payload
- 默认把 `variants[]` 当成“整数组替换”高风险字段
- 不要把单变体 / minimal PATCH 当成通用模板
- 如果本次确实要修改多个 SKU 的 medias，默认应改用 `--target-sku` 串行执行，而不是一把 PATCH

如果 payload 没带回线上全部变体，风险不是“某个字段不生效”，而是可能删除或重编号旧变体。

### 6. temp URL 与最终 CDN URL 不会相等

对已有 listing 修图时：

- PATCH payload 往往使用 `temp/product-medias/...`
- 成功落库后，Public API 读回的通常是 `product-medias/...` 永久 CDN URL

因此：

- `expected_src == actual_src` **不是** 成功判据
- `media patch-product` 当前以 `missing_positions` / `extra_positions` 的收敛结果作为自动验收基础
- 如果业务上还需要确认“图片内容是否确实换成目标图”，仍应按 case-specific 流程下载实图核对

### 7. `sellerid` 仍以 `seller_id` UUID 为准

PIM BFF header 中的 `sellerid`，标准来源仍是：

- `POST /v1/auth/apiKey`
- `jwtPayload.seller_id`

不要把 `sellerSapClient` 当成新的全局标准值写进脚本、工具或运营手册。

## 相关文档

- 迁移矩阵：`design/07-实施计划/2026-07-08-Paris-脚本迁移矩阵.md`
- 接口清单：`design/02-接口编排/2026-06-09-Paris-接口清单与脚本映射.md`
- 上架流程：`design/03-上架流程/2026-06-09-Paris-官方上架流程与踩坑手册.md`
- 传图指引：`design/03-上架流程/2026-07-01-Paris-BFF传图运营指引.md`
- 库存指引：`design/03-上架流程/2026-07-08-Paris-库存更新操作指引.md`
- 拒审排查：`design/04-审核拒审/2026-06-13-Paris-拒审排查工作流.md`
- 能力判断：`design/03-上架流程/2026-07-11-Paris-视图与能力判断指引.md`
