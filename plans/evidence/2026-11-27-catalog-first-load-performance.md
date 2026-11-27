# 商品库首次加载优化验收

2026-11-27。生产代码：`592d00851f81069e3bc03e0aef0c99ebfa87fa11`。

## 改动与根因

- `30e3865d`：首屏只收集入口和静态依赖资源，不提前加载全部动态路由资源；仍校验完整资源图。初始 CSS 从 24 个减为 1 个（213,948 → 26,023 字节），modulepreload 从 11 个减为 0 个。
- `fdefd1f3`：同一商品 Revision 解码避免重复验证，保留校验顺序、错误及跨文档一致性检查。
- `592d0085`：分类查询只构建必要投影；商品列表批量读取主图快照，减少重复连接。没有引入过期缓存或跳过 Revision 校验。

## 性能与结果一致性

相同生产数据经只读 Application 入口依次执行旧版和候选版，260 条商品，返回载荷 SHA256 分别完全一致：

| 查询 | 旧版服务器耗时 | 新版服务器耗时 |
| --- | ---: | ---: |
| 商品库 | 11.4428 秒 | 1.3259 秒 |
| 分类 | 5.9546 秒 | 1.1148 秒 |

这是一次配对测量，受当时负载影响，不代表浏览器总加载时间保证。部署后机器客户端两轮实测（包含网络及进程开销）：商品库 4.175 / 2.404 秒；分类 2.002 / 1.977 秒，均成功返回 260 条。

## 验证

完整日志位于本机 `/private/tmp/catalog-speed-20261127/`，临时文件不承诺永久保留。开发与测试使用显式临时数据根及 secrets 根，未读取凭证正文或改动正式业务数据。

- `catalog-read-tests.log`：商品查询、Web、分类、主图仓储及事务定向测试 168 passed，退出 0；审查后复用与合入补丁一致的代理证据。
- `integrated-tests.log`：商品库、分类 API、机器 API 和 Revision Adapter 集成测试 78 passed，退出 0。
- `codec-tests.log`：`uv run --project product-core/tool-src pytest -q product-core/tool-src/tests/test_v2_product_store.py`，56 passed，退出 0。
- `adapter-web-tests.log`：Adapter、React 入口、UI manifest/release 定向测试 36 passed，退出 0。
- `frontend-tests.log`：ProductsListPage 交互测试 25 passed，退出 0；使用前端 Git 树一致的隔离测试环境。
- `security-tests.log`：`python -m unittest discover -s scripts/security/tests -v`，49 tests OK，退出 0。
- `built-assets-http.json`：实际构建产物经合成身份 HTTP 验证，页面及 56 个静态资源返回 200，初始 1 CSS、0 preload。
- `paired-application-timing.jsonl`、`production-api-timing.jsonl`：上述性能及结果一致性证据。

用户明确允许不连接浏览器验证，本次没有宣称完成真实浏览器视觉或点击验收。使用组件交互测试、构建产物 HTTP 和生产受控 API 验证替代；最终页面体验由用户刷新查看。

## 发布与回滚

按既有 C 类兼容代码发布流程执行，没有数据迁移，没有新增全量数据备份/隔离恢复。保留 13 维证据及原 Admin enable-writes 门禁。构建耗时 162 秒，切换脚本退出 0，deploy doctor 通过。

- 证据：`/var/lib/commerce-ops-release-evidence/592d0085/react`，报告 `catalog-speed-592d0085`。
- 报告 SHA256：`5fb1a36de5cec5cc0681fa6999a515d923117d77a59f610b589ea8759539fcc9`。
- 实际旧代码（含先前独立前端发布）保存在 `/opt/commerce-ops-ui-releases/rollback-catalog-592d0085/react`，回滚只恢复代码，不覆盖业务数据。
- 新包保留旧版额外 29 个不可变静态资源，防止已有页面请求旧哈希资源时出现 404；前端 manifest 未改动。
- 部署后确认代码 SHA 为上述版本，模式 `write_enabled`，状态检查 4 项、0 错误、0 警告，health 为 ok；Web、Worker、广告同步和销售同步 timer 均 active；线上入口 1 CSS、0 preload。

未改变权限、API 响应合同、库存、渠道发布、生产写门禁或 UNKNOWN 保护；未执行远端 Git 推送。
