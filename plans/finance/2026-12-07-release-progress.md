# 订单资金释放进度与到账流水

本轮采用用户已确认的订单口径：选择某月，查看该月创建订单截至同步时的资金状态；后续月份释放、退款、投诉扣款仍归属原订单。页面只读本地快照，手动同步访问渠道。

## 释放进度

- 全部订单 N；全部有效付款明确 released 才算已释放 M。
- 待释放包含部分释放，部分释放另显示子数；无需释放及待核实单列。四个互斥计数相加等于 N。
- 一单多付款逐笔按 payment_id 核对；缺失、未知枚举、冲突均为待核实；不按预计日期推算释放。
- 已退款付款也可能显示 released，这只表示曾释放，绝不意味着订单盈利。
- 官方 billing 接口可能展开购物包其他订单，只接受已在本账号订单来源核验的目标订单，不重复计数。
- 新 GET `/api/v1/finance/orders?period=YYYY-MM&release_status=all|released|pending|partial|not_applicable|unknown&page=1&page_size=25`；沿用角色、账号授权，不增加机器入口。
- 旧快照兼容为待核实。新增字段仅在既有快照 JSON 内，不修改 schema。

## 到账流水尚需完成的接入

真实到账采用 Mercado Pago Released money report 的 NET_CREDIT_AMOUNT / NET_DEBIT_AMOUNT，按 ORDER_ID 或经过核实的付款身份映射到订单。净额已含的手续费只展示拆解，不能再减一次。释放后的退款、投诉扣款必须累加；成本沿用成交历史成本，未知不作零。未关联流水和公共费用保留，不能任意摊给订单。

当前只读核验：报告列表为空，配置 GET 返回404。不能由此断言已生成报表或已取得到账金额。现有总收入/总支出仍为旧账单口径，不改名伪装实际收益。

### 初始化方案（用户已明确授权）

仅初始化手动资金报表配置；不启用 schedule、不调用退款/转账等资金操作、不发送通知邮件、不修改已存在的配置。先 GET config，存在则检查并复用；确认为不存在时才单次 POST `/v1/account/release_report/config`，拟定参数：

```json
{
  "file_name_prefix": "commerce-ops-release",
  "notification_email_list": [],
  "frequency": {"hour":0,"value":1,"type":"monthly"},
  "scheduled": false,
  "execute_after_withdrawal": false,
  "include_withdrawal_at_end": false,
  "separator": ";",
  "display_timezone": "GMT-04",
  "columns": [
    {"key":"DATE"}, {"key":"SOURCE_ID"}, {"key":"EXTERNAL_REFERENCE"},
    {"key":"RECORD_TYPE"}, {"key":"DESCRIPTION"},
    {"key":"NET_CREDIT_AMOUNT"}, {"key":"NET_DEBIT_AMOUNT"},
    {"key":"GROSS_AMOUNT"}, {"key":"MP_FEE_AMOUNT"},
    {"key":"FINANCING_FEE_AMOUNT"}, {"key":"SHIPPING_FEE_AMOUNT"},
    {"key":"TAXES_AMOUNT"}, {"key":"COUPON_AMOUNT"}
  ]
}
```

官方配置参考已核对 frequency 为必填；scheduled=false 表示不启用自动生成。报表使用固定 GMT-04，解析时保留明确偏移；订单月份仍按 America/Santiago。不得猜测替换 payload 连续写入。通过受控 Admin Application 保存请求意图、响应任务标识及审计；超时只读核对，绝不自动重发。后续手动生成10月起至核对日期的报表，保留日期覆盖范围和账期差异；完整对账前不发布“落袋盈利”结果。

## 官方依据（2026-12-07）

直接页面打开受阻，以下采用官方搜索索引正文片段，不声称全文审阅；配合账号受控只读实测。

- https://developers.mercadolibre.cl/provisiones ：order/details 每次最多60订单，payment_info 提供 money_release_status/date。
- https://www.mercadopago.cl/developers/es/docs/reports/released-money/api ：配置、手动生成、查询、下载与 schedule 为独立操作。
- https://www.mercadopago.cl/developers/es/reference/releases-report/create-report/post ：POST begin_date/end_date，202异步任务；203不代表报表已生成。
- https://www.mercadopago.cl/developers/es/docs/reports/released-money/report-fields ：实际余额入/出金额、日期和关联标识。IS_RELEASED不是付款释放状态，不使用。

报表准备是独立 Admin Application 操作。复用现有追加式审计保存确定性请求意图与回执：事务门禁和唯一 event_id 提供单次发送 claim；意图存在而回执缺失只读核对，不重发。不增加 schema，不以审计存储业务 CSV；后续下载仅允许安全文件名及固定 origin。

## 操作与自动化边界

「手动」仅表示由用户点击启动，不表示人工下载 CSV 或手算。一次启动内由系统创建/复用报表、最多等待五分钟查询同一任务、下载、按付款身份关联订单和保存本地快照。未就绪时返回部分完成；再次同步只读取已有任务，不盲目重建。页面显示资料截至日期，不把尚未下载的报表算成零。

本次选择手动来自用户既有要求，技术上可以增加定时触发并复用相同服务。首次配置只做一次，frequency 是官方必填配置元数据，scheduled=false 才是未启用计划的关键；不调用 schedule 接口。本次不擅自开启自动业务同步。

当前金额呈现为「净入账、商品历史成本、订单贡献」，原平台账单移入参考展开区。净入账已经扣除内含费用；订单贡献不再重复扣账单佣金和运费，也不冒充已扣全部公共费用的企业净利润。未关联流水和成本缺失仍保留明确未知，不能声称已完成真实盈利核验。

## 本轮验收与待完成项

- 独立工作树完成；未改变库存、订单、退款、渠道刊登或机器凭证权限。
- 后端 Finance 定向回归86项通过；新增/调整边界又完成31项定向复验。前端9项通过、TypeScript通过。
- 本地真实 Chromium 验证进度筛选、订单详情、到账扣款展开和刷新；使用合成数据。
- 正式账号已完成配置初始化及三个报表请求；外部生成仍需等待可下载文件，真实 CSV 内容和10月到账金额尚未验收。
- 目前没有发布新版本。用户要求先核对10月再部署，该条件尚未满足。
- 测试均使用临时数据根、假凭证和合成数据；未读取或输出真实凭证正文。正式读取和报表准备经已授权 Admin Application、配置凭证与审计入口执行。
