# 卖家包装尺寸 hidden 限定修复上线

2026-11-28，用户明确启动部署。代码 cead46865820aa9cebfe308b8923bbb58df32a59，回滚包9ffd9904完整保留。

- 4个失败反例先复现；修复后ML适配器168项测试通过。仅使用fake HTTP与临时数据根。
- 官方build-release构建React完整候选；实包比对仅mercado_ops/adapters/v2/rules.py变化。依赖/前端一致，保留29个历史前端资源。
- 当前system doctor、原证据绑定验证、deploy dry-run通过。13维报告 seller-package-hidden-cead4686，哈希6c5594ca48aecc59ee1e99608b54f629b60fece2a1b6710fff531d6f3373041a。无迁移，不执行全量业务备份/恢复。
- 原deploy update成功，原system enable-writes成功；重启后write_enabled，status4项零错误零警告，deploy doctor10项通过，HTTP healthz成功、Web零重启循环。
- 公网HTTPS只读查询MLC412499：SELLER_PACKAGE_WIDTH/LENGTH/HEIGHT/WEIGHT的read_only均false；PACKAGE四项及两个DATA_SOURCE均true。未创建/修改/确认发布计划，未执行渠道写。
- 首次公网检查在启动窗口返回502；HTTP就绪后复验通过，不把首次失败隐藏为成功。
- 发布前数据盘仅590MB可用；确认不在运行后仅清理38fc69e4与866d6b62两份11月旧代码产物，保留当前/近期回滚包及全部业务备份，释放约1GB。磁盘仍偏紧。

服务器证据：/var/tmp/seller-package-release-20261128/；正式bundle：/var/lib/commerce-ops-release-evidence/cead4686/react。当前补丁允许输入，不替代真实发布校验；用户仍须以自己的计划执行校验和确认。
