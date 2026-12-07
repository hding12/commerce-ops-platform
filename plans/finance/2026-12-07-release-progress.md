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

## 到账流水接入

真实到账采用 Mercado Pago Released money report 的 NET_CREDIT_AMOUNT / NET_DEBIT_AMOUNT，按 ORDER_ID 或经过核实的付款身份映射到订单。净额已含的手续费只展示拆解，不能再减一次。释放后的退款、投诉扣款必须累加；成本沿用成交历史成本，未知不作零。未关联流水和公共费用保留，不能任意摊给订单。

首次核验时列表为空且配置404；后续已按用户授权初始化并接入。旧平台账单单列参考，不能改名冒充实际收益。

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
- 正式账号已完成报表初始化、下载及按购物包核对；发布前须经 Application 保存并回读本轮快照。
- 发布顺序仍为：实际对账通过、快照回读、C类兼容发布；动态运行状态以发布证据为准。
- 测试均使用临时数据根、假凭证和合成数据；未读取或输出真实凭证正文。正式读取和报表准备经已授权 Admin Application、配置凭证与审计入口执行。

### 同步完整性修复（12月7日）

- 账单按文档类型独立校验记录总数、费用、返还和净额；达到声明总数即可结束游标读取。仅数量/金额不一致可从头重读，最多三次，共用原限流与时间预算，不合并不同尝试的部分结果；重复冲突、认证失败和异常游标不自动重试。
- 资金生成任务与报表文件分离：任务未提供文件时，可经官方 `/release_report/search` 按精确起止时间查询已生成文件。必须校验账号、币种、区间、格式、分页完整性及唯一性；不猜文件名、不重复 POST、不改变定时配置。
- 已付款订单没有对应流水时，不得仅因文件下载成功就声称现金对账完整；保留已知金额、未匹配订单及未知值。历史成本缺失、退货成本待确认继续保留，不用当前成本或零值替代。
- 核验依据：2026-12-07 官方搜索索引可访问内容（正文直开失败，未声称阅读全文）：
  - https://developers.mercadolibre.cl/provisiones — `limit` / `from_id` 分页。
  - https://www.mercadopago.cl/developers/en/reference/releases-report/search-report/get — 精确时间区间查询、分页、`enabled` 文件记录。
  - https://www.mercadopago.cl/developers/es/reference/releases-report/download-report/get — 按返回的 `file_name` 下载。
- 代码修复不等于部署或全部财务数据验收；实际现金缺口未解释前，不将经营盈余标为已核准。

### 付款级只读核验补充

- 账单接口未确认释放状态时，使用官方 `GET https://api.mercadopago.com/v1/payments/{id}` 补查已属于授权订单的付款；逐笔校验付款ID、collector归属和CLP，只保留状态与释放时间，不保存买家字段。
- 沿用原同步总时间/请求预算；付款状态相对订单发生变化时保留未知，401/403/429停止备用读取。此入口不开放退款、转账、修改支付或新机器权限。
- 付款接口的净额不作为报表缺失行自动补账；现金完整性需单笔到账证据或下节的完整购物包守恒证据；单独出现退款/扣款不能证明收入完整。
- 官方依据（2026-12-07）：https://www.mercadopago.cl/developers/en/reference/online-payments/checkout-api-payments/get-payment/get 。正式结果仍以受控账号读取核验；当前业务数据缺口不以测试通过代替验收。

### 报表身份与历史成本修复

- `/list` 返回的已生成报表 ID 与 POST 返回的生成任务 ID 分开处理。已有创建回执优先沿用任务 ID；无回执的已有报表经精确区间搜索核验后下载，不再将报表 ID 传入 `/task/{id}`。
- `data-check-ready` 等中间状态继续在原等待预算内只读轮询，不创建第二份相同报表。
- 缺失的财务成本证据只允许从同一已绑定实物 SKU、销售时间之前已生效的成本历史补读；沿用销售成本的有效时间/录入时间/记录ID排序，核对商品行、数量和包装倍数。保留已有已知成本，不改库存流水或成本账本；无SKU或无历史成本继续未知。
- 界面将“流水已保存但付款尚未对齐”与采集失败区分，避免误称整个账期未返回。


### 合并结算对账（2026-12-07）

- Released money 是现金总账；Todas las transacciones 是结算拆分证据。先按 `GET /packs/{id}` 验证完整成员与物流身份，再核对每笔付款、订单、币种、释放状态及日期覆盖。组内结算净额必须与现金净额逐分相等；缺成员、重复记录、冲突或差额均保留未核对。
- 现金总额只累加原始到账/扣款一次。可逐笔归属时保留原始退款、冻结、解冻日期；仅确有合并付款时按交易报表的明确 ORDER_ID 展示拆分，不平均分摊、不凭支付净额补现金。订单详情、列表与总览的贡献统一为已核对净入账减历史商品成本。
- 官方资料未列举本账号出现的 `SHIPPING` 无释放日期变体。兼容仅接受同 SOURCE_ID、ORDER_ID、金额及正负方向完全一致且唯一的实际 `refund/shipping_cancel` 现金记录，时间使用该现金记录；其它情况不猜测。
- 交易报表使用独立固定 origin `/v1/account/settlement_report` 与独立审计命名空间。只读 `/list` 核对精确 ID、账号、CLP、日期和返回文件名；不将其不同形状的 `/task` 响应套用到账报表合同。保持 scheduled=false，不发邮件；原不确定请求不重发。
- 官方依据（2026-12-07，官方搜索索引正文可读，直开受阻）：
  - https://developers.mercadolibre.cl/es_ar/gestiona-ventas/gestion-packs ：包、订单、付款、物流的关联。
  - https://www.mercadopago.cl/developers/en/docs/reports/account-money/report-fields ：SETTLEMENT_NET_AMOUNT 为含手续费后的余额影响；IS_RELEASED 为该交易资金释放状态。
  - https://www.mercadopago.cl/developers/en/docs/reports/account-money/how-to-use ：结算、退款、投诉及运输交易类型。
  - https://www.mercadopago.cl/developers/es/docs/reports/released-money/report-fields ：SOURCE_ID、EXTERNAL_REFERENCE 与实际余额日期。
- 合并抵扣规则是受控实测并经金额守恒验证的账号行为，不声称官方保证所有账号均如此。未知成本及待确认退货成本继续保留未知，不把完成资金对账等同于最终盈利已确定。

### 2026-12-07 用户批准：成本缺口与到账口径呈现修复

- 仅修改本地财务快照的只读投影和 React 展示，无迁移、成本录入、库存调整或渠道请求。历史刊登关联和真实成本由用户补充，不猜测 SKU、包装倍数或金额。
- 商品成本保留已确认行的小计；订单贡献小计只汇总资金和整单净成本都完整的同一批订单，显示已核对单数，不能用全体净入账减部分成本冒充小计。
- 退款订单分别显示原始历史成本和待确认的回收冲回。没有回收证据仍不计算净成本，不修改库存或把退款直接当作回库。
- 主汇总采用订单到账口径。旧销售/账单汇总仅供参考，旧 `totals.surplus` 改称“账期参考差额”，不再作为经营盈余展示；API 原字段兼容保留。
- 当前快照没有已核验的公共费用归属证据，因此经营盈余明确显示待核对。未关联流水数量并不等于公共费用数量，也不能证明公共费用为零。此轮不虚构公共费用分摊或宣称最终盈利完整。
- 新增成本覆盖、原始成本和贡献小计字段均为兼容查询字段；旧快照可直接重算，旧客户端忽略新字段。发布属于 C，无需重新同步渠道资金或备份业务数据；保留原13维发布与恢复写入门禁。

- 账单分页与资金状态核验分别采用240秒/160请求的有界阶段，避免前阶段耗尽预算后将后阶段批量误报未知；跨阶段仍共用原13秒账单限流间隔，401/403/429、幂等与UNKNOWN规则不变。
