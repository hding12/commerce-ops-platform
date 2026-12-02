# 财务手动同步验收

日期：2026-12-02。基线 `c6465142`，工作分支 `codex/finance-manual-sync`；最终内容以本文件所在提交为准。

## 交付

ML 财务按月/年手动同步、SQLite 不可变快照、收入/支出/经营盈余、分类账单与逐单历史成本；移除优先检查和损失去向建议。读页面、切换筛选和刷新不请求渠道。角色、账号范围、CSRF、幂等、事务写门禁及审计沿用现有约束。

使用、金额口径和发布要求见 [使用说明](../finance/2026-12-02-manual-sync.md)。本次没有部署，没有同步正式月份。

## 验证

全部命令在隔离集成工作树运行，退出码均为 0。

- 后端：显式临时 `COMMERCE_OPS_DATA_ROOT=/private/tmp/finance-root-test/data`、`COMMERCE_OPS_SECRETS_ROOT=/private/tmp/finance-root-test/secrets`、`PYTHONDONTWRITEBYTECODE=1`，运行 `uv run --frozen --project commerce-ops pytest -q -p no:cacheprovider`，路径限定为 `commerce-ops/tests/test_finance_reader.py`、`test_finance_repository.py`、`test_finance_reporting.py`、`test_finance_service.py`、`test_finance_web_api.py`、`test_cli_bootstrap.py`、`test_react_preview.py`：85 项通过。
- SQLite：同一环境执行 `commerce-ops/tests/test_sqlite_database.py`：64 项通过。54–57 版本表/触发器清单补齐；旧迁移 DDL 未修改。
- 前端：`npm --prefix commerce-ops/frontend run test -- src/features/finance/FinancePage.test.tsx src/app/WorkspaceNavigation.test.tsx`：23 项通过；`run typecheck`、`run build` 通过。
- 浏览器：独立 Chromium，真实 FastAPI 路由、SQLite 和合成渠道端口。完成空数据 → 手动同步 → 分类账单 → 单笔账目 → 来源证据 → 刷新持久化 → 年度缺月份 → 移动端。一次 POST 对应一次合成渠道读取，刷新/筛选不新增读取，无横向溢出和浏览器异常。
- 浏览器脚本与证据：`/private/tmp/finance-browser-20261202/check-v2.mjs`、`evidence-v2.json`，截图 `overview.png`、`order-detail.png`、`mobile.png`。仅合成数据。
- `git diff --check` 通过；未改变依赖锁文件、旧渠道写合同、库存及采购成本。

## 边界与未决项

没有读取真实凭证正文、正式数据库、订单/买家信息或原始商品媒体；测试只用显式临时目录、自建凭证和合成响应。没有新增机器 scope、自动同步或渠道写入。

尚待用户给出测试月份后，验证当前账号账单权限、平台实际账期、费用/税费摘要与明细一致性、商品历史成本覆盖率。官方网页直开受阻，本次采用已记录的官方索引片段，不宣称完成真实账单验收。缺失或不一致继续保持未知，不以宽松校验制造盈余。
