# Mercado size grid 多尺码实现计划

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** 让 `meli_size_chart.py` 在同一张 Mercado Libre size grid 中创建多个尺码行，并支持 `S-M` 作为一行且映射到官方多值 `FILTRABLE_SIZE`。

**Architecture:** 保持现有脚本的 API 调用和旧单行 CLI 不变，把输入先规范化为 row spec 列表，再由一个纯构造函数根据官方 technical specs 生成所有 row attributes。新增 JSON 文件输入以避免复合尺码和多字段 CLI 解析歧义；创建后按输入顺序逐行核对并输出官方 row ID。

**Tech Stack:** Python 3 标准库、`argparse`、`json`、`unittest`、现有 Mercado API client。

---

### Task 1: 为多行构造与复合尺码映射补充失败测试

**Files:**
- Create: `/private/tmp/mercado-ops-worktrees/2026-09-22-meli-multi-size-grid/scripts/temporary/test_meli_size_chart.py`

**Step 1: Write the failing test**

测试导入临时脚本中的纯函数，使用合成 technical-spec 字段，覆盖：

- `S`、`M`、`S-M` 生成同一请求中的三行，胸宽值各自独立。
- `S-M` 自动映射为官方 `S`、`M` 两个 `FILTRABLE_SIZE` 值，并只生成一组测量值。
- 非 multivalued schema 拒绝复合映射。
- 重复主尺码和未知官方筛选值拒绝。

**Step 2: Run test to verify it fails**

Run: `python -m unittest discover -s scripts/temporary -p 'test_meli_size_chart.py' -v`

Expected: FAIL because the new normalization/build helpers do not exist yet.

### Task 2: 实现 row spec 规范化和官方值映射

**Files:**
- Modify: `/private/tmp/mercado-ops-worktrees/2026-09-22-meli-multi-size-grid/scripts/temporary/meli_size_chart.py`

**Step 1: Implement minimal helpers**

新增以下纯逻辑：

- 读取并校验 `rows` JSON 数组；校验非空、尺码非空且不重复、胸宽为有限正数、上限不小于下限。
- 对没有 `filtrable_sizes` 的行，先尝试官方同名值；复合标签再按 `-` 拆分并要求每个片段均为官方值。
- 对显式 `filtrable_sizes` 按官方 name/id 大小写不敏感匹配，输出官方 ID/name。
- 复合映射要求 `FILTRABLE_SIZE` schema 带 `multivalued` tag。
- 根据 `measure_type` 复用现有 BODY/CLOTHING 字段选择，并为每个 row 生成独立的测量 attribute。

**Step 2: Run focused tests**

Run: `python -m unittest discover -s scripts/temporary -p 'test_meli_size_chart.py' -v`

Expected: PASS for pure row normalization and request-row construction tests.

### Task 3: 接入 `--rows-file` 并保留旧 CLI

**Files:**
- Modify: `/private/tmp/mercado-ops-worktrees/2026-09-22-meli-multi-size-grid/scripts/temporary/meli_size_chart.py`

**Step 1: Add JSON input path**

新增 `--rows-file PATH`。提供该参数时读取 JSON 并禁止旧胸宽参数；未提供时把现有参数转换为默认 `M` 单行。让 `chart_body` 只负责获取官方 schema、构造通用 chart 元数据和调用 row builder，避免每行重复请求 technical specs。

**Step 2: Update command validation**

让 inspect/list/grid 查询模式拒绝建表专用 `--rows-file`；建表模式继续要求胸宽或 rows file；保留 `--chest-width-cm` 兼容行为。

**Step 3: Run CLI and syntax checks**

Run: `python scripts/temporary/meli_size_chart.py --help`

Expected: help text contains `--rows-file` and exits 0.

Run: `python -m py_compile scripts/temporary/meli_size_chart.py`

Expected: exits 0.

### Task 4: 创建后逐行输出并校验 row IDs

**Files:**
- Modify: `/private/tmp/mercado-ops-worktrees/2026-09-22-meli-multi-size-grid/scripts/temporary/meli_size_chart.py`

**Step 1: Replace single-size post-check**

创建后 GET chart，按输入 row 的 `SIZE` 精确匹配每一行；缺失、重复或 row ID 格式异常时停止并提示不要重建。成功时按输入顺序输出 `SIZE_GRID_ROW_ID size=<label> row=<grid>:<row>`。

**Step 2: Run full local checks**

Run: `python -m unittest discover -s scripts/temporary -p 'test_meli_size_chart.py' -v`

Expected: all tests PASS.

Run: `python -m py_compile scripts/temporary/meli_size_chart.py scripts/temporary/test_meli_size_chart.py`

Expected: exits 0.

Run: `git diff --check`

Expected: no whitespace errors.

仅运行不带 `--apply` 的本地/合成请求构造验证；不使用真实 secrets，不执行生产 API 写操作。

### Task 5: 审查并提交实现

**Files:**
- Modify: `/private/tmp/mercado-ops-worktrees/2026-09-22-meli-multi-size-grid/scripts/temporary/meli_size_chart.py`
- Create: `/private/tmp/mercado-ops-worktrees/2026-09-22-meli-multi-size-grid/scripts/temporary/test_meli_size_chart.py`

**Step 1: Review diff and scope**

Run: `git diff --stat` and `git status --short`

Expected: only the temporary script, its offline tests, and the already committed plan/design docs are changed; no secrets or runtime data are present.

**Step 2: Commit**

Run: `git add scripts/temporary/meli_size_chart.py scripts/temporary/test_meli_size_chart.py`

Run: `git commit -m "feat: support multi-size Mercado size grids"`

Expected: implementation commit is created in the isolated branch.
