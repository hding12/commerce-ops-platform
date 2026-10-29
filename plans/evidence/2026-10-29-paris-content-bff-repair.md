# Paris 内容更新 BFF 修复：隔离验收证据

日期：2026-10-29  
基线：`0d720085`  
工作区：指定隔离 worktree `paris-content-bff-repair`  
范围：新 Paris 内容计划通过既有 BFF 完整上下文 PATCH；旧 Public 计划按原传输保留。

## 行为与限制

- 新读/预览固定 `transport=bff`，保存 Public 商品与 schema 指纹、完整 BFF 文档/指纹及本地变体绑定。BFF 搜索按 seller、创建时间降序、limit 100/offset 0 查询；只有第一页明确完整且 `total <= 100` 时继续。由于 BFF offset 后续页语义没有官方依据或实测，本实现拒绝不完整/超过 100 条的集合，不猜后续页偏移。
- 读取要求 Public 与 BFF 账号 seller、商品 ID、seller SKU、family/category、全部变体 ID 与 seller SKU 精确一致；BFF 文档来自现有只读上下文构建逻辑，保留 publish、schPublish、价格、媒体、状态和属性原字段。
- 目前只允许标题与确认过 before 相同的自由文本属性变更；仅应用 changes 明确指定的字段。BFF 中枚举字段含 optionId/optionName，公开资料未定义 BFF 编辑时的值/名称映射，因此枚举写入 fail closed。此限制不触发 Public fallback。
- 确认时重读 Public 与 BFF、验证指纹/绑定/冻结目标；发送前 BFF 指纹漂移归为 STALE 且不 PATCH。持久 claim 后最多一次 BFF PATCH。PATCH 后 Public 与 BFF 两视图均匹配才成功；错误或任一视图不能确认则 UNKNOWN，保留锁。对账只回读，不重发。
- 无 `transport` 的存量计划仍使用 Public 读/schema 校验、Public PATCH 与 Public-only reconcile；不会升级为 BFF 计划。

## 测试证据

测试使用 `/private/tmp/paris-content-bff-test/{data,secrets}`，Python 缓存写入关闭；没有读取或修改真实运行态、secrets、credentials、生产商品数据或渠道接口。

1. 命令：

   ```sh
   COMMERCE_OPS_DATA_ROOT=/private/tmp/paris-content-bff-test/data \
   COMMERCE_OPS_SECRETS_ROOT=/private/tmp/paris-content-bff-test/secrets \
   PYTHONDONTWRITEBYTECODE=1 \
   PYTHONPATH=commerce-ops/src:paris-ops/tool-src/src:product-core/tool-src/src:product-ingest/src \
   /Users/huangweiding/Documents/CodexProject/mercado-ops/commerce-ops/.venv/bin/python \
   -m pytest -q commerce-ops/tests/test_paris_content.py \
   paris-ops/tool-src/tests/test_paris_content_bff.py \
   paris-ops/tool-src/tests/test_v2_paris_content.py -p no:cacheprovider
   ```

   结果：退出码 0，42 passed，4.29s。

2. 命令：

   ```sh
   COMMERCE_OPS_DATA_ROOT=/private/tmp/paris-content-bff-test/data \
   COMMERCE_OPS_SECRETS_ROOT=/private/tmp/paris-content-bff-test/secrets \
   PYTHONDONTWRITEBYTECODE=1 \
   PYTHONPATH=commerce-ops/src:paris-ops/tool-src/src:product-core/tool-src/src:product-ingest/src \
   /Users/huangweiding/Documents/CodexProject/mercado-ops/commerce-ops/.venv/bin/python \
   -m pytest -q commerce-ops/tests/test_machine_paris_content.py -p no:cacheprovider
   ```

   结果：退出码 0，4 passed，1.69s；仅有既存 Starlette/httpx 弃用警告。

覆盖包括：完整 16 变体上下文与价格/媒体保留、真实形状的文本和非目标枚举属性深拷贝、只读第一页完整性门禁、BFF 指纹漂移零发送、单次 PATCH、双视图单侧差异返回不匹配、持久化幂等/UNKNOWN/只读对账、旧 Public 计划原路径及旧 UNKNOWN 对账不调用 BFF。

初次 `uv run --project commerce-ops` 试验因隔离 worktree 文件系统策略无法创建 `.venv` / editable build `egg-info`，退出码 2；随后复用机器上已有的只读 Python 环境并通过 `PYTHONPATH` 指向当前 worktree 源码，不在 worktree 写测试缓存。

## 尚未验证

- 官方 OpenAPI 1.0.11 未说明 BFF API 的稳定性、条件更新、幂等或完整枚举更新格式；BFF 已有 SOP/Adapter 与本地 synthetic fixtures 只作为历史实现证据。写入 UNKNOWN 仍需只读核对。
- `offset=0` 完整一页之外的 BFF 搜索分页语义未验证，因此集合超过 100 条暂时不可用。
- 未执行真实浏览器、真实渠道写入、部署、凭证签发或生产验证；由主代理另行验收与安排。

不变量/越界检查：仅改隔离 worktree 内任务合同允许的源码、定向测试及两份指定文档；无 schema、权限 scope、公开路由、生产 gate 或旧 UNKNOWN 自动重试变更。未访问真实敏感路径，未访问或修改生产数据。
