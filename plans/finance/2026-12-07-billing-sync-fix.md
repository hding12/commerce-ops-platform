# 财务同步修复核对

2026-12-07。范围：兼容代码 C，无数据库 schema、迁移、凭证、库存或渠道写入变化。

根因：汇总请求缺少 document_type，真实传输异常使用 status 而非 http_status，导致上游参数错误被通用失败遮蔽。返还汇总允许负数；BILL 和 CREDIT_NOTE 必须分别读取、分别对账后去重合并。

官方依据：https://developers.mercadolibre.cl/es_cl/buenas-practicas-para-el-consumo-de-las-apis-de-reportes-de-facturacion 以及 https://developers.mercadolibre.cl/provisiones 。当前可访问的官方检索正文说明游标使用 last_id/from_id 直至空页、避免密集请求；不以页面总数推断结束。缺少 document_type 的422错误由受控 Application 诊断证实。

保留：金额严格对账、完整分页、账号校验、GET限定、调用和时间预算、旧快照失败保护、手动同步。账期不等于自然月时仍明确提示，不强行给出可靠利润。测试只用合成输入；不包含正式财务明细或凭证。

补充实测：上游429响应明确限定每分钟5次请求。账单读取采用同一reader内13秒最小间隔（包含重试、跨月份保留节流状态），仍受90秒及调用次数预算约束；超预算保留旧快照，不以汇总金额相同代替完整分页。通过受控Application完成一次低频真实采集，各document_type及合并总计严格对账后保存成功。正式发布前仍需既有C类发布门禁。

退款核对补充：已支付订单可能存在多笔 approved 付款。仅当付款标识互异、同币种、每笔显式零退款且正数 transaction_amount 合计严格等于商品行金额时，确认累计退款为零；重复、差额、退款与替换付款仍保留未知。退款统计仍是订单创建月份归属下截至同步的累计值，不冒称退款发生月份现金流。

账期展示补充：overview兼容增加billing_periods，仅返回所选账号及月份，保留BILL/CREDIT_NOTE独立日期，兼容旧billing_period。页面计算口径明确展示范围；不删除期间不匹配保护。自然月经营分析、平台费用账期核对和实际资金到账应区分，未授权切换默认月报口径。官方依据补充：https://developers.mercadolibre.cl/reportes-de-facturacion 与 https://www.mercadopago.cl/developers/es/docs/vtex/additional-content/reports/released-money（2026-12-07查阅官方索引正文，直接页面访问不可用）。
