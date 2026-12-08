# 财务本地成本重算

管理员可通过 `FinanceService.refresh_local_costs(context, period, idempotency_key, account_key=None)` 对已保存的完整月份重新计算成本。该操作沿用 `finance.sync` 写门禁、持久任务 claim、幂等键和审计；幂等键位于独立的 `local-cost:` 命名空间。

重算只读取本地保存的订单、已确认且同账号的外部刊登 SKU 映射和生效时间不晚于订单时间的采购成本记录，不访问渠道或现金来源，不写库存、价格或订单事实。每月生成新的不可变快照并以原始 `fetched_at` 保留账期来源时间；旧快照保留。缺失或不完整月份会拒绝执行。
