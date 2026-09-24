# 入库错误提示与研究集成交付（2026-09-24）

部署源码：`a851041f4595ce58c5eecc7f06ceb39118dd3ac4`，实施提交 `6f93ef5`、`43be8ec`（集成为 `a851041`）。本记录为后续文档，不改变运行源码。

- 根因：页面只读持久化 Proposal 错误，结构缺图直到手动校验才出现；Apply 的字段错误被前端简化为通用文案。
- 修复：GET/写响应只读派生当前缺主图/详情图问题，显示款式、变体和补图指引；补图后过滤过期结构码，保留其他错误。确认入库在 REVIEW 状态刷新校验；新增警告需重新确认，APPLYING/APPLIED 恢复路径不调用 validate。最终媒体错误通过白名单显示在检查区域，不透传动态服务端正文。
- 研究：只读研究工作树的 v41 prompt、开发集和泛化聚合报告，原文件哈希复核未变；未读原始封存图片或用盲测继续调参。生产提示词版本为 `v2`，整合 Style/Variant、Hero/Detail、精确媒体 ID 规则，保留现有字段/品类/尺码/人工审核合同。
- 压缩：共享 OpenAI-compatible provider 每张 AI 输入图片副本严格小于 `150000 B`（不含 Base64 开销），紧邻图片添加 opaque ID 标签。原图、上传要求、凭证和模型选择不变。

## 验收

两个隔离实施任务定向测试分别 142/134 项通过；Codex Linux 集成测试 621 项通过、退出码 0，两个既有依赖弃用警告。命令和临时数据根记录于服务器证据 `intake0924-tests-run.json`；测试范围为相关 AI、Intake/API/Web/Apply 与维护门禁，无生产模型调用。

Safari 真实操作确认：首次缺详情图立即提示并阻止入库；从素材库补图、刷新后旧错误消失；确认警告后入库成功；入库前新增警告停止提交；注入最终校验错误后当前检查区域显示具体中文且不泄漏动态错误正文。原生文件选择器未能确认测试上传，改走素材库补图完成主链路；上传实现未修改。

Linux 系统 Python 3.12 正式构建、deploy update、postflight 均成功；443 个安装源码/静态文件与提交一致。13 项门禁通过，无失败/未知/缺失/过期，Admin 正式启用写入。status/doctor 均为 write_enabled，doctor 7 项零错误/警告，三个服务 active。mingyue/dzk 的启用 publisher 身份访问入库页 200，页面写入标记为 1；未用生产业务写测试权限。

证据：`/var/lib/commerce-ops-evidence/intake-integration-a851041/final-gate-report.json` 及同目录 artifacts/intake0924-*；部署后核验为 `/var/lib/commerce-ops-evidence/intake-integration-a851041-postflight.json`。授权报告 SHA-256：`7131dd66d1860cc7a9a42ff44a12363abdd3db1a901b84c8a25947344923051e`。

## 限制与边界

v41 开发集通过不代表泛化正确：新盲测严格商品级仅 1/2 通过，仍有详情图跨款式错分。本次生产整合 prompt 不等同研究原文，也未重新调用真实模型评估精度，必须保留人工审核。

研究目录和两个用户未跟踪 uv.lock 保持不变。未读取密码、令牌或原始业务媒体，未修改商品数据、认证、schema、生产写门禁，未调用渠道写 API。生产凭证仅由既有受控部署/健康流程解析。pi-web 沙箱外连接失败后按仓库例外使用两个隔离 Luna 任务，Codex 独立审查并验收。
