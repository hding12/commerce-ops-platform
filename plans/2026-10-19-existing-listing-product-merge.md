# 已有渠道链接并入目标商品：有效绑定与库存单位迁移设计

## 目标与边界

把一个来源商品的六条 Mercado Libre listing 和目标商品原有六条 listing 合并显示在一张商品卡，并保留每个外部 listing、variation、原商品、原发布计划与原 SKU 的历史身份。两组各六个 SKU 均逐一映射到目标商品的对应活动 SKU。全部十二条 listing 的旧冻结 `units_per_sale` 都是 1；目标链接的渠道内容 `UNITS_PER_PACK=3`、来源链接内容 `UNITS_PER_PACK=5` 是 cutover 后采用的销售单位。cutover 前订单仍按旧冻结值 1 处理，cutover 后分别按 3 和 5 处理。

目标商品每个 SKU 的已盘点 500 件是唯一活动可售库存，总量 3000 件。来源每 SKU 30 件保持来源余额，只供 cutover 前成交的迟到订单按旧 1 件映射扣减；它不转入目标、不叠加活动可售库存，也不支持来源继续新建发布。单位换算改变时按远端套数重算每 SKU 占用，并审计转换前后差额，不宣称旧 SKU 总件数守恒。

迁移只改本地对 listing 的有效绑定和本地渠道占用归属，不调用渠道写 API，不改外部 ID、售价、远端可售套数、媒体或已发布内容，不创建替代 listing、不重发。目标 Product、SKU、包装、Gallery、已确认发布计划、listing/member、已归档订单都保留其原身份。来源库存也不转移；归档来源商品后，其 SKU 仍是迟到旧订单的合法历史扣库目标。

本合同只覆盖本次同商品卡归并，不开放通用商品合并、跨商品 SKU 重用或自由改写 Listing 的接口。远端读取和权限复用现有受控 Application/Adapter。实施前仍须遵循根合同核实适用的 Mercado Libre 官方文档；本设计不推断远端查询完整性或无副作用。

## 建议方案：追加生效时间绑定

不修改 `channel_listings.product_key`、`channel_listing_members`、旧冻结计划或旧占用身份。新增窄的 `ExistingListingBindingMigrationService`，在一个显式确认的迁移中为十二条 `(channel_account_key, listing_key, member_key)` 各追加一条带同一 `effective_at` 的目标绑定版本。六条目标旧链接绑定到目标同色 SKU 的 3 件包装；六条来源链接绑定到目标对应 SKU 的 5 件包装。绑定至少冻结：迁移 ID、来源/目标 Product 与 Revision、原/目标 SKU 和 Variant、原 listing/member/外部 variation 身份、目标 `packaging_id` 与配置版本、`units_per_sale`、原发布 Plan/Snapshot、原渠道 `UNITS_PER_PACK` 证据、预览远端身份指纹、操作者及时间。两组 listing/member 必须完整覆盖；每个来源 SKU 只能映射到一个目标 SKU，且颜色/尺码对应由用户显式确认，不能从名称或图片猜测。

目标 3 件及 5 件包装都须先经既有 `SalesPackagingService` 在目标商品建立为独立配置并固定版本；不把远端内容事实写回旧计划。迁移绑定使用对应保存版本，不能运行时读取“当前包装”替代快照。商品详情、渠道索引、库存与同步读面通过同一个 Application resolver 投影有效商品/SKU/包装；Listing 实体本身仍显示原始身份。完成迁移并验证后，来源商品走现有归档生命周期；迁移记录同时提供来源商品到目标商品的只读重定向证据。目标卡展示两组共十二条历史链接，来源卡隐藏于活动列表并在直接打开时给出目标卡入口。

预览和确认均逐项展示原/目标 SKU、包装件数、链接账号和外部身份、可售数量观察、单件库存版本、已确认/未知占用、待处理订单以及目标包装版本。执行一次整体事务；任何一条不匹配、状态变化或不足均回滚整组迁移。

Application 的最小接口固定为 `preview(context, *, request: BindingMigrationRequest) -> BindingMigrationPreview` 与 `confirm(context, *, request: BindingMigrationRequest, expected_fingerprint) -> BindingMigrationResult`。请求只含操作者选择的源/目标商品、预期 Revision、完整 source/target SKU pair 及目标包装 ID/版本；preview 只读。confirm 可重传这些用户选择，但不得接收 listing、远端观察、occupancy、订单/库存事实或 cutover 时间。服务端按请求重读可信 Repository/Adapter 事实并重算 fingerprint，事务内以它与 `expected_fingerprint` 比较；库存/订单/占用或远端身份变化一律 CAS 冲突。`ListingBindingVersion` 只读 DTO 至少含 binding/migration ID、account/listing/member、原 source product/SKU/variant/plan/snapshot/units、目标 product/SKU/variant/packaging/version/units、原远端内容件数、远端身份 fingerprint 与服务端 `effective_at`。

`ExistingListingBindingResolver.resolve_member(account_key, listing_key, member_key, *, as_of)` 对 cutover 后返回此 DTO；在 cutover 前返回 `None`，调用方继续沿原 frozen plan 解析；`list_for_product(product_key, *, as_of)` 和 `canonical_product_key(product_key)` 提供同一目标归并视图与来源重定向。Repository confirm 接受规范化用户请求、预览 fingerprint、ExecutionContext、server clock 与现有 write gate；在同一 `BEGIN IMMEDIATE` 事务重读本地事实、重算并比较可信快照后保存，不接受调用方传入的业务事实。

## 按成交时间解析订单

绑定采用半开时间区间：`effective_at <= sale_time` 时选最新有效绑定；早于生效时间的订单仍从原 listing/member 和原发布冻结快照读取原 SKU、原 `units_per_sale=1`。这同时适用于目标六条旧链接（原为目标 SKU）和来源六条旧链接（原为来源 SKU）。目标链接的渠道内容 3 件、来源链接的渠道内容 5 件只决定 cutover 后的有效绑定。不能用同步时间、当前 Product 状态或当前包装配置决定历史订单映射。

订单首次入库使用现有规范化成交时间（当前实现优先 `date_closed`，其次 `date_created`）。缺失或不带时区的时间不能猜测 cutover 侧，进入 `needs_review`，不得扣库。已经应用的订单保持原有 SKU、换算、成本、mapping fingerprint 和库存流水；新字段只对迁移后的新处理行写入 `binding_version_id` / `binding_effective_at`，不回填或改写历史行。尚未处理的迟到旧订单按成交时间走来源 SKU 和 1 件换算；来源余额不足或占用下限不满足时按既有安全流程待处理并可追溯，不静默丢弃，也不改扣成目标 SKU。

新成交的来源外部 listing 在 cutover 后解析到目标 SKU 和目标 5 件包装，购买 Q 套扣目标库存 `Q × 5`；目标原有 listing 在 cutover 后按 3 件绑定，购买 Q 套扣目标库存 `Q × 3`。订单行继续保存原外部商品/variation 身份，并追加被采用的绑定版本 ID 与来源，方便复核为什么一个远端 listing 按目标 SKU 扣库。全量订单归档、去重、付款/取消/物流核验、成本时间点、UNKNOWN 与永久审计沿用销售历史合同。

## 库存占用与渠道作业

迁移前必须逐 member 证明本地保留占用：优先使用身份、冻结计划、units 与当前 confirmed/unknown 数量一致的 `channel_link_occupancy` 明细；旧 aggregate-only 数据仅在完整覆盖账号/SKU全部链接、每条链接存在唯一成功发布及其完整成功占用历史、冻结成员数量能精确解释聚合总量时才可证明。不得按 aggregate 任意拆分多条链接。来源证明、明细效果、占用聚合和证明指纹均进入预览/CAS。相关 listing/member 的 `UNKNOWN`、未决 Job、未知占用、无法唯一归属的旧 aggregate、远端身份漂移或聚合与明细不一致，均阻断整组迁移；不能把 UNKNOWN 当零，也不能用一次查询无结果释放占用。

每条旧链接当前远端可售套数 Q 与本地保留占用是不同事实。cutover 前旧绑定的有效本地占用为已证明的 `P × 1`，其中 P 由逐链接账本或严格完整的成功发布证据证明；远端 Q 较低可能来自成交，不代表可释放本地保留量。cutover 后目标旧链接在目标 SKU 上保留 `max(P,Q) × 3`，来源旧链接从来源 SKU 释放已证明的 P 件，并在映射目标 SKU 上建立 `max(P,Q) × 5`。因此红色目标链接本地证明10、远端Q=9时仍保留30件；Q大于P时按较大Q增加占用。无法证明 P、或同 SKU 聚合包含未解释余额时阻断。对每个目标 SKU，活动占用必须满足“其它 confirmed/UNKNOWN + 各目标旧链接保留占用 + 各来源旧链接保留占用 ≤ 500”；不得把来源30件加入500，也不得把销售套数直接相加当作件数。审计记录保存证明来源、P、Q、旧/目标单位及换算差额。来源 SKU 30件余额不变，来源 channel allocation 在已证明旧占用迁往目标后归零。此操作不执行渠道数量同步。

保留受触发器保护的旧 `channel_link_occupancy` 与 effects 作为原始发布证据，新增绑定占用及追加式迁移效果表表示迁移后的当前 link exposure；不能 UPDATE/DELETE 旧表或禁用触发器。共享的有效占用读取逻辑对未迁移链接读原表，对已迁移链接读绑定占用，从 aggregate 校验中排除已被迁移覆盖的旧明细，再纳入新目标明细。迁移前后每个 `(account, SKU)` 的 `channel_allocations` confirmed/unknown 必须与这套有效明细相等；迁移时 UNKNOWN 必须为零。后续分配、对账、`UNKNOWN` 恢复及售出扣库必须带绑定版本，使用同一个有效占用解析器和事务写入器，避免旧 helper 再向被冻结的源 member 写目标 SKU。

未来库存页面对旧链接展示原外部 listing、目标 SKU/颜色、5 件包装和 Q 套/5Q 件两种单位；调库存只经既有 Inventory Distribution Application。归档后同步、对账、价格/内容读面继续保留远端 Listing 身份和来源 Plan 作为历史证据，并用有效绑定解析目标 Product。当前迁移不触发远端操作；后续用户明确操作时仍执行既有确认、门禁、CAS、幂等、审计及 UNKNOWN 规则。

## 幂等、CAS 与失败恢复

预览指纹覆盖全部十二条 listing/member 映射、两侧 Product Revision、目标 3/5 件包装版本、远端身份指纹、目标库存 balance revision、按账号/SKU 的 aggregate 与逐链接占用证明、相关销售订单映射状态和未决 Job 检查。确认不接受客户端回传的预览事实；Application 按可信 Repository/Adapter 重新读取全部事实并重算 fingerprint。确认沿用 Admin、维护/生产写门禁、全局写锁和强幂等。幂等键相同且请求指纹相同返回原迁移结果；键复用但请求变化冲突。确认时在锁内、SQLite 写事务前复核渠道身份；`BEGIN IMMEDIATE` 内再读并比较本地 fingerprint/CAS，生成服务端 cutover 时间。订单或库存任一变化、远端身份变化都使预览冲突。CAS、十二条绑定、每个目标 SKU effective aggregate delta、目标绑定占用、单位转换差额、迁移效果、幂等结果和原子审计同事务提交。缺少逐 member 账本且无法用唯一成功发布历史精确证明时阻断；任何 aggregate 不可解释余额不得拆分给链接。

两组 listing 的十二个 member 必须完整一一映射到目标六个活动 SKU，并保留每条 listing 指定的 3 或 5 件版本；不能因 SKU 重复而丢掉 listing 身份。任一源/目标 SKU Revision 过期、目标每 SKU 500 件容量不够、远端身份变化、渠道 Job 未完成、重复绑定或映射不完整时，全组不写。事务失败不留下半组生效时间。提交结果未知时只能用原幂等键读取恢复，不能以新键重跑。

来源商品只能在六条来源链接均有 5 件有效绑定、来源 effective channel allocation 为零、无 UNKNOWN/未决作业、目标包装与素材验收完成后归档。目标原有六条链接同时要求 3 件有效绑定。扩展既有 archive guard 只对具备完整来源绑定证明的历史 Listing 开放这一窄例外；不能绕过未迁移来源 listing、其它渠道计划/链接、未知/confirmed 来源占用。来源 30 件实物库存保留为 archived SKU 的历史余额，不作为目标可售或渠道占用，不因归档自动转目标或删除。归档来源商品时保留目标重定向；来源不得再新建发布，目标商品按现有流程发布 3/5 件新链接。

## 现有消费者覆盖

| 消费者 | 所需改动 |
|---|---|
| 商品详情渠道卡、渠道总览与按商品 Listing API | `ChannelQueryService.list_listings_for_product` 返回保留原 Listing 身份的 resolved 投影；目标卡包括目标旧链接的 3 件绑定和来源旧链接的 5 件绑定；来源 Product 只给目标重定向；账号/商品计数按 canonical target 聚合，不能重复显示来源卡。 |
| 渠道库存/分配/同步 | `ChannelInventoryCatalog`、`InventoryDistributionService`、相关 SQLite read/write helper 以 `(account, listing, member, effective_at)` 取有效 SKU、包装和占用；远端数量仍按 listing 的套数显示，不把 5Q 件写成远端 Q 数量，也不在迁移时发请求。 |
| 后续发布 | 现有发布只以目标 Product/SKU 创建新计划。目标 3/5 包装各自冻结 `packaging_id/version/units_per_sale`；来源商品停止新建计划。不克隆旧计划、不复用源 SKU、不把迁移绑定当新 Listing，不生成重复远端发布。 |
| 订单最新同步与历史补查 | `SQLiteSalesInventoryRepository._map_listing_member` 改为读取订单成交时间对应的有效绑定版本；十二条 listing 在成交时间前走原 frozen plan（units=1），之后分别走目标 3/5 件 binding。已归档扣库行不重映射；晚到来源旧订单仍扣来源余额。 |
| 价格/内容/状态/售后只读操作 | 商品级 Listing 目录按 canonical target 查找，但命令始终带原 account/listing/member 与远端身份；编辑远端数据仍须独立既有确认流程。订单归档、售后原始事实及外部资源身份不随本地归并改写。 |
| 商品归档与重复商品入口 | 来源商品仅在迁移证明完整后经现有管理 Application 归档；活动列表隐藏归档来源，来源详情给目标入口。历史页仍可访问原 Revision、SKU、Plan、Listing、库存流水。 |

## 最小代码写集与实施切分

写任务仍需各自隔离 worktree 和明确测试 allowlist；以下为预估实际改动面，不包含 unrelated 文档/重构。数据库迁移在当前主线后追加新版本，不修改既有迁移定义。

1. **绑定与原子迁移**：`commerce-ops/src/commerce_ops/application/channel/existing_listing_binding.py`（新窄 Application DTO/Port/预览/确认）；`commerce-ops/src/commerce_ops/infrastructure/sqlite/existing_listing_binding.py`（SQLite repository/归档 redirect 查询）；`commerce-ops/src/commerce_ops/infrastructure/sqlite/migrations.py`（只注册新迁移）；`commerce-ops/src/commerce_ops/infrastructure/sqlite/packaging_binding_migration.py`（新绑定及绑定占用/effects表、只读视图与不变触发器）；`commerce-ops/src/commerce_ops/application/inventory/allocation.py`、`commerce-ops/src/commerce_ops/infrastructure/sqlite/allocation_repository.py`（复用现有单 SKU aggregate mutation，增加绑定事务提交辅助）；`commerce-ops/src/commerce_ops/cli/channel_composition.py`、`commerce-ops/src/commerce_ops/cli/bootstrap.py`（composition）。先验证每 SKU 的原子释放/增加、回滚、CAS、幂等和 12 链接全或无。
2. **有效映射与订单**：`commerce-ops/src/commerce_ops/application/channel/services.py`（只读 resolver Port 与 resolved DTO）；`commerce-ops/src/commerce_ops/infrastructure/sqlite/channel_repository.py`（绑定查询/有效 Link occupancy）；`commerce-ops/src/commerce_ops/application/inventory/distribution.py` 和 `commerce-ops/src/commerce_ops/infrastructure/sqlite/inventory_distribution_store.py`（目标 SKU/package 与新绑定 occupancy 的分配路径）；`commerce-ops/src/commerce_ops/infrastructure/sqlite/packaging_occupancy.py`（共用有效占用校验/效果路由，不重写旧证据）；`commerce-ops/src/commerce_ops/infrastructure/sqlite/sales_inventory_repository.py`、新增迁移给 `sales_inventory_order_items` 追加 nullable binding ID/effective-time columns。必须加入成交时间边界、重复同步、迟到旧单、未知时间、3/5 并存及来源余额不足用例。
3. **商品与渠道读面/归档**：`commerce-ops/src/commerce_ops/web/api/channel.py`、`commerce-ops/src/commerce_ops/application/channel/published_content_catalog.py`（canonical product listing projection）；`commerce-ops/src/commerce_ops/web/pages/products.py` 和 `commerce-ops/src/commerce_ops/web/templates/product_detail.html`（来源重定向、目标 merged channels）；`commerce-ops/src/commerce_ops/application/product/management.py`（仅接受完整迁移后的来源归档证明）；`commerce-ops/src/commerce_ops/application/inventory/channel_catalog.py`（目标归属与单位投影）；`commerce-ops/src/commerce_ops/web/static/js/product_channels.js`、相关渠道/库存脚本（3/5 区分、套数和基础件数）；`commerce-ops/src/commerce_ops/web/app.py`（若迁移路由需注册）。真实浏览器验证单卡、来源重定向、刷新、分配展示和历史链接。
4. **包装、图片与机机契约**：目标 3 件、5 件包装先调用既有包装保存 Application；图像只按既有 Product Gallery/Hero Application 复制引用并按 SHA 去重，来源 Gallery/媒体不删除。若本次已批准机机客户端没有此专用迁移动作，不新增宽泛 machine scope；首版可用 Admin Web/CLI 明确确认。任何将迁移服务暴露给机器的工作另行补充 scope/界面对照和兼容客户端验收，不从现有 `product.packaging.write` 或 `channel.link.write` 推导迁移权限。

测试写集随实现任务明确冻结：第 1 项新增 `commerce-ops/tests/test_existing_listing_binding.py` 与 `test_packaging_binding_migration.py`；第 2 项扩展 `test_sales_inventory.py`、`test_inventory_distribution.py`、`test_packaging_distribution_race.py`、`test_channel_store_sqlite.py`；第 3 项扩展 `test_channel_web_composition.py`、`test_product_channels.py`、`test_product_management.py`、`test_product_detail_frontend.py`，并用真实浏览器验证合并卡片和来源重定向。测试不得修改正式数据库或调用渠道写 API。

第 1、2 项共享新表/有效占用接口，先冻结合同后串行实现；第 3 项依赖只读 resolved DTO，可独立实现；第 4 项只复用已有权限能力。集成屏障统一跑受影响 migration/channel/inventory/sales/security suites，不全库重复测试。

## 必须覆盖的验收

- 六组 SKU 映射必须完整一一对应；任一错色、错尺码、来源/目标 product ownership 不符、漏 listing/member、重复 mapping 均拒绝。
- 目标每 SKU 500 件下，目标旧链接从 1→3、来源旧链接从来源 1→目标 5 的占用重算后容量不足则整组拒绝；来源 30 件保持 archived-only，不加到活动余额；任一未知或无法解释的 aggregate-only exposure 阻断。
- 12 条 listing 继续是原外部 ID、价格、数量、媒体和状态；迁移只写本地事实，没有新增 Submission/Job、没有渠道 API 写调用。
- 两组 listing sale time 在 cutover 前均按各自原 SKU ×1；cutover 后目标旧链接按目标 SKU ×3，来源旧链接按目标 SKU ×5；恰好 cutover 使用新单位；缺失或无时区进入 `needs_review`。
- 同一旧 listing 的晚到 pre-cutover 订单扣来源 SKU ×1；cutover 后新订单扣目标 SKU ×5；相同订单重复查询/历史重扫只扣一次；已应用历史行无变化；单位/成本来源可追溯到绑定/原 Plan。
- 交易时来源库存不足或低于 effective occupancy floor 时不部分扣、不扣错 SKU，按既有待处理/审计显示。归档来源后该路径仍可处理合格晚到单。
- 同账号目标 SKU 容量计算按远端套数分别乘 3/5，写明因换算而产生的占用差额；source 30 不进入目标可售，物理余额不变。分配与 UNKNOWN 恢复只触及明确 binding，旧不可变 `channel_link_occupancy`/effects 证据不变。
- CAS 变化、重复 key 同/异 fingerprint、并发两次确认、SQLite 中途失败、回放、远端指纹漂移和 pending/running/UNKNOWN 全部按预期拒绝或原结果恢复；不能出现半套六色绑定或双重 aggregate exposure。
- 归档 guard 只有对完整迁移来源放行；遗漏或未决历史仍阻断。目标卡只出现一次，来源在列表隐藏、直达可重定向；页面与真实浏览器刷新保持一致。

所有开发/测试使用显式临时数据根、合成 SKU/listing/订单和 fake channel；不读取或修改正式数据、凭证或运行态。实施期要对迁移效果表的备份/恢复和旧数据零差异做测试；不要直接读取 SQLite 文件绕过 Application。
