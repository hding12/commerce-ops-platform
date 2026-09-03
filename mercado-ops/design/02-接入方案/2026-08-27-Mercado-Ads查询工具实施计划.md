# Mercado Ads 查询工具实施计划

> **For Luna Max:** REQUIRED SUB-SKILL: Use `executing-plans` to implement this plan task-by-task. Production code must follow the approved design and remain read-only.

**目标：** 新增 `mercado-ops ads snapshot`，把 Jingjing 智利本土店的 Ads 产品发现、Product Ads 全量查询和指标汇总输出为终端单一 JSON，且不生成结果文件。

**架构：** 扩展通用 Meli HTTP 客户端以保留状态码和自定义头；新增 Ads API 适配层封装端点、分页和指标兼容性；新增快照编排层处理产品能力差异和局部失败；CLI 只负责参数、JSON 序列化及退出码。

**技术栈：** Python 3.12、`argparse`、stdlib `urllib`、`zoneinfo`、`unittest`/`pytest` 现有测试体系；不增加第三方运行时依赖。

**设计依据：** `design/02-接入方案/2026-08-27-Mercado-Ads查询工具设计.md`

---

## Task 1：扩展通用 Meli GET 响应能力

**文件：**

- 修改：`tool-src/src/mercado_ops/meli/api_client.py`
- 新建测试：`tool-src/tests/test_api_client_response.py`

**步骤：**

1. 先写失败测试，覆盖自定义 headers、成功响应状态/JSON、非 2xx 响应状态/JSON、401 刷新一次后保留最终响应。
2. 运行：`cd tool-src && PYTHONPATH=src python3 -m unittest tests.test_api_client_response -v`，确认新测试先失败。
3. 新增不可变响应对象 `MeliApiResponse(status, body, headers)` 和 `meli_get_response(path, workspace_dir, store_key, *, headers=None)`。
4. `meli_get_response` 对非 401 HTTPError 不抛失去上下文的字符串异常，而是返回状态码和已解码 body；网络错误仍抛 `MeliApiError`。
5. 让现有 `meli_get` 调用新底层接口，并对非 2xx 继续抛 `MeliApiError`，保证所有旧调用行为兼容。
6. 请求头合并必须由客户端统一添加 Authorization，调用方不得覆盖 token；响应和异常消息不得包含 token。
7. 重跑新测试，再运行 `tests.test_meli_token_refresh_safety` 验证刷新安全回归。

**验收：** Ads 层能检查明确 404；现有调用方仍获得解析后的 dict/list 或 `MeliApiError`。

## Task 2：实现 Ads API 适配层

**文件：**

- 新建：`tool-src/src/mercado_ops/meli/ads_api.py`
- 新建测试：`tool-src/tests/test_ads_api.py`

**步骤：**

1. 先写失败测试，固定每个端点路径、query 编码、`Api-Version`、metrics 参数和返回根结构。
2. 定义 `AdsApiClient`，构造参数为 `workspace_dir`、`store_key`，通过可替换 request 函数方便单元测试。
3. 实现 advertiser discovery：`GET /advertising/advertisers?product_id={PADS|BADS|DISPLAY}`，使用 `Api-Version: 1`。
4. 实现 Product Ads Campaign search、Campaign detail、Campaign daily Ad Group metrics，使用本土店 `/advertising/{site_id}/...` 路径与 `Api-Version: 2`。
5. 实现 Ad Group search、单个 Ad Group detail、Ad Group ads/items、批量 item mapping；快照不会调用后两项诊断冗余接口，但适配层保留能力。
6. 用 `urllib.parse.urlencode(..., doseq=True)` 生成 query；禁止手工拼接未转义参数。
7. 集中定义 metrics 清单和 TACOS 兼容矩阵：Ad Group search、daily metrics、ads/items 支持 TACOS；单个 Ad Group detail 不发送 TACOS。
8. 实现基于 `paging.offset/limit/total` 的分页迭代器；检测重复 offset、无进度页和不合法 paging，抛出可定位的 `AdsApiError`。
9. 保留原始业务对象，不用严格 dataclass 丢弃未知或可选字段。
10. 运行：`cd tool-src && PYTHONPATH=src python3 -m unittest tests.test_ads_api -v`。

**验收：** 测试覆盖 Campaign 两页、Ad Group 两页、产品 404、daily metrics 数组根、`results: []`、TACOS 差异和 ITEM/FAMILY/CATALOG 透传。

## Task 3：实现 Ads 快照编排与输出契约

**文件：**

- 新建：`tool-src/src/mercado_ops/core/ads_snapshot.py`
- 新建测试：`tool-src/tests/test_ads_snapshot.py`

**步骤：**

1. 先写失败测试，固定 `schema_version=1` 顶层结构和 `success/partial/failed` 状态语义。
2. 定义 `AdsSnapshotRequest(store_key, workspace_dir, date_from=None, date_to=None)` 和 `build_ads_snapshot(request, *, client=None, now=None)`。
3. 读取 `workspace/state/<store>/meli-users-me.json` 获取 `site_id`；缺失时允许从 advertiser 结果补全，但不硬编码 Jingjing 店铺身份。
4. 增加站点时区映射，`MLC -> America/Santiago`；默认日期为该时区昨天。仅传单边日期、日期格式错误和反向日期范围应抛明确参数错误。
5. 依次发现 PADS、BADS、DISPLAY。仅 advertiser discovery 的明确产品级 404 标记为 `unavailable`；其他错误不得吞掉。
6. PADS 可用后拉取全量 Campaign metrics、每个 Campaign detail/daily Ad Group metrics、全量 Ad Group metrics及每组 Ads/Items。
7. Campaign 或 Ad Group 子查询失败时继续其他对象，记录结构化 `errors` 并将顶层状态设为 `partial`。
8. 配置、认证、网络、PADS advertiser 或 Campaign/Ad Group 主列表失败时形成 `failed` 快照；不得把敏感响应写入错误。
9. 原样保留缺失 metrics、`{}`、全零 metrics、空 daily results；不得自行用 0 补齐。
10. 生成稳定顺序和 `api_calls` 摘要；路径需脱敏，禁止 Authorization、token、secret、code。
11. 指标汇总以 API 返回的 Campaign/Ad Group `metrics_summary` 为准，不二次计算比例指标。
12. 运行：`cd tool-src && PYTHONPATH=src python3 -m unittest tests.test_ads_snapshot -v`。

**验收：** fixture 模拟 Jingjing 当前状态时，PADS available、BADS/DISPLAY unavailable、总体 success；任一子对象失败时 partial；主列表失败时 failed。

## Task 4：接入 CLI 并固定 stdout/退出码

**文件：**

- 修改：`tool-src/src/mercado_ops/cli/main.py`
- 新建测试：`tool-src/tests/test_ads_cli.py`

**步骤：**

1. 先写失败测试，通过 `build_parser()` 和 mock 编排层验证参数解析、stdout JSON 及退出码。
2. 注册二级命令 `ads snapshot`，参数为 `--store-key`、`--date-from`、`--date-to`、`--workspace-dir`。
3. `cmd_ads_snapshot` 只向 stdout 打印一次 `json.dumps(result, ensure_ascii=False, indent=2)`。
4. `success -> 0`、`failed -> 1`、`partial -> 2`；业务异常也要输出符合 schema 的 failed JSON，诊断文本不得混入 stdout。
5. argparse 自身参数错误保持既有 stderr/退出码行为。
6. 运行：`cd tool-src && PYTHONPATH=src python3 -m unittest tests.test_ads_cli -v`。
7. 执行帮助检查：`cd tool-src && PYTHONPATH=src python3 -m mercado_ops.cli.main ads snapshot --help`。

**验收：** mock 成功、局部失败和整体失败的 stdout 都能被 `json.loads` 解析，且没有前后缀文本。

## Task 5：补齐端到端 fixtures 与回归测试

**文件：**

- 新建：`tool-src/tests/fixtures/ads/advertiser-pads.json`
- 新建：`tool-src/tests/fixtures/ads/product-unavailable.json`
- 新建：`tool-src/tests/fixtures/ads/campaigns-page-1.json`
- 新建：`tool-src/tests/fixtures/ads/campaigns-page-2.json`
- 新建：`tool-src/tests/fixtures/ads/campaign-detail.json`
- 新建：`tool-src/tests/fixtures/ads/ad-groups-page-1.json`
- 新建：`tool-src/tests/fixtures/ads/ad-groups-page-2.json`
- 新建：`tool-src/tests/fixtures/ads/campaign-ad-groups-daily.json`
- 新建：`tool-src/tests/fixtures/ads/ad-group-ads-item.json`
- 新建：`tool-src/tests/fixtures/ads/ad-group-ads-family.json`

**步骤：**

1. 从已保存的脱敏探测响应抽取最小真实结构，禁止写入 token、code、secret 或完整账号凭据。
2. 覆盖 active/paused Campaign、自动/手动预算、ITEM/FAMILY/CATALOG、CLP、空结果、全零指标、字段缺失及两页分页。
3. 将 fixtures 接入 Task 2/3 测试，避免仅使用手写 mock 而遗漏真实根结构。
4. 运行 Ads 测试集合：`cd tool-src && PYTHONPATH=src python3 -m unittest tests.test_api_client_response tests.test_ads_api tests.test_ads_snapshot tests.test_ads_cli -v`。
5. 运行全量回归：`cd tool-src && PYTHONPATH=src python3 -m unittest discover tests -v`。

**验收：** 全量测试通过；现有 publish、orders、insights 和 token refresh 行为无回归。

## Task 6：独立严格审查与真实只读验收

**文件：**

- 仅在发现缺陷时修改上述生产代码与对应测试。

**步骤：**

1. 由独立 Luna Max 只读审查：端点路径、版本头、分页终止、错误分类、stdout 污染、敏感信息、无写接口。
2. 主线程逐项复核审查结论，不直接接受未经证据支持的修改建议。
3. 运行真实命令并直接管道给 `jq`：

   ```bash
   cd tool-src
   PYTHONPATH=src python3 -m mercado_ops ads snapshot \
     --store-key jingjing-mlc \
     --workspace-dir ../workspace | jq .
   ```

4. 验证命令退出码、顶层 schema、默认智利日期、PADS advertiser、Campaign/Ad Group 数量、BADS/DISPLAY unavailable。
5. 对比执行前后 workspace 文件清单及修改时间，确认没有生成 Ads 结果文件或调用写接口。
6. 对测试期间发生的 token 自动刷新，只允许现有 token 安全机制写入 token 状态；该行为不属于 Ads 结果持久化。
7. 最后再次运行 Ads 测试和全量回归。

**验收：** 真实输出是一个可解析 JSON；与已验证店铺现状一致；无敏感信息；全量测试通过；所有改动均在批准范围内。

## 执行方式

采用本会话内子 Agent 驱动：

- Luna Max 负责生产实现及高风险测试。
- Luna Medium/Low 可负责固定 fixture、机械性测试补充或只读检查。
- 主线程只负责架构约束、任务调度、差异审查、测试与真实 API 严格验证。
- 当前目录不是 Git 仓库，不执行 commit；每个任务以测试通过和主线程审查作为检查点。
