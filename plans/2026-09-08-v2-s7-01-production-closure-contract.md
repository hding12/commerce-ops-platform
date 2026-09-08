# Commerce Ops Platform V2 Stage 7 生产闭环补充合同

## 1. 目的与边界

本文收口 S7-01 生产 bootstrap 仍缺失的凭证解析、渠道 Adapter 装配与渠道图片准备边界。它补充而不替代：

- `plans/2026-09-02-commerce-ops-platform-v2-design.md`
- `plans/2026-09-08-v2-s7-01-deployment-runtime-contract.md`

本波只使用临时数据根、假凭证和 fake transport 验证；不读取正式 secrets/state，不调用真实渠道，不执行 S7-04 正式迁移，不执行 S7-05 `enable-writes`。

## 2. 凭证存储合同

### 2.1 引用与路径

- SQLite、Profile 与 Channel Account 只保存不透明 `credential_ref`。
- `credential_ref` 必须匹配 `[A-Za-z0-9][A-Za-z0-9._-]{0,127}`，禁止 `/`、`\\`、空白、控制字符、`.` 与 `..`。
- 唯一映射路径为 `<COMMERCE_OPS_SECRETS_ROOT>/credentials/<credential_ref>.json`；调用方不能提交相对或绝对路径。
- `credentials/` 必须是当前用户拥有的真实目录、权限不宽于 `0700`；凭证必须是当前用户拥有的普通文件、权限不宽于 `0600`。目录、文件或解析链中任一符号链接均 fail-closed。
- 单文件最大 64 KiB；只接受 UTF-8 JSON object，拒绝重复键、未知顶层键、空值、控制字符和类型漂移。

### 2.2 文件公共外壳

```json
{
  "schema_version": 1,
  "kind": "ai_api_key | mercado_libre_oauth | paris_api",
  "secret": {}
}
```

各 kind 的 `secret` 字段集合严格固定：

- `ai_api_key`：`api_key`。
- `mercado_libre_oauth`：`access_token`，可选 `refresh_token`、`expires_at`、`client_id`、`client_secret`。首个生产 Resolver 只返回未明确过期的 `access_token`；它不自行刷新。OAuth 刷新接入须由后续独立合同补齐原子轮换和不确定失败语义，不能静默放进 TokenProvider。
- `paris_api`：`public_api_key`，可选 `pim_bff_api_key`。`base_url`、`seller_id`、site/country 等非敏感配置保存在 Channel Account 的 `config_profile`，不写入凭证文件。

### 2.3 读取、写入与公开错误

- AI Resolver、Mercado `TokenProvider` 和 Paris 凭证 Resolver 共享同一个只读文件 Store，但按 kind 返回窄 DTO；kind 不匹配、过期、缺失、权限过宽、格式损坏均抛稳定配置错误。
- 所有异常、`repr`、日志、审计和 Web 响应不得包含 ref、解析路径、secret 值或文件正文。
- Admin CLI 是唯一写入口；只从 stdin 读取完整 JSON secret，不接受命令行 secret 参数，不回显正文。
- 写入/轮换使用同目录 `0600` 临时文件、flush+fsync、原子 replace、目录 fsync；校验成功后才替换。失败保留旧文件且不得产生可读临时残留。
- `inspect` 只输出 ref 的脱敏指纹、kind、schema、存在性、权限状态和更新时间，不读取后输出 secret 字段。
- Web 进程不构造渠道凭证 Resolver；Worker 与 Admin CLI 才能构造。AI Provider 仅在执行模型请求的服务进程内按 ref 瞬时解析。

## 3. Paris 客户端生产注入

- V2 组合不得调用旧 `runtime.env`，不得使用 store 名反查 `.env`，不得沿用源码内常量形式的 API key。
- `PublicApiClient` 与 `PimBffClient` 增加显式注入配置的生产构造路径；旧 CLI 的既有构造路径暂保留但不被 V2 import graph 使用。
- secret 只用于请求 header；client 的异常、结果、日志与 raw capture 不得保存认证 header。
- `PimBffClient` 只有在账号配置声明该能力且凭证含 `pim_bff_api_key` 时装配；否则 `ParisSession.bff=None`，由既有 Adapter 返回明确能力缺失。

## 4. 渠道图片与最终 payload 阻塞

### 4.1 已确认缺口

`ListingPlan.hero_version_refs` 指向本地不可变媒体版本，但 Mercado Libre 发布需要已上传图片的 `source/id`，Paris 发布也需要渠道可接受的媒体引用。现有 Adapter 没有从本地 Blob 上传并持久化外部媒体引用的生产步骤。因此当前不能诚实构造“最终可发送 payload”。

禁止以下伪实现：

- 把本地文件路径写进渠道 payload；
- 临时开放无认证媒体 URL；
- 在 Worker 发送商品时临时读取最新媒体并重编译冻结 payload；
- 把测试 fixture composer 或假 picture id 放入生产组合；
- 忽略图片并声称渠道生产组合可用。

### 4.2 后续最小闭环

新增 `ChannelMediaPreparation`，粒度为 `(channel_account_key, content_sha256)`：

1. 草稿选择主图版本后，Publisher 显式发起“准备渠道图片”。
2. Worker 读取冻结的本地 Blob 哈希，执行渠道图片上传；每个上传均记录 Job/Attempt/不确定结果，禁止盲目重发。
3. 成功后保存不可变 `external_media_ref`；相同账号、渠道、内容哈希可复用。
4. 计划 Preflight 要求所有选中图片均有成功且哈希匹配的外部引用；缺失、失败、UNKNOWN 均阻止确认。
5. `PlanPayloadComposer` 只能消费计划快照和已成功的外部媒体引用，生成最终渠道 payload；确认后仍按现有合同冻结 payload 与哈希。

该步骤需要独立领域/SQLite/Worker/UI 合同和迁移，不在凭证实现任务中偷渡。合同冻结前 `channel` 生产组继续 fail-closed，不得从 bootstrap 阻塞表移除。

## 5. 实施拆分与依赖

可立即并行：

- C1：安全 Credential File Store、三类只读 Resolver 与定向测试。
- C2：Admin `credential put/rotate/inspect` CLI 叶模块与原子写测试；依赖 C1 公共接口。
- C3：Paris client 显式注入构造路径与 header 脱敏测试。
- C4：Mercado/AI Resolver 接口适配与 fake transport 测试；依赖 C1。

必须串行等待媒体合同：

- C5：Channel Media Preparation 领域、SQLite、Worker 与页面交互。
- C6：Mercado/Paris 确定性 payload composer。
- C7：真实 Adapter registry、Channel production composition 与 bootstrap 解阻。

Intake production composition 与上述渠道图片链不共享写集，可另行盘点并行实施；它可以复用 C1 的 AI CredentialResolver，但在 C1 合并前只能使用明确注入的 fake resolver 测试。

## 6. 验收门禁

- 凭证：路径穿越、符号链接、权限过宽、重复键、未知字段、kind 错配、过期 token、原子替换失败、异常脱敏均有代表性正反例。
- Paris：V2 注入路径不读取旧 `.env`；fake transport 验证正确 header 到达传输层且任何公开结果不含 secret。
- 渠道：在 Channel Media Preparation、composer 和两家真实 Adapter fake transport 集成全部完成前，production bootstrap 必须继续报告 `channel` blocked。
- Stage 7 最终门禁前运行一次平台全量、Mercado/Paris Adapter 回归、安全测试与真实浏览器主链路；此前子任务只跑风险相关定向测试。

