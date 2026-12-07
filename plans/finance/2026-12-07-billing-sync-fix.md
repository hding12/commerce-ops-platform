# 财务同步修复核对

2026-12-07。范围：兼容代码 C，无数据库 schema、迁移、凭证、库存或渠道写入变化。

根因：汇总请求缺少 document_type，真实传输异常使用 status 而非 http_status，导致上游参数错误被通用失败遮蔽。返还汇总允许负数；BILL 和 CREDIT_NOTE 必须分别读取、分别对账后去重合并。

官方依据：https://developers.mercadolibre.cl/es_cl/buenas-practicas-para-el-consumo-de-las-apis-de-reportes-de-facturacion 以及 https://developers.mercadolibre.cl/provisiones 。当前可访问的官方检索正文说明游标使用 last_id/from_id 直至空页、避免密集请求；不以页面总数推断结束。缺少 document_type 的422错误由受控 Application 诊断证实。

保留：金额严格对账、完整分页、账号校验、GET限定、调用和时间预算、旧快照失败保护、手动同步。账期不等于自然月时仍明确提示，不强行给出可靠利润。测试只用合成输入；不包含正式财务明细或凭证。
