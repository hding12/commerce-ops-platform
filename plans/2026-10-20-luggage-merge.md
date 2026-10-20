# 四卡箱包商品的固定组合绑定迁移

## 范围

将 26 寸、22 寸、18 寸和三件套商品的既有 Mercado Libre 链接并入保留原 key 的 26 寸商品卡。目标商品为 18、22、26 寸分别追加实物 SKU；三个目标尺寸各有 130 件正式库存，目标库存由受控盘点准备。原 26 寸 `one_size` SKU 留存以解释 cutover 前订单，并由独立运营流程退役。三件套使用现有固定组合能力，版本组成是三个目标尺寸 SKU 各 1 件。

本方案只增加一个窄的 Admin Application 批次绑定操作及有效读取支持，不提供 UI，不调用渠道写 API。现有两商品同规格 3/5 件 `BindingMigrationRequest` 合同保持兼容。此次不转移三个来源 SKU 的旧库存余额；来源 SKU 与旧余额仅供历史事实保留，来源商品迁移完成后归档。

## 请求与有效绑定

新批次请求显式提供目标商品/Revision、每个来源商品及 Revision、每个来源 SKU 对应的用户选择，以及目标原有 SKU 对应关系。每项用户选择只能是：

- `single`：目标 Product 的明确活动 SKU；单件 `units_per_sale=1`。
- `fixed_bundle`：目标 Product 已保存且仍为当前活动版本的固定组合身份；组成从 `fixed_bundle_versions` 读取并冻结，禁止请求传入组件事实或从渠道件数推断。

服务器从可信 Repository 发现所有来源与目标活动 listing/member，并要求与映射完整一一覆盖。每个旧 listing/member 追加同一服务端 `effective_at` 的不可变绑定版本，保存原 Product/SKU/Variant/Plan/冻结 Snapshot/units、远端身份指纹、目标销售身份及目标固定组合版本。固定组合以独立 sale identity 表示，绝不填首个组件 SKU 作为目标 SKU。

旧 binding 表和历史 Listing/Plan/Snapshot/占用记录保持不变。新批次使用新增 append-only 表存储批次来源集合、成员版本、固定组合组件快照、逐 SKU 占用、占用效果、幂等结果和审计。

## 库存与订单

确认前必须无相关 UNKNOWN、待运行/未知渠道作业及待处理订单；每个来源和目标 listing/member 身份、Product Revision、目标 SKU、固定组合版本、余额 Revision、账号/SKU confirmed/unknown 聚合与逐链接占用证据必须与预览一致。任一证据漂移或容量不足，整批回滚。确认在一个 SQLite 写事务内写入所有绑定、全组件有效占用迁移、幂等结果与审计；失败不得留下部分 cutover。来源库存余额不改写、不转入目标余额，也不加入目标活动可售量。

cutover 前成交仍按原冻结 Plan/Snapshot 的来源 SKU 与单位解释；不得回填或改写已应用订单。cutover 后单件链接映射到对应目标单件 SKU；组合链接按冻结的固定组合版本及每组件数量扣减全部目标 SKU，同一订单重复同步不重复扣库。渠道分配、对账、UNKNOWN 恢复都必须用绑定版本和全组件占用，不改写历史占用明细。

来源商品仅在所有来源 listing/member 都有当前目标绑定、来源有效占用为零、无 UNKNOWN/待处理作业/订单、归档证明完整后，逐个经现有 Product Archive Application 归档。三个来源旧 SKU 和已归档历史仍保留；归档不是物理删除。

## 安全边界

远端只读身份核对复用现有受控 Adapter。迁移不改 Mercado Libre 商品、售价、库存、图片或内容，不创建发布记录、不执行重发。写操作只允许 Admin Application 经既有 write gate、事务内 CAS、强幂等与原子审计。结果不明时用原幂等键恢复，不创建新键重试。
