# Paris 状态映射补全验收依据

2026-11-30。官方资料 https://developers.ecomm.cencosud.com/estado_ordenes.xlsx 为官方开发者文档页面下载附件，链接从公开 portal.js 的 downloadable-order-state 元素绑定核实。7 printed_label 表示卖家已打印面单，不能按已交寄排除；1 awaiting_fulfillment 为准备中；19 closed_summary 为加入清单，仍不代表交寄；42/44 为长期未被卖家处理。32 home_picked_up 为已揽收。

21 delivery_in_progress：下载表描述错误/陈旧写为退回发件人；两家店当前官方 v1 状态对象均返回 name=delivery_in_progress，description=En camino，v1/v3 状态身份核对一致。本修复依据当前官方 API 可核实的含义归运输中，不按数字 ID 猜测。

生产只读诊断经 SalesWorkbenchService 与 ParisSalesSync 的授权预览完成；输出仅状态汇总。远端 count 与本地总数一致，两店分别69/83；当前待发货状态8共15，打印面单状态7共13，应计待处理28；状态21共8归运输中；地址未找到1保留待核对。数量是当时快照。

修复采用同一纯映射供同步Reader和查询投影使用；已落库且status_mapping=legacy_v1的可信名称重新解释，不修改历史原始状态或数据库。未知/未核实名称继续保留，不把所有未知并入待发货。列表、筛选、详情与summary用同一规则。C兼容代码发布，无schema/数据根/启动数据改写，无生产业务写，旧代码兼容；无需全量备份。旧版5c9a1c21可代码回滚。

## 已上线验收

代码 `a55daf20` 已部署，schema56不变；38项定向测试通过，包括旧unknown投影、未核实label、账号隔离、列表/详情/汇总一致性及同步Reader。前端实包哈希不变，复用同日真实浏览器证据。主代理独立完成实施和审查；委派未取得产出，已停止，没有合入代理补丁。

线上Application回读：Paris待处理28（两店15+13）、待核对1；全局78=ML50+Paris28，与对应待处理列表均一致。ML数量相对较早快照自然变化；不将不同时间快照差额当作修复效果。所有服务和销售timer active，healthz ok，write_enabled，deploy doctor全部通过。未更改远端订单状态、库存或原始数据。

发布证据 `/var/lib/commerce-ops-release-evidence/a55daf20/react`；报告SHA256 `b746f31fe8f079fa902dd608d7452e00633f898794e04e6243025cfc9713dde2`。候选、测试、官方资料依据及线上汇总见 `/var/tmp/paris-status-fix-20261130`。回退版本 `5c9a1c21/react`，只回代码、不恢复旧业务数据。
