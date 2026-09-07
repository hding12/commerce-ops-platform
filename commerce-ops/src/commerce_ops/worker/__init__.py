"""``commerce_ops.worker`` —— 单 Worker 执行入口包（S6-04B）。

本包只承载**进程内执行引擎**，供独立 Worker 进程（后台 daemon / CLI 启动器）组合
运行；Web / FastAPI **不导入本包**（Browser/CLI 经 Application Service 创建持久化
Job，不直接等待平台 IO，见 ``application.channel.services``）。

- ``worker.channel.ChannelWorker``：渠道 Job 执行循环（publish/update/reconcile）、
  发送前安全门禁、崩溃恢复（对未确认发送 fail-safe 为 UNKNOWN）。
- 只经 Port 依赖（``ChannelStore`` Repository Port / ``ChannelAdapter`` Port /
  ``InventoryAvailabilityPort`` / 维护只读门禁），占用写全部以不可变批次
  （``build_occupancy_effects`` → ``SkuOccupancyEffect``）作为
  ``ChannelStore.finalize_execution`` 的原子参数同事务提交；Worker 在 finalize
  之前不产生任何占用写副作用。不直接操作 Repository、不导入渠道具体 SDK、不做
  任何本地文件 IO。
"""

from __future__ import annotations

from .channel import (
    ChannelWorker,
    ExecutionDecision,
    SendBlockReason,
    SendGateBlock,
    SendGateScope,
    build_attempt_exchange,
    build_occupancy_effects,
    classify_execution_failure,
    evaluate_send_gate,
)

__all__ = [
    "ChannelWorker",
    "ExecutionDecision",
    "SendGateBlock",
    "SendGateScope",
    "SendBlockReason",
    "build_attempt_exchange",
    "build_occupancy_effects",
    "classify_execution_failure",
    "evaluate_send_gate",
]
