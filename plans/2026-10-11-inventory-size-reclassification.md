# 尺码库存重分类

用户批准：先按已确认实物数量盘点更正未分尺码记录，差额单独审计，再按同款式、同颜色的明确尺码组成原子转移，验收后归档旧记录。不得用出库、收货伪装重分类，不改渠道数量。

## 原子边界

- Application `InventoryCommandService.reclassify_batch` 接收同一来源、不同目标的有序转移组。每腿要求源与目标余额版本，仓库同一事务检查占用下限并写成对流水；任一失败整组回滚。
- 每腿幂等键从批次键及零基序号派生。完整组及顺序参与持久指纹；整组成功可重放，部分已存在、重排或拆组均拒绝。
- 兼容既有单对调用和历史指纹，不修改旧凭证与机器 scope。

## 管理员操作入口

`scripts/temporary/inventory_reclassify.py` 使用现有 Application 服务。预览保存私有清单，确认时持有运行锁核对商品版本、活动款式/颜色/尺码映射和相同单件成本，再提交一组转移。写入以正式数据库所属服务用户运行。

```sh
python scripts/temporary/inventory_reclassify.py preview \
  --product-key example-product --expected-revision REVISION \
  --source-sku EXAMPLE-UNSIZED --targets-json /private/path/targets.json \
  --reason '用户确认后的尺码重分类' --idempotency-key example-reclass-v1 \
  --manifest-out /private/path/manifest.json
python scripts/temporary/inventory_reclassify.py apply \
  --manifest /private/path/manifest.json --confirm-fingerprint FINGERPRINT
```

合成输入：`{"targets":[{"destination_sku":"EXAMPLE-M","quantity":100},{"destination_sku":"EXAMPLE-L","quantity":100}]}`。文件须为私有常规文件；目标 SKU 已存在并已开户，单件成本与来源一致。预览不改库存。真实盘点更正、结构追加、素材绑定和最终归档继续通过各自现有原子能力完成。

跨颜色与跨商品不承诺整体原子性；每组完成后回读余额和永久流水，保留成功结果。断线先查流水与状态，不换新幂等键盲目重发。旧 SKU 仅在零库存且无占用时归档。

## 验证

定向测试覆盖双边 CAS、确认及 UNKNOWN 占用下限、后腿失败回滚、完整组重放、拆组/乱序/部分已有拒绝、旧指纹兼容和角色/商品归属。管理员入口使用真实 Application、SQLite 迁移及 SKU Registry 合成测试，验证无尺码来源 400 件转四码各 100 件，重放后余额与流水数不变。测试不使用正式数据。
