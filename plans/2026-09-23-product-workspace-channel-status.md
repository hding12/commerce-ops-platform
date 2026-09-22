# 商品工作台与渠道状态实施计划

目标：品牌缺省 Genérica；商品库按 READY 主图版本显示；列表与单商品命名区分；单商品可按渠道查看实时链接和 SKU 状态；发布后验证写模式及指定运营账号。

## 已确认设计

- 全量页「商品库」，单商品页「商品工作台」，其内保留「商品资料」「款式与变体」，新增「渠道链接与状态」。沿用现有中文浅色运营界面与字号、间距、焦点样式。
- 品牌为空时在确定性入库边界使用 Genérica，保留已填品牌，经审核后 Apply 持久化；不把展示默认值冒充历史 Revision 已存数据。
- 依据 V2 §10.4：商品预览来自最近完成、未归档的 READY 版本第一个有效变体首图，显示来源名称；无有效主图占位，不回退随机 Gallery。预览不是渠道发布默认主图。
- 渠道分区采用渠道标签，再按账号组织链接。用户明确要求进入模块立即查询，切换渠道查询该渠道，重新进入/刷新重新查询；不额外要求点击按钮，不自动重试。
- 本地关联由 Application 查询聚合，不触渠道。实时读取复用既有 Listing GET、READ/channel.sync 门禁、快照成功/失败语义；不写渠道、不修改本地期望售价/库存。限制前端并发，失败可见且不把旧快照称为实时。
- 展示外部链接、外部 ID、status/sub_status、价格/币种、渠道观测库存、查询时间及本地 SKU/平台变体映射。0 与未知区分；传统变体共享链接状态；UP 单 SKU 独立链接。审核子状态/标签有数据时展示，不臆造详细处罚原因。
- 外链只允许已知渠道官方域和 http(s)，不渲染不可信 HTML；空态、部分失败、未发布、停用账号均明确展示。键盘可操作标签，移动端卡片不溢出。

## 实施与验收

1. 独立工作树修复品牌归一与目录缩略图及命名。先复现缺品牌、旧 Gallery 首图与新 READY 首图不同的反例，测试保留显式品牌、无主图占位、归档回退。
2. 独立工作树实现商品渠道聚合与独立脚本。测试跨商品隔离、READ 权限、切换渠道、重进新请求、失败 stale/空态及 URL 安全。
3. Codex 两文件补充 Mercado 观测字段：继续使用 int/str 标量合同，variation.<外部ID>.<字段> 精确匹配，不改变持久化 schema；合成 fixture 证明 0 库存与缺值不混淆。
4. 审查补丁与定向回归；真实浏览器验证商品库→工作台→渠道切换与失败语义。正常编辑链路也验证保存/刷新。测试根全部位于 /private/tmp。
5. 通过官方构建/部署门禁发布，核验最新证据与写入授权；检查指定运营账号身份、角色、编辑权限。只读验证生产，不调用渠道写 API，不通过改 gate 绕过授权。清理本轮临时部署构建，保留必要回滚。

## Mercado 官方依据与边界

- [传统变体](https://developers.mercadolibre.com.bo/en_us/listing-validator/variations)：GET /items/{id} 与变体资源可返回外部变体 ID、SELLER_SKU、价格、available_quantity 等；不能由本地成员数推断远端独立上下架状态。
- [User Products](https://developers.mercadolibre.com.mx/en_us/api-docs/user-products)：区分 item_id / user_product_id / family_id，变体可拥有独立销售条件；是否启用取决于卖家与实际返回结构。
- [审核状态](https://developers.mercadolibre.com.sv/es_ar/como-empezar/gestionar-moderaciones)：status + sub_status + tags 联合解释；active 也可能受图片/曝光限制。详细原因可用 /moderations/last_moderation 扩展，本版不增加该额外请求。
- [图片处理中及暂停](https://developers.mercadolibre.com.mx/es_ar/moderaciones-con-pausado)：paused/not_yet_active/under_review 下图片下载子状态不可简单标成失败发布或正常在售。
- 本版保留 active/paused/closed/under_review/not_yet_active/inactive 等原始状态 token，未知 token 明确未知。价格、库存、已售量均是查询观测，非内部业务权威；销量是平台字段，不承诺订单明细统计。访问量、促销、费用、配送报价、订单和买家信息不在本次范围。
