# 渠道可选属性辅助异步任务合同

状态：已批准实施。范围仅为现有渠道可选属性辅助的异步提交、任务查询和持久化结果；旧同步 API 保持兼容。

## 接口

- `POST /api/v1/channel/ai/optional-attributes/tasks` 接受现有可选属性请求字段及必填 `request_key`。成功立即返回 HTTP 202 与 `{data:{task_id,status,created_at,deadline_at,source_revision_id,hero_version_id}}`。
- `GET /api/v1/channel/ai/optional-attributes/tasks/{task_id}?channel_account_key=...` 返回相同任务身份和状态；`succeeded` 附 `result`，其结构与旧同步接口的 `data` 相同；`failed` / `interrupted` 附固定安全 `error:{code,reason?}`。
- 状态为 `pending`、`running`、`succeeded`、`failed`、`interrupted`。start 和查询均重新校验 `READ`、`AI_INVOKE` 及账号授权；只能读取同一 actor 和账号的任务。
- 同步 `POST /ai/optional-attributes` 的路径、输入与响应不变。

## 幂等、绑定与恢复

任务以 `(actor, account_key, request_key)` 唯一。服务端保存 canonical 输入 SHA-256；相同 key 和指纹返回原任务，不同指纹返回冲突。任务绑定账号、商品、Product Revision、渠道/Paris 类目、Hero 版本、证据预览及所选/锁定输入摘要。提交时冻结输入，后台不重新读取浏览器状态。

SQLite 只保存必要绑定、状态、deadline、进程 owner、固定错误码和已校验的 `OptionalAttributeSuggestion.to_public()` 结果；描述原文、完整输入、媒体、模型 raw、凭证和异常正文不落任务表。成功任务仅保存建议，不写 Product、Revision、草稿或渠道状态。

任务在单个进程 owner 下最多 claim 一次。重启不扫描并重派任务。owner 不同或 worker 不再可确认时，任务至多等待有界 `deadline_at`；deadline 过期后 GET 只读投影为 `interrupted`，不修改持久状态，也永不重新执行。相同 request key 的重复 start 对过期任务返回相同投影，不重新调度。用户显式重试须提交新 request key。

创建和开始任务要求系统写入模式启用。后台终态写入前再次检查同一维护门禁；门禁拒绝时不写成功/失败、不重派，任务留待 deadline 后由 GET 显示为 interrupted。GET 始终只读，过期状态不会写入 SQLite。

## 浏览器恢复

浏览器先在 `sessionStorage` 保存 request key、当前表单请求和本地 context fingerprint，再发 start。已有 task ID 时恢复轮询；仅有 request key 时使用相同请求重 POST 取得原 task。只有当前账号、商品、Revision、类目、Hero、证据预览及证据选择仍匹配时才把建议交给既有人工确认/草稿保存流程。

## 验收重点

权限/账号/Revision/证据绑定，幂等不重复调用 AI，并发单次 claim 与终态 CAS，持久结果可恢复，deadline 过期不重发，任务表不保存原始输入，安全错误投影，写门禁覆盖 start 和终态保存，以及旧同步接口回归。
