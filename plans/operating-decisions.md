# 运营决策索引与历史合同

按业务关键词查找对应条目，再核对生效范围、后续修订和当前实现。历史授权只适用于原定对象和操作，不构成新的生产授权。阶段性限制以同一范围内最新批准的决策为准。以下保留两份入口原有的不同细节。

## 工作区决策

2026-11-21 用户批准 Paris 商品主流程优先官方公开 API：新内容计划使用 Public 完整上下文更新；旧冻结 BFF/Public 计划与 UNKNOWN 历史保持原传输。正常发布可通过管理员配置的 HTTPS origin 引用已确认任务冻结的 Gallery 图片；仅精确计划/哈希 GET/HEAD，保留账号、Revision、30 天窗口及代理校验。选择 Paris 扩图主图时，详情图必须匹配已保存且原像素校验通过的同一派生配置。见 [切换方案](../plans/2026-11-21-paris-public-api.md)。

2026-10-09 用户批准已有渠道商品的查询预览与确认关联：Admin 使用独立 `channel.link.read` / `channel.link.write` scope，旧凭证不扩权；验证账号归属、逐 SKU 映射、重复关联、Revision 与远端关键指纹，事务保存来源证据、幂等结果与审计。界面统一展示渠道链接；后台保留真实来源，不伪造发布记录，不修改渠道商品。库存接管及历史补扣须另经用户确认，本次关联不触发。见 [合同](../plans/machine-access/2026-10-09-existing-listing-link.md)。

2026-10-07 用户批准入库非必填附加信息可明确延期处理及商品移除入口：成分与视觉纹理使用不同字段，关键 SKU/必填信息不得延期绕过。内部核对备注与原始提案分开持久化，经受控权限、维护门禁、CAS、幂等与原子审计写入，不作为正式属性进入 AI/渠道；正式商品移除采用既有生命周期归档而非物理删除。实施边界见 [方案](../plans/2026-10-07-intake-material-and-product-management.md)。

2026-10-08 用户批准错类目停用链接的受控替换：Admin CLI 预览与显式确认后，Worker 核验并删除指定 forbidden 链接；删除确认与旧占用释放同事务完成，新发布保留替代关系和历史。不得将 UNKNOWN/404 当删除成功，不扩展旧机器凭证，不开放通用删除透传。见 [方案](../plans/2026-10-08-forbidden-listing-replacement.md)。

2026-10-08 用户批准 Ads 模块先交付查询与 CSV 导出：所有入口经 Ads Application 账号授权；Admin 可查看，其他用户须 READ + 显式账号 grant，机器凭证不扩权。Admin 管理本地账号 grant 仍受维护门禁、CAS、幂等与原子审计约束。平台广告查询只调用 GET；创建、启停、预算/目标和商品调整等待本地站写合同。见 [方案](../plans/2026-10-08-ads-module-design.md)。

2026-10-08 用户批准商品「库存与分配」：Editor 盘点/拟定、Publisher/Admin 明确确认后由单 Worker 同步已关联渠道库存，先减后增并回读；新 `inventory.sync` scope 须显式签发，旧凭证不扩权。保留占用下限、CAS、UNKNOWN 与写入门禁；界面/机器合同见 [方案](../plans/2026-10-08-inventory-distribution.md)。

2026-10-09 用户批准销售模块只读范围：Editor 及以上可查询订单/物流、脱敏导出和显式下载 PDF 面单；Viewer 不访问订单。订单最小投影保存于统一 SQLite，不含买家资料、不进入 AI；不联动库存或退款/取消。机器仅 sales.read / sales.export，并须 Admin 另授账号范围，旧凭证不扩权，机器不下载面单。同步每 5 分钟、初次 90 天，落库遵循维护门禁。见 [销售合同](../plans/2026-10-09-sales-v1.md)。

2026-10-09 用户批准开放商品维护所需独立原子机器接口，由调用方组合完成商品整理，不新增合并专用接口。手工入库、正式字段读取、结构追加、Gallery/Hero、内部原始描述读取、归档及成本录入使用独立新 scope，首版仅 Admin 凭证显式授予，旧凭证不扩权；复用界面 Application 校验和门禁，不开放 AI、物理删除或通用透传。跨商品没有整体原子性；目标验收后才逐条归档来源，库存与渠道不随整理自动迁移。见 [能力合同与界面对照](../plans/machine-access/2026-10-09-product-operations-v1.md)。

2026-10-09 用户进一步批准销售完整历史归档与自动库存扣除：永久保存平台实际返回的完整订单/物流信息（包括个人信息）及变化版本；当前库存未扣过历史订单，需历史补扣。原销售 v1 的最小投影和不联动库存限制在此范围内被替代。原始归档不得进入 AI、普通日志或旧机器接口；扣库须精确 SKU 映射、稳定幂等、维护门禁、余额/占用保护与永久审计，历史销量不得机械释放当前渠道占用。方案见 [销售历史与库存联动](../plans/2026-10-09-sales-history-inventory.md)。

2026-10-09 用户批准销售售后查询、永久归档和导出：销售默认进入「配货与物流」，另设「订单」「售后」。售后仅 GET 查询投诉、退货及订单明确退款事实，按账号和资源身份去重并保存完整响应版本；不执行退款、取消、回复或自动回库。读取沿用销售角色与账号边界，旧机器凭证不自动增加售后权限。待处理角标优先复用现有分页总数与完整前端数据，仅补必要筛选，不新增计数专用接口、不保存计数；显示同步时间、未知及过期状态。见 [方案](../plans/2026-10-09-sales-aftersales.md)。

2026-10-10 用户批准同商品销售包装：任意整数多件套，同款同色同尺码、共用单件实物 SKU 库存；包装独立主图版本绑定、每计划一种包装、发布时手填售价。成交保存包装换算及历史单件成本，套装成本仅计算；不自动转换旧链接或新增退货回库。Viewer读取、Editor维护、Publisher/Admin发布；独立 `product.packaging.read/write` scope，旧凭证不扩权。实施合同见 [销售包装](../plans/2026-10-10-sales-packaging.md)。

2026-10-11 用户批准同商品固定组合，可跨款式、颜色、尺码选择明确 SKU 与数量；保留实物 SKU，以独立销售身份和版本化组成连接发布、全组件库存占用及订单扣库。整包一张主图和至少一张详情图，不按组成 SKU 数量强制配图。沿用包装角色与 scope，界面与机器共用校验；不得改写历史组成或以首个组件伪装组合。见 [固定组合合同](../plans/2026-10-11-fixed-bundles.md)。

2026-10-12 用户批准「渠道 → 渠道库存」暂独立于本地库存：按店铺直接设置远端可售数量，不校验或改动本地实物库存/分配，不改变订单扣库。Editor 预览，Publisher/Admin 明确确认；保留账号归属、远端身份/数量复核、幂等、写入门禁、审计和 UNKNOWN 核对。旧库存分配入口及机器 scope 不扩权。见 [渠道库存合同](../plans/2026-10-12-channel-inventory.md)。

2026-10-12 用户批准活动模块批量报名、参数修改及退出：按活动类型使用官方参数合同和实时商品资格，缩略图来自渠道；查询/拟定沿用已有营销账号授权，只有 Admin 能明确确认渠道写入。一次计划固定一个活动与动作，执行逐项重新校验、持久化 claim、幂等与永久审计，结果未知只对账不重发，不改实物库存或商品主数据。机器入口本轮不扩权。见 [实施合同](../plans/promotions/2026-10-12-module-implementation.md)。

2026-10-13 用户批准渠道成本核算辅助：官方佣金/物流GET报价与自定义扣款独立保存、单件实物成本按包装组成计算；店铺规则仅Admin维护，账号授权、写门禁、CAS、幂等与审计保持。已有链接可补算；活动与广告导出引用带时间/版本的预估，不冒充实际历史成本。订单优惠证据独立归档，广告归因未知不推断自然流量；旧机器权限不扩展。见 [成本与订单来源](../plans/2026-10-13-channel-costing-and-sales-origins.md)。

2026-10-13 用户批准已发布标题与描述双入口及机器能力：Editor 拟定，Publisher/Admin 确认；独立 channel.content.read/draft/execute scope，旧凭证不扩权。UP 共用名称按完整 Family 预览与更新，描述逐链接处理；冻结历史发布记录，字段级指纹、持久 claim、幂等、审计和 UNKNOWN 只读核对保留，不修改商品主数据、价格、库存或图片。见 [实施合同](../plans/2026-10-13-published-content.md)。

2026-10-14 用户批准商品资料页独立「尺码与测量」卡片：正式测量事实保存在 Product Revision 的可选 `size_measurements`，空字段保持旧 canonical 兼容；记录明确 SKU、尺码、人体/成衣/平铺类型和数值单位。Editor 经既有 PRODUCT_WRITE、CAS、幂等、维护门禁与审计确认保存；不改原始描述，不自动推定精确测量或创建 SKU，不改库存/渠道。历史归档 SKU 引用原样保留，新增/修改记录须引用当前活动 SKU；旧机器凭证不扩权。见 [合同](../plans/2026-10-13-product-size-measurements.md)。

2026-10-17 用户批准 Paris 已有拒审链接受控重新送审：首版 Admin CLI/Application，保留原链接身份、资料、媒体、价格与库存，仅提交必要复审标志；预览/执行复核远端指纹，新尝试独立冻结、持久 claim、幂等与审计，UNKNOWN 只读核对，不自动重发，不扩旧机器凭证。见 [合同](../plans/2026-10-17-paris-existing-review-repair.md)。

2026-10-29 用户批准 Paris 已有渠道链接内容的 API-only 机机能力：Admin 显式独立 `channel.paris_content.read/draft/execute` scope，旧凭证不扩权；支持标题及现有商品/变体文本和官方枚举属性。完整上下文预览、关联与远端/schema 指纹复核、持久互斥、幂等、审计和 UNKNOWN 只读对账，沿用生产门禁；不改商品库、类目、SKU 身份、图片、价格、库存或复审标志。能力合同见 [Paris 内容机机接口](../plans/machine-access/2026-10-29-paris-content.md)。部署状态以验收记录为准。

2026-10-29 用户批准商品库文本维护 API 与机机能力：已有 Product 层 TEXT 字段按 Product Type 约束逐字段修改，内部来源描述复用既有独立服务；新增 Admin 显式 `product.text.write` / `product.source.write` scope，旧凭证不扩权。两者共用 Mutation/Revision、维护门禁、CAS、幂等和审计，不自动修改渠道；正式事实查询补齐补充事实及尺码测量。见 [商品文本维护合同](../plans/machine-access/2026-10-29-product-text-write.md)。

2026-11-23 用户批准拒审修复限定补齐：Admin CLI 可为已发布单件商品补入官方 schema 中缺失的三个 PPUM 属性；旧内容机器接口不扩权。派生图支持单 SKU 同款多件包装，冻结包装数量与身份不变。保留完整上下文、CAS、审计、幂等与 UNKNOWN；见 [方案](../plans/2026-11-23-paris-rejection-repair.md)。

2026-11-25 用户明确同款同色不同尺码共用图片：详情图与主图版本以款色组单份维护，新增尺码直接引用；禁止用逐 SKU 批量写入模拟共享。保留旧 Revision、READY 版本和发布快照，差异图片须明确选定；权限、CAS、幂等、原子审计与旧机器 scope 不扩权。见 [共享图片合同](../plans/media/2026-11-25-shared-color-media.md)。

2026-11-25 用户批准已定稿主图版本更新已有 ML User Product / Paris 刊登：原界面选择店铺并明确确认，仅替换主图并保留详情图及其他业务字段；完整作用范围、SKU/包装、指纹、持久 claim、幂等、审计与 UNKNOWN 保护保留，回读核验后按 listing 记录使用版本、店铺去重。Publisher/Admin 浏览器入口，旧机器 scope 不扩展；见 [主图更新合同](../plans/2026-11-25-hero-shop-update.md)。

2026-11-25 用户进一步批准主图更新机机能力及部署：独立 channel.hero.read/draft/execute，读取 Viewer 以上、预览与执行 Publisher/Admin；共用原界面 Application、受限机器代理、CAS、幂等、审计和 UNKNOWN，旧凭证不扩权，独立签发受限凭证。见 [机机对照](../plans/machine-access/2026-11-25-hero-shop-update.md)。

2026-11-27 用户批准正式商品 Product/Style 的13项事实写入及现有 Variant 的 color/size 原地纠正：独立 Admin `product.facts.write` / `product.dimensions.write` scope，旧凭证不扩权；保留稳定ID、SKU及生成basis快照，当前维度可与生成快照不同，维度唯一性、CAS、Mutation/Revision、幂等、维护门禁与审计保持。只纠正同一实物商品资料，不自动改库存或渠道。见 [限定合同与调用说明](../plans/machine-access/2026-11-27-product-facts-dimensions-write.md)。

2026-11-27 用户批准公网HTTPS机器API：仅既有HTTPS应用站点的 `/machine/v1/*` 经外层TLS代理转发至回环8081机器认证代理；保留Bearer、角色/scope、账号范围、幂等、审计及生产写门禁。HTTP 8080继续关闭机器路径，8081仍仅监听回环，旧SSH隧道可用；不扩大旧凭证权限，不开放浏览器身份透传或直接FastAPI入口。此范围替代早期“机器只能通过隧道”的限制，部署与回退见 [运行说明](../plans/machine-access/operations.md)。

2026-11-27 用户批准共享详情图改色能力（所列A3）：既有dimensions Mutation在颜色身份改变时保留目标变体有效详情图引用和顺序，原共享组与其他变体不变；目标组图片不一致仍冲突，共享Hero绑定仍受保护。复用`product.dimensions.write`、CAS、幂等、Revision和审计，不重写主图版本或渠道图片；见 [事实与维度合同](../plans/machine-access/2026-11-27-product-facts-dimensions-write.md)。

2026-11-28 用户批准 ML 已关闭原生单件刊登的受控占用核销及机器接口：Admin 独立 `inventory.closed_release` scope，预览与确认均核验账号、SKU、完整 UP 销售条件和无销量事实，确认事务复核占用来源、指纹与未完成任务；只释放已证明的 confirmed 占用，不改实物库存、不释放 UNKNOWN、不写渠道。保留 STOPPED 与专属核销证据，后续新刊登保留替代关系；普通 STOPPED 不因此自动允许重发。旧凭证不扩权，见[使用说明](../docs/operations/closed-listing-release.md)。

2026-11-30 用户批准 Paris 订单接入现有销售工作台：后台经官方只读接口同步独立 SQLite 投影与水位，页面列表、筛选、详情和数量仅查本地；默认跨平台待处理，账号与复合订单身份隔离。同步不进入 ML 历史扣库链路，不扩旧机器 scope，不开放 Paris 退款、取消、面单或自动库存扣除。未知状态及过期覆盖不得当作零；来源状态须核对，派送日期不推定为未明确的截止时刻。见 [设计](../docs/plans/2026-11-30-paris-sales-workbench.md) 与 [运行说明](../docs/operations/paris-sales-workbench.md)。

2026-12-02 用户批准财务模块先接 ML：财务数据仅由明确手动同步落入统一 SQLite，页面和查询入口只读本地，不增加定时任务或机器权限。复用销售账号边界，Editor 及以上读取、Admin 同步；金额保留历史成本、费用返还、来源缺失与账期差异，未知不计为零，不将盈余称为实际到账。同步沿用维护门禁、幂等、事务 claim 和原子审计，不改库存或渠道数据。见 [财务实现与使用说明](../plans/finance/2026-12-02-manual-sync.md)。

商品分类机器访问是用户批准的受限入口，合同与界面能力对照见 [机机访问方案](machine-access/2026-10-04-catalog-v1.md)。2026-10-05 用户批准扩展渠道发布与库存机器操作，并明确角色与 scope 映射；实施范围及界面对照见 [渠道与库存合同](machine-access/2026-10-05-channel-inventory-v1.md)。库存修改需用户明确 SKU、动作与数量；界面和机器入口共用库存版本校验。必须复用既有 Application 业务约束；新增机器操作须补齐对照、权限与验收，不允许通用透传或绕过生产门禁。 2026-10-07 用户批准商品尺码配置的受限机器例外：只开放结构读取与 configure-sizes，独立 `product.structure.read` / `product.sizes.write` scope，旧凭证不扩权；[合同与界面对照](machine-access/2026-10-07-product-sizes-v1.md)。不开放通用结构编辑或独立 SKU 删除。

## 平台包补充

2026-10-07 用户批准入库非必填附加信息可明确延期处理及商品移除入口：成分与视觉纹理使用不同字段，关键 SKU/必填信息不得延期绕过。内部核对备注与原始提案分开持久化，经受控权限、维护门禁、CAS、幂等与原子审计写入，不作为正式属性进入 AI/渠道；正式商品移除采用既有生命周期归档而非物理删除。实施边界见 [方案](../commerce-ops/../plans/2026-10-07-intake-material-and-product-management.md)。

2026-10-08 用户批准错类目停用链接的受控替换：Admin CLI 预览与显式确认后，Worker 核验并删除指定 forbidden 链接；删除确认与旧占用释放同事务完成，新发布保留替代关系和历史。不得将 UNKNOWN/404 当删除成功，不扩展旧机器凭证，不开放通用删除透传。见 [方案](../commerce-ops/../plans/2026-10-08-forbidden-listing-replacement.md)。

2026-10-08 用户批准 Ads 模块先交付查询与 CSV 导出：所有入口经 Ads Application 账号授权；Admin 可查看，其他用户须 READ + 显式账号 grant，机器凭证不扩权。Admin 管理本地账号 grant 仍受维护门禁、CAS、幂等与原子审计约束。平台广告查询只调用 GET；创建、启停、预算/目标和商品调整等待本地站写合同。见 [方案](../commerce-ops/../plans/2026-10-08-ads-module-design.md)。

2026-10-08 用户批准商品「库存与分配」：Editor 盘点/拟定、Publisher/Admin 明确确认后由单 Worker 同步已关联渠道库存，先减后增并回读；新 `inventory.sync` scope 须显式签发，旧凭证不扩权。保留占用下限、CAS、UNKNOWN 与写入门禁；界面/机器合同见 [方案](../commerce-ops/../plans/2026-10-08-inventory-distribution.md)。

2026-10-09 用户批准销售模块只读范围：Editor 及以上可查询订单/物流、脱敏导出和显式下载 PDF 面单；Viewer 不访问订单。订单最小投影保存于统一 SQLite，不含买家资料、不进入 AI；不联动库存或退款/取消。机器仅 sales.read / sales.export，并须 Admin 另授账号范围，旧凭证不扩权，机器不下载面单。同步每 5 分钟、初次 90 天，落库遵循维护门禁。见 [销售合同](../commerce-ops/../plans/2026-10-09-sales-v1.md)。

2026-10-09 用户批准开放商品维护所需独立原子机器接口，由调用方组合完成商品整理，不新增合并专用接口。手工入库、正式字段读取、结构追加、Gallery/Hero、内部原始描述读取、归档及成本录入使用独立新 scope，首版仅 Admin 凭证显式授予，旧凭证不扩权；复用界面 Application 校验和门禁，不开放 AI、物理删除或通用透传。跨商品没有整体原子性；目标验收后才逐条归档来源，库存与渠道不随整理自动迁移。见 [能力合同与界面对照](../commerce-ops/../plans/machine-access/2026-10-09-product-operations-v1.md)。

2026-10-09 用户进一步批准销售完整历史归档与自动库存扣除：永久保存平台实际返回的完整订单/物流信息（包括个人信息）及变化版本；当前库存未扣过历史订单，需历史补扣。原销售 v1 的最小投影和不联动库存限制在此范围内被替代。原始归档不得进入 AI、普通日志或旧机器接口；扣库须精确 SKU 映射、稳定幂等、维护门禁、余额/占用保护与永久审计，历史销量不得机械释放当前渠道占用。方案见 [销售历史与库存联动](../commerce-ops/../plans/2026-10-09-sales-history-inventory.md)。

2026-10-09 用户批准销售售后查询、永久归档和导出：销售默认进入「配货与物流」，另设「订单」「售后」。售后仅 GET 查询投诉、退货及订单明确退款事实，按账号和资源身份去重并保存完整响应版本；不执行退款、取消、回复或自动回库。读取沿用销售角色与账号边界，旧机器凭证不自动增加售后权限。待处理角标优先复用现有分页总数与完整前端数据，仅补必要筛选，不新增计数专用接口、不保存计数；显示同步时间、未知及过期状态。见 [方案](../commerce-ops/../plans/2026-10-09-sales-aftersales.md)。

2026-10-10 用户批准商品销售包装：保留实物 SKU，任意整数多件套共享基础库存；一次发布计划一种包装、售价手填、仅维护单件成本。包装配置、渠道价格和确认快照保留独立身份；订单保存成交时组成与有效单件成本。新增 product.packaging.read/write scope 须显式签发，界面与机器共用权限、CAS、幂等、审计和写入门禁。见[设计](../commerce-ops/../plans/2026-10-10-sales-packaging.md)与[能力对照](../commerce-ops/../plans/machine-access/2026-10-10-sales-packaging.md)。

2026-10-11 固定组合扩展允许同商品跨款式、颜色、尺码，整包媒体独立于组件。Application/渠道/订单使用版本化组成与独立销售身份；所有组件占用和扣库原子完成，保留 UNKNOWN、历史成本及幂等。界面与机器复用包装能力，不伪造实物 SKU。见 [合同](../commerce-ops/../plans/2026-10-11-fixed-bundles.md)。

2026-10-12 活动模块采用 Application 统一的账号授权、预览、Admin 确认与逐项执行，SQLite 保存计划及操作审计，渠道 Adapter 固定 API 路径。UNKNOWN 只回读核对，旧机器凭证不扩权。见 [活动实施合同](../commerce-ops/../plans/promotions/2026-10-12-module-implementation.md)。

2026-10-12 用户批准独立渠道库存页面直接修改店铺可售数量，暂不联动本地库存/占用。专用 Application 窄服务保留预览、Publisher/Admin 确认、数量复核、幂等、审计及 UNKNOWN；不调用本地库存分配确认，不扩旧机器 scope。见 [合同](../commerce-ops/../plans/2026-10-12-channel-inventory.md)。

2026-10-13 用户批准渠道成本核算辅助：官方佣金/物流GET报价与自定义扣款独立保存、单件实物成本按包装组成计算；店铺规则仅Admin维护，账号授权、写门禁、CAS、幂等与审计保持。已有链接可补算；活动与广告导出引用带时间/版本的预估，不冒充实际历史成本。订单优惠证据独立归档，广告归因未知不推断自然流量；旧机器权限不扩展。见 [成本与订单来源](../commerce-ops/../plans/2026-10-13-channel-costing-and-sales-origins.md)。

2026-10-13 用户批准已发布标题与描述双入口及机器能力：Editor 拟定，Publisher/Admin 确认；独立 channel.content.read/draft/execute scope，旧凭证不扩权。UP 共用名称按完整 Family 预览与更新，描述逐链接处理；冻结历史发布记录，字段级指纹、持久 claim、幂等、审计和 UNKNOWN 只读核对保留，不修改商品主数据、价格、库存或图片。见 [实施合同](../commerce-ops/../plans/2026-10-13-published-content.md)。

商品「尺码与测量」卡片通过独立 Application 用例保存正式 Product Revision，复用 READ/PRODUCT_WRITE、CAS、幂等、维护门禁与审计；不绕过既有 SKU 分配，不修改库存或渠道，机器入口本轮不扩权。测量资料与渠道尺码表各自确认，不能假设跨两者事务。见 [合同](../commerce-ops/../plans/2026-10-13-product-size-measurements.md)。

2026-10-17 用户批准 Paris 已有拒审链接受控重新送审：首版 Admin CLI/Application，保留原链接身份、资料、媒体、价格与库存，仅提交必要复审标志；预览/执行复核远端指纹，新尝试独立冻结、持久 claim、幂等与审计，UNKNOWN 只读核对，不自动重发，不扩旧机器凭证。见 [合同](../commerce-ops/../plans/2026-10-17-paris-existing-review-repair.md)。

2026-10-29 用户批准 Paris 已有渠道链接内容的 API-only 机机能力：Admin 显式独立 `channel.paris_content.read/draft/execute` scope，旧凭证不扩权；支持标题及现有商品/变体文本和官方枚举属性。完整上下文预览、关联与远端/schema 指纹复核、持久互斥、幂等、审计和 UNKNOWN 只读对账，沿用生产门禁；不改商品库、类目、SKU 身份、图片、价格、库存或复审标志。能力合同见 [Paris 内容机机接口](../commerce-ops/../plans/machine-access/2026-10-29-paris-content.md)。部署状态以验收记录为准。

2026-10-29 用户批准商品库文本维护 API 与机机能力：已有 Product 层 TEXT 字段按 Product Type 约束逐字段修改，内部来源描述复用既有独立服务；新增 Admin 显式 `product.text.write` / `product.source.write` scope，旧凭证不扩权。两者共用 Mutation/Revision、维护门禁、CAS、幂等和审计，不自动修改渠道；正式事实查询补齐补充事实及尺码测量。见 [商品文本维护合同](../commerce-ops/../plans/machine-access/2026-10-29-product-text-write.md)。

2026-11-23 用户批准拒审修复限定补齐：Admin CLI 可为已发布单件商品补入官方 schema 中缺失的三个 PPUM 属性；旧内容机器接口不扩权。派生图支持单 SKU 同款多件包装，冻结包装数量与身份不变。保留完整上下文、CAS、审计、幂等与 UNKNOWN；见 [方案](../commerce-ops/../plans/2026-11-23-paris-rejection-repair.md)。

2026-11-25 用户明确同款同色不同尺码共用图片：详情图与主图版本以款色组单份维护，新增尺码直接引用；禁止用逐 SKU 批量写入模拟共享。保留旧 Revision、READY 版本和发布快照，差异图片须明确选定；权限、CAS、幂等、原子审计与旧机器 scope 不扩权。见 [共享图片合同](../commerce-ops/../plans/media/2026-11-25-shared-color-media.md)。

2026-11-25 用户批准已定稿主图版本更新已有 ML User Product / Paris 刊登：原界面选择店铺并明确确认，仅替换主图并保留详情图及其他业务字段；完整作用范围、SKU/包装、指纹、持久 claim、幂等、审计与 UNKNOWN 保护保留，回读核验后按 listing 记录使用版本、店铺去重。Publisher/Admin 浏览器入口，旧机器 scope 不扩展；见 [主图更新合同](../commerce-ops/../plans/2026-11-25-hero-shop-update.md)。

2026-11-25 用户进一步批准主图更新机机能力及部署：独立 channel.hero.read/draft/execute，读取 Viewer 以上、预览与执行 Publisher/Admin；共用原界面 Application、受限机器代理、CAS、幂等、审计和 UNKNOWN，旧凭证不扩权，独立签发受限凭证。见 [机机对照](../commerce-ops/../plans/machine-access/2026-11-25-hero-shop-update.md)。

2026-11-26 用户批准单条 ML 主图 UNKNOWN 人工恢复：独立 CLI Admin 预览/确认，绑定原请求与最新完整 UP 快照，原子转交锁并保留历史，最多新增一次发送；已生效跳过，异常仍锁定。旧机器 scope 与通用 UNKNOWN 保护不变，见[主图合同](../commerce-ops/../plans/2026-11-25-hero-shop-update.md#2026-11-26-已批准的单条人工恢复)。

2026-11-27 用户批准正式商品 Product/Style 的13项事实写入及现有 Variant 的 color/size 原地纠正：独立 Admin `product.facts.write` / `product.dimensions.write` scope，旧凭证不扩权；保留稳定ID、SKU及生成basis快照，当前维度可与生成快照不同，维度唯一性、CAS、Mutation/Revision、幂等、维护门禁与审计保持。只纠正同一实物商品资料，不自动改库存或渠道。见 [限定合同与调用说明](../commerce-ops/../plans/machine-access/2026-11-27-product-facts-dimensions-write.md)。

2026-11-28 已关闭 ML 刊登占用核销复用 Application、既有 SQLite 事务、幂等、审计及维护门禁。只支持可精确证明原生单件来源、无销量且完整 UP 条件均关闭的链接；独立 Admin `inventory.closed_release`，不修改实物库存或渠道。STOPPED 只有同时存在受控核销证明时才可用于后续替代发布，见[使用说明](../commerce-ops/../docs/operations/closed-listing-release.md)。

2026-12-02 用户批准财务模块先接 ML：财务数据仅由明确手动同步落入统一 SQLite，页面和查询入口只读本地，不增加定时任务或机器权限。复用销售账号边界，Editor 及以上读取、Admin 同步；金额保留历史成本、费用返还、来源缺失与账期差异，未知不计为零，不将盈余称为实际到账。同步沿用维护门禁、幂等、事务 claim 和原子审计，不改库存或渠道数据。见 [财务实现与使用说明](../commerce-ops/../plans/finance/2026-12-02-manual-sync.md)。


## 2026-12-08 渠道库存优先

用户批准商品详情直接按款式、颜色、尺码并列各店铺实时可售库存，明确保存后由应用完成校验、提交及回读，不要求额外预览确认。新发布不再受本地余额限制或新增本地占用；旧冻结计划及 UNKNOWN 保留原策略。停止新本地数量维护与分配，保留历史只读、旧未决任务对账、采购成本与订单成本快照。授权、账号、CAS、幂等、审计和生产门禁不变。实施与兼容边界见 [方案](plans/2026-12-08-channel-stock-primary.md)。

- [Paris 零库存刊登与变体停用](2026-12-19-paris-disable-zero.md) 使用独立管理员计划，普通库存与内容操作不获得停用权限。

2026-12-22 用户批准 MCP 使用 Auth0 原生 OAuth 自动登录，并明确取消额外网关转发：客户端直接取得 Auth0 令牌，原 MCP 进程验证并检查显式绑定的应用授权。仅开放已发布 S1.1/S1.2，原网页登录和旧凭证不扩权；Auth0 mcp.access 仅表示连接权限，不替代平台角色/scope/店铺范围。批准 DCR、resource 参数兼容、选定 domain-level 登录连接及专用 API 的有限用户委托授权。见 [实施合同](machine-access/oauth-component-review.md)。上线状态以发布证据为准。
