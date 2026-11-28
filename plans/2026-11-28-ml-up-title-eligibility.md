# ML User Product 标题改名资格修复

官方依据（核对日期：2026-11-28；用户提供的 PDF 下载于 2026-11-25）：

- Mercado Libre《User Products》FAQ（https://developers.mercadolibre.com.ar/es_ar/user-products，第 9/11 页）：`family_name` 长度不超过 domain 的 `max_title_length`；只有该 User Product 关联的所有销售条件均无销量时才可更新；多个 item 时名称同步至该 UP 的所有 item。
- 《Precio por variación》（https://developers.mercadolibre.com.ar/precio-variacion，第 23-24、28/44 页）：`PUT /user-products-families/{family_id}` 可仅提交非空 `family_name`；文档给出成功响应 201；改名会重算 family title，UP 可能迁移到另一 Family，名称传播到该 UP 的销售条件。
- 《Dominios y Categorías》（https://developers.mercadolibre.com.ar/dominios-y-categorias，2026-11-28 检索）：说明 `/domains/{domain_id}/technical_specs` 返回域技术规格；可访问资料没有证实该响应包含 `max_title_length`。一般刊登文档称 `max_title_length` 属于 category 设置。现有实现继续使用 category 的 `settings.max_title_length`；此处与 User Products FAQ 所称 domain 限制的对应关系仍待官方明确，不以推测改换接口。

实现门禁：完整枚举 Family 内 UP 的销售条件 item 后，只有每个 item 都明确返回整数 `sold_quantity == 0` 才允许改名；正销量、缺失或类型异常均关闭标题编辑，并保留描述编辑。传统 item 的原有销量规则不变。

待核对：Family 名称改动后平台可能改变 UP 的 `family_id`。当前写后核验要求原 title scope 与成员集合保持一致；若 Family 身份/成员变化，回读不会误报为成功。尚未为这种迁移增加恢复或等效性规则。
