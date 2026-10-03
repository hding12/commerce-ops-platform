# 商品工作台独立页面导航交付

- 日期：2026-10-03；源码 `7faf722a1bafb96b82075bf6a422b49912525792`；release `product-nav-7faf722`。
- 商品资料 `/products/{key}`、款式与变体 `/styles`、渠道状态 `/channels` 独立显示。共用商品身份与侧栏，标题和 aria-current 区分功能；图片、库存及发布页结构链接同步调整。
- 渠道查询从 IntersectionObserver 改为页面进入时执行；重复选当前渠道无请求；切换标签只查所选渠道，GET 显式 no-store。离页中止请求，BFCache 返回重查。旧锚点支持初次与 hashchange 的 replace 跳转，不形成后退循环。
- 变更局限于 8 个 Web 源码文件和 5 个定向测试文件；没有数据库、领域/服务合同、认证、生产门禁或渠道写接口变化。代理为原生 gpt-6-luna high，Codex 已复核 allowlist、逻辑、测试与浏览器；`git diff --check` 通过。

## 验收证据

- 本地与 Linux 均 **116 passed**（9 个测试文件：product_catalog_web、product_channels、product_detail_frontend、product_navigation、media_pages、inventory_frontend_contracts、product_bulk_sizes、structure_editor_frontend、catalog_classification_ui），退出码 0。Linux 初次 PATH 缺 Node 导致 26 skip，修正 PATH 后重跑全部通过、无 skip；两条既有测试依赖弃用警告。
- Linux 使用 frozen 系统 Python 3.12 构建，8 个变更源码/静态资源与候选 release 逐字节一致。证据在验收包的 tests.json/tests.log/artifact-verification.json，记录精确命令、提交与临时根。
- CUA 真实浏览器：旧版资料页滚动触发 1 次关联 + 4 次链接 GET；新版资料页滚到底 0 次渠道请求。资料编辑入口打开/取消、结构图片预览、尺码入口初始化、三个独立页/标题/选中态、图片与库存互通、渠道图集、重复标签不查询、切换 Paris 仅查 Paris、旧 hash 同文档跳转/后退无循环、刷新及 390px 无横向溢出均验证。
- no-store 后从图片页后退渠道：关联 GET 3→4，四个 ML 链接各 4→5。使用本地合成 Runtime/SQLite 与 fake Adapter；测试计数器只记录合成请求路径。夹具无有效商品类型/主图版本，新增结构预加载及尺码写入未以该夹具验收；既有结构/批量尺码定向测试通过，业务实现未改。
- 本地夹具采用显式临时环境校验替代旧 catalog fixture 的 unset 环境校验，两者内部均构造临时 RuntimeConfig；未读取真实凭证、商品媒体文件或生产日志。
- deploy update、13 维绑定门禁、enable-writes、restart 均退出 0；未受影响领域按明确 diff 审查复用上一版验收，不将本轮定向集冒充全量回归。
- 线上只读核对：三个页面仅渲染所选内容，JS 与源码一致，mingyue/dzk `can_write=true`；重启后 `write_enabled`，4 项状态检查，0 错误/警告。
- 验收包：`/var/lib/commerce-ops-evidence/product-nav-7faf722`；最终核对：`/var/lib/commerce-ops-evidence/product-nav-final-check.json`。报告哈希 `c41585815b8f20114f871e8d14d728266ee9f9e2551f832a1d0a6db2ed4da166`。

未执行渠道 API 写入、未推送 GitHub、未改用户原有未跟踪文件。浏览器验收在本地合成环境完成，线上采用真实 HTML/API/静态资源只读核对。规则效果样本尚不足，不宣称节省比例；本轮复核发现共享身份初始化及同文档旧 hash 两项问题，均在部署前修复。
