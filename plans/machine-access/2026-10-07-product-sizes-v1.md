# 商品尺码 SKU 配置机器入口

## 已确认方案

用户于 2026-10-07 明确批准开放商品尺码 SKU 扩展，并确认独立权限：`product.structure.read` 为 Viewer 及以上；`product.sizes.write` 为 Editor 及以上。Admin 显式签发，旧凭证不扩权。此方案是渠道/库存机器合同中“排除商品结构”的受控例外，仅开放下表两项。

| 命名操作 | 方法与机器路径 | scope | 角色能力 | 界面来源 |
|---|---|---|---|---|
| `products.structure_options` | GET `/machine/v1/products/{product_key}/structure/options` | `product.structure.read` | READ | 同商品结构 options handler |
| `products.configure_sizes` | POST `/machine/v1/products/{product_key}/structure/configure-sizes` | `product.sizes.write` | PRODUCT_WRITE | 同商品与渠道页面 configure-sizes handler |

技术方案沿用既有命名 registry 和原 Web handler 别名，不新增通用代理或第二套 SKU 生成逻辑，不改存储 schema。写入必须同时满足凭证 scope、角色能力、维护门禁、Product Revision CAS、幂等与既有业务校验。

## UI 与机器能力对照

| 步骤/限制 | 界面 | 机器 |
|---|---|---|
| 当前结构 | 商品页面读取结构及媒体投影 | `products.structure_options` 返回最新 revision、款式/变体身份、状态、维度政策和字段；SKU 与图片仍由既有 `media.workspace` 读取，需原有独立 scope |
| 来源与主图 | 选择活动款式/颜色代表 SKU 和 READY 主图 | 显式传 `source_variant_ids`、`hero_version_id`，不可猜测；主图读取仍需原有读取 scope |
| 预计数量 | 浏览器根据当前数据推算复用/新增/归档 | 调用方据同一结构数据计算，仅作估算；两端最终均以保存时服务端校验为准，未新增服务端预览 API |
| 保存 | 页面调用 configure-sizes | 同一个 handler、DTO、Application Service、Mutation/Revision 和审计；不自动发布 |
| 尺码与来源 | UI 去重、最多 200 个目标组合 | 服务端 canonical size 归一、来源唯一与组合上限；不把任意值猜为均码 |
| 复用 | 相同款式、颜色、规范尺码直接复用 | 完全相同；多个同义候选须明确来源，不猜选；历史归档身份冲突仍拒绝 |
| 属性及媒体 | 新尺码沿用来源属性和详情图，主图覆盖按现有逻辑准备 | 同一服务处理；主图准备失败保留原请求与幂等键，核对后恢复，不重新创建 |
| 旧 SKU | 无尺码来源按既有规则替代；其他旧尺码显式选择归档 | `retire_variant_ids` 默认空；不开放独立删除/归档操作；库存或渠道占用不允许绕过 |
| 库存 | 已有 SKU 库存不变，新 SKU 为 0 | 完全相同；录入库存必须另用库存接口和已确认数量，不随尺码配置自动盘点 |
| 尺码表 | 渠道页面可另行匹配行 | 本接口不接收 grid/row、不自动修改发布草稿；使用现有尺码表和渠道计划能力处理 |
| 网络失败 | 冻结请求，重试原请求 | 保存请求体与 key；未知结果先读取核对，不更换 key 重试，不自动循环提交 |

## 请求示例（合成数据）

```json
{
  "expected_revision_id": "synthetic-revision-1",
  "source_variant_ids": ["synthetic-blue-m"],
  "sizes": ["M", "L", "XL", "2XL"],
  "hero_version_id": "synthetic-ready-hero",
  "source_colors": {},
  "retire_variant_ids": []
}
```

来源已有 M 则复用该 SKU，只新增 L、XL、2XL；来源旧 one_size 且确认不再销售时显式选择该旧记录归档。任何库存或占用阻断先与用户处理事实，不清零绕过保护。

`ops invoke products.configure_sizes --params params.json --input body.json --idempotency-key <唯一键>` 沿用既有薄客户端。`params.json` 仅包含合成示例 `{"product_key":"synthetic-shirt"}`。先运行 discover 验证新凭证确实可用；未授权 scope 的操作不可调用。

## 实施与验收计划

1. 在独立工作树增加失败测试：角色/scope、旧凭证拒绝、未注册结构操作拒绝、幂等键、discover schema 和同 handler 挂载。
2. 修改 `application/system/machine_identity.py`、`machine_operations.py`、`web/api/machine_operations.py`、`product_structure.py` 、`web/deps.py` 和 `cli/web.py`；为两个来源路由命名并提取明确 DTO schema，结构服务必须在应用工厂注册机器别名前注入，不能启动后追加路由。
3. 先通过真实 `cli.web.serve` 生产启动路径检查别名注册与唯一界面路由，再用合成 runtime 走机器 HTTP：复用/新增、同 key 重放、改 body 冲突、过期 revision、维护、库存/渠道占用保护，以及原 UI API 读回。
4. 定向测试 `test_product_sizes_web_composition.py`、`test_product_sizes_machine_access.py`、`test_machine*.py`、`test_size_grid_machine_access.py`、`test_product_size_variants.py`、`test_size_matrix_acceptance.py` 和 `test_channel_size_expansion_flow.py`；每次显式临时数据/凭证根，不复制生产数据。
5. Codex 审查补丁与边界后合入；Linux 构建与受影响测试、保留现有部署门禁。无需数据库迁移。真实浏览器工具若不可用则明确记录，不能把 API 读回描述为浏览器验证。
6. Admin 独立签发最小新 scope 凭证（不更改旧凭证），部署后验证 discover；先对一款已授权商品核对尺码与库存，再推进其余商品。签发密文不打印、不写仓库。

不开放通用结构 create、旧 size-variants、独立 archive-variant、任意商品资料/图片编辑或直接渠道 API。任何新增范围另行明确。

## 验收与部署结果（2026-10-07）

已部署 Linux 源码 `bf1a16b68e3c001d9ec6e01b7f57fb2e860e3b7b`（release `product-sizes-bf1a16b`），schema 23 不变。

- 本地接口测试 42 项通过；库存下限兼容的测试修复 6 项通过；生产启动路径与 CLI/机器回归 70 项通过。Linux 最终屏障 **301 passed, 1 skipped**，退出码 0；6 个安装运行文件与源码逐字一致。
- 唯一 skip 是合成 Caddy 测试所需固定 8081 端口已被生产服务占用；未中断服务来抢占端口。代理配置本次未改，沿用已有验收，实际 SSH 隧道上的机器请求另行验证成功。
- 首次线上能力发现暴露生产结构路由后挂载问题，已用 `cli.web.serve` 真实 Runtime 回归复现并修复。最终新凭证 discover 恰好返回批准的两个操作，且 POST schema 为严格 DTO。此前阶段未使用缺失的接口修改正式 SKU。
- 未修改界面模板/JS，浏览器控制工具本轮超时；未声称新的真实浏览器验收通过。沿用未变更界面证据，新增测试验证机器写后原界面 API 读回、同 handler 与唯一路由。
- 13 维部署门禁通过，Admin 显式 enable-writes 后复核为 `write_enabled`，既有操作账号可写，系统 4 项检查 0 错误/警告，未认证站点仍 401。
- 独立 Editor 凭证仅签发本合同两个 scope，有效期 7 天，旧凭证未扩权；密文仅在私有凭证目录，远端临时导出文件已删除，未进入仓库或工具输出。
- 以用户已确认的九款商品完成业务验收：先一款再八款，最终 36 个活动 SKU（复用 2、新增 34、归档旧记录 7）；对应颜色、详情图及 READY 主图覆盖一致。通过独立库存接口按已授权事实录入每 SKU 30 件。本轮没有提交这些商品的渠道发布，尺码表/渠道属性须按新 Revision 重新核对。

服务器验收 bundle：`/var/lib/commerce-ops-evidence/product-sizes-bf1a16b/`；最终运行检查：`/var/lib/commerce-ops-evidence/product-sizes-final-bf1a16b.json`。程序回滚备份保留在 `/var/lib/commerce-ops-evidence/product-sizes-rollback-9ef2280/`，回滚也须复验对应写门禁，不靠服务重启开放写入。候选 release 与临时源码已清理，磁盘剩余约 1.8 GiB；该数值仅为本次时点。
