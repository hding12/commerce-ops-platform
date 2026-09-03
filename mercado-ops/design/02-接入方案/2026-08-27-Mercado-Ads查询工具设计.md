# Mercado Ads 查询工具设计

日期：2026-08-27  
状态：已实现并通过真实只读验收

## 1. 背景与目标

Jingjing 是 Mercado Libre 智利站（`MLC`）本土店铺。现有项目已经具备店铺配置、OAuth token 管理与通用 Meli API 客户端，但 Ads 查询仍依赖临时脚本，无法稳定复用、验证和自动化。

首版目标是把当前已验证的 Ads 只读查询能力固化为 `mercado-ops` CLI 子命令，一次性汇总店铺可访问的广告产品、Product Ads 活动、Ad Group、广告商品和指标，并在终端输出一个结构化 JSON。

## 2. 范围

### 2.1 首版包含

- 发现当前店铺可访问的 `PADS`、`BADS`、`DISPLAY` advertiser。
- 对可用的 Product Ads advertiser 分页查询全部 Campaign 与指标。
- 查询每个 Campaign 的详情和按日 Ad Group 指标。
- 分页查询全部 Ad Group 与指标。
- 查询每个 Ad Group 下的 Ads/Items。
- 支持 `ITEM`、`FAMILY`，并兼容未来可能出现的 `CATALOG` 类型。
- 输出查询期间发生的 API 调用摘要和非致命错误。
- 复用现有店铺配置、token 加载及 401 刷新机制。

### 2.2 首版不包含

- 创建、修改、启停 Campaign、Ad Group 或广告商品。
- 自动调价、预算优化和投放建议。
- 定时任务、数据库、报表文件或 runtime snapshot 文件。
- Global Selling Ads API；Jingjing 使用智利本土店铺 API 路径。
- 为快照结果额外执行无业务增量的单个 Ad Group 详情和商品映射请求。对应适配能力可保留，供后续诊断命令使用。

## 3. 命令接口

```bash
mercado-ops ads snapshot \
  --store-key jingjing-mlc \
  [--date-from YYYY-MM-DD] \
  [--date-to YYYY-MM-DD] \
  [--workspace-dir PATH]
```

日期规则：

- 未传日期时，默认查询 `America/Santiago` 时区的昨天，`date_from` 与 `date_to` 相同。
- 仅传一个日期参数视为参数错误，避免产生隐式范围。
- 日期范围必须满足 `date_from <= date_to`。
- 首版店铺时区由 `site_id=MLC` 映射为 `America/Santiago`，后续可扩展为站点时区表。

输出规则：

- stdout 只能写入一个合法 JSON 文档。
- 不生成结果文件，不修改 runtime 数据。
- 诊断日志如有需要只能写入 stderr。
- JSON 使用 UTF-8；键名和枚举值保持稳定。

## 4. 总体架构

采用分层快照编排方案，避免把 API 细节、业务容错和 CLI 输出耦合在一起。

### 4.1 通用 API 客户端

文件：`tool-src/src/mercado_ops/meli/api_client.py`

职责：

- 保持现有 `meli_get` 等接口向后兼容。
- 新增可传自定义请求头的底层读取能力，以支持 Ads API 的版本头。
- 提供保留 HTTP 状态码和响应体的响应接口，供 Ads 层判断兼容性与产品不可用状态。
- 继续复用现有 token 加载及首次 401 后刷新并重试一次的行为。
- 不在该层判断 `BADS`、`DISPLAY` 的业务含义。

### 4.2 Ads API 适配层

文件：`tool-src/src/mercado_ops/meli/ads_api.py`

职责：

- 封装本土店 Product Ads、Brand Ads 和 Display Ads 的只读端点。
- 统一维护端点路径、版本头、分页参数与 TACOS 兼容矩阵。
- 将 endpoint 特有的数组、对象和分页根结构转换为稳定的适配层返回值。
- 对已知不支持 TACOS 的端点不发送该指标，不能依靠每次 400 后再试来完成正常查询。
- 保留单个 Ad Group 详情和商品映射适配方法，但首版快照编排不调用。

### 4.3 Ads 快照编排层

文件：`tool-src/src/mercado_ops/core/ads_snapshot.py`

职责：

- 解析店铺站点、日期和时区。
- 发现 Ads 产品并按能力执行后续查询。
- 负责全量分页、去重、结果排序与汇总。
- 区分产品不可用、局部查询失败和整体失败。
- 保留 API 原始指标值，不把缺失值、空对象、空结果和全零指标混为一类。
- 生成与 CLI 无关的 Python 数据结构，不打印、不写文件。

### 4.4 CLI 层

文件：`tool-src/src/mercado_ops/cli/main.py`

职责：

- 注册 `ads snapshot` 子命令和参数校验。
- 调用快照编排层。
- 将结果序列化为一个 JSON 文档写入 stdout。
- 根据总体状态返回稳定退出码。

## 5. 查询流程

1. 读取 `--store-key` 对应店铺配置和有效 token。
2. 根据站点确定时区并解析查询日期。
3. 分别发现 `PADS`、`BADS`、`DISPLAY` advertiser。
4. 若 Product Ads 可用，分页拉取全部 Campaign 及区间指标。
5. 对每个 Campaign 查询详情及按日 Ad Group 指标。
6. 分页拉取全部 Ad Group 及区间指标。
7. 对每个 Ad Group 查询 Ads/Items。
8. 汇总顶层指标、API 调用摘要和错误，输出最终 JSON。

查询必须设置分页终止条件，并对异常重复页或无进度页进行保护，避免无限循环。

## 6. 输出契约

顶层结构：

```json
{
  "schema_version": 1,
  "status": "success",
  "generated_at": "2026-08-27T00:00:00Z",
  "store_key": "jingjing-mlc",
  "site_id": "MLC",
  "timezone": "America/Santiago",
  "period": {
    "date_from": "2026-08-26",
    "date_to": "2026-08-26",
    "defaulted": true
  },
  "products": {
    "PADS": {},
    "BADS": {},
    "DISPLAY": {}
  },
  "product_ads": {
    "metrics_summary": {},
    "campaigns": [],
    "ad_groups": []
  },
  "api_calls": [],
  "errors": []
}
```

### 6.1 `status`

- `success`：主查询成功。`BADS` 或 `DISPLAY` 返回已知产品不可用 404 仍属于成功。
- `partial`：Product Ads 主体可返回，但一个或多个 Campaign、Ad Group 或 Ads 子查询失败。
- `failed`：配置、认证、网络、advertiser 发现或 Product Ads 主查询失败，无法形成可信快照。

### 6.2 `products`

每个产品至少包含：

- `status`：`available`、`unavailable` 或 `error`。
- `advertiser_id`：可用时返回，否则为 `null`。
- `http_status`：最近一次发现请求状态码。
- `reason`：不可用或失败的简短机器可读原因。

`BADS`、`DISPLAY` 的产品级 404 应标准化为 `unavailable`，不得污染顶层 `errors` 或使总体状态降级。

### 6.3 Product Ads 数据

- `campaigns` 保留 Campaign 基础字段、详情、区间指标和按日 Ad Group 指标。
- `ad_groups` 保留所属 Campaign、类型、状态、区间指标和 Ads/Items。
- 原始数字不做字符串格式化，不将 `null` 或缺失字段强制替换为 `0`。
- `{}`、`[]`、指标字段缺失和所有指标为零具有不同语义，必须原样可辨。
- 输出顺序稳定：Campaign 按 ID 排序，Ad Group 按 Campaign ID、Ad Group ID 排序。

### 6.4 `api_calls`

记录足以排查问题的请求摘要，不得包含 access token、authorization code 或敏感请求头。每项至少包含：

- 产品、操作名、HTTP 方法和脱敏路径。
- HTTP 状态码、耗时和结果数量。
- 页码或 offset/limit（若适用）。
- 是否为兼容性降级或重试。

### 6.5 `errors`

每项至少包含：

- `scope`：失败所属 advertiser、campaign、ad_group 或 ads/items。
- `operation`：失败操作。
- `http_status`：无 HTTP 响应时为 `null`。
- `code` 与 `message`：适合机器判断和人工阅读的错误信息。
- `retryable`：是否适合稍后重试。

## 7. 错误与退出码

| 状态 | 退出码 | 含义 |
| --- | ---: | --- |
| `success` | `0` | 查询完成，或仅存在已知不可用广告产品 |
| `failed` | `1` | 无法形成可信 Product Ads 快照 |
| `partial` | `2` | 主体数据可用，但存在局部失败 |

参数解析错误沿用 CLI/argparse 的现有退出行为，不包装为快照 JSON。

## 8. 兼容性与安全约束

- 仅访问 GET 类只读端点。
- 不打印或保存 access token、refresh token、client secret、authorization code。
- Product Ads 使用本土店 `/advertising/...` 路径，不使用 Global Selling `/marketplace/advertising/...` 路径。
- API 版本头集中维护，不能散落在 CLI 或编排层。
- TACOS 是否支持按具体 endpoint 定义；已实测单个 Ad Group 详情不支持 TACOS。
- 广告产品不可用只按明确的产品发现 404 归类，不能把任意 404 都吞掉。

## 9. 验证策略

### 9.1 单元与契约测试

- advertiser 发现：可用、产品级 404、认证失败。
- Campaign 和 Ad Group 多页分页、空页终止、重复页保护。
- Campaign 详情及按日 Ad Group 指标的数组根结构。
- `ITEM`、`FAMILY` 字段差异和 `CATALOG` 透传。
- 指标缺失、空对象、空结果和全零指标的差异保留。
- TACOS endpoint 兼容矩阵。
- 局部失败生成 `partial`，主查询失败生成 `failed`。
- stdout 可被 `jq` 直接解析且没有日志污染。
- 不生成任何快照文件。

### 9.2 真实只读集成验证

使用 Jingjing 店铺执行：

```bash
mercado-ops ads snapshot --store-key jingjing-mlc | jq .
```

验收重点：

- Product Ads advertiser、Campaign、Ad Group 和 Ads/Items 数量与直接 API 探测一致。
- `BADS`、`DISPLAY` 不可用时命令仍以 `success` 和退出码 `0` 完成。
- 默认日期使用智利时区昨天。
- 终端只输出一个 JSON，执行期间不产生结果文件。
- 全流程不调用写接口。

## 10. 后续扩展

在不破坏 `schema_version=1` 的前提下，可增加独立的诊断、报表和写操作命令。写操作必须重新设计审批、幂等、审计和回滚机制，不能直接复用本快照命令的容错语义。

## 11. 实施与验收记录

2026-08-27 使用 Jingjing 店铺按默认日期执行真实只读验收：

- 顶层状态为 `success`，默认日期为智利时区昨天 `2026-08-26`。
- PADS advertiser 为 `3267878`；BADS、DISPLAY 为预期产品级 404，不使总体状态降级。
- 返回 2 个 Campaign、24 个 Ad Group（17 个 `ITEM`、7 个 `FAMILY`）和 24 个 Ads/Items。
- 共记录 33 次 GET：31 次 HTTP 200、2 次预期 HTTP 404，`errors` 为空。
- 离线全量测试为 180 passed，Ads/API client 契约测试为 28 passed。
- 未生成 Ads 结果文件；access token 到期后由既有 OAuth 安全机制正常刷新 token 与 last-good 备份。
