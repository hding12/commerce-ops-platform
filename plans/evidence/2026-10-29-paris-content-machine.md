# Paris 内容机机接口验收记录

日期：2026-10-29（北京时间）。隔离基线：`49a88ff2`。本文前半为部署前记录；当前部署和正式验收结果见末尾续验。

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

## 线上部署续验（2026-10-29）

- 15 个生产源码文件逐一核验与隔离基线相同后，部署 `b02a1009`，保存原文件备份；Web、Worker 重启后均 active。未修改维护门禁。
- 独立签发仅含 `channel.paris_content.read/draft/execute` 的 Admin 机器凭证，有效期 7 天；旧凭证未扩权。凭证正文未显示，不进入仓库。
- 专用本机入口为 `~/.local/share/commerce-ops/machine-access/paris-content-ops`，复用已有受限隧道；独立客户端注册表，不替换共享旧客户端。读取超时 180 秒，以容纳官方完整枚举分页。
- discover 已确认五项操作可见。实际读取暴露分页缺陷：官方 `/v2/attributes-options/attribute/{id}` 参数 `offset` 明确为 `Número de página`，原代码错当记录偏移；提交 `312cd3cf` 已修复页码并使用每页 1000 条。短页不被直接判缺失，但总数一致、重复 ID、空页未达总数及最大页数保护保留。合成反例先失败，修复后 5 项定向测试通过。
- 实际读取进一步发现 GET 变体状态为 `ENABLED`，原校验只接受 PATCH 文档大小写 `Enabled`；正在修复与复验。上述部署记录不代表内容读写全链路验收已通过。

### 实际读取验收通过

- 状态兼容补丁 `5c05b319` 已部署，仅将已知 Enabled/Disabled 的大小写形式映射到官方 PATCH 形式；未知值仍拒绝。分类读错误转成安全结构化错误，不回显渠道正文。33 项定向测试通过。
- 两个已关联的正式 Paris 商品均由新机器接口读取成功，各返回 16 个变体、完整属性与枚举；不把真实响应写入本证据或测试夹具。
- 官方品牌枚举使单次返回约 4MB，专用客户端响应上限调整为 16MiB，保持有限上限。原共享客户端未改动。
- 旧凭证对新读取操作的真实请求返回 `forbidden / machine_scope_denied`。新凭证 discover 可见五项操作。
- 初始全量定向回归的既有失败仍如前述，不以本轮成功掩盖该失败。

### 正式操作及 UNKNOWN 保护

- 按已有用户授权，对一个目标链接创建四字段更正预览，人工审查 diff 与尺码指南保留后执行一次。渠道返回 HTTP 504，计划持久化为 UNKNOWN。
- 随后通过机机 reconcile 只读回查，目标内容尚未匹配；仍保留 UNKNOWN 和互斥锁，没有重发，也没有向另一目标链接继续发送写入。不得宣称此次内容更正完成。
- read、preview、confirm、get/reconcile 的生产入口均已到达相应 Application 流程；实际远端写入成功尚未验证。测试证明的成功路径与此次实际 UNKNOWN 结果分开记录。
- 当前线上源补丁为 `b02a1009`、`312cd3cf`、`5c05b319`，逐文件基线与备份保留。

### 修改失败排障补丁

- 确认本地缺陷：写后回读与 UNKNOWN 对账会吞掉异常，返回空 observed，使调用方无法区分读取失败与内容不匹配。已改为保留安全结构化 read_error，不回显任意异常正文；UNKNOWN 状态、互斥锁和禁止重发不变。
- 新增写后回读/对账两个失败反例：修复前均失败，修复后连同内容服务与机机路由测试共 31 passed（exit 0）。测试使用显式临时数据与凭证根。
- 单文件补丁已按现有校验、备份、服务重启流程部署，备份标记 20261029-paris-content-readback。
- 最新成功对账仍有四个目标字段不匹配。只读诊断另外观察到官方枚举 GET 返回 HTTP 504；这只能证明读取链路也出现网关错误，不能据此确定此前 PATCH 504 的根因或证明无副作用。
- 官方后台比对尚未完成，不能将本次诊断补丁当作远端内容修改成功。未新增渠道写入，未修改商品主数据、库存、价格或媒体。
