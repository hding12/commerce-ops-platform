# 渠道图片明确失败重试

本补丁只允许 Publisher/Admin 对 `FAILED` 图片上传显式发起一次新尝试。`UNKNOWN`、`PENDING` 一律拒绝；原始上传记录保持终态不变，新尝试通过 `previous_upload_id` 与追加式 retry intent 永久关联。重试只走现有 uploader port，不进入发布确认/发送链。

GET 媒体准备状态提供 `retry_token`（SHA-256）和 `retryable_failed`。token 绑定当前计划完整公开快照与每个唯一媒体键的最新 attempt 身份、状态和更新时间。POST `action=retry_failed` 要求同一 token、幂等键、Publisher/Admin 能力与生产写门禁；Application 经授权 Query 重新读取计划，SQLite `BEGIN IMMEDIATE` 内再次校验完整计划指纹和媒体 token 后追加 intent/attempt。相同幂等键与请求重放只返回当前 inspect，不再次上传；同键异请求冲突。machine `channel.media_actions` 不开放该 action，也不扩展机器 scope。

Schema migration 47 新增 append-only retry intent 与 attempt 表，不改写 migration 16 的 `channel_media_uploads` 原始记录。已有数据根须由运维在停止服务、备份并确认维护状态后应用当前注册表迁移，再执行完整性与外键检查；本说明不授权生产部署或恢复操作。
