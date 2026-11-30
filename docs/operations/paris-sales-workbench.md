# Paris 销售同步与统一工作台

销售默认显示全部有权店铺的待处理订单。平台、店铺和搜索常驻；日期、状态、物流等在更多筛选中。每张配货卡显示平台和店铺，订单详情及选择按平台、账号与订单身份区分。首次进入和发现新待处理订单时短暂强调数量；减少动态效果的系统设置会关闭动画。

## 数据路径

后台 `commerce-ops sales sync` 同步 ML 与 Paris；现有销售定时器继续调度。Paris 写入独立 SQLite 子订单投影与同步水位，页面账号、分页、筛选、统计和详情只读本地数据，不因刷新访问 Paris。

Paris 以官方 v3 子订单为主体，官方 v1 订单只补充 v3 缺少的状态名称与派送日期。v1 已标记“Por Deprecar”；补充查询仅在后台同步中发生。账号及子订单身份、状态 ID 均须一致。每页数据和游标同事务保存；失败不推进水位，下一轮续跑。计数变化重新扫描，重复读取按身份覆盖，不产生重复订单。

未知状态保留原值并标记待核对。同步失败或过期不能冒充“0 单”。同一订单的多个子订单分开配货、订单数量去重。Paris 本阶段不自动扣库存、不取消或退款、不下载面单；原 ML 库存、面单和单店 CSV 保持既有路径。Paris 成交仍按此前约定人工处理库存。

## 操作

```bash
# 服务器使用既有管理员入口及已配置的数据根，勿在源码目录创建运行态
commerce-ops sales sync
commerce-ops sales sync --account-key <已配置的Paris店铺标识>
```

首次采集按页完成；返回 `running` 表示仍有后续页，可由下一轮定时任务继续。`failed` 时查看脱敏原因并恢复连接后续跑，不删除水位或业务数据。`--reconcile-inventory` 仅作用于原 ML 分支，不会处理 Paris。

浏览器查询入口（沿用现有登录与销售权限，不扩旧机器凭证）：

- `GET /api/v1/sales/workbench/accounts`
- `GET /api/v1/sales/workbench?view=shipments&bucket=pending&channel=paris`
- `GET /api/v1/sales/workbench?view=orders&account_key=<店铺标识>&page=1&page_size=50`
- `GET /api/v1/sales/workbench/orders/<订单号>?account_key=<店铺标识>`

## 发布

本次新增 schema 56，为数据变更发布；不能使用纯前端或兼容后端免迁移路径。先完成候选与测试，再按 [部署说明](../../deploy/commerce-ops/README.md) 做一致备份、隔离恢复和原迁移/启写门禁。旧 schema 55 程序不识别新版本，不能在迁移后直接切旧程序并宣称可写；回滚须按迁移方案处理，不能用旧数据覆盖上线后的新业务。

## 官方依据（2026-11-30 查阅）

- [官方开发者文档](https://developers.ecomm.cencosud.com/docs)及其公开 [OpenAPI](https://back-dev-portal.ecomm.cencosud.com/documentations)：v3 子订单分页、卖家过滤和更新时间窗口；v1 订单含状态对象及派送日期，标记待弃用。
- [官方文档 CMS](https://strapi-cms.ecomm.cencosud.com/api/documentations)：同商品购买两件会返回两条独立 item。每条表示一个销售单位；本阶段不据此自动转换包装或扣库。
- `dispatchDate` 保存为平台派送日期事实；不凭字段名捏造更精细的截止时刻。数字状态码不独立推定语义，使用经身份核对的官方状态名；未知值保留。

### 首次同步的更新时间范围

2026-11-30 官方接口实测：`/v3/sub-orders` 只传 `lteUpdatedAt` 会返回 400 `gteUpdatedAt is required`；官方 OpenAPI 虽列出了两个可选字符串参数，但未写明这个配对约束。Reader 对没有水位的首次同步及旧失败窗口补入 `1970-01-01T00:00:00Z` 作为起始时间，保留原截止时间；已有增量水位不覆盖，无日期的只读预览保持不变。成对范围的单条读取已验证返回与无日期查询相同的总数。此修复无需重置游标或重复创建订单，沿用原幂等 upsert。
