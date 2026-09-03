# Mercado Ads 体系全景与 API 参考

> 资料检索截止：2026-08-27  
> 适用项目：`mercado-ops`  
> 当前店铺上下文：Jingjing，智利站 `MLC` 本土店  
> 资料口径：API 以 `developers.mercadolibre.cl` 本土卖家文档为准，产品体系以 Mercado Ads Knowledge Hub 和 Academy 官方资料为辅。

## 1. 文档目的与结论

本文用于回答四个问题：

1. Mercado Ads 目前有哪些广告产品，各自解决什么问题。
2. 哪些产品有公开 API，API 能读取或管理到什么粒度。
3. Product Ads 在 2026 年 Ad Group 迁移后应采用哪套接口。
4. `mercado-ops` 后续接入 Ads 时，应如何划分实体、指标、同步和写操作边界。

核心结论：

- Mercado Ads 的业务产品体系大于开放 API 体系。业务侧包含 Search、Brand、Display、Video、Dynamic Catalog、Audience 和品牌合作产品；公开 Developer API 当前明确暴露的产品标识只有 `PADS`、`BADS`、`DISPLAY`。
- Video Ads 没有发现独立的公开 `product_id`。Developer 文档将视频表现为 Display 的 `Social` 或 `Video` 类型 line item。
- Product Ads 是卖家最直接的效果广告能力，也是 Jingjing 最适合优先接入的 Ads 产品。
- 2026 年 Product Ads 已从 item/ads 旧模型迁移到 `ad_group` 模型。新实现不得继续依赖已在 2026-05 永久下线的旧端点。
- 应用 Advertising 功能权限、店铺 OAuth 授权和具体 Ads 产品开通是三层独立条件。token 可读写不代表该卖家已经获得 `PADS`、`BADS` 或 `DISPLAY` advertiser。
- 本阶段应先做只读发现和报表同步；在实体映射、时区、归因和幂等性验证完成前，不应直接开放预算、状态和投放对象写操作。

## 2. 资料可信度标记

本文使用以下标记区分事实和工程判断：

| 标记 | 含义 |
|---|---|
| **官方确认** | Mercado Libre / Mercado Ads 官方页面明确说明，或官方 API 示例明确展示 |
| **工程判断** | 基于官方接口结构得出的接入设计建议，不代表平台承诺 |
| **待实测** | 官方资料不完整、路径存在版本差异，必须用 Jingjing 授权做实际请求确认 |

官方文档存在地区路由混杂、旧页仍可访问和页面更新不同步的问题。实现时应以本文列出的 2026 新模型为基线，并在上线前重新核对官方页。

### 2.1 本土店资料边界

- Jingjing 是智利 `MLC` 本土店，不属于 Mercado Libre Global Selling。
- 可执行 API 契约以 `developers.mercadolibre.cl` 发布的本土卖家文档为第一优先级。
- Global Selling 文档可以作为实体演进的旁证，但其中 `/marketplace/advertising/...` 等路径不得直接用于 Jingjing。
- 本土 Product Ads 文档当前使用 `/advertising/{site_id}/...`；路径中的 `channel=marketplace` 是投放渠道字段，不代表应增加 `/marketplace` URL 前缀。
- 若本土文档与 Global Selling 文档冲突，先按本土文档实现，再用 Jingjing 授权做无副作用 GET 实测。

## 3. Ads 产品体系全景

### 3.1 业务产品层与开放 API 层

| 业务族 | 产品/形态 | 主要目标 | 典型位置或载体 | 独立公开 API 状态 |
|---|---|---|---|---|
| Search Ads | Product Ads | 转化、销量、商品曝光 | 搜索结果、商品页及推荐位中的赞助商品 | **官方确认**：`product_id=PADS` |
| Search Ads | Brand Ads | 品牌词/类目词曝光和引流 | 搜索结果 Position 0，品牌素材加 3 个商品 | **官方确认**：`product_id=BADS` |
| Display Ads | Programmatic Display | Awareness、Consideration、Conversion | Mercado Libre、Mercado Pago 及扩展网络中的原生展示位 | **官方确认**：`product_id=DISPLAY` |
| Display Ads | Guaranteed | 保量曝光 | 直接采购的固定 CPM 库存 | **官方确认**：属于 `DISPLAY` campaign |
| Video Ads | Social Commerce Video Ads | 品牌发现与全链路测量 | TikTok 竖版 feed，由 Mercado Ads DSP 管理 | **官方确认产品存在**；未发现独立公开 API 契约，MLC 可用性待确认 |
| Video Ads | Streaming Video Ads | 品牌认知 | Mercado Play、Disney+ 等流媒体横版视频库存 | **官方确认产品存在**；Display 有 `Video` line item，但不能视为完整产品 API，MLC 库存待确认 |
| Video Ads | Online Video Ads | 站外视频触达 | Extended Network 的 In-Stream、Out-Stream、Interstitial | **官方确认产品存在**；未发现独立公开 API 契约，MLC 可用性待确认 |
| Catalog | Dynamic Catalog Ads | 基于目录动态展示商品 | 动态商品素材 | **官方确认产品存在**；未发现独立公开 API 契约 |
| Audience/Data | Audience Hub | 第一方受众洞察与激活 | 受众创建、分析、激活 | **官方确认产品存在**；未发现独立公开 API 契约 |
| Brand Solutions | BrandLab / Co-Branded | 定制化品牌合作 | 内容、专题和联合营销 | **官方确认产品存在**；未发现标准化公开 API |

这里的“没有发现独立公开 API”不等于产品不可购买，只表示当前官方 Developer 文档未提供可供本项目直接集成的独立 API 契约。

Video 商业产品与 Display API 的 line item 类型不是严格一一对应关系。Display 开发者文档中的 `Social` 指 Mercado Libre Clips 竖版视频位；Knowledge Hub 的 Social Commerce Video Ads 指通过 DSP 投放 TikTok feed。两者名称接近，但不能共用一个产品定义。

### 3.2 三个公开 API 产品的定位

#### Product Ads

- 面向有在售商品的卖家，按赞助商品参与竞价。
- 系统可自动挑选适合推广的商品，也可由卖家在自定义 campaign 中管理。
- 官方资格条件包括：信誉至少为黄色、账号达到一定注册时间和销量门槛、没有 Mercado Libre 逾期账单。
- 归因窗口为广告点击后 14 天。
- 区分直接销售、间接销售和自然销售，用于计算广告贡献与整体经营效果。

#### Brand Ads

- 面向符合资格的品牌店铺，争夺搜索结果 Position 0。
- 素材通常包含品牌信息和 3 个商品。
- 竞价由关键词、最大 CPC 和 Ad Score 共同影响。
- Marketplace 版本官方列出的支持站点包含智利 `MLC`。
- 资格通常要求 Official Store 或 Mi Página、绿色及以上信誉、至少 3 个 listing。

#### Display Ads

- 覆盖上层漏斗到转化，可运行 programmatic 或 guaranteed campaign。
- 通常由 Mercado Ads 商务顾问开通，不应假设所有卖家可通过 API 自助启用。
- API 公开 campaign、line item、creative 和报表读取能力。
- Video 在开发者实体模型中隶属于 Display line item，而不是第四个独立 advertiser 产品。

### 3.3 Audience、DSP 与跨产品测量

Mercado Ads 的高级能力还包括：

- Audience Insights / Audience Hub：基于第一方交易数据使用 In Market、购买倾向、人口属性、自定义/CRM 和 Lookalike 受众。
- Dynamic Catalog Ads：把商品目录动态投放到 Extended Network。
- Conversion Path：按 DSP Display、DSP Video、Brand Ads、Product Ads 分析归因销售与辅助销售路径。
- Brand Analytics、Media Planner、BrandLab 等规划、创意和测量服务。

这些能力主要面向获得 DSP 或品牌/agency 账户权限的 advertiser。官方当前没有给出 Audience Hub、CRM audience、Lookalike、Conversion Path 的公开 Developer API，Jingjing 也不能因为获得 Product Ads 权限就默认获得这些能力。

DSP 高级账户不是本土卖家的默认能力，通常需要 Mercado Ads 商务顾问或 CSM 创建账户结构并释放权限。

## 4. 统一访问模型

### 4.1 三层准入条件

一次 Ads API 调用成功至少依赖三层条件：

1. 应用配置了 Ads 功能权限。
2. 当前店铺完成 OAuth 授权，access token 仍有效，并授予应用所需的标准 `read` / `write` 操作范围。
3. Mercado Ads 为该卖家开通了目标产品，并生成该产品下的 advertiser。

Mercado Libre 官方把 Advertising 归类为应用的功能权限，把 `read`、`write`、`offline_access` 归类为 OAuth scopes。二者相关但不是同一个概念；本项目不得虚构名为 `advertising` 的标准 OAuth scope。

因此，以下两种判断都是错误的：

- “OAuth 成功，所以 Product Ads 一定可用。”
- “同一个卖家有 PADS advertiser，所以 BADS 和 DISPLAY advertiser_id 相同或必然存在。”

### 4.2 Advertiser 发现

三个产品都先从 advertiser discovery 开始：

```http
GET /advertising/advertisers?product_id=PADS
GET /advertising/advertisers?product_id=BADS
GET /advertising/advertisers?product_id=DISPLAY
Authorization: Bearer <ACCESS_TOKEN>
Api-Version: 1
```

工程上应把 advertiser 主键建模为：

```text
(store_key, site_id, product_id, advertiser_id)
```

不能只保存一个全店通用的 `advertiser_id`。

Product Ads 官方文档说明，若 discovery 返回 `404` 且消息类似 `No permissions found for user and application`，通常表示该用户尚未开通该广告产品，而不只是 OAuth token 无效。

### 4.3 统一实体关系

```text
Meli application
  -> OAuth authorization for Jingjing
    -> advertiser(PADS)
      -> campaign
        -> ad_group(ITEM | FAMILY | CATALOG)
          -> ads / item variants
    -> advertiser(BADS)
      -> campaign(automatic | custom)
        -> items
        -> keywords
    -> advertiser(DISPLAY)
      -> campaign(programmatic | guaranteed)
        -> line_item(Display | Social | Video)
          -> creatives
```

### 4.4 共同技术约束

- 使用 OAuth bearer token，不在设计文档或日志中落盘明文 token。
- Product Ads 新端点普遍要求 `Api-Version: 2`；advertiser discovery 示例使用版本 1。
- 报表请求通常只支持最近 90 天，不能把 Ads API 当作无限期历史仓库。
- 指标会延迟更新。Product Ads 官方说明数据约在 GMT-3 10:00 后可用，因此当天数据必须标记为未结算。
- `site_id`、时区和币种必须随快照保存。Jingjing 的站点是 `MLC`，金额通常为 CLP，但应以 API 返回值为事实来源。
- 不同 Ads 产品的同名指标不一定具有完全相同的归因口径，跨产品汇总前必须保留 `product_id` 和原始字段。

## 5. Product Ads 深入参考

### 5.1 自动与自定义 campaign

| 类型 | 行为 | 适用场景 |
|---|---|---|
| Automatic | 平台根据销售表现自动选择商品，首次使用时通常是默认方式 | 快速启动、商品较多、暂时不需要精细分组 |
| Custom | 可创建多个 campaign，自行设置预算、目标和商品范围 | 分品类、毛利、季节或经营策略精细管理 |

自动选择不代表完全不可干预；官方资料说明卖家仍可添加或移除推广对象。具体可写端点必须以当前写操作文档为准。

### 5.2 2026 年 Ad Group 模型

Product Ads 当前把投放对象统一为 `ad_group`：

| `ad_group` 类型 | 含义 | 影响范围 |
|---|---|---|
| `ITEM` | 传统单 listing | 该 listing 对应广告 |
| `FAMILY` | User Product 家族 | 同一 User Product 下的变体统一管理 |
| `CATALOG` | Catalog Product | 目录商品关联的广告集合 |

重要变化：

- 变体和 Catalog/User Product 关系不再适合用旧 item 端点逐个管理。
- 对 `ad_group` 的状态、campaign 归属等操作可能影响组内全部变体。
- item_id 仍可作为搜索过滤条件，但返回的稳定管理实体是 `ad_group_id`。
- 新实现必须先建立 `item_id -> ad_group_id -> campaign_id` 映射，再读取指标或执行写操作。

### 5.3 当前只读端点

除 advertiser discovery 外，以下端点按 `developers.mercadolibre.cl` 的 2026 本土卖家新模型整理。不要给这些路径增加 Global Selling 的 `/marketplace` 前缀：

| 能力 | 方法与路径 | 版本 | 说明 |
|---|---|---|---|
| 搜索 campaigns | `GET /advertising/{site_id}/advertisers/{advertiser_id}/product_ads/campaigns/search` | 2 | campaign 列表、分页和过滤 |
| campaign 详情 | `GET /advertising/{site_id}/product_ads/campaigns/{campaign_id}` | 2 | 状态、预算、目标、策略和份额类指标 |
| 通过 item 查 ad group | `GET /advertising/{site_id}/advertisers/{advertiser_id}/product_ads/ad_groups/search?filters[item_ids]={item_id}` | 2 | 必须使用复数 `filters[item_ids]` |
| 搜索 ad groups | `GET /advertising/{site_id}/advertisers/{advertiser_id}/product_ads/ad_groups/search` | 待实测 | 可结合日期、指标和过滤条件；本土当前示例未明确展示 version header |
| ad group 详情 | `GET /advertising/{site_id}/product_ads/ad_groups/{ad_group_id}` | 待实测 | 广告组属性和指标；本土当前示例未明确展示 version header |
| campaign 下 ad group 指标 | `GET /advertising/{site_id}/product_ads/campaigns/{campaign_id}/ad_groups/metrics` | 2 | 替代旧 ads metrics |
| ad group 下广告对象 | `GET /advertising/{site_id}/product_ads/ad_groups/{ad_group_id}/ads` | 2 | 读取组内 ads/items |

表中已确认版本 2 的请求应显式发送：

```http
Authorization: Bearer <ACCESS_TOKEN>
Api-Version: 2
```

官方页面在不同地区路由下仍可能展示旧路径。若页面没有 `site_id`、没有 `ad_groups`，或仍以 item/ads metrics 为主，应视为旧版资料。

本土文档在部分页面中列出 `marketplace` 和 `mshops` channel，但当前 Ad Group 页面并不完全一致。Jingjing 是 Marketplace 本土店，第一版只使用 `channel=marketplace`；不要在未实测前扩展到 `mshops`。

### 5.4 Campaign 目标与 2026 ROAS 迁移

Product Ads 已迁移到 `roas_target`：

- `roas_target` 从 2026-01 起启用，并成为当前标准目标。
- `acos_target` 只用于迁移兼容，官方给出的过渡期截至 2026-03-30；新数据模型不得再把它作为主配置字段。
- 官方范围为 `1 <= roas_target <= 35`。
- 较低 ROAS target 倾向于扩大竞争力和销量，较高 ROAS target 倾向于保护广告收益率但可能减少流量。
- 官方返回策略值包括 `PROFITABILITY`、`INCREASE`、`VISIBILITY`。

官方不同产品页面对未消耗预算是否滚存存在不一致表述。本项目不得硬编码预算 rollover 规则，应以 Jingjing Ad Manager 的实际账户规则和 API 响应为准。

两者关系：

```text
ROAS = 广告归因销售额 / 广告消耗
ACOS = 广告消耗 / 广告归因销售额 * 100
ACOS = (1 / ROAS) * 100
```

### 5.5 Product Ads 指标

官方接口中常见字段如下，最终以实际响应为准：

| 类别 | 字段 | 含义 |
|---|---|---|
| 流量 | `prints`、`clicks`、`ctr` | 展示、点击、点击率 |
| 成本 | `cost`、`cost_usd`、`cpc` | 本币消耗、美元消耗、平均点击成本 |
| 效率 | `acos`、`roas`、`cvr`、`tacos` | 广告成本率、广告回报、转化率、整体广告成本率 |
| 直接归因 | `direct_items_quantity`、`direct_units_quantity`、`direct_amount` | 点击广告商品后购买该卖家的同一商品 |
| 间接归因 | `indirect_items_quantity`、`indirect_units_quantity`、`indirect_amount` | 点击广告后购买该卖家的其他商品 |
| 自然销售 | `organic_items_quantity`、`organic_units_quantity`、`organic_amount` | 非广告归因销售 |
| 合计 | `units_quantity`、`total_amount`、`advertising_items_quantity` | 销量、销售额和广告商品数量等汇总 |
| 竞争份额 | `sov`、`impression_share`、`top_impression_share` | 曝光份额及顶部曝光份额 |
| 丢失份额 | `lost_impression_share_by_budget`、`lost_impression_share_by_ad_rank` | 因预算或广告排名丢失的曝光份额 |
| 基准 | `acos_benchmark` | 平台提供的 ACOS 参考基准 |

`tacos` 的工程解释通常是“广告消耗 / 总销售额”，但在进入经营看板前应使用 Jingjing 实际响应和官方字段说明验证分母口径，不能只按名称推断。

### 5.6 归因和时间窗口

- Product Ads 采用点击后 14 天归因窗口。
- 同一卖家、同一商品形成直接归因；同一卖家的其他商品形成间接归因。
- API 报表通常只允许查询最近 90 天。
- 当日和最近日期可能因 GMT-3 的数据刷新节奏发生回补。
- 本地同步必须支持覆盖更新最近若干天，而不是把每日结果视为不可变事件。

建议同步策略：

```text
每日同步：重拉最近 21 天，覆盖 14 天归因窗口并留出回补余量
历史回填：按不超过 90 天的窗口分页拉取
事实主键：store_key + product_id + entity_type + entity_id + metric_date
原始证据：保存请求参数、响应时间、API version 和原始响应快照
```

以上同步策略属于**工程判断**，不是 Mercado Ads 官方 SLA。

### 5.7 已下线的旧端点

官方 2026 迁移说明已将以下旧模式端点列为永久删除。新代码不得使用：

```text
GET /advertising/product_ads/items/{item_id}
GET /advertising/{site_id}/product_ads/items/{item_id}
GET /advertising/advertisers/{advertiser_id}/product_ads/items
GET /advertising/{site_id}/advertisers/{advertiser_id}/product_ads/items/search
GET /advertising/product_ads/campaigns/{campaign_id}
GET /advertising/advertisers/{advertiser_id}/product_ads/campaigns
GET /advertising/product_ads/campaigns/{campaign_id}/metrics
GET /advertising/product_ads_2/campaigns/{campaign_id}/metrics
GET /advertising/product_ads/campaigns/{campaign_id}/ads/metrics
GET /advertising/product_ads_2/campaigns/{campaign_id}/ads/metrics
GET /advertising/product_ads/ads/search
```

删除时间集中在 2026-05-27 至 2026-05-30。旧的 campaign ads metrics 应改用 campaign 下的 `ad_groups/metrics`。

### 5.8 Product Ads 写操作边界

本土官方新文档导航中包含添加、移动、更新、批量管理和删除广告对象，但 2026 当前页面是 `lectura` 文档，没有完整确认 MLC 可用的 POST、PUT、DELETE 路径、body 和幂等规则。本文不使用 Global Selling API 补齐这些空白，也不把旧本土页面直接当作当前可执行契约。

在实现任何写操作前，必须逐项确认：

1. 当前正式 URL、HTTP method 和 `Api-Version`。
2. 操作对象是 `ad_group` 还是组内 `ads`。
3. 对 `FAMILY`、`CATALOG` 变体的影响范围。
4. campaign 状态、预算和 ROAS target 的合法状态转换。
5. 批量请求的单批上限、部分成功结构和重试语义。
6. 删除是逻辑停投、移出 campaign，还是不可逆删除。

### 5.9 报表、异步任务和限流

- 本土 Product Ads 公开文档当前提供同步 JSON metrics 查询。
- `metrics_summary=true` 只是让响应包含汇总值，不是异步报表任务。
- 没有确认“创建报表任务、轮询状态、下载 CSV/XLSX”的 Product Ads reports endpoint。
- 没有公布 Product Ads 专属 RPM、QPS 或固定的 `429` 重试窗口。
- 实现必须对 `429` 使用带 jitter 的指数退避，限制同一 advertiser 的并发，并记录 endpoint、时间和 HTTP status。
- 在官方未公布硬上限时，不能把测试观察到的阈值写成平台承诺。

## 6. Brand Ads 深入参考

### 6.1 Campaign 类型

| 类型 | 商品和关键词管理 | API 读取表现 |
|---|---|---|
| Automatic | 平台管理与 `official_store_id` / `destination_id` 关联的商品和关键词 | 单独读取 items/keywords 可能返回空的 `200`，应主要看 metrics |
| Custom | 广告主管理 3 至 10 个商品、1 至 200 个关键词 | 可读取 items、keywords 和各层指标 |

### 6.2 Brand Ads 端点

| 能力 | 方法与路径 |
|---|---|
| Advertiser 发现 | `GET /advertising/advertisers?product_id=BADS` |
| Campaign 列表 | `GET /advertising/advertisers/{advertiser_id}/brand_ads/campaigns` |
| Campaign 详情 | `GET /advertising/advertisers/{advertiser_id}/brand_ads/campaigns/{campaign_id}` |
| Campaign 商品 | `GET /advertising/advertisers/{advertiser_id}/brand_ads/campaigns/{campaign_id}/items` |
| Campaign 关键词 | `GET /advertising/advertisers/{advertiser_id}/brand_ads/campaigns/{campaign_id}/keywords` |
| 全 Campaign 指标 | `GET /advertising/advertisers/{advertiser_id}/brand_ads/campaigns/metrics` |
| 单 Campaign 指标 | `GET /advertising/advertisers/{advertiser_id}/brand_ads/campaigns/{campaign_id}/metrics` |
| 关键词指标 | `GET /advertising/advertisers/{advertiser_id}/brand_ads/campaigns/{campaign_id}/keywords/metrics` |
| 汇总 | `GET /advertising/advertisers/{advertiser_id}/brand_ads/campaigns/full_summary` |

指标接口需要按官方要求传入 `date_from`、`date_to`，部分接口支持 `aggregation_type=daily`。历史范围通常为最近 90 天。

### 6.3 Brand Ads 指标

常见指标包括：

- `prints`、`clicks`、`ctr`、`cvr`
- `consumed_budget`、`cost_per_clicks`、`acos`
- `attribution_order_conversions`、`attribution_order_amount`
- `leads`
- 关键词层的 `won_auctions`、`goal_cpc_max`、`recommendation`

常见状态包括 `active`、`paused`、`disabled`；汇总响应也可能使用大写 `ACTIVE`、`PAUSED`、`BLOCKED`。本地模型应保留原值，并另做规范化展示，不能假设大小写和枚举完全统一。

Brand Ads 指标请求的本土错误语义包括：无指标可能返回 `204 No Content`；缺少参数、日期超过 90 天或参数非法返回 `400`；无权访问 advertiser 返回 `401`；平台异常返回 `500`。空 `200`、`204` 和 `404` 必须分别处理。

智利本土文档没有确认 Brand Ads advertiser 会自动迁移到 Product Ads。即使其他地区或 Global Selling 文档出现迁移说明，也不能据此修改 Jingjing 的产品发现逻辑。

## 7. Display 与 Video Ads 深入参考

### 7.1 Campaign 和 Line Item

| 层级 | 类型 | 说明 |
|---|---|---|
| Campaign | Programmatic | 支持 Awareness、Consideration、Conversion 等目标，按程序化方式投放 |
| Campaign | Guaranteed | 直接合同、固定 CPM、保量库存 |
| Line Item | `Display` | 图片、文字等原生展示素材，覆盖 Mercado Libre / Mercado Pago 等库存 |
| Line Item | `Social` | 竖版视频加底部 banner，典型载体为 Clips |
| Line Item | `Video` | 横版流媒体视频，仅支持 Awareness |

因此，本项目的 API 模型应把 Video 作为 Display line item 的媒介类型，而不是自行创建 `VIDEO` advertiser product。

### 7.2 Display 端点

| 能力 | 方法与路径 |
|---|---|
| Advertiser 发现 | `GET /advertising/advertisers?product_id=DISPLAY` |
| Campaign 列表 | `GET /advertising/advertisers/{advertiser_id}/display/campaigns` |
| Campaign 指标 | `GET /advertising/advertisers/{advertiser_id}/display/campaigns/{campaign_id}/metrics` |
| Line Item 列表 | `GET /advertising/advertisers/{advertiser_id}/display/campaigns/{campaign_id}/line_items` |
| Line Item 指标 | `GET /advertising/advertisers/{advertiser_id}/display/metrics?dimension=line_items&campaign_id={campaign_id}` |
| Creative 列表 | `GET /advertising/advertisers/{advertiser_id}/display/campaigns/{campaign_id}/line_items/{line_item_id}/creatives` |
| Creative 指标 | `GET /advertising/advertisers/{advertiser_id}/display/metrics?dimension=creatives&line_item_id={line_item_id}` |

指标请求还需传入 `date_from` 和 `date_to`。官方资料给出的可查询历史通常为最近 90 天。

### 7.3 Display 指标和归因视角

常见媒体指标：

- `prints`、`clicks`、`ctr`
- `reach`、`average_frequency`
- `active_views`、`completed_views`
- `consumed_budget`、`cpm`、`cpc`

常见转化指标：

- `cpa_order`、`cpa_ppv`、`roas`
- `units`、`direct_amount`、`direct_item_quantity`
- `attribution_ppv`、`add_to_cart`、`bookmark`、`checkout`
- `leads`、`cpl`

Display 报表提供两种重要的归因时间视角：

| 视角 | 含义 |
|---|---|
| `event_time` | 转化或行为实际发生的日期 |
| `touch_point` | 被归因的广告点击或曝光发生日期 |

两种视角不能直接相加。经营报表应明确展示所选视角，底层快照应分别保存。

Knowledge Hub 对 Display / Extended Network 的业务口径是 14 天归因窗口，同时包含 click-through 和可见曝光后的 view-through；多次交互时点击优先。该业务口径不改变 API 中 `event_time` 与 `touch_point` 必须分开保存的要求。

## 8. 跨产品指标口径

### 8.1 可直接理解的基础公式

```text
CTR  = clicks / prints
CPC  = cost / clicks
ROAS = attributed_revenue / cost
ACOS = cost / attributed_revenue * 100
```

当分母为 0 时，不要写入 0 冒充真实比率，应保存为 `null` 或明确的不可计算状态。

### 8.2 不能直接合并的指标

- Product Ads 的直接/间接销售与 Display 的 event-time/touch-point 归因不是同一维度。
- Brand Ads 关键词竞价指标不能与 Product Ads ad group 指标按名称硬拼。
- `prints` 虽可统一展示为“曝光”，仍应保留来源产品和原始字段名。
- `cost`、`consumed_budget` 需统一币种后才能汇总；不要混合 CLP 和 USD 字段。
- 当天数据、14 天归因回补和 90 天查询限制应在报表元数据中明确表达。

## 9. `mercado-ops` 推荐接入顺序

以下为**工程判断**，不是官方要求。

### 阶段 0：权限和产品发现

- 为 Jingjing 分别请求 `PADS`、`BADS`、`DISPLAY` advertiser。
- 保存 HTTP status、官方 error body、advertiser_id、site_id 和 discovery 时间。
- 把“OAuth 有效”和“广告产品已开通”拆成两个健康状态。

### 阶段 1：Product Ads 只读快照

- 拉取 campaign 列表和详情。
- 拉取 ad groups、组内 ads 和最近 21 天指标。
- 建立 item_id、ad_group_id、campaign_id 映射。
- 保存 API version 和原始 JSON 证据。
- 验证 MLC 时区、CLP 金额、无投放店铺和空结果行为。

### 阶段 2：经营洞察

- 在现有 `insights` 中增加广告消耗、归因销售、ROAS/ACOS、自然销售和总销售的分层展示。
- 对最近 14 至 21 天标记为可回补数据。
- 商品维度按 ad group 聚合后再与 listing 经营数据关联。
- 默认只读，不在日报过程中自动修改预算或投放状态。

### 阶段 3：受控写操作

- 先实现 dry-run 和请求证据落盘。
- 只允许显式指定 store、product、advertiser、campaign 和 ad group。
- 对预算、ROAS target、状态变更增加前后值校验和人工确认。
- 写操作失败不得自动改用旧 item/ads 端点降级。

### 阶段 4：Brand / Display 扩展

- 只有 discovery 确认产品已开通后再建设对应同步器。
- Brand Ads 重点保留关键词和 Position 0 竞价指标。
- Display 重点保留 line item 类型、creative 和两种归因时间视角。
- Audience Hub、Dynamic Catalog Ads、BrandLab 暂不纳入 API 实现范围，除非官方提供明确契约或商务侧提供专用接口。

## 10. Jingjing 当前待验证清单

| 检查项 | 当前结论 |
|---|---|
| 店铺与站点 | 已知：`jingjing-mlc` / `MLC` |
| OAuth 授权 | 已完成回调；实际 token 健康状态应由现有 auth 工具验证 |
| 应用 Advertising 权限 | **待核对**：在 DevCenter 确认 Advertising 功能权限及 Read and write；不能只根据 token 的标准 scopes 推断 |
| PADS advertiser | **待实测** |
| BADS advertiser | **待实测**；MLC 在 Brand Ads Marketplace 官方支持站点内，但店铺资格未知 |
| DISPLAY advertiser | **待实测**；通常需要 Mercado Ads 商务开通 |
| Product Ads campaign/ad group | **待实测**；只有 discovery 成功后才查询 |
| 当地币种与报表时区 | **待实测**；预期 CLP，报表刷新参考 GMT-3 |

注意：不要把 OAuth callback 中收到的 authorization code 当作长期 access token 使用，也不要把 token 或 app secret 写入本文。

## 11. 实现前的最小探测请求

以下请求只用于说明顺序，执行时应从现有安全 token 存储读取，不要把 token 直接写入 shell history：

```bash
curl -sS 'https://api.mercadolibre.com/advertising/advertisers?product_id=PADS' \
  -H 'Authorization: Bearer <ACCESS_TOKEN>' \
  -H 'Api-Version: 1'

curl -sS 'https://api.mercadolibre.com/advertising/advertisers?product_id=BADS' \
  -H 'Authorization: Bearer <ACCESS_TOKEN>' \
  -H 'Api-Version: 1'

curl -sS 'https://api.mercadolibre.com/advertising/advertisers?product_id=DISPLAY' \
  -H 'Authorization: Bearer <ACCESS_TOKEN>' \
  -H 'Api-Version: 1'
```

只有响应明确返回 advertiser 后，才拼接后续 campaign 路径。不要猜 advertiser_id，也不要跨产品复用。

## 12. 官方参考资料

### Developer 文档

- [Introducción a Mercado Ads](https://developers.mercadolibre.cl/es_ar/manejo-de-envios/introduccion-a-mercado-ads)：开发者侧三类公开 Ads API 总览。
- [Product Ads 旧版读取参考](https://developers.mercadolibre.cl/es_ar/pads-read)：用于识别旧模型，不能作为 2026 新实现的唯一依据。
- [Product Ads for Catalog and User Products - Lectura](https://developers.mercadolibre.cl/es_ar/gestiona-reservas/product-ads-para-catalogo-y-user-products-lectura)：2026 Ad Group、variants、metrics 和旧端点迁移的主要依据。
- [Product Ads 新模型备用地区路由](https://developers.mercadolibre.cl/es_ar/publica-productos/product-ads-para-catalogo-y-user-products-lectura)：同一主题的官方地区路由页面。
- [Brand Ads](https://developers.mercadolibre.cl/es_ar/como-empezar/ads-bads)：资格、站点、campaign、items、keywords 和 metrics。
- [Display Ads](https://developers.mercadolibre.cl/es_ar/publica-productos/display)：campaign、line item、creative、metrics 和 Video 类型。
- [Permisos funcionales](https://developers.mercadolibre.cl/es_ar/permisos-funcionales)：应用 Ads 功能权限说明。

### Mercado Ads 产品资料

- [Mercado Ads Knowledge Hub](https://knowledgehub.academy.mercadoads.com/)：当前广告产品和解决方案入口。
- [Product Ads Knowledge Hub](https://knowledgehub.academy.mercadoads.com/product-ads)：Product Ads 产品定位与业务说明。
- [Display Ads Knowledge Hub](https://knowledgehub.academy.mercadoads.com/display-ads)：Display、扩展网络和全漏斗能力。
- [Dynamic Catalog Ads](https://knowledgehub.academy.mercadoads.com/dynamic-catalog-ads)：动态目录广告与 Extended Network 产品说明。
- [Social Commerce Video Ads](https://knowledgehub.academy.mercadoads.com/social-commerce-video-ads)：TikTok feed、DSP 管理和竖版视频产品说明。
- [Streaming Video Ads](https://knowledgehub.academy.mercadoads.com/streaming-video-ads)：流媒体视频产品及地区库存说明。
- [Online Video Ads](https://knowledgehub.academy.mercadoads.com/online-video-ads)：Extended Network 视频广告形态。
- [Audience Insights](https://knowledgehub.academy.mercadoads.com/audience-insights)：第一方受众、CRM 和 Lookalike 能力。
- [Conversion Path](https://knowledgehub.academy.mercadoads.com/conversion-path)：跨 Product、Brand、DSP Display/Video 的转化路径分析。
- [Mercado Ads 101](https://academy.mercadoads.com/student/page/1702600-mercado-ads-101)：Ads 生态、第一方数据和 Audience Hub 背景。

## 13. 后续维护规则

- 每次实现 Ads 写操作前，重新检查 Product Ads 新模型页面的更新时间和 deprecated 列表。
- 新发现的端点必须记录 `product_id`、API version、官方来源、实测站点和实测日期。
- 官方页面与实测响应冲突时，保留原始响应证据，并在本文增加“官方说明/实测行为”双口径记录。
- 若未来 Ads 形成独立运营模块或出现多份方案，再新建 `design/06-广告运营/`；在只有本文一份参考文档时，不为目录对称性提前拆目录。
