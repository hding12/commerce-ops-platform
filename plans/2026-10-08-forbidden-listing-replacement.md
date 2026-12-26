# 停用链接受控替换实施方案

用户于 2026-10-08 批准：删除本次错误类目导致停用的渠道链接，保留平台历史；确认删除并处理旧占用后，以已审核的新类目草稿重新发布，沿用商品、SKU、图片、价格和每 SKU 发布数量。

## 边界

采用 Admin CLI → Application → SQLite Job → Worker → Mercado Adapter。首版仅支持 Mercado、每 SKU 独立链接、同商品同账号同 SKU 成员的替代。界面/机器普通发布已有权限不扩张；不新增通用平台请求透传。维持现有维护门禁、单 Worker、锁、审计、幂等及 UNKNOWN 状态机。

相较直接复制发布，此方案避免旧渠道占用重复累计；相较直接改库释放，只在外部删除有确切证据后释放。新版链接用 `supersedes_listing_key` 指向旧记录，旧外部 ID 不覆盖，Product/SKU/实物库存不变。

## 执行与恢复

1. 只读预览核对目标草稿与旧链接组、原发布成功记录、占用来源及数量；返回指纹。存在其它未决写、UNKNOWN、其它有效链接或不能归属的占用时拒绝。
2. 显式确认携带预览指纹及原因，经权限和维护门禁后建立持久替代关系、冻结删除 Submission 与 Job。身份确定性生成，重放不创建第二份删除。
3. 删除使用专用 payload schema `mercado.forbidden-delete.v1`，请求体仅 `{"deleted":"true"}`，复用 UPDATE operation。Adapter 执行前实时确认准确 item 为 under_review/forbidden；已经 deleted 可零写核验。通用 update 不接受 deleted。
4. 每条最多一次 PUT，随后 GET 核验准确 item 的 deleted 标记。超时、无法核验、错误 ID、404 不当作已删除；保留旧占用，进入 UNKNOWN 或待人工核对。显式只读对账确认 deleted 后可终结，不自动再 PUT。
5. 删除成功、旧链接 external_deleted、对应 confirmed 占用释放在同一事务内提交。新增明确的删除释放语义，只适用于该专用 Submission；校验来自持久原发布记录，不能由调用者任意指定减量。重复终结不二次释放；失败或不确定不释放。
6. 旧链接删除确认前禁止确认替代计划，并在 Worker 发送前再检查。全部就绪后使用既有发布/描述流程；新发布成功正常增加占用，最终回到用户原定的渠道数量。部分失败保留已成功的结果，按真实状态继续，禁止整批盲重发。

## 实施与验收

- 渠道 Adapter 与平台 Bridge：独立 worktree；专用删除/只读核对，fake 覆盖错误 ID、状态、payload、超时和读回失败。
- Application/SQLite/Worker：独立 worktree；预览确认、替代引用、删除终结与原子占用释放；覆盖权限/维护、指纹漂移、来源绑定、并发、UNKNOWN、崩溃恢复、重复终结与事务回滚。
- CLI 与集成：OS 真实用户授权的 Admin 上下文；只调用 Application，默认预览、显式 apply；输入不接受自报 actor 或任意 HTTP body。
- 主代理审查补丁并集中执行相关回归；远端 Linux 构建验证后按现有部署门禁上线。不改写入门禁语义，不引入新机器 scope。
- 生产验收逐 SKU 核对：旧链接删除与历史可查，新链接正确类目/图片/价格/数量/描述；实物库存与渠道占用等于原批准数量，UNKNOWN 为零。新链接审核状态另行如实报告。

## 界面与机器能力对照

普通界面、机器渠道发布/查询不变。本次替换仅 Admin 运维 CLI；它使用相同 Application 门禁与 Job/Worker，不作为普通发布绕过入口。未来开放界面或机机替换，需要显式权限、入口对照与交互验收。

## 本次批准清单的强制限制

自动审批要求不把十条链接授权扩大为任意停用商品删除。Application prepare 与渠道删除 Adapter 均默认禁止；仅运维在受控配置中临时注入 `CHANNEL_FORBIDDEN_DELETE_TARGETS` 明确的账号/外部 ID 对，最多十条，无通配符。Web adapter 不接收该配置；只有受控 Admin CLI 与 Worker 使用。真账号和 ID 不写入源码或文档。执行完后移除临时配置并重启 Worker，恢复默认关闭。与此清单不匹配的任何请求均拒绝。

## 直管库存与刊登监测补充

渠道直管库存的旧刊登不产生本地占用。仅对单 SKU、同版本、同成员、不同类目且新旧均直管的计划允许零释放替换。预览、提交、发送和终结检查原发布成功记录与本地占用冲突。沿用精确批准清单、外部禁售核验、删除回读、审计和 UNKNOWN 保护。自动监测不会触发替换。

后台空闲时与市场采样串行轮转，每轮最多一个刊登，间隔至少 64 秒，每次复用详情读取及审核查询。前三天和异常目标间隔 1 小时，其他目标 8 小时，按最久未更新优先，积压时延后。失败单条冷却 30 分钟，明确限流暂停采样 30 分钟。持久化复用最近成功快照，超期标历史，审核接口 not_found 不代表违规或通过。渠道总览和账号详情用本地快照展示，告警随下次成功观测更新。参考 [ML 审核说明](https://developers.mercadolibre.cl/es_ar/inmobiliaria-gestiona-preguntas-y-contactos/gestionar-moderaciones)，核对日期 2026-12-26。
