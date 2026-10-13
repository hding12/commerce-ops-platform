# 已发布标题与描述：界面与机器共用操作

用户已批准独立权限：Viewer及以上 `channel.content.read`；Editor及以上 `channel.content.draft`；Publisher/Admin `channel.content.execute`。Admin 显式签发，旧凭证不扩权。沿用既有渠道账号可见范围，不宣称凭证按账号隔离。每个请求都检查账号启用、MLC卖家归属及门禁。

| 界面操作 | 机器操作 | Scope |
|---|---|---|
| 选择店铺 | channel.content_accounts | read |
| 全店/指定商品目录 | channel.content_catalog | read |
| 读取所选最新文案 | channel.content_read | read |
| 预览修改 | channel.content_preview | draft |
| 历史/逐项结果 | channel.content_plans / channel.content_plan | read |
| 明确确认执行 | channel.content_confirm | execute |
| 未知结果只读核对 | channel.content_reconcile | execute |

上表 scope 均带 `channel.content.` 前缀。核对远端只用GET，但会持久化审计与释放已核实的锁，因此仍要求execute及写入门禁。

## 操作顺序

先 `ops discover` 核实已部署版本和当前凭证实际能力；不通过换客户端或入口绕过缺失scope。共同客户端配置沿用 [operations.md](operations.md)。

1. 查询账号和目录，分页至所需范围；目录仅作选择，不能作为更新指纹。
2. `channel.content_read` 请求 `{"item_ids":["MLC100"]}`（合成示例）。
3. 人工核对后预览：targets逐项包含 `item_id`、读取结果的 `expected_fingerprint` 以及明确修改的 `title` / `description`；外层提供 `reason`。未修改字段省略，禁止空值清空。最多50链接。
4. 预览展示逐字段前后值和所有 `affected_item_ids`。同Family共用名称只执行一次，描述逐item；传统变体共用item内容。只有READY项目可执行。
5. 明确确认后调用confirm，body为 `{"expected_version":预览版本}`。请求参数固定account_key和plan_id；写操作使用稳定幂等key。
6. 逐项核对结果，不能把HTTP200或计划存在当作成功。超时先查plan；UNKNOWN/SENDING只reconcile，不再次提交。因官方传播延迟而未知时，后续继续只读核对。成功项目不重复执行，STALE/FAILED先理解原因再重新预览。

```sh
# 参数及路径是合成示例，不含真实店铺或凭证
commerce-ops ops invoke channel.content_read --params /private/tmp/account-params.json --input /private/tmp/read-content.json
commerce-ops ops invoke channel.content_preview --params /private/tmp/account-params.json --input /private/tmp/reviewed-content.json --idempotency-key content-preview-01
commerce-ops ops invoke channel.content_confirm --params /private/tmp/plan-params.json --input /private/tmp/confirmed-version.json --idempotency-key content-confirm-01
commerce-ops ops invoke channel.content_plan --params /private/tmp/plan-params.json
```

account-params为 `{"account_key":"synthetic-store"}`；plan-params额外包含plan_id。首版同步执行可能持续较久，客户端可设置超时；断线不表示失败。

## 保持不变

只提交指定标题/描述字段；不更新本地商品、历史发布payload、价格、库存、图片、类目或包装。共享范围不全、KIT家族、远端身份/指纹变化时阻断受影响项目。既有销量限制按官方模式执行。SQLite schema46新增独立计划、锁和永久审计，部署需迁移与备份；回退必须代码与数据配套。详细依据见 [实施合同](../2026-10-13-published-content.md)。
