# 主图版本更新到店铺

## 已确认范围与操作

已定稿主图版本在原商品媒体页增加「更新到店铺」：选择店铺、预览可更新刊登数量、明确确认，完成后原版本面板显示使用店铺。只替换主图，保留远端详情图顺序、文案、价格、库存及刊登身份。ML 仅 User Product，Paris 支持多尺码变体。不新增独立进度页，不要求历史主图版本先补关联。

Viewer/Editor 可读使用记录；Publisher/Admin 经浏览器明确确认写入，复用 CHANNEL_PUBLISH、账号校验、CSRF、维护门禁与幂等。旧机器凭证及 machine alias 不扩展。后续用户已批准独立机机能力，见 [机机对照](machine-access/2026-11-25-hero-shop-update.md)。本合同不授予任何具体生产刊登的更新授权。

## 官方依据（2026-11-25 阅读）

用户提供的四份官方网页 PDF 已读取相关全文；之前在线 403 是访问受阻，并非平台无文档。页码为 PDF 页码：

- [User Products](https://developers.mercadolibre.com.ar/es_ar/user-products)，第5页：通过 PUT /items 修改，pictures 异步同步到同一 User Product 的全部 items；第8页：按 user_product_id 查询卖家的关联 items。传播范围是 User Product，不是整个 Family。
- [Precio por variación](https://developers.mercadolibre.com.ar/precio-variacion)，第9–10页、第32页：确认 User Product 更新模式与关联刊登查询；新模式不能按旧 variations 模式更新。
- [Imágenes](https://developers.mercadolibre.cl/trabajar-con-imagenes)，第4–6页：POST /pictures/items/upload 取得图片 ID；PUT /items/{id} 提交完整有序 pictures，新 ID 与需保留的旧 ID 一起提交。
- [Sincroniza y modifica publicaciones](https://developers.mercadolibre.com.ar/producto-sincroniza-modifica-publicaciones)，第4–5页：item PUT 图片添加/替换，具体规则指向图片专题。
- Paris 官方 [Developer Portal](https://developers.ecomm.cencosud.com/) 的 OpenAPI v1.0.11，缓存来源 `/private/tmp/paris-mats-20261121/official-documentations.json`（11月21日，可能滞后）：PATCH /v2/products/{id} 要求完整商品上下文；未规定幂等或 5xx 无副作用保证。

上述资料未给出异步传播完成时限及安全自动重试保证。本实现不据 HTTP 接受响应宣称图片已生效，不对 UNKNOWN 重发。

## 实现边界与不变量

- Application 从该商品已有本地刊登及来源计划定位 SKU、颜色、包装，不依赖所选主图版本的旧发布关联。仅精确映射进入预览；历史未决 Submission、迁移重绑定、包装不一致或来源计划缺失均阻断。单件与明确绑定同款多件包装可处理；固定组合有独立整包媒体，不使用组件主图替换。
- ML 再核实 user_product_listing、User Product ID、卖家归属、SKU、非 catalog 刊登；按官方搜索分页取得完整关联集合。只有全部关联均映射到本商品、使用同一目标主图且原详情图顺序一致，才每个 User Product 发送一次 PUT。
- 关联搜索额外返回的远端 item，须逐条核实同一账号、同一 UP 和已映射的精确 seller SKU，状态仅 active/paused/closed；冻结完整快照和影响范围，不伪造本地关联或发布历史。确认只向原本地可编辑 item 发送一次图片 PUT，回读覆盖全部 item。关闭刊登是否传播及完成时间无单独官方保证，未完全匹配仍 UNKNOWN；预览明确提示额外关联数量及关闭数量。旧主图可不同，需保留的详情图顺序仍须完全一致。
- Paris 按 SKU 核对全部变体，冻结官方 schema 与完整商品上下文，只改 position=1 的媒体源；保留其他内容，不提交复审标志。
- 复用已有 published_content 存储与事务审计，新增独立 schema `channel.hero_update.v1`，不新增数据库迁移。预览15分钟有效；CAS、持久 claim、跨计划互斥、上传回执持久化、再次远端指纹校验均保留。
- ML 上传回执在 item PUT 前保存；Paris 主图仅通过已确认计划绑定的公开媒体地址供平台读取，来源字节经 SHA 校验，窗口30天。未确认计划、无关图片、错误后缀及过期地址均拒绝。
- 明确的校验/认证 HTTP 拒绝保存 FAILED；408/429/5xx、断连、缺失响应或回读不一致保存 UNKNOWN 并保持锁。核对入口仅 GET，不上传、不 PUT/PATCH；中断未发送行标记 STALE。
- 只有完整远端回读匹配才新增 SUCCEEDED 使用记录。ML 校验同一 UP 全部 items 的图片 ID 顺序及保护字段；Paris 核对原来源 URL，或官方固定 CDN 返回图片字节的 SHA，并核对完整上下文。平台重编码导致无法证明同图时保持待核验，不能以相似图冒充确认。
- 使用记录按逐 listing 的最近核验时间覆盖当前版本归属，店铺去重；部分成功只记录已确认 listing。原发布快照与历史引用不改写。该显示是最近核验记录，不能检测用户之后在平台后台的独立修改。
- 多店铺逐店预览并保留成功结果，失败明确店铺及尚未提交。预览渠道 GET 最多并发4条，写入仍串行。确认响应丢失先 GET 原持久化计划；RUNNING 只轮询本地状态，终态刷新使用记录；不自动重发确认、图片上传或渠道 PUT/PATCH。原任务进行中不允许重新选择遮蔽进度。
- Paris 同次预览仅在同账号、同家族内复用完整属性 schema；每条商品及图片仍独立读取、校验和冻结，不跨预览缓存。确认前仍重新读取完整商品/schema指纹。商品、属性和选项的只读GET遇到502/503/504或传输中断最多尝试3次（间隔0.5/1秒），仅重查失败页；认证、限流、业务拒绝不重试，POST/PUT/PATCH不进入此机制。持续失败仍阻断，页面区分临时查询失败与图片列表缺失。

## 验收与交付

2026-11-26 用户要求全量核对同 SKU 的遗漏刊登并先补关联。已确认的 `external_listing_association` 也是主图目标来源；沿用其真实 association identity、来源 Revision、逐 SKU 映射与关联指纹，不创建伪发布计划或改写历史。仅支持目标商品的活动单 SKU、无远端 variation 的 ML User Product，仍核验实际卖家、SKU、完整 UP 集合、媒体和保护字段；绑定包装的版本及远端明确多件包装不适用。外部关联与系统发布记录分别解析，回读和使用记录均保留原 `external:association_id`。没有关联的远端 SKU 不自动成为写入目标；关联仍须经过既有 Admin 预览/确认合同，不接管库存。

预览可选 `listing_keys` 只收窄本商品、本账号已通过映射的目标，不接受任意远端 ID；空集、重复、未知或跨账号条目均拒绝，集合参与幂等指纹。同一 UP 的影响范围仍完整展开，不因选择子集跳过关联核验。此用于补更新增关联，避免重发既有成功或 UNKNOWN 任务；未知结果仍走原只读核对，不提供恢复重发能力。

见 [验证记录](evidence/2026-11-25-hero-shop-update.md)。开发使用临时合成环境，发布和真实店铺写入另按既有流程执行。

## 2026-11-26 已批准的单条人工恢复

仅 CLI Admin 经独立恢复服务，对用户明确批准的原始 ML UNKNOWN 行预览并确认一次。保留原状态、快照、回执和审计；子计划绑定原计划版本、行指纹、商品/账号/刊登/UP/SKU身份及最新完整远端快照。确认事务原子转交原 UNKNOWN 锁并记录子计划，最多一次；普通界面与机器确认不得执行恢复子计划，旧 scope 不扩权。复用可信原图片回执；若旧尝试在回执持久化前失败，则仅上传原绑定哈希媒体一次。已证明生效则跳过，保留最新其它图片、价格、库存和状态。

恢复异常或预检变化仍锁定 UNKNOWN，即使新请求被明确拒绝，也不能据此解除原请求的不确定性。旧计划核对仅处理自己持有的锁，不能释放子计划锁。原始行已有恢复子计划时不再创建第二次执行，不对恢复子计划递归恢复。两个关闭同UP刊登未同步的案例保持原完整核验口径，不随此次恢复放宽。

CLI：`python -m commerce_ops.cli.hero_shop_recovery preview|confirm`；必须显式指定商品、账号、计划、刊登、版本和幂等键；预览还需原行与审批原因，确认需 `--accept-unknown-risk`。执行后复用既有 `hero_plan` / `hero_reconcile` / `hero_usage` 只读核验与使用记录。官方资料仍未保证异步完成期限或安全重发，此入口依赖逐次明确人工授权，不能自动调度。

恢复预览使用专属行状态 `RECOVERY_READY`，普通新旧版本都没有可确认的 READY 行；即使回滚代码且原请求随后核验成功释放旧锁，也不能从旧普通确认入口执行恢复。

## 2026-12-20 补充：已合并商品的 ML 单件主图

用户批准对已完成正式合并的 ML 单件刊登开放精确匹配。原计划和原刊登校验原商品、原 SKU、变体、卖家 SKU 和单件身份；按同账号与刊登唯一有效的绑定版本定位目标在用变体及定稿主图。绑定版本纳入确认指纹。无唯一绑定、包装不符、传统刊登及 Paris 跨卡场景仍阻断。保留完整 UP 校验、原图顺序、渠道写门禁、审计、幂等和 UNKNOWN 锁。CLI Admin 的专项执行仅允许单条明确选择的已合并刊登，不能确认恢复计划。普通 Web 和机器入口仍使用原有角色与 scope。此修订不授权其他具体刊登写入。
