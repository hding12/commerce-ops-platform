# Paris 内容更新 BFF 修复：隔离验收证据

日期：2026-10-29  
基线：`0d720085`  
工作区：指定隔离 worktree `paris-content-bff-repair`  
范围：新 Paris 内容计划通过既有 BFF 完整上下文 PATCH；旧 Public 计划按原传输保留。

## 行为与限制

- 新读/预览固定 `transport=bff`，保存 Public 商品与 schema 指纹、完整 BFF 文档/指纹及本地变体绑定。真实只读读取确认 `/api/products/search` 的响应顶层含 `limit`、`offset`、`results`、`total`；实际页为 limit 100、offset 0、total/count 94。代码按这个已确认形状解析，不兼容 Public 的 `paging` 嵌套格式。搜索按 seller、创建时间降序、limit 100/offset 0 查询；只有第一页明确完整且 `total <= 100` 时继续。由于 BFF offset 后续页语义没有官方依据或实测，本实现拒绝不完整/超过 100 条的集合，不猜后续页偏移。
- 读取要求 Public 与 BFF 账号 seller、商品 ID、seller SKU、family/category、全部变体 ID 与 seller SKU 精确一致；BFF 文档来自现有只读上下文构建逻辑，保留 publish、schPublish、价格、媒体、状态和属性原字段。
- 目前只允许标题与确认过 before 相同的自由文本属性变更；仅应用 changes 明确指定的字段。BFF 中枚举字段含 optionId/optionName，公开资料未定义 BFF 编辑时的值/名称映射，因此枚举写入 fail closed。此限制不触发 Public fallback。
- 确认时重读 Public 与 BFF、验证指纹/绑定/冻结目标；发送前 BFF 指纹漂移归为 STALE 且不 PATCH。持久 claim 后最多一次 BFF PATCH。PATCH 后 Public 与 BFF 两视图均匹配才成功；错误或任一视图不能确认则 UNKNOWN，保留锁。对账只回读，不重发。
- 无 `transport` 的存量计划仍使用 Public 读/schema 校验、Public PATCH 与 Public-only reconcile；不会升级为 BFF 计划。

## 测试证据

自动测试使用 `/private/tmp/paris-content-bff-test/{data,secrets}`，Python 缓存写入关闭，只使用 synthetic fixture。父代理另按既有授权做了只读 BFF 搜索核验以确定响应 envelope；未执行生产写入，未读取或输出凭证/secrets，未把生产商品内容复制到测试或文档。

1. 命令：

   ```sh
   COMMERCE_OPS_DATA_ROOT=/private/tmp/paris-content-bff-test/data \
   COMMERCE_OPS_SECRETS_ROOT=/private/tmp/paris-content-bff-test/secrets \
   PYTHONDONTWRITEBYTECODE=1 \
   PYTHONPATH=commerce-ops/src:paris-ops/tool-src/src:product-core/tool-src/src:product-ingest/src \
   /Users/huangweiding/Documents/CodexProject/mercado-ops/commerce-ops/.venv/bin/python \
   -m pytest -q commerce-ops/tests/test_paris_content.py \
   paris-ops/tool-src/tests/test_paris_content_bff.py \
   paris-ops/tool-src/tests/test_v2_paris_content.py \
   commerce-ops/tests/test_machine_paris_content.py -p no:cacheprovider
   ```

   结果：退出码 0，46 passed，4.46s；仅有既存 Starlette/httpx 弃用警告。

覆盖包括：完整 16 变体上下文与价格/媒体保留、真实形状的文本和非目标枚举属性深拷贝、只读第一页完整性门禁、BFF 指纹漂移零发送、单次 PATCH、双视图单侧差异返回不匹配、持久化幂等/UNKNOWN/只读对账、旧 Public 计划原路径及旧 UNKNOWN 对账不调用 BFF。

初次 `uv run --project commerce-ops` 试验因隔离 worktree 文件系统策略无法创建 `.venv` / editable build `egg-info`，退出码 2；随后复用机器上已有的只读 Python 环境并通过 `PYTHONPATH` 指向当前 worktree 源码，不在 worktree 写测试缓存。

## 尚未验证

- 官方 OpenAPI 1.0.11 未说明 BFF API 的稳定性、条件更新、幂等或完整枚举更新格式；BFF 已有 SOP/Adapter 与本地 synthetic fixtures 只作为历史实现证据。写入 UNKNOWN 仍需只读核对。
- `offset=0` 完整一页之外的 BFF 搜索分页语义未验证，因此集合超过 100 条暂时不可用。
- 未执行真实浏览器、真实渠道写入、部署、凭证签发或生产验证；由主代理另行验收与安排。

不变量/越界检查：仅改隔离 worktree 内任务合同允许的源码、定向测试及两份指定文档；无 schema、权限 scope、公开路由、生产 gate 或旧 UNKNOWN 自动重试变更。无生产写入，未访问真实凭证/secrets。

## 主代理部署与受控运营续验

- 主代理审查提交 `59cb4afb` 与 `a214fcb7`；现有四文件部署前哈希与基线一致。五文件初次部署和后续单文件响应解析修复均保存备份、核验哈希，Web/Worker 重启后 active；未改凭证、scope 或生产门禁。
- 真实只读请求暴露 BFF 分页元数据位于根对象；先以合成顶层响应复现失败，再修复。最终内容与机机回归共 46 passed，exit 0。
- 一个此前未执行修改的授权目标经重新 read/preview/confirm，发送一次 BFF PATCH。目标仅标题、描述、材质和成分；尺码指南保留，没有新增成分比例。Public 完整内容投影无差异，BFF 目标四字段亦无差异。
- BFF 读回的 32 张图片地址和顺序与冻结文档相同；仅媒体 name/hash/isNew 元数据有差异（hash=null、isNew=true 变成缺失，name 变化）。价格、状态、发布标志和其余字段无差异。原始图片未下载，真实业务响应未复制进本文或测试。
- 商品目标内容已生效，但计划仍 UNKNOWN：没有将元数据差异忽略、没有放宽成功条件或重发。已有另一个 Public UNKNOWN 计划只读对账仍有原四字段差异，继续保留锁。
- 当前证据只能证明该目标内容与关键非目标字段的回读结果；仓库及已阅官方资料未找到 BFF hash/isNew/name 变化的正式语义，不能据此取消 UNKNOWN 保护。

## 用户授权的一次人工恢复续验

- 用户明确授权旧 Public UNKNOWN 的一次受控人工恢复，并确认旧请求迟到风险。提交 `bcc66542` 新增 Admin CLI/Application 恢复记录，复用原共享锁、维护门禁、CAS、幂等及原子审计；未扩展机器权限。
- 定向命令：`COMMERCE_OPS_DATA_ROOT=/private/tmp/paris-content-recovery-test/data COMMERCE_OPS_SECRETS_ROOT=/private/tmp/paris-content-recovery-test/secrets PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=commerce-ops/src:paris-ops/tool-src/src:product-core/tool-src/src:product-ingest/src /Users/huangweiding/Documents/CodexProject/mercado-ops/commerce-ops/.venv/bin/python -m pytest -q commerce-ops/tests/test_paris_content_recovery.py commerce-ops/tests/test_paris_content.py commerce-ops/tests/test_machine_paris_content.py commerce-ops/tests/test_published_content_repository.py -p no:cacheprovider`，43 passed、exit 0，两个既有弃用警告。CLI help 与 diff check 均 exit 0。
- 主代理完成代码、写集、状态机和故障恢复审查；部署四个源码文件前核验生产基线，安装备份后 Web/Worker 均 active。部署清单与提交源码 SHA256 一致。
- Admin CLI 以服务身份读取最新快照并生成预览，主代理核对仅原四字段变化及尺码指南保留后，使用显式风险确认参数执行一次 BFF PATCH。
- 写后 Public 完整投影差异为空，BFF 无非媒体字段差异；媒体仅 name/hash/isNew 共 96 个差异路径，图片地址和位置不变。授权的两个目标链接文案均已生效；不据此声称 BFF 媒体元数据语义已确定。
- 恢复记录保持 UNKNOWN；原 Public 行前后完整相等、原 UNKNOWN 历史与锁保持，不伪称旧请求成功、不再次写入。未修改商品库、库存、类目、SKU 身份或主动更换图片。测试仅合成数据；未读取凭证正文、未复制真实商品响应至证据或 fixture。
