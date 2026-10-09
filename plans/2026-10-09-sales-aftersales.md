# 销售售后与待处理导航实施方案

目标：销售默认进入配货与物流，订单、售后三个子模块；售后首版查询、归档、导出，不执行退款/取消/回复/回库。用户已确认设计并要求继续。

架构：沿用Sales Application、账号授权、GET-only渠道Reader、SQLite投影和完整版本归档。售后需要独立业务列表能力；不新增角标接口，不存计数，不扩旧机器凭证。前端优先使用完整数据/现有分页total，后端仅补必要的needs_attention过滤。

技术：Python/FastAPI/SQLite，现有HTML/CSS/原生JS。无新增依赖。

## 固定接口与交互
- 现有orders、shipments增可选needs_attention:boolean，使用同一谓词筛选明细和total。默认false保持兼容。账号范围内全历史待处理数字不受列表日期过滤；页面明确标注。
- 新GET /api/v1/sales/aftersales：account_key,page,page_size,date_from/date_to（售后发生日期）,search,statuses,needs_attention。返回items,total,page,page_size,coverage。
- item字段：account_key,claim_id,resource,resource_id,order_ids,type,stage,status,reason_id,title,description,problem,date_created,last_updated,due_date,action_responsible,needs_attention,urgent,fetch_status,last_error_code,returns[],orders[]。orders使用既有安全order投影含item_rows图片；returns含return_id,status,status_money,shipments[]（id,status）,orders[]（order_id,item_id,variation_id,total_quantity,return_quantity,context_type）。金额只显示已取到值，未知不猜测。
- coverage：last_success_at,last_attempt_at,last_error_code,status（pending/running/complete/failed），完整同步未成功计数未知；部分结果可见但注明。
- 现有export kind=aftersales，按售后行粒度导出关联订单与退货事实；禁止原始PII/公式注入。旧机器sales.export不可用新增kind，机器sales.read不自动开放售后路由。
- 后台同步复用5分钟任务，有界分页持久游标、成功后推进、失败可续、详情失败独立重试。优先活跃售后且历史不被饿死。所有真实API仅GET。响应归属验证seller player，原始数据永久快照/观察，latest投影拒绝旧覆盖。
- 默认配货；角标点击设置待处理筛选。不把当前页条数当总数。使用现有分页total(page_size1)计算精确数，无独立count API；完整数据可前端去重计算。切账号取消旧请求/防迟到，失败保留同账号旧数标过期，不跨账号串数，未加载显示—。
- 可见时60秒刷新，后台不轮询，操作后更新；红色紧急/橙色普通缓慢脉冲，0静态；reduced-motion静态，不能只靠颜色。
- 沿用现有视觉风格、表头固定、行首展开、窄屏横滚、键盘焦点和状态文案。第一期无仓库验收按钮、无售后写操作。

## 实施与验收
1. 后端先写合成反例：账号隔离、分页去重、部分退货、查询失败不当无售后、旧响应、门禁、机器不扩权、CSV安全；实现Reader/Application/SQLite迁移32/同步/API。
2. 前端独立实现三个tab、默认配货、售后表格展开、精确角标、刷新与错误恢复；node helper测试。
3. 主代理审查并集成：定向sales回归、迁移恢复/安全，真实浏览器合成多页/失败/切账号/窄屏/展开/刷新。不得真实订单/库存/渠道写入作为测试。
4. 文档记录UI/机器权限（新售后首版Web/CLI、旧机器不扩权）。本轮完成本地验收后报告，生产部署另按既有门禁进行，不隐含执行退款或回库。

官方依据（2026-10-09检索）：
https://developers.mercadolibre.com.ar/es_ar/que-es-un-reclamo/
https://developers.mercadolibre.com.ar/es_ar/gestionar-devoluciones
