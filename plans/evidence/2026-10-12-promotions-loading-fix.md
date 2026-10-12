# 活动加载与 HTTP 预览修复

源码 `22b92fde74b3c9517e31e9a0f251edd796753f59`，2026-10-12 部署；schema42 不变。

- 根因：分页每次绘制列表但未锁定互动；页完成状态错误累积为 AND；预览与确认直接调用仅安全上下文提供的 randomUUID。
- 修复：加载遮罩、旋转动画、实时分页进度和 inert/aria-busy；分页结束统一绘制；取消/失败解除锁定，旧请求不能解除新请求锁定。最终页确认结束且全程无错才算完整。所有活动幂等键使用安全 UUID helper，HTTP 下回退 getRandomValues，没有安全随机源则明确拒绝。
- Node 3 项通过；Linux Web 定向 13 项通过；安全扫描 49 项通过；3 个运行文件哈希与候选一致。
- 真实浏览器使用临时合成数据、4 页慢响应和最后空页：加载遮罩可见、页签点击无效、取消后解除锁定；完整结束开放选择。测试脚本显式移除 randomUUID，预览、确认、fake 渠道执行和回读均成功。没有调用真实活动写接口。
- 既有部署流程备份后切换，运营账号页面/账号 API/JS/CSS 均 200；检查线上模板有 inert 区域，JS 有安全 UUID helper。13 维门禁通过，Admin 恢复写入。未变更后端权限/API/数据库或业务规则，相关未变边界复用前版证据。
- 服务器证据 `/var/lib/commerce-ops-evidence/promotions-ui-22b92fd/`；备份 ID `promotions-ui-22b92fd`；回退程序包位于同名 `-rollback/release`。

本地截图 `/private/tmp/promotions-loading-browser/loading-overlay.png` 与 `preview-fixed.png` 仅为合成验收。没有读取凭证明文、修改正式活动或库存、推送 GitHub。
