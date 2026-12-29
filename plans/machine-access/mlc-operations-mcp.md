# MLC 刊登维护、库存与核算

先看 `tools/list` 和 `product_help(topic="workflow")`，检查 `operation_permissions`。渠道动作要求启用的 MLC 店铺、有效的持续授权及管理员身份。示例中的 `<shop>` 指授权内的渠道账号键。每次只操作一个店铺。不能用商品读取权限代替刊登授权。

| 编号 | 工具 | 操作 |
| --- | --- | --- |
| 01 | listing_status → listing_media_retry | 仅重传本授权草稿中明确失败的图片。待处理、结果未知时不重传 |
| 02、04 | sku_cost_record、sku_movements | 共享实物 SKU 追加 CLP 采购成本，明确是否设为当前值。流水仅作历史查阅 |
| 05、06 | shop_stock_read → shop_stock_preview | 核实现量 expected_quantity 与目标绝对数量 quantity。手动暂停需指定 resume 或 keep_paused |
| 07 | listing_live | 用 listing_key 读审核与可售证据，留意查询时间和快照是否过期 |
| 08、09 | shop_content_read → shop_content_preview、shop_hero_preview | 确认文案指纹、商品族影响范围和主图涉及的全部链接 |
| 10–12 | listing_submission_action、listing_plan_cancel、listing_job | 明确失败才可重提，阻塞用 requeue。取消须原因。任务完成后仍须查渠道 |
| 13、14 | listing_search | kind 选 plans、listings、submissions 或 jobs。按 item_id 反查本店已知 listings，按 next_offset 翻页 |
| 15、16 | listing_associate、shop_family_preview | 关联已有链接先核对所有权与完整 SKU 映射。已刊登款追加商品族先核对来源与目标 |
| 17 | packaging_list → listing_price_set → listing_draft_save | 核对包装版本，多件装按包装定价，固定组合直接在 member 给价。按销售单位填数量。继续[标准发布流程](product-to-listing.md) |
| 18 | size_grid_query → size_grid_draft → size_grid_preview → size_grid_publish → size_grid_status | 校验模板，预览有效后核对版本、preview_id 和 confirm。未知只对账 |
| 19、20 | listing_description_backfill、listing_recovery_draft | 只补本授权的原描述，已有描述或状态不明时停止。克隆草稿保留原计划，须重新查重与校验 |
| 22 | listing_release_closed | 仅释放已证实关闭且满足零销量等条件的占用，不调渠道库存 |
| 23、24 | costing_calculate、costing_history、costing_rules | 试算经确认后请求并保存。规则修改须完整列表与当前版本，空列表清空 |

03 实物账写入和 21 跨渠道分配已由平台停用。只保留历史查询。渠道补货不会同步记实物账。

## 预览、确认和恢复

- 按需查 `product_help` 的 maintenance、inventory、costing、pack_listing 主题。带可选 confirmation_id 的工具先省略该字段预览，经运营确认后 5 分钟内原样重传并附编号。
- 每次新建渠道更新预览使用唯一 request_id。核实 plan 全部行，向 shop_update_confirm 传原 proposal 各字段、shop、confirmation_id 和 confirm=true。没有可确认的预览时停止。
- 超时、断线或 UNKNOWN 时先查 shop_update_status，必要时 reconcile=true。刊登用 listing_reconcile，尺码表用 size_grid_status。禁止盲目重发。结果过大时缩小范围，先回读已提交的操作。

## 管理员配置

P0 与 P1 各要求 `mcp.mlc.p0:<shop>` 或 `mcp.mlc.p1:<shop>`，且同时具有同店 `product.shop:<shop>` 与 `mcp.mlc.listing:<shop>`。共享成本和历史流水分别要求 mcp.sku.cost 与 mcp.sku.movements。授权工具不代表授权实际业务写入。

OAuth 可在原绑定配置同目录使用文件名追加 .supplements 的受限 JSON 对象。键为已绑定的主授权编号，值为仅含上述新增范围的附加授权编号。文件只允许所有者或受信服务组读取，随服务启动加载。每次请求复核双方状态及同一管理员，渠道范围取主授权店铺交集。原授权的其他访问方式不继承 OAuth 附加权限。撤销附加授权可单独收回新增权限，回滚时原版本忽略该文件。
