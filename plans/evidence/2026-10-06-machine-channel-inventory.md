# 渠道与库存机器入口：候选版本验收

日期：2026-10-06。代码候选 `30efc9dd9834dc801ed3651dc09be5cd9ffc9831`，基线 `4ce430c83965353f467bb71e67c59c59c411e445`。已完成代码审查、隔离验证与用户批准后的生产部署。Linux 运行源码为该候选提交，schema 22，写入已恢复。

## 交付范围

- 固定白名单机器操作复用界面 Application 服务；凭证 scope 与角色权限取交集，旧凭证不扩权。AI 辅助结果仍须核对，不能绕过发布校验。
- 界面和机器库存入口共同要求余额版本；事务内拒绝旧请求，拒绝扣减/盘点后低于所有渠道已确认与 UNKNOWN 安全占用之和。成功请求重放返回原结果，不能重复扣库存。
- 渠道建稿、改稿、克隆和售价保存的幂等凭据与业务写入原子提交。schema 22 新增 `channel_command_idempotency` 及两个禁止更新/删除的触发器，不转换现有商品或库存记录。
- CLI 仅连接本地隧道，无自动重试；未知写入结果保留原幂等键供核对。

## 验证与限制

- 本地集成：2319 passed、6 failed、2 skipped；6 个失败均在未修改主线复现，属于旧 V1 商品迁移目标 schema 白名单过时。本轮不扩大范围修复。
- Linux 独立源码构建成功；明确排除上述 6 个基线失败后，2319 passed、2 skipped、6 deselected，退出码 0，179.10 秒。两项跳过分别为同进程已导入模块检查、机器代理端口 8081 已占用；不声称本轮重新通过 Caddy 独立验收，部署后须检查实际隧道。
- 安全扫描 49 项通过。Linux 安装包的 16 个变更运行文件逐字节匹配候选源码。
- 真实浏览器、临时 SQLite 数据：双标签陈旧版本拒绝；总库存 6、占用 5 时盘点为 4 拒绝，盘点为 5 成功且刷新持久化；中文预览/错误信息已验证。
- 本轮未执行生产发布或修改生产库存。测试只使用显式临时数据根、假凭证和合成业务数据；未将真实凭证、原图、生产业务记录写入交付物。
- 内部 `commit_reclassify` 不属于本轮暴露入口；未来开放前须另加相同占用保护。

原始证据：本机 `/private/tmp/machine-channel-acceptance/`（`browser.json`、`tests.log`、`baseline-migration-full.log`、`security-tests.log`）；Linux 临时目录 `/tmp/machine-channel-30efc9d-evidence/`（`tests.json`、`tests.log`、`artifact-verification.json`、完整含基线失败日志）。命令、退出码及明确排除项保存在 tests.json。

## 上线授权与执行方案

自动审批曾要求明确授权 schema 21→22 生产持久化变更；用户随后回复“允许”。以下步骤据此执行。

1. 进入维护状态、停止 Web/Worker，备份一致的数据库、当前 release 和配置，记录恢复点；核对磁盘空间后执行 schema 21→22。
2. 检查数据库完整性、既有表内容摘要不变，部署已验证 Linux 包，验证真实机器隧道、账号权限与写入门禁；通过后恢复原有写入状态，并按批准 scope 签发机器凭证。
3. 若在新增业务写入前失败，成套恢复旧数据库与旧 release/配置；若已产生新业务写入，停止写入后单独制定恢复方案，不直接覆盖数据库。
4. 上线后再进行首件真实商品流程；实际库存等缺失事实由用户提供，涉及尺码表的商品先跳过并列明。

## 生产结果

- 回退包先行完成；schema 21→22 成功，49 张既有业务表摘要不变，新幂等表为空，完整性与外键检查通过。
- release `machine-channel-30efc9d`；运行绑定的 13 维验收通过，Admin 执行 `system enable-writes`，服务重启后仍为 `write_enabled`。mingyue/dzk 均 `can_write=true`；状态检查 4 项、0 错误、0 警告。重启后的首次立即探测早于监听就绪而连接拒绝，随后服务 active 且完整检查通过，无重复写入授权。
- 真实 Caddy 8081 仅监听回环：无凭证 401，公网机器路径 404，直接 API 机器请求 401，非白名单路径 404，未授予分类管理 scope 返回 403；商品/库存读取均 200。新凭证可发现 30 项操作，业务写入测试为 0。
- 新机器凭证为 Publisher，仅授予已批准的 9 个 channel/inventory scopes，有效期 7 天。本机既定私有目录新增 `channel-ops` 和受限 token 文件；旧分类凭证不变。
- 原始证据与回退包分别位于服务器 `/var/lib/commerce-ops-evidence/machine-channel-30efc9d`、`machine-channel-30efc9d-rollback`；最终状态 `machine-channel-final-30efc9d.json`。
- 本轮尚未发布真实商品、改变库存数量或调用真实 AI；首件真实流程仍需确认实际库存等事实。
