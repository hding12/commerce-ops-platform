# 渠道库存常规能力补齐

用户于2026-12-08批准继续扩展既有「渠道→渠道库存」，不要临时业务脚本。业务目标：指定商品全部M/L尺码，在ML、Paris两店对应刊登可售数量归零，验证后本地实物库存归零；XL/XXL、售价、内容、成本不改。

## 本次发布范围

按用户最新优先级，本次仅发布 ML 共享 UP、对应机器接口与常规 CLI。Paris adapter 与本地占用释放不纳入候选；本地实物归零须待全部渠道占用按正式流程处理后再进行。

## 实施边界

- 复用DirectChannelStockService、原计划/逐行状态/数据库锁/审计及原界面。渠道操作仍不隐式改本地实物或占用。
- ML共享UP仅支持完整核实的同卖家、同SKU、单selling_address且非Full/非多仓组。远端库存锁以UP为单位，相同目标只提交一次，冲突目标拒绝。确认前核对完整组，异步传播回读未齐保持UNKNOWN，仅GET对账；不改关联刊登状态。
- Paris复用已配置账号的官方公开API。精确商品/变体/marketplace SKU/seller SKU匹配，完整分页、单仓；仅数量字段，零是有效目标。未知仓库、身份或响应不完整不写。官方参数仍须读到规范后冻结。
- 机器操作复用原Web handler，新增独立channel.stock.read/draft/execute scopes，旧凭证不扩权，保留角色、账号、幂等、维护门禁和UNKNOWN。
- 常规渠道调整后本地占用与实物仍单独处理。释放确认占用必须有精确远端归零及全链接覆盖证据，不释放UNKNOWN或未经核实的其他链接占用；不得用入库/负入库绕过。
- 发布按C类兼容代码流程；若发现需schema变更另评估，不能假定免迁移。先假服务测试、真实浏览器主链路，再部署，再执行已授权业务。

## 官方依据与缺口

ML：用户提供官方《User Products.pdf》（2026-11-25），原页 https://developers.mercadolibre.com.ar/es_ar/user-products 。第5页说明通过PUT /items改变available_quantity会异步同步同UP关联item。2026-12-08 stock-distribuido正文抓取403，搜索摘要仅定位、不当作全文依据。多仓与Full不在此次开放范围。

Paris：官方门户 https://developers.ecomm.cencosud.com/ 公开首页为JS应用，正在查找已保存/官方公开OpenAPI1.0.11。未以旧脚本替代官方写合同。
