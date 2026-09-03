# 商品详情中文信息架构与库存实施计划

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** 在不迁移 `product.json` 库存字段、不引入平台概念的前提下，建立 canonical 变体总库存、可追溯流水、CLI/API 共用服务，以及商品详情中文六区信息架构。

**Architecture:** 库存由 `tool-src` 的 domain、service 和 SQLite repository 分层实现，CLI 与 App API 只调用同一 service；App 通过 read model 展示商品 JSON、素材和库存事实，但不直接写 SQLite。商品详情页拆为身份栏、只读商品素材库、库存、主图版本、详情图、属性和诊断六个职责区，保留现有主图状态机并让详情图独立编辑。

**Tech Stack:** Python 3.12 标准库 `sqlite3`、SQLite WAL/`user_version`/Backup API、现有 FastAPI/Jinja 页面、现有 Python pytest、Node drag 测试；不增加数据库依赖。

---

## 执行边界

- 本计划在项目根 `/Users/huangweiding/Documents/CodexProject/mercado-ops/product-core` 执行。
- 当前目录不是 Git 仓库；执行本计划时不运行 `git` 命令、不初始化 Git、不设置 Commit 步骤。
- 本次只创建本计划文件；当前回合不修改生产代码、不运行测试、不启动服务器。
- 所有未来测试、CLI 演练、API 演练和浏览器验收都使用临时 workspace 与临时 SQLite，禁止写正式 `workspace/state`；读操作也不得为了查询而创建临时 DB。
- 正式库存唯一源固定为 `${PRODUCT_CORE_WORKSPACE_DIR}/state/inventory/inventory.sqlite3`。
- `tool-src/src/runtime/paths.py` 当前不读取 `PRODUCT_CORE_WORKSPACE_DIR`，App config 已读取；Task 1 先用测试统一两者，默认路径仍为项目下的 `workspace`。
- `product.json` 不迁移、不保存库存；商品标题、属性、素材注册表和主图版本仍由商品 JSON 管理。
- canonical variant 只读取 `product.catalog_model` 且 `schema_version=2` 的 `styles[].colors[].sizes[].variant_key`；`catalog_structure` 永远不是库存权威源。
- App 不直写 SQLite；CLI 与 API 共用 `tool-src` 的 inventory domain/service/repository 和稳定错误码。
- 每个 Task 的失败命令和通过命令都是实施阶段命令，不在本回合运行；每条 `Run` 都独立包含 `cd` 和所需环境变量。

## 阻断停止条件

- restore 无法取得 exclusive lock、legacy 库存字段 preflight 命中、正式 products/inventory hash 变化、出现任何新增 warning、或浏览器验收仍为 pending，任一项都阻断完成，不得标记验收成功。

## 阶段依赖与冲突写集

### 串行依赖

1. Task 1 先冻结 workspace 路径契约，Task 2 才能确定 canonical 输入和测试 fixture 的边界。
2. Task 2 先定义模型、错误码和 canonical reader，Task 3 才能把数据库列和 repository 返回值固定下来。
3. Task 3 先完成 schema、WAL、迁移和读写原语，Task 4 才能在同一事务上实现调整 service。
4. Task 4 的事务与幂等行为是 Task 5 reconcile、Task 6 Doctor、Task 8 CLI 和 Task 9 API 的共同基础。
5. Task 5 先定义变体生命周期，Task 6 才能准确报告缺失、孤立和 archived 状态。
6. Task 7 依赖稳定 schema 与 Doctor，Task 8 才能暴露安全的备份/恢复相关命令或输出。
7. Task 8 依赖 service 的稳定调用契约；Task 9 依赖相同契约装配 API。
8. Task 10 必须先把库存 read model 和管理封面 view model 固定，Task 11-13 才能只消费 view model，不在模板推导业务事实。
9. Task 11-13 必须按顺序修改 `product_detail.html`、`product_detail.js` 和相关 CSS；Task 14 只能在三者均完成后做全量回归和浏览器验收。

### 冲突写集

- `tool-src/src/cli/main.py` 只在 Task 8 修改；Task 1-7 通过 domain/service/repository 测试，不提前改 CLI。
- `app-src/src/product_core_app/main.py` 只在 Task 9 修改；App 装配集中完成，避免 router/service 半装配状态。
- `app-src/src/product_core_app/web/templates/product_detail.html` 由 Task 11、Task 12、Task 13 串行修改；后一个 Task 必须基于前一个 Task 的模板结构，不并行编辑。
- `app-src/src/product_core_app/web/static/product_detail.js` 由 Task 11 创建，Task 12、Task 13 串行修改；Node `.mjs` 只加载这一份静态行为实现。
- `app-src/src/product_core_app/services/product_read_model_service.py` 在 Task 10 完成库存/身份 view model；Task 13 只消费字段，不重复读取 product JSON，也不再修改该文件。
- `tool-src/src/runtime/paths.py` 只在 Task 1 修改；Task 7 复用既有路径 helper，不再形成第二套 workspace 解析。
- `app-src/src/product_core_app/config.py` 只在 Task 1 修改；Task 9 只 Verify `AppConfig.inventory_db_path`，不再修改 config。
- 既有 hero/media 状态机只由 Task 13 统一收口；商品资料 Gallery 在 Task 11 严格只读，不能从 Gallery 调用 media 写接口。

## Task 1: 基线和统一 workspace 路径契约

**Files:**
- Modify: `tool-src/src/runtime/paths.py`, `app-src/src/product_core_app/config.py`
- Create: `tool-src/tests/test_inventory_paths.py`, `app-src/tests/test_inventory_workspace.py`

**失败测试：**
- 测试设置临时 `PRODUCT_CORE_WORKSPACE_DIR`，断言 tool runtime 与 App config 得到同一 workspace；断言 `state/inventory/inventory.sqlite3`、`backups/inventory/`、`logs/inventory/`、`tmp/inventory/`、`exports/inventory/` 均从该根派生。
- 测试未设置环境变量时仍得到项目默认 `product-core/workspace`，不改变既有产品路径。

**失败命令/预期：**
- Run: `cd tool-src && ../.venv/bin/python -m pytest -q tests/test_inventory_paths.py::test_env_workspace_is_shared_by_tool_and_app`
- Expected: FAIL，因为 `runtime.paths.workspace_root()` 当前固定返回项目下 `workspace`，与 App config 不一致。

**最小实现：**
1. 在 tool runtime 中集中读取 `PRODUCT_CORE_WORKSPACE_DIR`，空值回退到现有默认 workspace；对路径做 `expanduser`/绝对化，但不写死开发机路径。
2. 暴露 inventory DB、inventory backup、inventory log、inventory tmp、inventory export 的派生 helper；DB 路径必须精确为 `${workspace}/state/inventory/inventory.sqlite3`。
3. 让 App config 使用同一默认/环境变量语义，并提供只读 `inventory_db_path` 或等价派生属性；不在 config 中创建数据库。
4. 测试通过 `tmp_path` 和环境变量隔离，不创建正式 `workspace/state`。

**通过命令/预期：**
- Run: `cd tool-src && ../.venv/bin/python -m pytest -q tests/test_inventory_paths.py`
- Expected: PASS，默认路径和临时 workspace 路径均符合契约。
- Run: `cd app-src && ../.venv/bin/python -m pytest -q tests/test_inventory_workspace.py`
- Expected: PASS，App 与 tool 对同一临时 workspace 的解析一致。

**验证检查点：**
- `PRODUCT_CORE_WORKSPACE_DIR` 改变时只有临时 workspace 受影响。
- 未设置环境变量的既有路径保持不变。
- 代码中没有第二个固定 SQLite 路径，也没有把 inventory 路径写入 `product.json`。

## Task 2: inventory domain、errors、reason codes 和 canonical variant reader

**Files:**
- Create: `tool-src/src/core/inventory/__init__.py`, `tool-src/src/core/inventory/models.py`, `tool-src/src/core/inventory/canonical_variants.py`
- Create: `tool-src/tests/test_inventory_canonical_variants.py`, `tool-src/tests/test_inventory_models.py`

**失败测试：**
- 用最小 product fixture 覆盖 schema v2、多 style、多 color、多 size、重复/缺失 `variant_key`、非 v2 和缺失 `catalog_model`。
- 断言 reader 只输出 `(product_key, style_key, variant_key)` 及原语言展示值，完全忽略同 fixture 中故意不一致的 `catalog_structure`。
- 断言 `on_hand` 非负、revision 为正整数、direction 仅 `increase/decrease`，reason 不在受控集合时返回 `invalid_reason`；错误对象包含稳定 `code`、中文 `message` 和可选 `details`。

**失败命令/预期：**
- Run: `cd tool-src && ../.venv/bin/python -m pytest -q tests/test_inventory_canonical_variants.py tests/test_inventory_models.py`
- Expected: FAIL，inventory 模型、错误码和 canonical reader 尚不存在。

**最小实现：**
1. 定义不可变 canonical variant、balance、movement、adjustment result、reconcile plan/report 的轻量模型；展示 label 保留产品原语言。
2. 定义初始受控 reason code 与中文标签：`opening_balance/期初库存`、`purchase_receipt/采购入库`、`customer_return/客户退回`、`stock_count/盘点调整`、`manual_correction/人工修正`、`damage/破损`、`loss/丢失`、`other/其他`；本阶段 reason 与 direction 不做额外组合限制。
3. 定义稳定错误码，至少包含 `invalid_request`、`unknown_product`、`unknown_variant`、`invalid_delta`、`negative_inventory`、`invalid_reason`、`idempotency_conflict`、`concurrency_conflict`、`inventory_not_initialized`、`inventory_integrity_error`、`internal_error`。
4. reader 先验证 `catalog_model.schema_version == 2`，沿 `styles -> colors -> sizes` 提取 `variant_key`；不回退 `catalog_structure`，结构不满足时返回可诊断错误。
5. 对重复 canonical key、空 key、非法节点形状做确定性报错，不能静默覆盖；reader 不修改传入 product dict。

**通过命令/预期：**
- Run: `cd tool-src && ../.venv/bin/python -m pytest -q tests/test_inventory_canonical_variants.py tests/test_inventory_models.py`
- Expected: PASS，所有 fixture 的来源、错误码和不变量稳定。

**验证检查点：**
- 搜索实现时只看到 `product.catalog_model` 作为库存变体输入。
- `catalog_structure` 变化不会改变 canonical variant 集合。
- reason 的机器值与中文 UI 标签分离；产品内容不会被翻译或改写。

## Task 3: sqlite3 schema 和 repository

**Files:**
- Create: `tool-src/src/runtime/inventory_repository.py`, `tool-src/tests/test_inventory_repository.py`

**失败测试：**
- 测试临时 DB 的 `user_version`、WAL journal mode、迁移幂等和首次创建目录。
- 测试 summary/movements/Doctor 等只读 repository 调用在 DB 不存在时不创建目录、DB、WAL 或 SHM；缺 balance 的 adjust 场景留给 Task 4 验证 `inventory_not_initialized`。
- 测试 `inventory_balances` 的 product/style/variant 复合主键、非负 `on_hand`、active/archived 与 `archived_at` 一致性、正 revision。
- 测试 `inventory_movements` 的正 delta、方向公式、非负前后数量、 `(product, style, variant, idempotency_key)` 唯一键及 append-only repository API。
- 测试异常写入回滚、product JSON hash 不变，并验证普通读/写持 shared operation lock 时 restore 的 exclusive lock 会超时并返回稳定 `concurrency_conflict`。

**失败命令/预期：**
- Run: `cd tool-src && ../.venv/bin/python -m pytest -q tests/test_inventory_repository.py`
- Expected: FAIL，repository、schema migration 和约束尚未实现。

**最小实现：**
1. repository 接受显式 `workspace_dir` 或 `db_path`，默认只通过 Task 1 path helper 取得正式路径；测试必须传临时路径；连接分为不创建 DB 的 read-only probe 与明确写入/初始化连接。
2. 使用 Python 3.12 标准库 `sqlite3` 与 `fcntl.flock`（当前 macOS/Linux 本地环境）：DB 已存在时所有 repository 连接在整个操作期间持 `LOCK_SH`，restore 以带 deadline 的非阻塞 `LOCK_EX` 独占同一 `state/inventory/inventory.lock`；超时统一为 `concurrency_conflict`。
3. 创建 `inventory_balances` 与 `inventory_movements`，精确实现复合键、CHECK、唯一幂等键和 UTC 时间列；movement 没有业务 update/delete 方法。
4. 提供读取商品余额、流水、总数、幂等记录、revision 和 schema 状态的最小接口；读接口使用 `query_only`/存在性检查，DB 不存在时返回未初始化，不创建目录或文件；写入接口接受 service 已校验的数据。
5. 迁移和首次目录创建不触碰 `product.json`；异常必须回滚，不留下半个 movement 或 balance。

**通过命令/预期：**
- Run: `cd tool-src && ../.venv/bin/python -m pytest -q tests/test_inventory_repository.py`
- Expected: PASS，schema、WAL、user_version、约束和事务回滚全部通过。

**验证检查点：**
- 复合主键保证一个 canonical variant 一条 balance。
- movement 只能追加；重复幂等键不能产生第二条流水。
- schema version 与应用 schema 常量一致，未来迁移可重复执行。
- App 启动和所有只读查询不创建 inventory DB/WAL/SHM；只有 reconcile apply 或明确初始化写操作允许创建。

## Task 4: adjust service

**Files:**
- Create: `tool-src/src/core/inventory/service.py`; Modify: `tool-src/src/runtime/inventory_repository.py`; Create: `tool-src/tests/test_inventory_service.py`

**失败测试：**
- 覆盖增加、减少、恰好归零、正整数 delta、缺失 reason、非法 direction、未知商品、未知 canonical variant、负库存拦截。
- 覆盖幂等唯一范围为 `(product_key, style_key, variant_key, idempotency_key)`：同一 key 在不同 variant 可独立使用；同一 variant 内同 key 只有完整规范化请求相同才 replay。
- 请求指纹明确包含 product/style/variant、delta、direction、reason、note、actor 和调用方提交的正整数 `expected_revision`；同 key 改变 expected_revision 或任一其他字段均为 `idempotency_conflict`。
- replay 先用既有 movement 的 `revision_after - 1` 还原首次 expected_revision 并比较完整请求；完全相同则返回原结果，即使当前 balance revision 已继续变化也不失败。
- 覆盖 expected_revision 正确更新、旧 revision 返回 `concurrency_conflict`，失败时 balance、movement 和 revision 均不改变。

**失败命令/预期：**
- Run: `cd tool-src && ../.venv/bin/python -m pytest -q tests/test_inventory_service.py`
- Expected: FAIL，调整入口和原子事务 service 尚不存在。

**最小实现：**
1. service 先读取商品并确认 variant 属于当前 `catalog_model`；缺少 balance 不自动建档，返回 `inventory_not_initialized`，只有 reconcile apply/明确初始化写操作建档。
2. 要求 `expected_revision` 为调用方必填正整数，并将 product/style/variant、delta、direction、reason、note、actor、idempotency key、expected_revision 全部规范化。
3. 用 `BEGIN IMMEDIATE` 写事务；事务内第一步按四元 key 查既有 movement，以其字段和 `revision_after - 1` 还原首次请求。完整相同立即 replay，任一字段不同返回 `idempotency_conflict`，两者都不读取当前 revision 作重放判定。
4. 只有不存在既有 movement 的新请求才读取 balance，要求当前 revision 等于提交的 expected_revision，计算非负结果、插入 movement，并以 `UPDATE ... WHERE product/style/variant AND revision = expected_revision` 做 CAS；影响行数非 1 时回滚为 `concurrency_conflict`。
5. 捕获四元唯一键竞争后回滚并重新读取 movement，再按相同还原规则决定 replay 或 `idempotency_conflict`；任一异常都不能留下半条流水。
6. product JSON 只读，不把余额或流水写回商品文件；任一异常回滚并映射为 Task 2 稳定错误码。

**通过命令/预期：**
- Run: `cd tool-src && ../.venv/bin/python -m pytest -q tests/test_inventory_service.py`
- Expected: PASS，事务、幂等、revision 和错误映射全部稳定。

**验证检查点：**
- 调整的四个写动作在同一事务中，没有先更新余额再补流水的窗口。
- 重放不会新增 movement 或 revision；提交不同 expected_revision 的同键请求不会 replay。
- API/CLI 未来只调用 service，不复制一份库存业务逻辑。

## Task 5: reconcile 生命周期

**Files:**
- Modify: `tool-src/src/core/inventory/service.py`, `tool-src/src/core/inventory/canonical_variants.py`, `tool-src/src/runtime/inventory_repository.py`; Create: `tool-src/tests/test_inventory_reconcile.py`

**失败测试：**
- 新 canonical variant 出现在商品模型时，reconcile 计划新增 active balance，`on_hand=0`、`revision=1`。
- 当前模型移除非零余额时必须阻断；移除零余额时只 archive、填写 UTC `archived_at`，不删除 balance 或 movement。
- 已归档 key 再次出现时，默认报告需要显式 reconcile，不能静默复活；只有 `--apply`/等价 apply 调用才恢复 active，并保留历史 revision/movement。
- 默认 dry-run 不写 DB；apply 后再次执行 dry-run 得到空计划或明确无变更；不存在 inventory DB 时 dry-run 也不创建它。

**失败命令/预期：**
- Run: `cd tool-src && ../.venv/bin/python -m pytest -q tests/test_inventory_reconcile.py`
- Expected: FAIL，当前没有生命周期差异计算、dry-run/apply 边界或 archived 规则。

**最小实现：**
1. 用当前 `catalog_model` canonical 集合和数据库 active/archived balance 集合计算新增、移除、孤立和重现四类计划。
2. `reconcile` 默认只返回计划；`apply=False` 严禁 INSERT/UPDATE；`apply=True` 在单事务中创建新 balance、归档零余额、恢复显式允许的 archived key。
3. 非零移除返回稳定阻断错误并保留数据库原状；同 key 重现必须显式标记 restore/reconcile，不允许商品读取时自动复用。
4. reconcile 只处理库存 canonical 生命周期，不读取或修改主图版本、详情图或其他 media 状态；media compatibility 由既有 media 逻辑独立负责。

**通过命令/预期：**
- Run: `cd tool-src && ../.venv/bin/python -m pytest -q tests/test_inventory_reconcile.py`
- Expected: PASS，dry-run 无写入、apply 生命周期和重现规则全部符合规格。

**验证检查点：**
- `product.json` 的 mtime/hash 在 reconcile dry-run 和 apply 后都不变。
- 删除只归档 balance，不删除流水。
- total 只汇总当前 canonical 集合对应的 active balances，不汇总孤立/归档记录。

## Task 6: Doctor

**Files:**
- Create: `tool-src/src/core/inventory/doctor.py`, `tool-src/tests/test_inventory_doctor.py`; Modify: `tool-src/src/runtime/inventory_repository.py`

**失败测试：**
- 构造缺失 balance、孤立 active balance、负数/非法 status、重复幂等键、movement 前后公式错误、方向错误、revision 不连续和派生总数不一致的临时 DB。
- 断言 Doctor 报告稳定错误码、product/style/variant key、问题详情、检查时间和修复建议，并能区分阻断问题与 warning。
- 断言不存在 DB 时 Doctor 不创建目录/DB/WAL/SHM；已存在 DB 时启用 `query_only`，连接关闭后比较逻辑表内容/SQL dump hash、movement/balance 行数和 product JSON hash，不要求原始 WAL/SHM 文件逐字节不变。

**失败命令/预期：**
- Run: `cd tool-src && ../.venv/bin/python -m pytest -q tests/test_inventory_doctor.py`
- Expected: FAIL，Doctor 和只读完整性检查尚不存在。

**最小实现：**
1. Doctor 读取当前 canonical 集合、balance、movement 和 schema，不调用任何写入 repository 方法；DB 不存在返回只读 `inventory_not_initialized`，不初始化。
2. 检查缺失、孤立、负数、status/archived_at、重复幂等、流水公式、quantity 连续性、revision 与派生 total。
3. 以稳定排序输出 issues，错误码不包含随机文本；每项提供中文 message、details 和建议使用 reconcile/人工检查的 action。
4. 提供 `has_blocking_issues` 与稳定 JSON/文本序列化，`inventory_not_initialized` 和 integrity error 的语义不混淆。
5. 连接设置 `PRAGMA query_only=ON`，显式关闭后再由验收脚本生成 SQL dump/hash；SQLite `integrity_check` 作为独立命令验证，不由 Doctor 伪造。

**通过命令/预期：**
- Run: `cd tool-src && ../.venv/bin/python -m pytest -q tests/test_inventory_doctor.py`
- Expected: PASS，正常 DB 通过，注入损坏事实能稳定报告且不写入。

**验证检查点：**
- CLI/API 可把 Doctor 结果映射为退出码/HTTP read-only response，但不能自动修复。
- 报告中的内部键只在诊断/CLI JSON 中出现，不进入普通身份栏。

## Task 7: Backup/restore

**Files:**
- Create: `tool-src/src/core/inventory/backup.py`, `tool-src/tests/test_inventory_backup.py`; Modify: `tool-src/src/runtime/inventory_repository.py`

**失败测试：**
- 在临时 workspace 以 WAL 模式写入余额和流水，备份期间保持连接，验证备份能通过 SQLite Backup API 一致快照读取。
- 断言备份目录为 `backups/inventory/<timestamp>/inventory.sqlite3` 和 `manifest.json`；manifest 包含 schema version、backup time、file size、SHA256，hash/size 不匹配时不标记成功。
- 断言备份不把 live `-wal`/`-shm` 复制为事实；恢复先写 `tmp/inventory/<operation_id>/`，运行 Doctor，确认后原子替换，替换前保留现库备份。
- 断言备份/恢复日志写入 `logs/inventory/`，不修改 product JSON；不存在 DB 的 read-only backup probe 不创建 DB，restore 只有明确写操作才允许初始化。
- 以普通 repository 读取和写入分别持有 shared `fcntl.flock`，验证 restore 的 exclusive lock 超时拒绝，现库逻辑内容、行数和 product hash 保持不变。

**失败命令/预期：**
- Run: `cd tool-src && ../.venv/bin/python -m pytest -q tests/test_inventory_backup.py`
- Expected: FAIL，Backup API、manifest 校验和临时恢复预演尚不存在。

**最小实现：**
1. repository 使用短连接并在每个读写操作结束显式关闭；用 `sqlite3.Connection.backup()` 生成一致 snapshot，显式处理 WAL checkpoint/连接关闭顺序，但不把 live WAL/SHM 作为备份文件。
2. 写 manifest 前完成目标文件大小与 SHA256 计算；任何校验失败都删除/标记失败 staging 结果，不报告成功。
3. restore 对 Task 3 的同一 lock 文件调用 `fcntl.flock(fd, LOCK_EX | LOCK_NB)` 并按固定 timeout/deadline 重试；任何 shared holder 未释放都返回稳定 `concurrency_conflict`，随后关闭自身连接并在同 filesystem staging 验证 manifest/Doctor。
4. 原子替换前用 Backup API 一致备份当前库；替换时隔离/移除旧 `-wal`/`-shm`，不得让旧日志重放到新库；失败时保留现库并回滚 staging/lock。
5. 所有时间使用 UTC、目录名 operation/timestamp 可追踪；日志只记录元信息与结果，不写敏感产品内容。

**通过命令/预期：**
- Run: `cd tool-src && ../.venv/bin/python -m pytest -q tests/test_inventory_backup.py`
- Expected: PASS，在线备份、manifest、预演恢复、Doctor gate 和原子替换全部通过。

**验证检查点：**
- manifest 的 SHA256 对应快照文件，不对应活跃库的 WAL/SHM。
- restore 的 Doctor 是只读 gate；未通过不得替换正式库。
- 有并发连接占用时 restore 明确拒绝，不等待重试占用端口/数据库；现库 hash、行数和 product hash 不变。
- 测试输出明确显示正式 workspace 未被访问。

## Task 8: argparse CLI

**Files:**
- Modify: `tool-src/src/cli/main.py`; Create: `tool-src/tests/test_inventory_cli.py`

**失败测试：**
- 参数归属精确为：reconcile/show/movements/doctor 必填 `--product-key`；adjust 另必填 style/variant/delta/direction/reason/actor/idempotency/`--expected-revision` 正整数；backup 是全库且无 product-key；restore 必填 `--manifest <path>`，默认只验证/预演，只有 `--apply` 替换。
- movements 参数为 `--limit` 默认 50、最大 200，`--offset >= 0`，UTC `--from/--to`；结果按 `occurred_at DESC, movement_id DESC` 稳定排序。
- 退出码固定为：0 成功；1 无子命令并显示帮助；2 argparse 语法错误、参数/领域冲突、Doctor 阻断、restore 拒绝。reconcile dry-run 有 blocking 返回 2，无 blocking 返回 0。
- 断言 CLI 读取同一个 `PRODUCT_CORE_WORKSPACE_DIR` 下的 products 与 inventory DB；inventory 命令不接受造成一半覆盖的 `--products-root`，或者明确拒绝该组合，不得一边改 product root、一边仍写默认 DB。
- 断言 CLI handler 不执行余额 SQL，只构造 repository 依赖并调用 service、Doctor 或 backup facade；临时 `PRODUCT_CORE_WORKSPACE_DIR` 隔离所有测试。

**失败命令/预期：**
- Run: `cd tool-src && ../.venv/bin/python -m pytest -q tests/test_inventory_cli.py`
- Expected: FAIL，parser 没有 inventory 命令，dispatch 和中文错误输出尚不存在。

**最小实现：**
1. 在现有 `build_parser()` 增加顶层 inventory 和七个子命令，在 `_command_path()` 增加 `inventory_command`，并让 `_command_path`、parser、`main()` dispatch、异常映射和上述参数归属保持一致。
2. handler 只组装 request、构造显式 repository 依赖并调用 inventory service、Doctor 或 backup facade；handler 不直接执行余额写 SQL、不复制事务逻辑。
3. `reconcile` 默认 dry-run，blocking 决定 0/2；`doctor` 永远只读；`adjust` 强制 expected revision 并返回 movement_id、前后数量、revision、replayed。
4. `backup` 对全库调用 Backup API facade 且拒绝 product-key；`restore --manifest` 默认 validate/Doctor 预演，只有 `--apply` 调用 lock、当前库备份和原子替换。
5. inventory 命令统一从 `PRODUCT_CORE_WORKSPACE_DIR` 派生 products 和 DB；不新增半覆盖的 `--products-root` 语义。复用现有 `main()` 异常边界，不改变旧命令默认行为。
6. CLI fixture 用临时 workspace、临时 product JSON 和临时 SQLite；显式关闭连接后才比较 hash，正式 workspace 不被初始化。

**通过命令/预期：**
- Run: `cd tool-src && ../.venv/bin/python -m pytest -q tests/test_inventory_cli.py`
- Expected: PASS，七个命令的参数归属、0/1/2 退出码、分页排序、中文/JSON 输出、dry-run/apply 和错误映射稳定。

**验证检查点：**
- CLI 与 API 后续调用同一 service，不存在 CLI-only 的余额更新代码。
- 同一 variant 同幂等 key 同指纹 replay，不因当前 expected revision 已变化失败；不同 variant 可独立使用同一 key；不同指纹冲突且不写新流水。
- `_command_path`、parser、dispatch、异常映射和 `--json` schema 一致；backup/restore 均是 facade 调用。
- 正式 workspace/state 没有任何测试产物。

## Task 9: App 装配与 inventory API

**Files:**
- Modify: `app-src/src/product_core_app/main.py`; Verify: `app-src/src/product_core_app/config.py`; Create: `app-src/src/product_core_app/api/routes_inventory.py`, `app-src/tests/test_inventory_api.py`

**失败测试：**
- summary 未初始化返回 200 与 `initialized=false`；movements 未初始化返回 200 与 `initialized=false, items=[]`；adjust 未初始化返回 409，三者都不创建 DB/WAL/SHM。
- movements 支持 limit 默认 50/最大 200、offset 非负、UTC from/to、variant 筛选，并按 `occurred_at DESC, movement_id DESC` 稳定排序。
- `POST .../inventory/adjustments` 只接受 `application/json`，style/variant/delta/direction/reason/actor/idempotency_key/expected_revision 必填，expected_revision 必须为正整数。
- HTTP 映射固定：422 `invalid_request/invalid_delta/invalid_reason`；404 `unknown_product/unknown_variant`；409 `negative_inventory/idempotency_conflict/concurrency_conflict/inventory_not_initialized`；500 `inventory_integrity_error/internal_error`。
- App 使用 `AppConfig.workspace_dir` 装配共享 repository/service；测试通过 dependency/state 注入临时 workspace，不能连接正式 DB。

**失败命令/预期：**
- Run: `cd app-src && ../.venv/bin/python -m pytest -q tests/test_inventory_api.py`
- Expected: FAIL，inventory router 未注册，App state 没有共享 inventory service。

**最小实现：**
1. 在 `create_app` 使用 Task 1 已统一的 `AppConfig.workspace_dir`/`inventory_db_path` 装配 inventory repository/service，并放入 app state；复用既有 catalog repository 读取 product JSON，不修改 config。
2. 注册 `routes_inventory`，只负责 JSON/content-type、分页/UTC filter、稳定排序和上述 HTTP status/error code 转译，不复制事务逻辑。
3. `POST` 要求正整数 expected_revision 并将完整请求传给 service；不允许客户端直接给 after quantity。
4. GET 未初始化使用 200 的明确 initialized 状态，POST 未初始化使用 409；错误 body 固定为 code/message/details，且不暴露数据库绝对路径。

**通过命令/预期：**
- Run: `cd app-src && ../.venv/bin/python -m pytest -q tests/test_inventory_api.py`
- Expected: PASS，summary/movements/adjustment、错误响应、幂等和临时 workspace 装配均通过。

**验证检查点：**
- Verify `AppConfig.inventory_db_path` 与 Task 1 tool path helper 完全一致；App 启动只读检查不创建 inventory DB/WAL/SHM。
- App 源码没有 `sqlite3.connect` 或 SQL 写入调用；所有写操作都流经 tool inventory service。
- API 返回的总库存由 active canonical balance 汇总，不能读 product JSON 里的旧库存字段。
- API 与 CLI 对同一临时 DB 的 adjustment 结果一致。

## Task 10: read model 与管理封面

**Files:**
- Create: `app-src/src/product_core_app/services/inventory_read_model_service.py`, `app-src/tests/test_product_detail_read_model.py`; Modify: `app-src/src/product_core_app/services/product_read_model_service.py`, `app-src/src/product_core_app/web/routes_pages.py`

**失败测试：**
- 断言页面 read model 提供 identity、inventory、gallery、attributes、diagnostics；每张 Gallery 卡的“主图版本引用次数”由 `hero_version_sets` 派生，模板不计算。
- 管理封面优先读取显式 `management_cover_asset_key`；缺失时按 canonical style/variant 顺序，在每个 variant 内按 `hero`、`detail`、`size_chart`/其他角色及已存 `sort_order` 取第一张已注册且文件可用素材；再缺失时给中文占位状态。
- 用多个同样可用素材构造 fallback fixture，精确断言 style/variant 顺序、角色优先级和 sort order；未注册或文件缺失素材永远不能被选中。
- per-variant 库存缩略图顺序固定为兼容的 active hero version 映射、canonical variant hero、detail、其他已注册且文件可用素材、中文占位；只读且不回写。
- fallback 只读、不回写 product JSON；普通身份栏不含 product_key、asset key、绝对路径或 DB path，诊断 view 才包含这些信息。
- inventory 未初始化时 identity 显示“未初始化”，而不是“0”；既有 hero version view 仍完整可用。

**失败命令/预期：**
- Run: `cd app-src && ../.venv/bin/python -m pytest -q tests/test_product_detail_read_model.py`
- Expected: FAIL，当前 read model 没有库存/身份封面聚合，且页面模型仍把诊断与展示字段混在一起。

**最小实现：**
1. inventory read model service 调用共享 inventory service/repository 只读接口，输出稳定 summary、balance rows、movement preview、initialization state 和 error state。
2. product read model service 以 canonical 顺序构建 identity/variant thumbnail，按上述优先级解析已注册且文件可用素材；从 `hero_version_sets` 统计每个 asset 的版本引用次数，所有 fallback/统计只读不持久化。
3. 保留产品标题、类型、style、variant、属性和素材原语言；中文只用于 UI labels/status/help。
4. routes_pages 仅组装模板 context 和 media URL，错误转为页面可显示的状态，不在路由中进行 SQLite 写操作。

**通过命令/预期：**
- Run: `cd app-src && ../.venv/bin/python -m pytest -q tests/test_product_detail_read_model.py`
- Expected: PASS，封面优先级、未初始化、隐藏内部字段、hero view 回归和临时 workspace 读取均通过。

**验证检查点：**
- read model 中有明确的 `management_cover` 用途标记“仅后台识别”。
- Gallery、身份栏和库存缩略图使用已注册且文件可用素材的安全 URL；缺失图片不因模板异常而暴露路径。
- inventory read model 失败显示可恢复错误状态，不伪造成功数据。
- fallback 测试覆盖 hero/detail/size_chart/其他四类角色及 sort order，结果不依赖字典迭代偶然顺序。

## Task 11: 中文信息架构、身份栏、只读商品素材库 Gallery

**Files:**
- Modify: `app-src/src/product_core_app/web/templates/product_detail.html`, `app-src/src/product_core_app/web/static/styles.css`; Create: `app-src/src/product_core_app/web/templates/product_detail/_product_identity.html`, `app-src/src/product_core_app/web/templates/product_detail/_product_data.html`, `app-src/src/product_core_app/web/static/product_detail.js`, `app-src/tests/test_product_detail_zh_ia.py`

**失败测试：**
- 页面测试断言固定导航顺序为“商品资料、库存管理、主图版本、详情图管理、商品属性、诊断”，默认“商品资料”，tab 有正确 `aria-selected`、键盘左右/Home/End 和刷新保持已选区。
- 断言身份栏含只读 deterministic 管理封面、标题、状态、类型、款式数、canonical 变体数、素材数、库存总数/“未初始化”；不显示内部键、绝对路径、DB path。
- 断言商品资料只显示基础信息和“商品素材库” Gallery，可筛选/分组/查看；每张卡显示缩略图、用途、款式、variant 和 read model 提供的主图版本引用次数。
- 断言 Gallery 没有替换、删除、排序、上传、主图激活或“当前商品图片”文案。
- 断言新模板不继续增加 inline `style`/inline JS；页面行为由 `product_detail.js` 提供，样式由语义 class 提供。

**失败命令/预期：**
- Run: `cd app-src && ../.venv/bin/python -m pytest -q tests/test_product_detail_zh_ia.py`
- Expected: FAIL，现有模板只有英文四区导航，并在素材卡片中提供写操作。

**最小实现：**
1. 将页面顶部、身份栏和商品资料内容拆到 `_product_identity.html`、`_product_data.html`；主模板只保留固定页面骨架和 context 传递。
2. 用中文替换 UI labels、按钮、状态、帮助、空态和错误；商品标题、类型、style、variant、版本名和属性值保持原语言。
3. Gallery 只消费 read model，包括主图版本引用次数；模板不遍历 `hero_version_sets` 做统计，点击只打开大图与元数据，诊断页才显示内部 key/path。
4. 创建 `product_detail.js`，集中实现六区 tab、hash 状态、大图查看器、基础 focus/keyboard hooks；Task 12-13 在同一文件上串行追加库存/媒体行为，不把脚本塞回模板。
5. 为六个 panel 留出稳定 id/data attributes；用 hash 或等价前端状态保存选中 panel，不改变 product key 或复制数据。
6. 将本页新增/迁移的布局从 inline `style` 改为语义 class，并只补充必要的 responsive/accessibility CSS，保证中文长文案、移动端、对比度和图片替代文本。

**通过命令/预期：**
- Run: `cd app-src && ../.venv/bin/python -m pytest -q tests/test_product_detail_zh_ia.py`
- Expected: PASS，六区结构、中文 UI、身份栏字段隔离和 Gallery 只读约束均通过。

**验证检查点：**
- 页面文案统一称“商品素材库”，不称“当前商品图片”。
- 商品资料没有任何能调用 media 写接口的 form/button。
- identity 的“管理封面”明确显示“仅后台识别”，且从不进入导出/渠道 payload。
- `product_detail.html` 不承载持续增长的 inline JS/inline style；模板只声明语义 class、data 属性和 partial include。

## Task 12: 库存页面

**Files:**
- Modify: `app-src/src/product_core_app/web/templates/product_detail.html`, `app-src/src/product_core_app/web/static/product_detail.js`, `app-src/src/product_core_app/web/static/styles.css`; Create: `app-src/src/product_core_app/web/templates/product_detail/_inventory.html`, `app-src/tests/test_inventory_page.py`

**失败测试：**
- 页面测试断言库存区有“库存概览”“变体余额”“调整库存”“库存流水”四个职责区；总库存、canonical 变体数、有库存数、缺货数、最近调整和数据源说明均来自 API/read model。
- 断言变体余额显示缩略图、原语言款式/variant、on_hand、更新时间和“调整库存”；页面没有平台/渠道/店铺/Listing 字段。
- 未初始化空态显示中文初始化指引和 `product-core inventory reconcile --product-key <key> --apply` CLI 入口，但不显示内部路径/DB，且没有 UI reconcile 写接口。
- 断言调整抽屉展示对象确认、正整数 delta、增加/减少、受控原因、备注、actor、幂等 key、前后预览；打开聚焦、Escape 关闭并返回触发按钮，失败保留输入。
- 断言成功后关闭并刷新余额/汇总/流水，重复提交被禁用；负数、invalid reason、冲突和网络错误由稳定 error code 映射为中文且不假报成功，API 原始 message 不为 UI 翻译而改变。

**失败命令/预期：**
- Run: `cd app-src && ../.venv/bin/python -m pytest -q tests/test_inventory_page.py`
- Expected: FAIL，模板没有 inventory panel、drawer focus 管理或流水刷新逻辑。

**最小实现：**
1. 新建 `_inventory.html`，只渲染 inventory read model，并使用 API 的稳定字段；库存总数只显示 service 派生结果。
2. 在主模板接入库存 tab/panel，并在 Task 11 创建的 `product_detail.js` 中串行实现 drawer、焦点、Escape、错误保留、提交锁和成功刷新；写入只请求 Task 9 API。
3. 方向/原因使用中文 label 到稳定机器 code 的映射；不让模板自行计算 after quantity 或 revision。
4. 对 loading/empty/uninitialized/success/validation/conflict/network/error 提供中文状态；未初始化只给 CLI 指引，不新增 UI reconcile API/按钮；流水无编辑/删除控件，错误文案由前端 code map 生成。
5. CSS 支持桌面与移动端抽屉、表格溢出、触控目标和清晰 focus ring。

**通过命令/预期：**
- Run: `cd app-src && ../.venv/bin/python -m pytest -q tests/test_inventory_page.py`
- Expected: PASS，四区内容、抽屉状态、键盘可用性、错误保留和 API 刷新均通过。

**验证检查点：**
- 同一幂等 key 的重试在页面上显示原流水结果，不新增流水。
- 页面不把“未初始化”渲染成数字 0。
- 所有库存写操作都经过 API -> service -> repository 单事务链路。

## Task 13: 独立主图版本、详情图、属性、诊断页面

**Files:**
- Modify: `app-src/src/product_core_app/web/templates/product_detail.html`, `app-src/src/product_core_app/web/static/product_detail.js`, `app-src/tests/test_detail_drag_sort.mjs`
- Create: `app-src/src/product_core_app/web/templates/product_detail/_hero_versions.html`, `app-src/src/product_core_app/web/templates/product_detail/_detail_media.html`, `app-src/src/product_core_app/web/templates/product_detail/_attributes.html`, `app-src/src/product_core_app/web/templates/product_detail/_diagnostics.html`, `app-src/tests/test_product_detail_media_pages.py`
- Verify: `app-src/src/product_core_app/api/routes_media.py`, `tool-src/src/core/media_control/service.py`, `tool-src/tests/test_media_control_service.py`, `app-src/tests/test_media_crud_api.py`, `app-src/tests/test_hero_version_api_integration.py`

**失败测试：**
- 主图版本测试覆盖三步创建、名称必填、当前 canonical variant 全量一图、创建后 inactive、查看/重命名/原子激活/归档；已启用不能归档，variant 集合变化时不可激活。
- 详情图测试覆盖按 style/variant 选择、选文件即替换、Pointer 事件拖拽图片本体和 `⋮⋮` 手柄、松手立即保存、刷新保持顺序、失败顺序不变、键盘替代操作；页面不得出现 `▲`/`▼` 可见按钮。
- 属性页按必填/自然语言/结构化分组并显示缺失/格式错误；诊断页只读显示结构、映射、媒体引用和库存一致性，内部 key/path/DB path 只在诊断。
- Node 测试修改现有 `tests/test_detail_drag_sort.mjs`，加载静态 `product_detail.js`，保留基线 31 passed 并增加键盘组合、无 `▲`/`▼` 控件、aria-live、图片本体/手柄 Pointer 和失败回滚覆盖；新增用例通过后总数必须 `>=31`。
- 既有 media API/service 测试必须继续通过；引用保护只由既有 `tool-src/src/core/media_control/service.py` 负责，不把保护逻辑移入 `routes_media.py`。

**失败命令/预期：**
- Run: `cd app-src && ../.venv/bin/python -m pytest -q tests/test_product_detail_media_pages.py`
- Expected: FAIL，现有模板把主图版本、详情图、属性和诊断混在英文 media panel 中，且未形成独立中文职责区。
- Run: `cd app-src && node --test tests/test_detail_drag_sort.mjs`
- Expected: FAIL，静态 JS 尚未承载完整 Pointer/键盘排序行为，且现有测试尚未验证无 `▲`/`▼` 控件。
- Run: `cd tool-src && ../.venv/bin/python -m pytest -q tests/test_media_control_service.py`
- Expected: FAIL 或暴露回归，作为引用保护基线检查；实现不得通过修改 API 路由绕过既有 service 保护。

**最小实现：**
1. 把现有完整 hero version 状态机迁入 `_hero_versions.html`：三步全量覆盖、默认 inactive、重命名不改 version_id、激活一次切换全部 variant、启用版本不可归档、归档保留历史引用。
2. 把详情图迁入 `_detail_media.html`，与主图版本解耦；选择文件立即调用既有安全 media replace API，禁止要求第二个 Replace 按钮。
3. 在 `product_detail.js` 将 Pointer listener 同时绑定图片本体和 `⋮⋮` 手柄，拖拽失败恢复原顺序；键盘替代使用聚焦图片卡/手柄后的固定 `Alt+ArrowLeft/Right` 组合和 `aria-live`，不新增可见上下箭头按钮，不依赖透明图命中。
4. `routes_media.py` 只 Verify 既有参数/响应契约；有效 hero version 引用保护由既有 media service 提供，UI 中文错误由 `product_detail.js` 按稳定 code 映射，不能无必要改变 API message。
5. 接入 `_attributes.html` 和 `_diagnostics.html`；诊断只读、分阻断/warning/检查时间/code/建议，普通页面不泄露内部路径。
6. 保持产品资料 Gallery 只读；主图版本与详情图的编辑控件只能出现在各自 panel，属性页不承载素材/库存/版本操作；模板通过 semantic class，行为全部进入静态 JS。

**通过命令/预期：**
- Run: `cd app-src && ../.venv/bin/python -m pytest -q tests/test_product_detail_media_pages.py`
- Expected: PASS，主图完整状态机、详情图即时替换/排序、属性、诊断和引用保护均通过。
- Run: `cd tool-src && ../.venv/bin/python -m pytest -q tests/test_media_control_service.py`
- Expected: PASS，既有引用保护、不可破坏性替换/删除和 media service 语义保持不变。
- Run: `cd app-src && ../.venv/bin/python -m pytest -q tests/test_media_crud_api.py tests/test_hero_version_api_integration.py`
- Expected: PASS，现有 API/hero 集成不因中文 UI 重构回归。
- Run: `cd app-src && node --test tests/test_detail_drag_sort.mjs`
- Expected: PASS，结果总数 `>=31`；新增键盘组合和无 `▲`/`▼` 控件断言通过。

**验证检查点：**
- 主图版本集合与 canonical variant 集合不一致时可查看/重命名但不能激活，并显示中文提示。
- 详情图刷新从服务端顺序读取；网络失败不改变客户端列表顺序。
- 页面不存在 `▲`/`▼` 可见上下按钮；聚焦图片卡/手柄后使用约定的 `Alt+ArrowLeft/Right` 完成键盘替代，并通过 `aria-live` 宣布结果。
- `routes_media.py` 未承载引用保护；稳定 error code 到中文文案只在前端映射，既有 API message 和 service 行为保持不变。
- 六个 panel 的 tab 顺序、焦点返回、图片替代文本、WCAG AA 对比度和移动端布局均可检查。

## Task 14: 全量验收与文档

**Files:**
- Create: `scripts/accept_inventory.sh`
- Modify: `tool-src/README.md`, `app-src/README.md`, `workspace/README.md`
- Verify: `tool-src/tests/test_inventory_paths.py`, `tool-src/tests/test_inventory_canonical_variants.py`, `tool-src/tests/test_inventory_models.py`, `tool-src/tests/test_inventory_repository.py`, `tool-src/tests/test_inventory_service.py`, `tool-src/tests/test_inventory_reconcile.py`, `tool-src/tests/test_inventory_doctor.py`, `tool-src/tests/test_inventory_backup.py`, `tool-src/tests/test_inventory_cli.py`, `tool-src/tests/test_media_control_service.py`
- Verify: `app-src/tests/test_inventory_workspace.py`, `app-src/tests/test_inventory_api.py`, `app-src/tests/test_product_detail_read_model.py`, `app-src/tests/test_product_detail_zh_ia.py`, `app-src/tests/test_inventory_page.py`, `app-src/tests/test_product_detail_media_pages.py`, `app-src/tests/test_media_crud_api.py`, `app-src/tests/test_hero_version_api_integration.py`, `app-src/tests/test_detail_drag_sort.mjs`
- Runtime artifact: `workspace/experiments/inventory-acceptance/<UTC run-id>/`（只存验收文本、hash、Doctor 和 manifest 副本，不是源码）

**失败测试：**
- preflight 扫描当前正式 `workspace/state/products/*/product.json`；当前未发现 `inventory`、`stock`、`on_hand`、`quantity` 字段。若未来发现既有字段，立即阻断，另做定向迁移设计，绝不猜测迁移或双写。
- 任何正式 `workspace/state/products` 文件 hash、`workspace/state/inventory` 存在性/内容、或任一 `product.json` hash 改变都失败；不把 `apps/` cache 或 `logs/` 变化计入严格不变范围。
- 复跑全量 pytest、真实 Node 文件、CLI dry-run/apply/idempotency、API、Doctor、SQLite integrity_check 和浏览器清单；已有 warning 可保留但不得新增。

**失败命令/预期：**
- Run: `./scripts/accept_inventory.sh`
- Expected: 脚本从自身路径解析项目根，在一个 shell 内创建临时 workspace/SQLite 并执行 CLI/API/backup/restore/hash/integrity；临时数据清理，验收文本保留在 experiments run 目录。
- Run: `cd tool-src && ../.venv/bin/python -m pytest -q`
- Expected baseline lower bound: `608 passed, 1 skipped`；新增测试后总数上升，零 failure/error，已有 warning 可保留且无新增 warning。
- Run: `cd app-src && ../.venv/bin/python -m pytest -q`
- Expected baseline lower bound: `143 passed`；新增测试后总数上升，零 failure/error，已有 warning 可保留且无新增 warning。
- Run: `cd app-src && node --test tests/test_detail_drag_sort.mjs`
- Expected: 总数 `>=31` 且新增键盘/无箭头用例通过。

**最小实现：**
1. 创建脚本并使用 `set -euo pipefail`；`ROOT="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"`，所有工具调用使用 `"$ROOT/.venv/bin/product-core"`、`"$ROOT/.venv/bin/python"` 和绝对文件路径，不用 `cd` 改变后续 cwd。
2. `TMP_WORKSPACE="$(mktemp -d "${TMPDIR:-/tmp}/product-core-inventory.XXXXXX")"` 只保存临时 fixture/DB；run-id 使用 UTC，stdout/stderr、hash、Doctor 和 manifest 副本写入 `"$ROOT/workspace/experiments/inventory-acceptance/$RUN_ID"`，禁止复制 DB、secrets 或产品媒体。
3. preflight 必须写为 `if rg -n '"(inventory|stock|on_hand|quantity)"' "$ROOT/workspace/state/products" --glob 'product.json'; then ...; exit 2; fi`，无匹配的 exit 1 被 if 消化，不能触发 `set -e`。
4. 脚本依次运行 dry-run/apply、adjust/replay/conflict、Doctor、backup/restore 与 `integrity_check`；CLI 使用 `PRODUCT_CORE_WORKSPACE_DIR="$TMP_WORKSPACE" "$ROOT/.venv/bin/product-core" inventory ...`，不依赖 shell cwd。
5. 正式 products hash 使用 `find "$ROOT/workspace/state/products" -type f -exec shasum -a 256 {} + | sort`；inventory subtree 不存在时写 `ABSENT` sentinel，存在时逐文件 hash，before/after 均写 run 目录并以 `cmp -s` 比较，另单独 hash product.json。
6. 浏览器交互模式打印已展开的实际 TMP_WORKSPACE/PORT 命令并等待用户确认后才清理；非交互模式跳过浏览器、记录 `browser=pending` 并返回未完成，不假报成功。三份 README 只写操作契约，不写 secrets/机器绝对路径。

**通过命令/预期：**
- Run: `cd tool-src && ../.venv/bin/python -m pytest -q`
- Expected: 基线 `608 passed, 1 skipped` 为下限，新增测试后总数上升，零 failure/error 且无新增 warning。
- Run: `cd app-src && ../.venv/bin/python -m pytest -q`
- Expected: 基线 `143 passed` 为下限，新增测试后总数上升，零 failure/error 且无新增 warning。
- Run: `cd app-src && node --test tests/test_detail_drag_sort.mjs`
- Expected: `>=31` passed，新增键盘替代和无 `▲`/`▼` 控件断言通过。
- Run: `./scripts/accept_inventory.sh`
- Expected: 临时 shell 内的 CLI dry-run 不写 DB，`--apply` 才初始化/写入；同 variant 同指纹 replay、不同指纹冲突、不同 variant 同 key 独立；API、backup/restore、Doctor、manifest 和 `integrity_check` 全部通过。
- 浏览器人工协助点打印实际值，例如 `PRODUCT_CORE_WORKSPACE_DIR="/tmp/..." "$ROOT/.venv/bin/python" -m uvicorn product_core_app.main:create_app --factory --app-dir "$ROOT/app-src/src" --host 127.0.0.1 --port 8765`；代理只提供命令并等待，sandbox 不能绑定时不重试抢端口。

**验证检查点：**
- CLI dry-run/apply/idempotency、API、浏览器和全量回归结果都留存为验收记录，且所有数据位于临时 workspace/SQLite。
- 浏览器确认固定导航顺序、中文 UI/原语言产品内容、Gallery 只读、库存四区、完整 hero 状态机、详情图即时替换/Pointer/键盘替代、属性分组和诊断隔离。
- 正式范围只比较 `workspace/state/products` 全部文件，以及 `workspace/state/inventory` 测试前后的存在性/内容；`product.json` hash 必须不变，`workspace/apps`、cache、logs 不计入严格不变 hash。
- 连接关闭后再比较逻辑表/SQL dump hash、movement/balance 行数；不要求 Doctor 只读前后原始 WAL/SHM 逐字节不变。SQLite `integrity_check` 单独必须为 `ok`。
- experiments run 目录不得包含 inventory DB、WAL/SHM、secrets 或产品媒体；浏览器 pending、lock conflict、legacy 命中、hash 差异或新增 warning 都保持阻断状态。
- 以测试报告、Doctor、SQLite `integrity_check`、备份 manifest、before/after `shasum`+`cmp` 和浏览器清单替代 Commit 证据；不执行 Commit。
