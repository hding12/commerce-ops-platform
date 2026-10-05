# 渠道属性：文本与绑定主图集成验收

## 范围与依据

用户要求基于 v2-research 最新实验更新系统，并确认将商品资料、已勾选原始描述短证据及对应变体主图发送到既有 OpenRouter，由 `openai/gpt-6-luna` 辅助渠道属性填写。最新 2026-10-05 修正实验撤回“停用主图”的建议：图片需保留已有变体映射；小样本不构成视觉准确率保证。研究 worktree 只读，未复制真实图片或密钥。

源码 `ac22d6a281df3110c1b7d4334ce30fbd9816ba70`；基线 `c5fa84d`。分工提交：profile `6ce64f6`、Web `4c936a0`、Application `79f71d6`，由 Codex 审查后集成。根目录既有未跟踪 research 与两个 uv.lock 保留；未推送 GitHub。

- 新模式 `bound_vision_p2`，prompt `channel_attributes_bound_p2_v1`，保留 `text_p2` 回退。
- 图片只支持官方 Schema 允许的变体 COLOR/PATTERN，已有文字事实优先；品牌/性别/材质不能仅据图生成。
- 复用现有绑定与只读 Loader，不修改 SKU、库存或图片绑定。缺失可用媒体降级文字；身份/Revision 不一致仍拒绝。
- 预览令牌绑定 Hero、映射与媒体身份，变更后重新预览；模型只收到匿名图片引用及批准短证据，不收到整段原始描述或内部 Product/Style ID。
- 只发送仍需视觉辅助的图片并去重；已填/人工锁字段保留，不重复调用无可填字段。既有 150000 bytes 单图压缩路径不变。

## 验证

- 配置/部署资产：140 passed，exit 0。
- Web/API：39 passed，exit 0。
- Application/输入边界：66 passed，exit 0。
- 集成定向：124 passed，exit 0，2 条既有弃用警告；日志 `/private/tmp/bound-image-acceptance/integration-tests.log`。
- Linux Python 3.12 构建及 13 组相关测试：479 passed，exit 0，2 条既有弃用警告，28.27s；安装后的 6 个变更源码文件与源文件字节一致。
- 正反例包括：未知/跨变体/非白名单图片引用、文字不可被图覆盖、空值严格格式、无文本时 PATTERN 图触发、COLOR 文本不挡 PATTERN 图、仅发送第二张图时重编号、换图令牌失效、缺图降级与 Revision 漂移拒绝。

真实 IAB 浏览器在 8938 端口使用临时合成商品、合成图片及 fake 模型/渠道：

1. 预览显示 2 张绑定图，原始短证据默认不勾选，无自动属性调用。
2. 未勾选证据时性别保持空；文字 COLOR/SIZE 与图片 PATTERN 均填入 SKU。
3. 勾选 GENDER 后，一次请求同时带 2 张图和批准短证据；性别填 Mujer。
4. 人工 PATTERN=Manual 重试后保留；切换已有 Hero 版本取消旧勾选并重新预览。
5. 浏览器保存草稿并刷新，GENDER/BRAND 保留；只读 fixture API 确认两个 SKU 的 PATTERN=Manual/Rayas 均持久化。未点击渠道上传或发布。
6. 缺失媒体的商品显示文本降级，确认后 GENDER=Hombre、SKU Negro/M；无证据图案保留空白。
7. 目检证据区排版与操作按钮。现有 fixture 的 User Products 查询标志与冻结账号快照不一致，刷新后组合标签不同；该既有测试环境限制已在此前验收记录，未修改生产组合行为。

合成请求图数依次为 2、0、2、0：包含仅现有资料、后续文字填充、组合输入以及缺图降级。完整合成 fixture 和请求证据留在部署验收包中。未重新发起真实模型实验；本轮验证生产集成与约束，不宣称模型准确率。

## 部署

2026-10-05 已在远端 Linux 构建并部署 `bound-image-ac22d6a`，按维护→官方 deploy update→运行绑定验收→Admin enable-writes→服务重启完成。非敏感配置仅将 `CHANNEL_ATTRIBUTE_AI_MODE` 从 `text_p2` 改为 `bound_vision_p2`，prompt 自动派生；部署脚本逐项断言其它配置不变。

- 验收 bundle：`/var/lib/commerce-ops-evidence/bound-image-ac22d6a`，13 passed / 0 failed / 0 unknown / 0 stale。
- 报告 SHA256：`9734276606db464b39924894c5752767657384cae3bed9a0d9c113ceae5b683e`。
- 最终只读核对：源码 `ac22d6a281df3110c1b7d4334ce30fbd9816ba70`，`write_enabled`，system status 4 checks / 0 errors / 0 warnings；mingyue/dzk `can_write=true`；web/worker/caddy 均 active，未认证公共入口返回 401。
- 属性 `bound_vision_p2` / `openai/gpt-6-luna` / `channel_attributes_bound_p2_v1`；Intake 仍为 `qwen/qwen3.8-27b`；线上 channel.js 哈希与验收源码一致。
- 最终记录：`/var/lib/commerce-ops-evidence/bound-image-final-ac22d6a.json`。保留本次验收、运维脚本及旧 release 回滚包，清理本次临时构建和测试目录。

本轮未读取密钥内容或真实商品媒体，未写商品/SKU/库存，也未调用生产渠道写 API。读取范围限研究资料、源码、部署配置与授权的运行/权限核对；模型和渠道业务验证只用临时合成 fixture。
