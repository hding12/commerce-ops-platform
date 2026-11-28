# 卖家包装尺寸 hidden 标签限定纠正

用户提供 MLC412499 官方原始属性证据：SELLER_PACKAGE_HEIGHT/LENGTH/WIDTH/WEIGHT仅带hidden；DATA_SOURCE及厂家PACKAGE属性另带read_only。原归一将hidden等同不可写，导致本地拒绝四项、远端却报item.attribute.missing.seller.package.dimensions。

最小修复：仅四个卖家尺寸/重量属性不因hidden而阻断；fixed/read_only仍优先拒绝，其他hidden字段规则不变。属性schema与计划校验共用规则；官方required若存在仍生效。不会添加DATA_SOURCE，不强制所有类目必填，不改销售包装/库存或执行发布。

文档核对2026-11-28：https://developers.mercadolibre.cl/es_cl/atributos 正文403；官方同主题搜索索引包含5400必填、5402整数cm/g说明，但不将索引视为全文证据，也不将number_unit类型整体推定为禁止小数。使用用户授权整数值仍须渠道验证，不自动取整、修改估算值或确认刊登。

测试：fake HTTP属性schema、计划校验四字段hidden/fixed/read_only组合及其他隐藏字段保护；全部适配器回归。无数据迁移，不涉及UI改动，发布按兼容后端代码流程执行。
