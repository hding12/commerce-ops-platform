# Ripley API 对接与自动化运营架构

日期：2026-07-11

## 1. 目标

为未来 `ripley-ops` 的实现提供一份可以直接落代码的架构基线，范围包括：

- API 对接边界
- 目录空间规划
- 自动化运营路线
- 首期 CLI 模块拆分

## 2. 核心设计原则

本方案直接吸收 `paris` 项目后期沉淀出的稳定经验：

1. **probe-first**
   - 任何写入前先确认当前 seller 的真实接口能力。
2. **write-after-verify**
   - 不以 HTTP `200/202` 作为最终成功判据，必须有写后验证。
3. **evidence-first**
   - 所有请求体、回执、错误报表、验证结果都必须落盘。
4. **目录三分离**
   - `design/`、`tool-src/`、`workspace/` 分开，不把稳定工具堆进 `tmp/`。
5. **不和 `mercado-ops/` 混仓**
   - Mirakl 与 Mercado Libre 的认证、状态模型、导入机制不同，不应塞进同一项目。

## 3. 项目结构

建议结构如下：

```text
ripley-ops/
├── Agent.md
├── design/
│   ├── README.md
│   ├── 01-前期探索/
│   └── 02-接入方案/
├── tool-src/
│   └── README.md
└── workspace/
    └── README.md
```

实现阶段扩展为：

```text
ripley-ops/
├── design/
├── tool-src/
│   ├── pyproject.toml
│   ├── README.md
│   ├── src/ripley_ops/
│   │   ├── cli/
│   │   ├── clients/
│   │   ├── core/
│   │   ├── runtime/
│   │   └── models/
│   └── tests/
└── workspace/
    ├── secrets/
    ├── state/
    ├── logs/
    ├── exports/
    └── tmp/
```

## 4. 运行空间规划

### 4.1 店铺分区键

建议仍采用 `<shop_name_slug>-<site_code>` 模式。

示例：

- `ripley-cl`
- `longsee-ripley-cl`

在未确认 Ripley 对 seller 的命名规则前，不应过早固定。

### 4.2 `workspace/secrets/<shop_key>/`

放：

- `credentials.production.env`
- `credentials.production.env.example`
- 其他本地敏感配置

### 4.3 `workspace/state/<shop_key>/`

建议至少拆成：

- `probes/`
- `catalog/`
- `publish-drafts/`
- `imports/`
- `offers/`
- `orders/`
- `messages/`
- `returns/`
- `reports/`

### 4.4 `workspace/exports/<shop_key>/`

放：

- 订单导出
- 报表导出
- 待处理清单

### 4.5 `workspace/tmp/<shop_key>/`

只放：

- 一次性探索脚本
- 手工排错产物

## 5. 模块划分

### 5.1 `cli`

负责：

- 参数解析
- 触发命令
- 输出结果

建议首批命令：

- `store probe`
- `catalog cache`
- `publish prepare`
- `publish validate-import`
- `publish list-product-imports`
- `publish list-offers`
- `publish import-offers`
- `publish import-products`
- `publish verify`
- `orders pull`
- `messages pull`
- `returns pull`

### 5.2 `clients`

负责：

- Mirakl seller API HTTP 适配
- 认证头组装
- 错误响应归一
- 异步导入结果轮询

建议先有：

- `mirakl_http.py`
- `seller_api.py`

### 5.3 `core`

负责：

- 探针逻辑
- 层级 / 枚举缓存
- 渠道输入转工作稿
- 导入执行与回执解析
- 写后验证
- 订单 / 消息 / 退货同步

建议先拆：

- `probe.py`
- `catalog_cache.py`
- `publish_prepare.py`
- `import_apply.py`
- `import_verify.py`
- `orders_sync.py`
- `messages_sync.py`
- `returns_sync.py`

### 5.4 `runtime`

负责：

- 路径管理
- 凭据读取
- 结果落盘
- 报表保存
- 状态文件定位

建议先有：

- `paths.py`
- `env.py`
- `output.py`
- `snapshots.py`

## 6. API 对接策略

### 6.1 先只读，后写入

一期探针顺序建议：

1. `version`
2. `platform configuration`
3. `hierarchies`
4. `products/attributes`
5. `values lists`
6. `products/imports`
7. `offers`
8. `offers/imports`
9. `orders`
10. `messages`
11. `returns`

只有只读链稳定后，再开始写链。

### 6.2 写链不要只信 OpenAPI 下载件

Mirakl 官方 seller OpenAPI 下载件并不覆盖全部 product import 端点。

这意味着：

- `offers` 类写链可以优先按公开 REST 文档实现
- `products / product+offer import` 必须同时设计：
  - OpenAPI / docs 参考
  - portal 抓样
  - 错误报表回收
  - 导入任务轮询
  - 当前 seller 的 `products/imports`、`offers/imports` 历史读取

### 6.3 写后验证是强制项

导入类接口即使返回 `200/202`，也只能代表：

- 请求已受理
- feed / import job 已创建

不能代表：

- 商品已成功落库
- offer 已成功生效
- 错误字段已被接受

所以每次写入后都要至少验证：

1. import job 状态
2. transformation / integration error report
3. 对应业务只读接口的最终状态
4. 对于 product import，确认 category 已落到 leaf node

## 7. 与 `product-core` 的边界

仍沿用现有多项目工作区的规则：

- `product-core` 负责输出稳定渠道输入
- `ripley-ops` 只消费渠道输入，不直接读取通用主数据内部结构

推荐数据流：

```text
product-core export channel-input
  -> ripley-ops publish prepare
  -> Ripley 工作稿
  -> Mirakl import payload / file
  -> import job
  -> verify + evidence
```

## 8. 自动化运营路线

### 阶段 0：凭据与基线探针

目标：

- 拿到 seller API key
- 跑通最小只读探针

产物：

- `credentials.production.env.example`
- `probes/version.json`
- `probes/platform-configuration.json`

### 阶段 1：目录与缓存基线

目标：

- 缓存 hierarchy / values list / additional field 信息
- 缓存 product attribute schema
- 建立稳定 shop 运行空间

产物：

- `catalog/hierarchies.latest.json`
- `catalog/values-lists.latest.json`
- `catalog/product-attributes.latest.json`

### 阶段 2：发布前工作稿

目标：

- 消费 `product-core` 渠道输入
- 生成 Ripley 工作稿

产物：

- `publish-drafts/<product_key>.json`

### 阶段 3：导入执行与验证

目标：

- 执行 offer / product import
- 固化 import job、error report、verify result
- 在真实写链前先具备导入前校验能力：
  - leaf category 校验
  - `sku_seller` 格式校验
  - locale / delimiter / decimal 规则校验

产物：

- `imports/<topic>/request.*`
- `imports/<topic>/job.json`
- `imports/<topic>/errors.*`
- `imports/<topic>/verify.json`

### 阶段 4：订单 / 消息 / 退货自动化

目标：

- 轮询订单、消息、退货
- 输出待处理清单

产物：

- `orders/*.json`
- `messages/*.json`
- `returns/*.json`
- `reports/*.md`

## 9. 首期不做的事

- 不先做前端 UI
- 不先做 webhook-first 架构
- 不先抽象成通用 `mirakl-ops` 母项目
- 不把临时探索脚本直接当正式实现

## 10. 初始验收标准

初始实现完成时，至少应满足：

1. 能从本地凭据成功跑 `store probe`
2. 能把平台层级和枚举缓存到 `workspace/state`
3. 能把 `product-core` 渠道输入转为 Ripley 工作稿
4. 能执行一条最小导入并拿回 job / error report / verify result
5. 能拉取订单只读数据并生成待处理摘要

## 11. 下一步实现顺序

建议严格按以下顺序推进：

1. 先拿凭据
2. 再做 `store probe`
3. 再做 `catalog cache`
4. 再做 `publish prepare`
5. 再做导入与验证
6. 最后做订单、消息、退货自动化

## 12. 参考资料

- Mirakl Marketplace Platform docs:
  - <https://developer.mirakl.com/content/product/mmp>
- Mirakl Seller REST OpenAPI:
  - <https://developer.mirakl.com/specs/content/product/mmp/rest/seller/openapi3-download.json?download=>
- Ripley seller portal:
  - <https://ripley-prod.mirakl.net/>
