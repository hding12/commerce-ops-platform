# Paris 批量发布恢复的 Admin CLI 补充入口

状态：实现草案，待 Codex 验收。适用范围仅为既有 Paris 批量发布恢复服务的 CLI 调用身份。

## 边界

恢复服务继续复用原发布计划、来源 submission 指纹、库存保护、幂等和事务审计。现有 Web 身份与权限保持原样。新增 CLI 调用只接受由 `SystemOperatorAuthorization` 建立的系统管理员上下文，并要求 `Source.CLI`、Admin capability、非 machine actor；不新增机器路由或 scope，不改变存储 schema。

来源 SEND 结果存在 UNKNOWN 或其它歧义时，确认必须同时提交人工核查未找到、接受重复发布风险、理由和预览返回的来源指纹。系统查询无结果不能代替人工核查。缺少任一确认项或来源指纹漂移时拒绝确认。此实现不代表已核查任何真实发布结果，也不授权实际恢复。

## 官方依据

使用 2026-12-06 已查阅的 Paris 官方 OpenAPI 文档（内部任务副本 `/private/tmp/paris-openapi.json`，不随本方案发布）：`POST /v2/products` 是分步创建流程；官方响应合同没有说明 400 响应保证无副作用。因此响应失败或查询暂未发现对象都不能证明创建未发生，必须保留 UNKNOWN 和对账保护。官方合同未声明查询完整性及可安全重发条件。
