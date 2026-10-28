# Paris 内容机机接口验收记录

日期：2026-10-29（北京时间）。隔离基线：`49a88ff2`。未部署、未签发凭证、未修改正式商品。

## 主代理审查

- 核实当前官方 OpenAPI 1.0.11 完整正文；依据与未说明事项写入实施方案。
- 审查 Application、严格 DTO、机器 scope/白名单、Web 组装、Paris Adapter 与共享 SQLite 计划锁。
- 已修正只读投影误要求变更、空 optionId 覆盖原值、旧接口越权读取新计划、family 选项域扩大、本地 SKU 关联漂移、正常 PREVIEW 被对账失效、描述换行等价、回读 datetime 无法 JSON 落库等缺陷。
- 本次 API-only，无界面改动；使用 FastAPI TestClient 验证机机链路，不将其称为浏览器验收。
- 范围不含生产数据迁移、商品库字段修改、远端发布、图片/价格/库存写入。

## 测试结果

实施隔离工作树使用显式临时数据根/凭证根、合成 gateway 和 SQLite。最终集中回归日志：`/private/tmp/paris-content-api-final-pytest.log`，**220 passed，1 failed**；失败为下述已确认基线问题，不宣称全绿。

覆盖：字段白名单、官方枚举域、16 变体保留、机器 scope/discover/严格请求模型、TestClient→Application→SQLite 完整链路、幂等一次发送、漂移不发送、UNKNOWN 保留共享锁、旧描述入口互斥、只读核对、维护门禁和账号边界、实际 Adapter 回读结果 JSON 落库、旧内容计划隔离。

既有失败：`paris-ops/tool-src/tests/test_v2_adapter.py::test_publish_http400_with_sku_errors_is_local_sku_failure`，仍断言 validation_errors 中保留原商品 seller SKU，当前基线返回规范化值。主代理在未应用实现补丁的 `49a88ff2` 工作树单独复现：**1 failed in 0.27s，exit 1**。没有借本任务修改旧发布错误归一逻辑。

基线复现命令（仅测试合成数据）：

```sh
COMMERCE_OPS_DATA_ROOT=/private/tmp/paris-content-baseline-check/data \
COMMERCE_OPS_SECRETS_ROOT=/private/tmp/paris-content-baseline-check/secrets \
PYTHONDONTWRITEBYTECODE=1 \
PYTHONPATH="$PWD/paris-ops/tool-src/src:$PWD/commerce-ops/src" \
/private/tmp/mercado-ops-worktrees/paris-content-api/commerce-ops/.venv/bin/python \
-m pytest -q -p no:cacheprovider \
paris-ops/tool-src/tests/test_v2_adapter.py::test_publish_http400_with_sku_errors_is_local_sku_failure
```

## 交付边界

内容成功与审核成功分开；未知结果不重发。当前官方文档没有提供条件 PATCH 保证，本地锁不能排除卖家后台等外部客户端的并发修改。

旧凭证不能调用新接口。正式使用还需部署经过审查的补丁，并通过管理员既有流程显式签发新 scope；本文不代表上述步骤已执行。没有读取凭证正文，也没有使用正式业务数据制作测试夹具。

## 集成与最后复核

代理提交 `a92f625edb6dab3b008ba28265a55c933f29da73` 经主代理审查后 cherry-pick 为 `b02a1009`；源码/测试树差异为空，无冲突。最终仅调整 reconcile 的账号校验先于 PREVIEW 返回；相关对账与机器完整链路测试 **2 passed，exit 0**。`git diff --check` 通过。测试证据与集成补丁一致，未重复无关项目全量测试。

最后定向命令（实施隔离 worktree 根）：

```sh
PYTHONPATH="$PWD/paris-ops/tool-src/src" UV_CACHE_DIR=/tmp/paris-content-api-uv-cache \
COMMERCE_OPS_DATA_ROOT=/tmp/paris-content-api-test-data \
COMMERCE_OPS_SECRETS_ROOT=/tmp/paris-content-api-test-secrets PYTHONDONTWRITEBYTECODE=1 \
uv run --project commerce-ops pytest -q \
commerce-ops/tests/test_paris_content.py::test_reconcile_leaves_unconfirmed_preview_unchanged_and_gate_denies_preview_before_read \
commerce-ops/tests/test_machine_paris_content.py::test_machine_route_end_to_end_uses_real_sqlite_paris_service \
-p no:cacheprovider
```
