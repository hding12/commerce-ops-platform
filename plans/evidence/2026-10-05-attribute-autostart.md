# 渠道属性自动辅助与降级提示修复

2026-10-05，源码 `287a4899e441ff1466cd2834021a368b8427ba02`，Linux release `attribute-autostart-287a489`。

## 根因与改动

文本/绑定主图模式原有 `!manual` 分支阻止自动调用，即使没有可勾选原始描述证据也必须手动提交。另将 `image_count=0` 一律解释成缺图，但该计数实际为通过属性候选与已有文字事实过滤后本次使用的图片数。

- 进入发布内容并取得类目属性后自动准备证据、辅助填写；自动请求强制为空的原始描述批准列表。原始描述短证据保持默认不选、人工勾选后发送。
- 区分无需视觉推断、绑定不完整和其它图像不可用提示。人工值、已填值和旧请求隔离保持。
- 同一上下文避免并发重复自动请求；向导往返保留完成/失败状态，异步中断可手动重试。
- 代码仅修改 `channel.js` 及其定向测试；不改变后端、模型、数据库、商品/SKU/库存、主图绑定、权限或生产写门禁。

## 验收

- 原生 Luna high 实施两文件补丁，Codex 审查与最终验收。前端定向 21 passed。
- Linux Python 3.12：前端、API、属性证据及边界等 5 组相关测试 125 passed，exit 0，2 条既有依赖弃用警告。产物 channel.js 与源文件字节一致。
- 真实 IAB + 临时合成商品/图片/fake provider：复现旧未提交状态；新版本类目选择后自动调用，带 2 张图片但不带原始证据；勾选后 GENDER 填入 Mujer，人工 PATTERN 保留；无视觉候选自动文字辅助且不误报缺图；刷新载入最终补丁，返回/前进保持成功摘要及字段，无新增模型请求。请求图数 2/0/0/0/0，原始证据数 0/1/0/0/1。
- 未触及的冻结维度复用上一部署可追溯证据，并重新绑定当前 release。13 维门禁通过，Admin 经既有 enable-writes 恢复业务写入。

## 部署结果

验收包 `/var/lib/commerce-ops-evidence/attribute-autostart-287a489`，回滚包同目录 `attribute-autostart-287a489-rollback`。最终记录 `/var/lib/commerce-ops-evidence/attribute-autostart-final-287a489.json`。

最终检查：`write_enabled`；4 checks / 0 errors / 0 warnings；mingyue/dzk `can_write=true`；未认证公网入口 401；线上 channel.js SHA256 `29914d622605946bfd709ce54868e619b7f67a988cb81977fc9edce3ca6c1532`。渠道模型仍为 `openai/gpt-6-luna`，Intake 仍为 `qwen/qwen3.8-27b`。

本轮没有生产渠道写调用、商品数据修改或真实模型实验；未读取密钥正文。此前针对用户指定商品的只读核查确认存在 READY 主图绑定；生产浏览器被客户端阻止打开，因此交互验收使用真实浏览器合成环境，线上采用资产、身份权限和健康检查验收。未声称取得用户当次请求的具体降级原因。
