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

补充：无投诉单但订单/付款明确退款的记录纳入售后；case_id以claim:<id>或order:<id>:refund稳定标识。已有关联投诉时不额外生成退款fallback行。cancelled不等于退款或退货，未知金额不猜测。

## 本地验收与运行边界（2026-10-09）

- 销售定向回归：`pytest -q -p no:cacheprovider $(rg --files commerce-ops/tests -g 'test_sales*.py')`，133 passed，退出码 0；使用显式临时数据根、合成凭证和 fake transport。新增安全反例另见后续验收记录。
- `test_machine_identity.py` / `test_machine_proxy.py`：18 passed、1 skipped（本机无 Caddy 二进制），退出码 0；未改代理配置。安全扫描 49 passed；JS 语法、下载 helper 和 `git diff --check` 通过。
- 真实浏览器合成数据：默认配货；售后 62 条按 50 条分页并加载更多；角标保持列表 total；切账号不串数据；失败显示未知而非 0；展开展示两条商品及部分退货 1/2、资金状态和退货物流；390px 窄屏与桌面、长表滚动固定表头已验证。CSV 实际下载并核对文件内容，不以点击代替下载成功。
- 浏览器证据为临时本地文件 `/private/tmp/sales-aftersales-browser/aftersales-desktop.jpg`；测试日志同目录。所有商品/订单均为合成 fixture，图片占位不代表正式店铺图片。
- schema 32 仅新增售后表与索引，升级/备份恢复使用合成 schema 31 数据验证。渠道只调用 GET；不扣/回库存、不退款、不取消、不发送消息。
- 本轮未部署，未读取正式订单、凭证或生产日志，未做真实美客多账号验收。上线仍需备份后升级 schema 32，并核验真实账号售后接口权限、返回形状与首次同步结果；接口失败必须保持未知提示，不能宣称没有售后。
- 计数含义是当前账号已同步记录的待处理个数：配货按包裹、订单按订单、售后按售后单。一个退货可关联多个售后单，导出保留关联引用，不能直接将引用数量相加作为实物退货数。

最终追加持久化反例：`test_sales_aftersales.py` 单文件 17 passed（含新增 3 项），退出码 0。验证事务门禁拒绝无落库、快照失败回滚投影、重复响应不重复 case/内容版本但保留每次观察。此后无后端实现改动，复用前述 133 项销售回归证据。

## 上线与真实接口兼容修复（2026-10-09）

用户批准部署。首次发布 `0f9224f` 完成 schema31→32 备份迁移，76 张既有表签名一致；Linux 247 passed、1 skipped（机器代理测试端口8081被正式服务占用，未停用正式代理），安全49 passed。首次真实GET发现仅卖家+角色查询返回400 `atLeastOneFilterProvided`，加入固定MLC站点条件后成功；退货数量进一步确认为 `"1.0"`、`"6.0"`，最终兼容整数小数格式并拒绝真正分数、负数及NaN，沿用数量上下界校验。兼容修复提交 `4f04dc0`、`9c91962`、`67fd355`；最终本地定向42 passed。前两次Linux定向37/38 passed，最终Linux验收另记。未缩窄售后状态，不以404推断无退货。

官方字段依据：https://developers.mercadolibre.com.ar/es_ar/que-es-un-reclamo/ 。实际站点对筛选条件的行为以上述真实GET验证为准。原始错误正文只定向提取错误信息，诊断输出不含token或买家数据。

最终发布源码 `67fd35573b0cacf2a0ef7cf93001e13daaf9a312`，release `sales-aftersales-67fd355`。Linux定向42项及安全49项通过，13维门禁全通过后Admin显式恢复 `write_enabled`；Web、Worker、Caddy、sales-sync.timer均active。mingyue/dzk页面及售后账号/列表API均HTTP200，当前可见7条售后记录；6个claim中5个完整、1个退货接口404仍标partial待核对，不以404作为无退货依据。订单仍99笔且重复键0，既有表迁移/更新前后签名一致。未执行退款、取消、回库或渠道写入。

最终证据 `/var/lib/commerce-ops-evidence/sales-67fd355/`，发布后API证据 `/tmp/sales-aftersales-quantity-rollout/evidence/api-smoke.json`，最终替换前数据库与release备份 `/var/lib/commerce-ops-evidence/sales-aftersales-rollback-67fd355/`。写入恢复后不得直接回滚数据库；须先维护并评估新数据。所有状态和数量仅代表本次核验时点。
