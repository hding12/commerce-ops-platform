# 活动模块实施合同

目标：已确认的活动中心、带渠道商品缩略图的批量选品、按类型编辑及预览、Admin 明确确认执行、逐项持久化结果和只读对账。沿用现有视觉。此轮开发不报名真实商品。

## 边界
- Web/CLI → Application → Port → Adapter/SQLite。只使用统一数据库，不改变商品、实物库存、成本、渠道发布计划。
- 查询/拟定沿用现有营销账号授权（Ads账号grant）；Admin执行。机器入口本轮不扩权，拒绝 machine actor。
- 维护门禁在事务内验证。执行前持久化claim并锁定account/item，超时或崩溃保留UNKNOWN/SENDING锁，禁止自动重发；每次执行最多一项、前端串行推进、刷新可恢复。只读对账成功才释放未知锁。
- 预览固定10分钟快照；确认校验版本和幂等键；执行逐项重查账号归属、活动资格及关键价格/条件指纹，变化则跳过该项并提示重新预览，不阻断其它商品。一个计划一种活动/一种动作，最多200项。
- 成功须独立GET回读验证，HTTP 2xx不足以认定完成。任何不确定保留结果待核对。失败明确无写入才能释放锁。
- 不以缺loyalty tag阻止DEAL第二档价。文案Meli+优惠价；提交绝对价格而非百分比。默认不新增额外优惠；已参加商品必须保留已配置第二档价，清除需独立合同，首版不提供清除。
- 支持DEAL加入/修改/退出，SMART和VOLUME加入/退出，LIGHTNING加入及未开始时退出，PRICE_DISCOUNT加入/退出（改价明确先退出再新预览，不自动补发）。未知活动只读。日期按America/Santiago，PRICE_DISCOUNT最多14天。
- SMART接受官方报价，不可自拟；VOLUME接受活动规则，不改活动定义；LIGHTNING库存是活动预留，不修改本地实物库存。

## 冻结模块接口（dict DTO，仅列业务字段，不输出凭证或平台原始错误）
Gateway MercadoPromotionsGateway(token_provider, transport):
- catalog(account, cursor=None, limit=20) -> {items:[item],next_cursor,complete,total,queried_at,errors:[]}; scan账号全部listing，按页查每item全部活动，禁止只凭seller活动清单，limit<=50。item={item_id,title,thumbnail_url,permalink,status,original_price,current_price,available_quantity,family_id,activities:[activity],error?}。
- inspect(account,item_id) -> item。同一item带全部活动，检验/users/me及item seller/site。活动完整性异常必须拒绝写。
- write(account,item_id,action,promotion,parameters) -> {http_status:int}; action join/modify/exit；promotion为已验证活动原始白名单结构。
activity至少 {id(PRICE_DISCOUNT可空),type,name,status,price,original_price,top_deal_price?,min_discounted_price?,max_discounted_price?,suggested_discounted_price?,ref_id?,offer_id?,stock?,start_date?,finish_date?,buy_quantity?,discount_percentage?,allow_combination?,meli_percentage?,seller_percentage?,boosted_offer?...}。使用固定path及严格ID；不接受任意URL。thumbnail仅https且mlstatic.com子域。不吞错误为空活动。

Application PromotionsService(accounts, grants, gateway, store, write_gate, clock=None):
- accounts(ctx) -> [{account_key,label,can_draft,can_execute}]
- catalog(ctx,account_key,cursor=None,limit=20) -> gateway结果，增加每activity actions及input_rules
- preview(ctx,account_key,*,promotion_id,promotion_type,action,rows,idempotency_key) -> plan（持久化）；rows=[{item_id,parameters:{deal_price?,top_deal_price?,stock?,start_date?,finish_date?}}]。不要接收前端指纹或信任客户端资格。逐项inspect；失败保留BLOCKED行，至少一READY行才可确认。
- get_plan(ctx,plan_id) -> plan
- history(ctx,account_key) -> [plan摘要] 最新50
- confirm(ctx,plan_id,*,expected_version,idempotency_key,confirm) -> plan，不立即网络写
- execute_next(ctx,plan_id) -> plan，Admin，单行claim然后网络执行和回读；已终态幂等无写
- reconcile(ctx,plan_id) -> plan，仅回读SENDING/UNKNOWN，不再次write
plan={plan_id,account_key,promotion_id,promotion_type,action,version,state,created_at,expires_at,rows:[{row_id,item_id,title,thumbnail_url,original_price,current_price,parameters,proposed_price,proposed_top_price,state,reason,observed?...}],can_execute}
存储由后端任务自定Port但保持Application不依赖sqlite；SQLite新增独立迁移常量由主代理注册。

## Web冻结路由
GET /api/promotions/accounts -> {data:accounts}
GET /api/promotions/catalog?account_key=&cursor=&limit= -> {data:catalog}
POST /api/promotions/previews body={account_key,promotion_id,promotion_type,action,rows,idempotency_key} -> {data:plan}
GET /api/promotions/plans/{id} -> {data:plan}
GET /api/promotions/history?account_key= -> {data:[summary]}
POST /api/promotions/plans/{id}/confirm body={expected_version,idempotency_key,confirm:true}
POST /api/promotions/plans/{id}/execute body={} ->最多推进一项
POST /api/promotions/plans/{id}/reconcile body={} ->只读平台后存结果
所有POST用既有CSRF机制；服务端权限是权威。

## 交互
/ promotions（实际无空格）导航“活动”。账号、刷新、查询进度与时间；活动归组紧凑表，默认可报名，进行中/待处理/记录。逐页自动加载可取消，未完成明确标记非全店、禁用“全部”选择；保留已加载内容。活动展开后每商品缩略图+标题/变体ID，原价/活动价/Meli+价/补贴分列。
勾选本活动商品，批量折扣（原价基准）、金额减免、官方建议、逐行覆盖；按类型显示输入。金额CLP整数预览，不默默夹紧范围。SMART/VOLUME无自定义价格。确认弹窗再展示缩略图、旧新价、活动数量、费用承担、阻断原因及可执行项数。非Admin仅拟定，Admin明确确认后串行执行，成功项不重复。
固定表头/商品列，长标题截断可展开，窄屏横滚；不整屏卡片堆叠。空/错/部分/过期状态与键盘focus、dialog关闭/焦点回返。

## 实施与验证
1. Adapter固定读写路径和全部字段、分页、图片URL、身份校验，fake transport测试。
2. Application校验/计划/CAS/幂等/单项锁/UNKNOWN恢复；SQLite事务审计及迁移；合成并发、越权、门禁关闭、价格变化、部分失败测试。
3. Web API与UI，服务组合、导航、迁移注册由主代理集成。
4. 定向集成测试+真实浏览器操作：分页选品、缩略图、批量价、校验错误、Editor拒绝执行、Admin确认、重复点击、部分失败和刷新恢复、窄屏/滚动。全部临时数据+fake平台，不修改正式数据。

## 2026-10-13 用户明确授权后的单条 UNKNOWN 恢复

用户要求继续尝试已超时的原价折扣报名。增加仅 Admin CLI 可用的 Application 显式恢复入口，不扩 Web/机器 scope，不自动重试。仅 PRICE_DISCOUNT join；相同账号、链接、价格、日期，原计划其余行不能仍待执行。保留原 UNKNOWN 完整快照和永久审计，不把未确认的原请求伪记为失败。

恢复要求距离原 claim 至少10分钟、此前只读核对仍为 candidate/原价，最新完整官方查询仍为相同状态与价格且参数有效。已生效应只读核对归档；查询失败、资格/价格变化、他人锁或版本冲突均拒绝。观察到原价不是“原请求绝对无副作用”的证明，因此还必须显式 confirm、acknowledge_unknown、用户授权原因；此例外不能用于无人确认的后台重试。

在同一执行锁内完成新查询和事务恢复；事务复核Admin权限、版本、门禁及原行锁归属，保存历史/审计/幂等后仅将该行恢复为待执行并记录本次确认。重复同幂等请求不得再重置，变化请求拒绝。实际提交继续使用既有 execute_next 和写前复核，成功必须回读；再次未知仍锁定，不自动追加提交。

本次核对的官方依据：[单品折扣](https://developers.mercadolibre.com.ar/es_ar/trabajar-con-imagenes/descuento-individual)、[活动管理](https://developers.mercadolibre.com.ar/es_ar/trabajar-con-imagenes/central-de-promociones)。日期按当地日历日处理；sync_requested/restore_requested均不是可重新报名状态。官方未提供超时重放幂等保证，10分钟为本地保守等待条件而非平台承诺。网关写请求使用30秒单次等待；只分类固定传输原因，不自动重发，不输出异常原文。
