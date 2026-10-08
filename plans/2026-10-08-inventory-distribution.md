# 商品库存与分配

用户于 2026-10-08 批准。入口沿用 `/products/{product_key}/inventory`；显示名称为「库存与分配」，采购成本为次级入口。实物修改与渠道同步分别预览确认，不承诺跨远端原子成功。

## 界面语义

- 主表固定表头与商品规格列，SKU 缩略图、实物库存、已关联渠道账号的实际可售数、可再分配数并列；账号筛选与待处理筛选不发远端请求。
- 进入页面查询一次渠道，带查询时间；0、未上架、查询失败、未知映射不同。可再分配仍为实物减本地确认及 UNKNOWN 占用，不能直接减远端库存。
- 单 SKU 侧栏默认盘点，支持收货/出库；勾选批量时明确每 SKU 数量并列出逐项变化及合计。实物操作复用既有原子批量、余额版本、原因和占用下限校验。
- 第二步输入各账号目标可售数，只列变化项供确认。Editor 拟定，Publisher/Admin 确认同步。未上架商品走已有发布流程，不隐式创建链接。
- 结果按 SKU/步骤显示，某 SKU 失败/UNKNOWN 停止其后续步骤，其他 SKU 可独立处理；刷新从持久操作恢复，不重发已完成操作。
- 数量差异只提示核对，不能推断已售、扣实物、释放占用或自动补货。

## 服务与状态

Web/机器共用 Application，Web 不写渠道。`channels/preview/confirm/get/reconcile` 为窄服务；preview 冻结实物版本、占用、目标链接及远端观测，confirm 入队。单一既有 Worker 执行，逐 SKU 先减后增。

增加步骤发送前，同事务领取并预占本次增量为 UNKNOWN 安全占用，复核总库存，避免发送途中盘点/发布抢占。明确失败释放该步骤预占；超时/失联/崩溃保留并进入 UNKNOWN，禁止自动重发。远端响应和精确链接回读一致后才把预占转确认或释放已减量，步骤、占用、审计原子提交。只读核对经用户显式操作排队，不能盲目将失败或同数量当成功。

保留现有库存版本/CAS、维护门禁、幂等、授权，不绕过生产 gate。旧设计 §11.2 中“允许低于占用盘点”的旧句由后续已批准合同取代：仍拒绝低于确认与 UNKNOWN 占用之和，引导先减少渠道占用。

## UI 与机器对应

统一 API 前缀为 `/api/v1`；机器前缀为 `/machine/v1`，相同路径、参数、校验、响应与 Application handler。

| 界面能力 | 路径（省略 `/products/{product_key}`） | 机器 scope | 角色 |
|---|---|---|---|
| 库存与成本读取、库存动作 | 原 `inventory-workspace`、`inventory/actions` | 沿用既有规则 | 沿用 |
| 实时渠道库存 | GET `/inventory/channels` | inventory.read + channel.read + channel.sync | Viewer+ |
| 分配预览 | POST `/inventory/distributions/preview` | inventory.allocate + inventory.read + channel.read + channel.sync | Editor+ |
| 操作详情/恢复 | GET `/inventory/distributions/{distribution_id}` | inventory.read + channel.read | Viewer+ |
| 确认同步 | POST `/inventory/distributions/{distribution_id}/confirm` | inventory.sync + inventory.read + channel.read + channel.sync | Publisher+ |
| 显式核对 | POST `/inventory/distributions/{distribution_id}/reconcile` | 同确认同步 | Publisher+ |

新增 `inventory.sync` 仅允许 Admin 明确签发给 Publisher/Admin；旧凭证无该 scope，不自动扩权。确认及核对请求体 `{}`，预览为 `{reason, rows:[{internal_sku, targets:[{channel_account_key, quantity}]}]}`。所有 POST 使用既有幂等键。

## 渠道能力与验证

能力按实时链接/库存模型判断。普通单库存与共享 User Product、多仓、Full 不能混用；没有可靠写合同的渠道仅只读，原因可见。依据美客多官方 [分布式库存](https://developers.mercadolibre.com.ar/stock-distribuido) 和 [变体](https://developers.mercadolibre.com.ar/en_us/variations)。不自动选择仓库或把相同 UP 的多个链接当独立库存。

第一版美客多仅同步账号归属、SKU 与链接身份均核实的单 SKU 链接：普通单库存，或验证仅关联一个 item 且只有 selling_address 库存位置的 User Product。多变体链接、共享 User Product、多仓及 Full 仅查询；Paris 按精确 seller SKU 查询库存，本轮不接通写入。只读账号保留原有本地占用，不妨碍同 SKU 其他合格账号在安全余量内调整。

远端普通数量更新接口没有与本地事务共享的 CAS。执行前复查冻结数量、执行后回读能发现差异，但不承诺消除远端销售或卖家后台同时操作的竞态；无法确认时保留安全占用并提示核对。

只用临时数据及 fake transport：单/批 SKU，多账号，超分配/并发盘点/重复提交/维护模式/角色，先减后增与部分失败，超时及崩溃恢复、未知占用，回读差异、unsupported。真实浏览器覆盖长表、窄屏、固定上下文、侧栏、错误定位与刷新恢复；不以生产库存验证写链路。

## 本地验收（2026-10-08）

- 平台库存、分配、Worker、机器权限、迁移及界面定向回归：536 passed、1 skipped。跳过项为同进程导入隔离检查，单独运行所在文件 34 passed。命令入口 `uv run --project commerce-ops pytest -q`，显式指定上述受影响测试文件，数据与凭证根均为临时目录。日志：`/private/tmp/inventory-distribution-final-tests.log`、`/private/tmp/inventory-distribution-isolation.log`。
- Mercado adapter 158 passed；Paris adapter 69 passed；安全扫描 49 passed。JavaScript 语法检查与 `git diff --check` 通过。
- 真实浏览器使用合成数据验证：实物盘点保存并刷新、占用下限错误定位、批量预览与确认、待核对结果恢复、Editor 无确认权限、30 行固定表头及 SKU 列、390px 窄屏横向滚动；滚动未产生渠道查询请求。截图：`/private/tmp/inventory-distribution-sticky.png`。
- 未读取或修改真实凭证、生产日志、商品媒体和正式业务数据；未执行生产渠道写入。本次完成代码与本地验收，未部署，未核验线上运行状态。
