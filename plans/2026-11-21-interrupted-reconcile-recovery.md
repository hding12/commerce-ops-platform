# 中断只读对账恢复（2026-11-21 用户批准）

用户批准补齐并显式执行一次中断后的只读对账。本补充仅扩展原 needs_review 终态中的 Worker 中断恢复情形：固定中断标记、最新 SEND UNKNOWN、没有后续完成的 RECONCILE attempt，且最新持久任务为 RECONCILE/UNKNOWN、已启动、结束时间匹配提交当前版本、无活动任务、计划与刊登绑定一致。普通对账完成仍未确认的 needs_review 不开放。

沿现有 channel.sync、账号授权、维护门禁、CAS、机机幂等与审计调用同一 Application。原发送、冻结 payload、旧中断任务永久保留；新建的只能是只读对账任务。领域与 SQLite 同时拒绝非中断状态转换。无匹配、歧义、查询失败仍不构成重发证明，不增加 resubmit 权限、不解除 UNKNOWN 发送保护。核对成功后原调度器重新判断原发布组，不新建替代计划。

此轮不增加 Web 控件，机器已有显式 reconcile 动作复用该入口，公开恢复按钮投影保持保守。测试使用合成 SQLite 和 fake adapter，覆盖中断恢复、幂等、记录缺失、时间不符、普通未决结果、维护门禁和原库存占用不重复。

另以真实 SQLite 合成用例复现：带 RESERVED/UNKNOWN 库存历史的发布遇到查询异常时，旧 Worker 错误进入 FAILED 并提交空占用效果，触发 occupancy_effects_drift 后进程退出。查询失败不能证明原渠道发送失败；现修正为 NEEDS_REVIEW，保留原 UNKNOWN 占用与发送记录，不释放、不重发。
