# ripley-ops

`ripley-ops` 是 Ripley Marketplace（Mirakl）渠道的 CLI 工具骨架。

当前已实现的最小能力：

- `store probe`
  - 读取本地 `credentials.production.env`
  - 调用 seller-side Mirakl 只读接口
  - 输出版本、店铺、类目树、属性、枚举、导入历史、offer 历史摘要
  - 可选保存摘要与原始响应到 `workspace/state/<store>/probes/`
- `catalog cache`
  - 从 seller API 拉取类目、商品属性、枚举、语言与平台配置
  - 每次运行生成独立的 catalog 快照，再更新 `catalog/latest.json` 指针
- `publish validate-import`
  - 使用一个指定的本地 catalog 快照预检 `ripley-import-draft/v1` 工作稿
  - 不调用 Ripley API，不会创建商品、offer 或导入任务
- `publish prepare`
  - 消费 `product-core export channel-input --channel ripley-cl` 的产物
  - 生成可回溯的本地工作稿并立即做同快照预检

## 安装

```bash
cd ripley-ops/tool-src
pip install -e .
```

或直接：

```bash
cd ripley-ops/tool-src
PYTHONPATH=src python3 -m ripley_ops --help
```

## 命令示例

```bash
python3 -m ripley_ops --store ripley-cl store probe
python3 -m ripley_ops --store ripley-cl --format json store probe --save --save-raw
python3 -m ripley_ops --store ripley-cl catalog cache
python3 -m ripley_ops --store ripley-cl publish prepare --input ../product-core/workspace/exports/ripley-cl/<product_key>.json
python3 -m ripley_ops --store ripley-cl publish validate-import --input draft.json --save-report
```

## 商品目录快照

`catalog cache` 的一次成功运行会写入：

```text
workspace/state/<store>/catalog/
├── latest.json
└── snapshots/<snapshot_id>/
    ├── manifest.json
    ├── account.json
    ├── platform-configuration.json
    ├── hierarchies.json
    ├── attributes.json
    ├── values-lists.json
    └── locales.json
```

`latest.json` 只是最后一个完整快照的指针。需要可复现的预检时，可用
`publish validate-import --snapshot <manifest.json>` 固定使用历史快照。

## 导入预检工作稿

`publish validate-import` 当前支持的输入是本地中间合同，不是 Mirakl CSV 或写入 payload：

```json
{
  "schema_version": "ripley-import-draft/v1",
  "products": [
    {
      "sku_seller": "LONGSEE-001",
      "category_code": "<Ripley 叶子类目 code>",
      "attributes": {
        "<Ripley attribute code>": "<平台 value code>"
      }
    }
  ]
}
```

预检会验证类目存在性及叶子限制、所选类目的必填属性、`sku_seller` 的平台长度和正则、文本规则，以及 `values_list` 枚举 code。校验失败的命令退出码为 `2`；读取草稿或快照失败为 `1`。

若需要保留证据，使用 `--save-report`，报告写入：

```text
workspace/state/<store>/publish-drafts/validation-reports/
```

## 从 product-core 准备工作稿

先从通用主数据导出 Ripley 渠道输入：

```bash
cd ../product-core/tool-src
PYTHONPATH=src python3 -m cli.main export channel-input \
  --channel ripley-cl \
  --product-key <product_key>
```

在批准的商品 `channel_mappings.ripley` 中维护已确认的平台映射：

```json
{
  "category_code": "<Ripley 叶子类目 code>",
  "sku_seller": "<唯一 seller SKU>",
  "attributes": {
    "Marca": "<MARCAS N MAYUSCULA 的 value code>",
    "imagen1": "https://<公开可访问的主图 URL>"
  }
}
```

`publish prepare` 从渠道输入自动取 `title_full.es-CL`（否则 `title.es-CL`）和详情摘要（否则短描述），但不会猜测类目、品牌 code 或公开图片 URL。CLI 参数 `--category-code`、`--sku-seller`、`--brand-code`、`--image-url` 和重复的 `--attribute CODE=VALUE` 可覆盖 mapping。

每次准备运行都会写入：

```text
workspace/state/<store>/publish-drafts/<product_key>/
├── latest.json
└── runs/<timestamp>/
    ├── import-draft.json
    └── validation-report.json
```

## 凭据路径

默认从以下路径读取：

```text
ripley-ops/workspace/secrets/<store>/credentials.production.env
```

当前已知店铺：

- `ripley-cl`
