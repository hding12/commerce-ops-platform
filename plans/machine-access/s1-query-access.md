# S1.1 商品查询权限讨论

[返回 S1 清单](s1-product-management.md) · 2026-12-21 · 讨论稿，未实施

运营方向是让普通只读操作对 Viewer、Editor、Publisher、Admin 一致可见。管理员专用的应用授权管理页保持不变。以下为建议，尚未批准扩大任何权限。

## 现状

下表的角色是机器授权最低角色。网页用户能否看到某个字段还取决于页面与服务，不能直接套用此表。

| 读取内容 | 当前 scope | 最低角色 | 需要解决的问题 |
|---|---|---|---|
| 目录、分类 | catalog.read | Viewer | 只支持部分查询条件 |
| 结构选项 | product.structure.read | Viewer | 选项不含完整商品事实 |
| 正式资料、完整结构及测量 | product.facts.read | Admin | 服务只要求 READ，授权白名单却排除其他三个角色 |
| 销售包装 | product.packaging.read | Viewer | 可沿用 |
| 图片工作区、图库列表、图片文件、主图列表与详情、另一目录接口 | channel.read | Viewer | 查商品需要渠道权限，前五项是媒体，第六项是 products.catalog |
| 管理状态 | product.archive | Admin | management_get 与归档共用权限，普通查询只返回必要状态 |
| 来源备注 | product.source.read | Admin | 服务读取检查 READ，机器另限 Admin，不能把机器限制当作网页隔离证明 |

## 逐项建议

| 清单编号 | 建议 | 边界 |
|---|---|---|
| 01–05、09、10、13、14 | 四角色可读 | 含正式字段、款式、变体、SKU、测量和销售包装。保持当前数据范围 |
| 06–08、15 | 补齐后四角色可读 | SKU 反查、状态筛选、统一详情、批量详情沿用相同字段范围，逐商品校验 |
| 12 | 四角色可查看商品图片 | 只提供预览、顺序及版本信息。剔除渠道账号、刊登及内部存储信息。原图下载另议 |
| 11 | 保留机器独立授权 | 原始输入和内部备注不随普通详情返回，不自动进入 AI 或渠道 |
| 16、17 | 历史摘要及差异待定 | 先定义可见字段，避免从旧版本、差异或操作人信息间接泄露受限数据 |
| 18–20 | 沿用 S2–S6 各模块授权 | 商品查询不附带渠道、库存、成本、售价、销量或利润权限 |

## 最小改动与验收

1. 先核对正式资料返回字段，确认仅含预期数据后，让四种角色都可被授予 product.facts.read。管理员可选一个“查看商品”权限组，明确展示包含的读取范围。应用须显式获授，旧授权不自动增加 scope。
2. 为商品图片预览提供独立的只读入口或受限返回。继续保留原有渠道接口边界。普通商品查询不要求 channel.read 或 product.archive。
3. 再补 SKU 反查、状态过滤、统一详情及批量查询。新接口单独审查旧授权兼容性。查询不会触发同步或写入。
4. 验收四角色网页与机器正例，另验未授权、撤销、停用、缺 scope、跨范围、原图、历史、敏感字段及写操作拒绝。保留管理员页面仅人类管理员可读可写。

依据见[角色白名单](../../commerce-ops/src/commerce_ops/application/system/machine_identity.py)、[商品事实服务](../../commerce-ops/src/commerce_ops/application/product/structure.py)、[来源备注服务](../../commerce-ops/src/commerce_ops/application/product/source_description.py)、[持续授权合同](continuous-identity.md)。
