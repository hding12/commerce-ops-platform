# 销售包装：界面与机器能力对照

用户于2026-10-10批准。具体设计见[销售包装](../2026-10-10-sales-packaging.md)。本文件描述批准的能力合同；实际部署与权限签发以当次上线记录为准。

| 界面能力 | 机器原子操作 | 权限 | 共同约束 |
|---|---|---|---|
| 查看销售包装 | product.packaging.list | Viewer+、product.packaging.read | 产品归属、活动Revision、历史配置只读 |
| 新建/配置包装、选择适用SKU和已有主图版本 | product.packaging.save | Editor+、product.packaging.write | 整数件数≥2；同商品同件数唯一；活动SKU；主图属同商品；库存不变 |
| 停用/恢复包装 | product.packaging.set_active | Editor+、product.packaging.write | 版本校验、历史保留；不修改已有远端链接 |
| 设置包装售价 | 现有渠道价格操作增加product_key/packaging_id | 原pricing角色与channel.price scope | 手填正整数CLP；按包装隔离；验证SKU与包装归属 |
| 包装发布草稿/预览/确认/结果 | 现有channel操作增加packaging_id/packaging_version | 原Editor/Publisher边界及明确scope | 单计划一种包装；件数/主图/成员与配置一致；确认冻结；旧凭证不增加包装维护权 |
| 多包装链接库存分配 | 现有inventory预览/确认/执行/核对 | 原Editor/Publisher边界、inventory.sync | 显式链接身份；套数乘件数；基础总占用校验；CAS/幂等/UNKNOWN |

HTTP前缀为 `/api/v1/products/{product_key}/sales-packagings`：GET读取，PUT保存；`/{packaging_id}/active` PATCH停用/恢复。具体已部署字段应以 `ops discover` 为准。

新建示例为合成数据：

```json
{
  "units_per_sale": 3,
  "internal_skus": ["SYNTHETIC-BLACK-M"],
  "hero_version_id": null,
  "expected_version": 0,
  "expected_product_revision_id": "synthetic-revision-1",
  "base_unit_confirmed": true
}
```

写入需独立幂等键。`base_unit_confirmed`是用户对基础库存单位的明确确认，不能由调用方猜测或自动勾选；绑定当前Revision且保存审计。已有明确单件证据可免确认；明确原生多件套等矛盾事实不能绕过。图片可未配置保存，发布前必须补齐。

调用顺序：读取商品/包装及版本→取得单位与成员事实→保存包装→明确选择主图版本→独立手填包装售价→草稿/模型辅助核对→预览数量与基础占用→确认发布→回读。切换包装必须重新核对SKU、图片、售价和数量。操作失败先查询状态；未知结果不自动重发，不自动扩大scope，不直接改库。

scope必须由Admin显式签发。已有ops/product-ops共享凭证不会因部署自行扩权；是否更换凭证、有效期及实际验收结果在上线记录中另行说明。调用方仍需用户明确业务任务授权；开放包装能力不授权自动为全部商品创建或发布多件套。

类目无可用包装属性时，界面与机器统一以标题和描述中的“Pack de N unidades”表达包装，不因属性缺失阻断；仅发送类目允许的属性。预览展示最终渠道内容，确认冻结同一内容；平台实际校验拒绝仍返回具体原因。内部件数与库存换算不从标题反向猜测。
