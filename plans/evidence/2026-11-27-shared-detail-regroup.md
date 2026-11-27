# 共享详情图改色保留验收

用户要求在A1/A2/A3任一方案中提供可用能力。采用A3，不新增永久图片分组身份，不扩张Token权限。实现提交`9ffd9904`；隔离工作树`/private/tmp/mercado-ops-worktrees/shared-detail-regroup-20261127`。

## 实际行为

- 修改已有dimensions时携带当前有效详情图引用和顺序，目标无共享图集则保留为变体独立引用；不复制图片文件。
- 原共享组及其它变体保持原样。目标共享列表或同色活动变体图片不同则拒绝`shared_media_target_conflict`。
- 任何版本原组/目标组共享Hero绑定仍拒绝`shared_media_regroup_required`，不改历史主图或店铺图片。
- 唯一运行代码差异是`variant_dimensions.py`，原CAS、幂等、锁内重校验、审计、写门禁、SKU、序列化与scope不变。

## 验证

显式临时`COMMERCE_OPS_DATA_ROOT`、`COMMERCE_OPS_SECRETS_ROOT`、`UV_CACHE_DIR`，全部合成商品及媒体引用；未读取真实媒体或凭证正文。

命令：`uv run --project commerce-ops pytest -q commerce-ops/tests/test_product_variant_dimensions.py commerce-ops/tests/test_product_fact_mutations_regressions.py commerce-ops/tests/test_product_fact_mutations_machine.py`。

先新增3项反例，旧实现3项失败；修复后扩展至35项全部通过。覆盖唯一/多成员原组、目标共享/独立不同图拒绝、相同图保留、旧Revision不变、共享Hero锁内竞争、媒体/SKU/名称越界、机器HTTP、维护只读及幂等。日志`/private/tmp/shared-regroup-release/artifacts/tests.log`，旧失败`red-tests.log`。

官方构建器完成候选，实包对比当前691644f3仅一个Python文件不同；依赖和前端一致，保留29项旧哈希资源。原deploy dry-run通过；当前system doctor 7项0错误0警告，schema55、pending、完整性及外键通过。13维报告`shared-detail-regroup-9ffd9904`，SHA256 `d8fc94195e8174caa8e1d9ae67a6285713fdd27fd26ba92328ec8f1e8e56e5e3`。未改维度复核当前691644f3真实证据与代码差异，不声称重跑无关测试。

回滚保留691644f3，使用相同既有媒体结构，无schema/启动数据改写或业务数据恢复。未执行用户之前失败的9个变体修改；线上可用性以发布后验收补记为准。

## 发布后核验

已上线`9ffd9904a4a97b384e7d122a693d2dbdb1f5d32f`；切换152秒。healthz正常，启动后write_enabled，system status 4项0错误0警告，deploy doctor10项通过，广告/销售任务恢复。公网HTTPS使用现有product.token查询capabilities成功且包含`products.variant_dimensions_update`；未签发新Token、未执行正式商品修改。发布日志服务器`/var/tmp/shared-regroup-release-20261127/switch.log`，原13维bundle `/var/lib/commerce-ops-release-evidence/9ffd9904/react`。文档补记不改变线上代码提交。
