# 渠道库存：本地验收

2026-10-12。基线 `dd09158`；隔离分支 `codex/channel-stock-page`。本轮未部署，未访问生产数据或凭证正文，未修改正式库存、价格、渠道商品。仅使用临时目录内合成数据和假渠道响应。

## 结果

- 「渠道 → 渠道库存」独立子页，原渠道总览与商品库存分配保留。
- 单店铺直接设置远端可售数量，不要求本地 SKU 映射、不检查或改变实物账/成本/分配。首次目录范围是本系统已登记的发布或关联链接。
- Family / Listing / 变体树表，近30日智利日期销量排序、低库存/售罄/未知区分、变体规格、缩略图放大、固定表头与身份列。
- Application 保留角色、账号归属、当前数量/指纹、15分钟预览、幂等、CAS、逐行审计、远端身份锁、未知回查。仅数量 payload；普通变体写入保留全部变体 ID。
- schema43 新增独立操作记录，不迁移库存；备份支持经严格检查的空操作锁文件。既有机器 scope 未扩权。

## 自动测试

统一临时环境：`COMMERCE_OPS_DATA_ROOT=/private/tmp/channel-stock-tests/data`、`COMMERCE_OPS_SECRETS_ROOT=/private/tmp/channel-stock-tests/secrets`、`PYTHONDONTWRITEBYTECODE=1`。Python 使用 `/private/tmp/promotions-module-tests/venv/bin/python`，PYTHONPATH 为五个项目的 src；pytest 显式指定测试路径、禁用缓存。

- `python -m pytest -q -p no:cacheprovider commerce-ops/tests/test_direct_channel_stock.py commerce-ops/tests/test_channel_inventory_gateway.py commerce-ops/tests/test_channel_inventory_catalog.py commerce-ops/tests/test_channel_inventory_api.py commerce-ops/tests/test_backup_worker_lock.py commerce-ops/tests/test_sqlite_migrations.py`：86通过，退出0。
- 加入无本地 SKU 的远端增库存及维护模式反例后，单独重跑 `test_direct_channel_stock.py`：13通过（比上述新增1例），退出0。
- `test_cli_bootstrap_inventory.py test_inventory_distribution_api.py test_bundle_inventory_distribution.py test_packaging_distribution_race.py`（均在 commerce-ops/tests/）：44通过，退出0。
- `node --test commerce-ops/tests/js/channel_inventory.test.mjs`：9通过，退出0。
- `python -m pytest -q -p no:cacheprovider commerce-ops/tests/test_channel_inventory_page.py`：4通过，退出0。
- `node --check commerce-ops/src/commerce_ops/web/static/js/channel_inventory.js`、`git diff --check`：退出0。

共144个不同相关测试。首次 UI 文案断言因“项目标”改为“项目的目标”失败，已同步正确文字并重跑通过。只出现现有 Starlette/httpx 弃用警告。

## 真实浏览器

CUA 操作本机合成服务8941（Publisher）与8942（Editor）；fixture 为 `commerce-ops/tests/fixtures/inventory/channel_stock_browser_fixture.py`，不调用真实渠道。后端持久化/幂等由上述真实SQLite+fake gateway测试验证，不将浏览器fixture当作其证据。

通过：加载禁用；默认销量排序；Family/Listing展开；两变体批量输入/预览；单项编辑；页面内勾选确认；成功/失败/UNKNOWN混合结果；成功回读13即时展示；未决行禁止编辑；回查后保留失败、整单显示部分成功；刷新查看历史不重发；历史PREVIEW重新明确确认；Editor只能拟定不能提交；0/2/3/5低库存排序、未知排除；缩略图弹窗；长表纵向滚动表头保留；600px窄屏横向滚动商品规格仍固定；无前端error日志。

验收修正：初始“已修改”筛选误开启导致空表、变体规格缺少、已编辑输入重绘后比较基准不正确、PREVIEW错误锁行、确认原生弹窗阻塞、校验原因隐藏、窄屏身份列过宽。反例纳入测试或浏览器复验。

## 限制

- 未做正式渠道写入测试，不能据fake测试宣称某个真实店铺库存已生效。
- GET核验至平台PUT之间仍存在远端并发窗口，不承诺平台原子CAS。
- 不支持或无法确认的Full/多仓/共享库存模型保持只读；售罄链接补库存可能由美客多恢复销售，页面已提示。
- 未部署、未推送GitHub；上线需备份并升级schema43。
