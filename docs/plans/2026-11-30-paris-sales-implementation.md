# Paris 销售工作台实施计划

目标：Paris后台同步SQLite，ML与Paris统一待处理工作台，页面请求仅访问本地投影。
架构：独立Paris只读Reader/同步服务复用既有账号存储；新增聚合Application+Repository+Web查询；React沿用现有页面。保留ML同步/库存/权限保护。Python/FastAPI/SQLite/React，无新增依赖。

1. 官方资料核对：获取当前公开订单/子订单schema及状态，文档缺口明确记录，受控只读验证不得代替未知合同。冻结适配器字段映射；先写合成分页/状态/账号校验反例，再实现同步。同步不触库存、订单远端写及面单接口。
2. 并行本地聚合查询：新application/sales/workbench.py、infrastructure/sqlite/sales_workbench_repository.py、web/api/sales_workbench.py，test_sales_workbench*.py。新GET workbench、workbench/accounts、workbench/orders/{id}仅数据库；角色及账号授权先行；全局分页、复合ID和去重订单统计。不得逐页加载所有店铺到浏览器。
3. 并行React SalesPage/salesDomain/sales.css及直接测试：默认全部平台/店铺待处理，平台店铺过滤，同列表response summary，短时数字强调，reducedmotion，隐藏页暂停本地轮询，失败不报0，保留原功能。
4. Codex整合composition/router/CLI/scheduler，明确Paris同步从ML历史补扣中隔离；root审查边界后合入。所有测试设置临时DATA_ROOT/SECRETS_ROOT。
5. 按补丁跑Python定向销售/库存/权限回归、前端定向vitest与typecheck；真实浏览器使用合成fixture验收默认汇总/过滤/详情/刷新/动效/失败。
6. 受控只读同步实际Paris账号，核对覆盖与本地统计，不复制个人资料到测试。发布根据实际schema差异采用C/D门禁，未部署不得声称线上完成。

API约定：GET /api/v1/sales/workbench，view=shipments|orders|aftersales，channel及account_key可空，其余现有筛选兼容。返回data {items,total,page,page_size,coverage,summary}，row补channel/account_key/account_display_name/row_key。summary含pending_orders、platform_counts、overdue_orders、due_soon_orders、unknown_orders；未知值null，不冒充0。GET /workbench/accounts返回账号数组；GET /workbench/orders/{id}?account_key读取本地详情。机器scope本轮不扩权。
