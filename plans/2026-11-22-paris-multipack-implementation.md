# Paris同款包装实施计划

用户已批准设计、实施、部署及本次真实刊登。基线3be2997e，独立工作树codex/paris-multipack-20261122。沿用现有Python模块化单体、SQLite、React；不新增依赖或迁移。

1. Application：services.py开放Paris同款包装价格与草稿，继续禁止fixed_bundle；新增paris_packaging.py验证冻结payload标题、描述、卖家SKU、包价、包数、PPUM件数一致。先增失败测试，再实施。
2. Composer：审查paris_payload.py已有seller SKU及包装父身份；用真实composer合成测试证明远端数量10、包装身份独立、媒体来自所选包装、原图不变。
3. 集成：补充test_channel_services.py的Paris包装创建、价格隔离与版本拒绝测试；复用库存占用、分配、销售扣减的现有框架添加Paris代表用例，证明Paris自动扣库仍被拒绝且账面不变，以及UNKNOWN占用保护（按用户最新选择，Paris成交人工处理）。
4. Web/API：核验既有包装UI及机器传参；不新增页面。若存在渠道硬限制才局部调整并真实浏览器验收。
5. 串行验收：显式临时COMMERCE_OPS_DATA_ROOT/SECRETS_ROOT运行相关Python、适配器和必要前端测试及安全扫描。检查补丁边界、兼容性与幂等，无生产数据fixture。
6. 发布：先完成兼容备份与隔离恢复、13维验收，按原管理员enable-writes恢复写入；验证账号/机器能力不变。使用真实类目schema和用户确认包装准备首条，创建/媒体/包价/包数/基础占用核对通过后继续余下刊登。UNKNOWN只读对账，审批风险不扩大。
