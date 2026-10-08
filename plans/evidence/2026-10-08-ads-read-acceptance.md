# Ads 查询导出本地验收（2026-10-08）

代码基线 `dab429eed87772faa4ebda60d8f8634575b2d512`；只读里程碑，未部署、未进行真实广告 API 请求。完整 Ads 写入模块仍等待私有本地站文档。操作说明见 `../2026-10-08-ads-read-operations.md`。

## 变更与边界

- 独立 Ads Application、纯 GET Mercado reader、统一 SQLite migration25、Admin 本地 grant CLI；Web 与生产 Runtime 接线。
- 账号隔离、machine拒绝、查询途中撤权复核；同绑定+日期+活动缓存，旧观测不得覆盖新缓存。
- Campaign/Group/Item/Daily 查询与四类 CSV；保留零/缺值、币种、完整性、时间与警告，公式注入转义。
- 不改变四角色/七能力合同、不扩张旧机器权限，不创建 Campaign、不调用广告写入、不改商品/库存/Listing。
- 全部开发在独立 worktree；只使用临时自建 fake transport、合成账号和 SQLite。未读取真实凭证正文、生产业务数据或生产日志。只读查看现有 SSH 进程连接参数用于定位部署入口，该连接是受限隧道，不具备部署 shell。

## 可追溯测试

环境：macOS / Python3.12；显式临时 COMMERCE_OPS_DATA_ROOT、COMMERCE_OPS_SECRETS_ROOT、UV_CACHE_DIR、UV_PROJECT_ENVIRONMENT，PYTHONDONTWRITEBYTECODE=1、pytest `-p no:cacheprovider`。命令入口均为 `uv run --project commerce-ops pytest -q -p no:cacheprovider <明确测试文件>`。

- `/private/tmp/ads-integration-test.log`：Ads 7个测试文件 + web_app_composition、cli_bootstrap、cli_main、sqlite_migrations，142 passed / 4 failed；失败均为旧 migration24 尾版本硬编码。
- `/private/tmp/ads-integration-recheck.log`：修复该测试尾版本口径后 sqlite_migrations + ads_web，10 passed。v23/v24自身定义断言仍保留固定版本，当前尾版本从注册表派生。
- `/private/tmp/ads-regression-test.log`：ads_composition、intake_notes、size_grid_migration、cli_web_serve、channel_credential_injection、write_authorization_core，154 passed / 3 failed；两项为旧 schema24 绑定硬编码，一项为基线 generic adapter0.2断言（现有实际0.3）。
- `/private/tmp/ads-final-recheck.log`：修复以上断言后 cli_web_serve + write_authorization_core，122 passed。
- `/private/tmp/ads-service-final.log`：最终 Application 撤权复核/安全错误提示 + 真实生产 builder→GET fake transport→SQLite缓存→Web→CSV 完整接线，12 passed。包含401/403提示不泄漏正文、cache stale字段不与活动status混淆、未授权viewer不出网。
- `/private/tmp/ads-security.log`：`python3 -m unittest discover -s scripts/security/tests -v`，49 tests / OK。
- `node --check commerce-ops/src/commerce_ops/web/static/js/ads.js`、`git diff --check`：退出0。

最终无未解释失败。复用同补丁、相同依赖环境的定向证据，不重复无关项目全量测试。两个现有 FastAPI/Starlette 弃用警告保留，未进行无关依赖升级。

## 真实浏览器

本机临时服务（仅合成数据，独立身份中间件只在 `/private/tmp/ads-browser-fixture.py`，不进入源码）通过 CUA 操作验证：自动查询、选择活动查看组/商品指标、实际ROAS与目标分列、无图保留商品名称、日期筛选、无效日期明确提示、切换空账号不残留旧活动、返回原账号重新查询、刷新自动读取、按当前活动下载商品CSV。下载文件内容已核对为合成账号与items筛选。最终时间显示北京时间，无完整ISO长串。前期浏览器工具有连接/下载等待异常，恢复后完成上述验收。

浏览器验证页面交互；实际 Application/SQLite/transport 全链路由生产组合集成测试补齐，未把合成界面数据当作真实店铺验收。

## 生产部署补充（2026-10-08）

用户要求回查历史后，从此前实际部署记录恢复管理 SSH；不再把受限机器隧道当作唯一入口。最终运行版本 `8f6a0245658ac4d671c8a6a55d7de5d554c3e88e`，release `ads-read-8f6a024`，schema25。

- 远端 Linux：最终明确范围 314 passed，退出0。证据 `/var/lib/commerce-ops-evidence/ads-read-8f6a024/artifacts/tests.json` 与 `tests.log`。历史迁移测试固定 v23/v24 的位置检查，避免追加版本破坏历史不变性断言。
- 受控维护后备份旧 release、配置与 SQLite，schema24→25；旧表完整内容指纹和历史迁移台账一致，integrity/FK通过。回滚材料目录 `/var/lib/commerce-ops-evidence/ads-read-rollback-9da41f9`（仅服务器受限保存，不复制到仓库）。
- 首次部署因 uv 管理 Python 位于服务账号不可遍历的 home 目录失败，部署器自动回退；改用 `UV_PYTHON_PREFERENCE=only-system` 后服务账号执行验证通过。每日指标补丁构建时，逐文件校验拦截旧 wheel 缓存，使用 `UV_NO_CACHE=1` 重建。最终21个安装文件与源码一致。
- 真实只读 API 发现 DAILY 响应使用 `{results: [...]}`，新增合成失败用例并修复兼容；旧数组响应仍支持。该补丁本地15项测试通过，已包含于最终Linux314项。
- 部署医生及13项门禁通过，Admin正式 `system enable-writes` 恢复写入。未执行真实广告写入、未改变商品/库存/渠道链接。
- 本轮按用户授权使用既有凭证解析器查询真实广告数据；未输出凭证正文。仅查看部署相关服务错误日志。生产数据仅留在受限运行态；文档不保存真实店铺或业务数据。
- 最终真实列表及抽查详情均为 fresh，无警告，每日指标与 CSV 生成正常；`system status` 4项检查零错误零警告，web/worker/caddy均active。
- 线上浏览器复验受客户端 TLS/访问阻断，未伪称已完成线上浏览器登录；本地真实浏览器交互证据仍适用。受管HTTP入口未登录返回401，保留认证。

账号授权默认不扩展：Admin可查询，非Admin须明确指定账号grant。广告创建/启停等写能力仍等待官方合同。

本轮3个边界任务并行（Application/SQLite、适配器、Web），审查发现并修正权限与报表边界；测试有旧断言修复与定向复查。没有可靠token/费用或对照耗时数据，不报告节省比例。
