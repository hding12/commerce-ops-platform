# Product Ads 接口核验记录（2026-10-08）

核验范围是 Mercado Libre 本地站（目标 MLC），不将 Global Selling `/marketplace/advertising` 的合同套用到本地站。以下仅是公开官方文档与源码核对，未使用真实凭证、未调用生产广告写入。

## 已核实读取能力

- `GET /advertising/advertisers?product_id=PADS`，Api-Version 1：当前授权可访问的 advertiser 与 site。
- `GET /advertising/{site}/advertisers/{advertiser}/product_ads/campaigns/search`，Api-Version 2：Campaign 分页列表。
- `GET /advertising/{site}/product_ads/campaigns/{campaign}`：当前配置与按日期指标。
- `GET /advertising/{site}/advertisers/{advertiser}/product_ads/ad_groups/search`：当前广告组；`filters[item_ids]` 为复数。
- `GET /advertising/{site}/product_ads/ad_groups/{ad_group}` 和 `/ads`：组及实际成员/指标。
- `GET /users/{seller}/items/search?status=active`：全店铺活跃刊登；需完整分页，大量结果使用 `search_type=scan`/scroll_id，不能把只读 ad_groups 列表当作全部可投放候选。**活跃不等于已验证可投放**；公开资料尚无完整广告资格候选合同。
- 广告组类型 ITEM/FAMILY/CATALOG，平台组成员可能覆盖多个变体。
- 公开读文档给出目标 ROAS 1–35 倍。预算 glossary 描述为月预算的日均值，当月未用余额可后续使用；不是经核实的单日消费硬上限。实际币种看 currency_id。
- 独立 Publicidad 功能权限；GET 需 read，POST/PUT/DELETE 需 write。当前应用的实际权限尚未核验。

## 写入待证据项

官方本地站读写页面显示密码保护，未尝试绕过。以下没有可复用为生产合同的公开证据：

1. Campaign 创建、允许的初始 paused 状态、必填字段、策略编码、预算上下限。
2. 修改、启用/暂停的精确 method/path/body。
3. 未投放商品资格判断，以及 Ad Group 加入、迁移、移除与分组成员影响范围。
4. 远端幂等、条件更新、写入超时后的唯一对账依据。

因此不能通过修改跨境路径、猜测旧 endpoint 或发收费请求试探来填补。可继续独立的权限、草稿、状态机、只读页面与 fake 测试，但功能完成验收必须等写合同齐全。

## 官方来源

- Product Ads 本地读取（页面标注 2026-07-06）：https://developers.mercadolibre.com.ar/product-ads-para-catalogo-y-user-products-lectura
- 本地读写受保护入口：https://developers.mercadolibre.com.ar/es_ar/publica-productos/product-ads-para-catalogo-y-user-products
- 功能权限（页面标注 2026-03-04）：https://developers.mercadolibre.cl/es_ar/trabajar-con-reclamos/permisos-funcionales
- 店铺刊登查询：https://developers.mercadolibre.com.ar/es_ar/usuarios-y-aplicaciones/items-y-busquedas

## 文档申请交接

2026-10-08 用户确认当前没有私有文档访问权，需要申请。公开资料未找到专用密码申请入口。官方 [Soporte para Integradores](https://developers.mercadolibre.cl/es_ar/introduccion-vehiculos/soporte-para-integradores) 面向 DPP 集成商；具备资格时可提交 Consulta，否则需先向开发者支持询问可用申请途径。未代用户提交任何工单。

文档访问、应用 Publicidad 读写权限、卖家 Product Ads 开通是三个独立条件，不能相互替代。申请提供应用 ID/名称、目标站点 MLC、业务目的及受保护文档链接；不要附带 Client Secret 或 Access Token。

建议西语工单：

> Asunto: Acceso a documentación privada de Product Ads para MLC
>
> Estamos integrando Product Ads de Mercado Libre Chile en una plataforma interna. Necesitamos consultar campañas y métricas, crear campañas, modificar presupuesto y objetivo ROAS, pausar/activar campañas y gestionar sus productos, siempre con confirmación de un administrador. La documentación local de lectura y escritura solicita contraseña. ¿Cuál es el procedimiento para solicitar acceso? ¿Requiere pertenecer al DPP u otra habilitación? Solicitamos también confirmar los permisos de Publicidad necesarios y el contrato vigente para creación inicialmente pausada, elegibilidad y gestión de Ad Groups, límites de presupuesto, idempotencia y conciliación tras timeout. Aplicación: [ID y nombre]. Sitio: MLC.

在取得可核验合同前，保留设计和本地基础代码；不开放创建、启停或商品调整，不使用 Global Selling 路径替代。
