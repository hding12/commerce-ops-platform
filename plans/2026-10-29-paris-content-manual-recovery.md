# Paris 旧 Public UNKNOWN 的一次人工恢复

状态：受控实施合同；不扩大机器 scope，不改变旧计划原始状态。

## 范围与风险

本流程仅适用于一个既有 Paris 内容计划：原始传输为 Public、唯一行状态为 `UNKNOWN`、原计划和行身份完整、共享锁仍由该计划/行持有且锁状态为 `UNKNOWN`。恢复只能从原计划冻结的 changes 派生目标字段，不接受任意 changes。读取最新 BFF 完整上下文，保留身份、非目标属性、价格、媒体、状态与发布设置；仍使用现有 BFF PATCH，写后按既有 Public+BFF 双视图规则验证。

HTTP 错误、超时或断线不能证明原 Public PATCH 无副作用。用户明确承担旧请求可能迟到并覆盖新内容的风险，才允许一次 BFF 人工恢复。官方 Cencosud OpenAPI 1.0.11（2026-10-29）未说明 BFF 幂等、条件更新或 504 无副作用保证；本流程不声称平台提供这些保证，也不放宽媒体 metadata 差异或 `UNKNOWN` 对账判定。

## 状态与门禁

- Admin CLI 经 `SystemOperatorAuthorization` 和现有 Application 写门禁。此入口不新增 route、machine scope 或自动 fallback。
- `preview` 只接受 legacy Public UNKNOWN 计划、当前版本和 reason；验证账号、本地 listing/variant binding、成功发布来源、原共享 UNKNOWN lock。预览固定 15 分钟、恢复 ID、原 changes 指纹、最新 Public/schema/BFF 指纹和完整目标文档。
- `confirm` 必须显式 `--accept-unknown-risk`，提供新幂等键、expected version 和审计 reason。发送前重新读取账号、发布来源、绑定、Public/schema/BFF 指纹并比较冻结文档；漂移转为 `STALE`，零 PATCH。
- SQLite 事务把唯一恢复从 `PREVIEW` CAS 到 `SENDING` 并写审计，然后最多调用一次 BFF PATCH。发送前进程中断或 PATCH 结果未知都不重发。相同确认幂等请求返回保存结果；参数不同的同键请求冲突。
- 恢复结果独立记录；旧 Public 行继续是 `UNKNOWN`，旧锁不释放。旧计划普通 reconcile 遇到恢复记录时跳过原行，避免把恢复结果误归因于旧请求。恢复 reconcile 只 GET/核对，不 PATCH，且要求原账号、发布来源和变体绑定仍一致。
- 每计划最多建立一个恢复 envelope；不提供清理、重置或再次恢复入口。对账仍未知时保持原锁。
- `get`/CLI 输出仅暴露安全状态摘要、字段 diff、指纹和错误码，不返回冻结完整文档。

## Admin CLI

在已获授权的 `commerce-ops` OS 主身份下运行 `python -m commerce_ops.cli.paris_content_recovery`。先 `preview --account-key <key> --plan-id <id> --expected-version <n> --reason <reason> --idempotency-key <key>`；确认必须显式追加 `confirm` 的 `--accept-unknown-risk`，并使用新的幂等键。`reconcile` 仅检查恢复结果。真实部署与操作由管理员按其生产运行规程执行，不在开发测试中读取生产数据或发送渠道请求。

## 依据与未决项

- 官方依据：[Cencosud OpenAPI 1.0.11](https://back-dev-portal.ecomm.cencosud.cl/documentations)，2026-10-29 阅读。Public 与 BFF 幂等、条件写和超时副作用保证未有官方说明。
- 本地实现约束：已存在的 Paris 内容 Application、BFF Adapter、双视图 verifier 与持久 UNKNOWN lock；它们说明当前系统行为，不构成平台保证。
- 剩余风险：旧 Public 请求可能稍后生效；BFF PATCH 与本地记录无法跨系统原子提交；人工确认后的超时/中断仍只能 UNKNOWN 只读对账。
