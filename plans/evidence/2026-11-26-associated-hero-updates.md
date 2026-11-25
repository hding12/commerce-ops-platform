# 外部关联刊登纳入主图更新

## 问题与修复

原主图目录仅遍历本系统发布的 ChannelListing，不包含经 Admin 确认的 external_listing_association；同 SKU 的其他 User Product 不会因原 UP 换图而自动更新。此次保留外部来源，读取既有关联的逐 SKU 映射、来源 Revision、绑定指纹；不制造发布计划、不迁移库存。原生与外部关联共用预览、确认、指纹、锁、审计、完整 UP 回读及使用记录。

新增可选 listing_keys 子集仅收窄同商品、同店铺的已验证目标，集合参与幂等指纹，用于补更遗漏关联；不能传任意远端商品 ID。明确多件包装、错 SKU、远端 variation、重复或跨商品关联仍阻断，UNKNOWN 不重发。

## 本地验收

- 原实现先复现9个失败用例；修复后主图、机机权限及外部关联相关定向测试73 passed，退出码0。覆盖真实外部来源、不伪造计划、绑定漂移、单SKU与包装边界、子集不扩权、失联后只读核验、使用记录及原渠道写保护。
- 安全扫描49 tests passed，退出码0。
- 真实独立 Chromium 操作实际 React HeroShopUpdateControl、使用记录 hook 与 HeroShopUsage：外部关联预览、明确确认、店铺使用记录和页面刷新均通过；仅一次确认、无页面异常。API使用合成 fixture，不冒充线上浏览器验收。
- 开发与测试仅使用任务临时数据根、假账号及合成媒体；未读取凭证正文，未直接读写正式数据库。另行授权的运营关联和只读核对均通过既有 Application。

本地证据：`/private/tmp/hero-result-reconcile-20261126`。上线及实测结果另记，以上不代表候选已部署。
