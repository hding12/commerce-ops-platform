# 商品文本字段机器写入（2026-10-29）

新增两个窄写操作：`POST /api/v1/products/{product_key}/text-fields` 只修改请求指定的、已存在且在当前 Product Type 定义为 Product 作用域 `TEXT` 的字段；`POST /api/v1/products/{product_key}/source-description` 复用既有来源备注 Application 服务。两者均经共享 MutationExecutor、Revision 锁内 CAS、幂等、维护门禁与审计。`text-fields` 不新增字段、不修改身份、Style、Variant、来源备注、媒体或其它字段；`text-fields` 对已归档商品拒绝编辑，须先恢复。

机机操作分别使用 `product.text.write` 与 `product.source.write`，仅 Admin 凭证可授予，并在 machine operation 注册表再次要求 `Capability.ADMIN`。既有凭证不扩权。Web Application 仍使用现有 `PRODUCT_WRITE` capability。请求体拒绝额外字段；TEXT 值按 Product Type 的 `TextConstraint` 和正式 es-CL `FormalText` 校验。

`products.facts` 的正式 Product 投影增加 `supplementary_facts` 与 `size_measurements`，继续排除 `source_description`。没有新增补充事实写入口。

本合同未开放通用 PATCH、未新增字段定义，也不修改 Product 的渠道导出规则。
