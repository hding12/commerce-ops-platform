# V2 Stage 0 运行版本兼容评估证据（S0-03）

> 文档角色：运行版本 baseline 的证据记录。初稿由 Pi + DeepSeek 评估代理依隔离副本元数据撰写；后续版本由同一代理依据 **Codex/Luna 在正式源码只读测试实际执行/核验的结果** 分轮更新。
>
> **本轮主判定：Stage 0 运行时基线（Runtime Baseline）= PASS。**
> 目标四项目在统一 Python 3.12.11 下现有离线/全量测试范围全部通过，统一运行时采用 3.12 可进入后续实现。
>
> **重要边界：Runtime Gate PASS ≠ Stage 0 或 Git 初始化已完成。**
> Git Init Gate 仍需 Codex 单独核对实施计划 3.3 的完整测试矩阵、预计跟踪清单、用户授权源文件范围等门禁；本文档未宣称 Git 初始化完成。两门禁在下文分开呈现。
>
> 责任边界：所有“通过/失败/退出码/统计/耗时”均由 Codex 在正式源码执行取得，**不是 Pi 执行**；Pi-web 无 shell 测试能力，未伪造任何结果。本文件区分：§1 静态元数据结论 vs §2/§3 实际运行证据 vs §5 修复前历史。本文件不构成最终验收。

---

## 0. 边界与依据声明

- 本任务 S0-03 只写本文件；未写入任何其他文件。
- 本次 Codex 已应用修复并验证：仅改动测试、一项配置和文档，未触碰渠道源码；本文档只做评估报告更新。
- 未读取、删除、移动任何运行态；§4 遗留副作用已按用户授权由 Codex 精确删除（本代理未读取其内容）。
- 未访问正式 `workspace/`、secrets、`.env`、state、订单/买家数据、日志、媒体、生产数据、副本外路径；未联网。本文件不含真实用户名、店铺标识、凭据或生产值。

---

## 1. 各项目 Python 版本声明依据（静态元数据结论）

> 本节为**声明层面**观察，源自各 `pyproject.toml` / `uv.lock` / `pytest.ini` / `README.md`，与实际运行证据分开记录。

### 1.1 product-core —— 目标 3.12
- 根 `pyproject.toml`：`[tool.uv.workspace] members = ["tool-src","app-src"]`。
- `tool-src/pyproject.toml`：`requires-python = ">=3.12,<3.13"`；`Pillow>=10.0`；dev `pytest>=9.0.3`。
- `app-src/pyproject.toml`：`requires-python = ">=3.12,<3.13"`；fastapi/uvicorn/jinja2/python-multipart + workspace `product-core==0.1.0`；dev `httpx>=0.27`、`pytest>=9.0.3`。
- 根 `uv.lock`：`requires-python = "==3.12.*"`，`revision = 3`，`members = ["product-core","product-core-app"]`。

### 1.2 product-ingest —— 目标 3.10
- 仅 `pyproject.toml`：`requires-python = ">=3.10"`；依赖 `Pillow`、`numpy`、`scipy`、`PyYAML`、`python-docx`；无上界。

### 1.3 mercado-ops —— 目标 3.10
- `tool-src/pyproject.toml`：`requires-python = ">=3.10"`；副本中 `dependencies` 未声明、无 dev group。
- `tool-src/pytest.ini`：`testpaths = tests`；`pythonpath = src`。

### 1.4 paris-ops —— 目标 3.11
- `tool-src/pyproject.toml`：`requires-python = ">=3.11"`；`dependencies = []`；`[tool.pytest.ini_options] pythonpath = ["src"]`。

---

## 2. 实际运行证据（修复后最终结果，Codex 在正式源码执行）

> 环境：**Python 3.12.11**。下表为修复后最终结果；修复前失败仅作为历史证据保留于 §5，不参与当前结论。

| 包 | 命令/范围 | 解释器版本 | 退出码 | 结果统计 | 耗时 |
| --- | --- | --- | --- | --- | --- |
| product-core/tool-src | 正式源码全量 | 3.12.11 | 0 | **869 passed / 1 skipped / 6 warnings** | 10.48s |
| product-core/app-src | 正式源码全量 | 3.12.11 | 0 | **236 passed / 1 warning** | 5.13s |
| product-ingest | 正式源码全量 | 3.12.11 | 0 | **97 passed** | 1.84s |
| mercado-ops | 离线（排除 3 个 integration 文件） | 3.12.11 | 0 | **180 passed** | — |
| paris-ops | 正式源码全量 | 3.12.11 | 0 | **236 passed** | — |

### 2.1 Git 初始化门禁补充测试（2026-09-03）

| 项目/门禁 | 退出码 | 结果 |
| --- | --- | --- |
| walmart-ops | 0 | **351 passed** |
| ripley-ops | 0 | **29 passed**；另从仓库根执行 runtime path 定向测试 **6 passed** |
| agent-control | 0 | **83 passed** |
| Git boundary（pytest） | 0 | **49 passed** |
| Git boundary（unittest） | 0 | **49 passed** |
| mercado-oauth-callback/service-src | 5 | `no tests ran`：当前没有测试文件 |
| mercado-oauth-callback/deployer-src | 5 | `no tests ran`：当前没有测试文件 |

- Ripley 原 4 个失败来自测试用 `Path("ripley-ops/workspace").resolve()` 依赖进程当前目录；现改为由测试文件位置推导期望项目根，生产路径实现未变。
- OAuth callback 两个包不是测试失败，而是**尚无测试套件**；该缺口保留，不把 pytest 退出 5 表述为通过。

**逐项说明（修复后）：**

1. **product-core/app-src：绿。** 236 passed / 1 warning，exit 0，5.13s。原 12 个失败已确认是过时页面合同测试；迁移到六区页面、只读 Gallery 与外部 `product_detail.js` 合同后全绿。
2. **product-core/tool-src：绿。** 869 passed / 1 skipped / 6 warnings，exit 0，10.48s。`cubre_wc` T slot 已补 `fallback_field=size_scheme_hint`，未引入回归。
3. **product-ingest：绿。** 97 passed，exit 0，1.84s。运行方式：使用 product-ingest 自身 pyproject 声明依赖（含 PyYAML）+ pytest，并把 `product-core/tool-src/src` 作为**只读 PYTHONPATH**；测试使用显式临时数据/秘密根。`process_run` 测试现 monkeypatch `WORKSPACE` 到 `tmp_path`、输入根与运行根分离、stub `split_all_images`、显式断言 `SystemExit(1)`，**没有生成 `product-ingest/workspace`**。
4. **mercado-ops：绿（离线）。** 180 passed，exit 0；Paris：236 passed，exit 0。本轮仅改测试/一项配置与文档，未触渠道源码，结果与修复前一致。
5. **统一运行时 3.12 兼容性**：实际解释器 3.12.11；四包在 3.12.11 下现有离线/全量范围全部通过。失败根因（过时页面合同测试、PyYAML 依赖装入、`process_run` 固定写路径/吞异常、`cubre_wc` 缺字段）均已修复且与解释器兼容无关。当前无任何已证明的 3.12 兼容故障。

---

## 3. 统一平台运行时采用 3.12 的评估结论

**静态（声明级）**：四包 `requires-python` 下限均 ≤ 3.12（ingest/mercado 3.10、paris 3.11、product-core 3.12）；唯一上界在 product-core（`<3.13`，与 3.12 一致）。声明层无版本区间冲突。

**实际（运行级）**：修复后四包在同一 Python 3.12.11 下现有离线/全量范围**全部通过**（见 §2）。按实施文档 S1-01“四包导入与测试通过后采用 3.12”的门禁，**统一运行时 3.12 可进入后续实现（S0-03 Runtime Gate = PASS）**。

**适用口径**：本 PASS 基于“目标四项目在统一 Python 3.12.11 下现有离线/全量测试范围全部通过”，不扩展到尚未创建的 `commerce-ops/` 组合根代码（属 S1 范围）。

---

## 4. 遗留副作用处置（已结案）

- 修复前 product-ingest 测试曾误创建正式路径 `product-ingest/workspace/runs/run-20260903-105453`（记录于上版 §4）。
- 处置进展：该副作用**已获用户授权，由 Codex 精确删除，未读取其内容**；`process_run` 测试的固定写路径/吞异常缺陷亦已修复（monkeypatch WORKSPACE 到 tmp_path、输入根与运行根分离、stub、显式断言 SystemExit(1)），修复后运行**不再生成 `product-ingest/workspace`**。
- **本报告不再宣称该路径“等待授权”或“仍存在”。**

---

## 5. 修复前失败（仅作历史证据，不参与当前结论）

> 下列数据为修复前状态，保留用于审计追溯；当前主状态、表格与结论一律以 §2 修复后结果为准，二者不互相矛盾。

- product-core/app-src（修复前）：224 passed / **12 failed** / 1 warning，exit 1。12 个失败均为过时页面合同测试落后于当前六区页面与外部 `product_detail.js`：`test_browser_pages.py` 10 个旧媒体管理断言、`test_hero_version_api_integration.py` 1 个旧分区名断言、`test_integration_browser_flow.py` 1 个要求内联 `getHashState` 的过时断言；代表性当前新合同测试 88 passed。已迁移修复（见 §2.1）。
- product-ingest（修复前）：77 passed / **17 failed** / 3 skipped，exit 1。失败分组归因（无完整历史日志时未逐条绝对归属）：约 14 个直接 YAML front matter 候选（PyYAML 未进入当时实际测试环境）；2 个 `process_run` 测试固定写 `product-ingest/workspace/runs` 且吞异常的隔离缺陷；1 个 `cubre_wc` 配置合同缺 `fallback_field=size_scheme_hint`。已分别修复（见 §2.3、§2.2）。

---

## 6. 门禁判定（分开呈现）

### 6.1 Runtime Gate —— **PASS**

```text
Runtime Gate（Stage 0 Git init 前之一）
================================================
Python 实际解释器：3.12.11
[x] product-core/tool-src：exit 0｜869 passed / 1 skipped / 6 warnings｜10.48s
[x] product-core/app-src：exit 0｜236 passed / 1 warning｜5.13s
[x] product-ingest：exit 0｜97 passed｜1.84s（显式临时数据/秘密根，PYTHONPATH 只读）
[x] mercado-ops 离线：exit 0｜180 passed
[x] paris-ops：exit 0｜236 passed
[x] 正式根安全扫描：907 candidate files｜violation_count 0｜exit 0
[x] Walmart vendored raw specs：6 个 JSON/meta 候选；最大 3,959,642 bytes，小于 5 MiB 门限
[x] 副作用 run-20260903-105453：已获授权由 Codex 精确删除（未读取内容）

判定：RUNTIME BASELINE = PASS。
统一运行时采用 3.12 可进入后续实现。
```

### 6.2 Git Init Gate —— **LOCAL PASS**

```text
Git Init Gate（独立于 Runtime Gate，Codex 单独核验）
================================================
[x] 实施计划 3.3 现有测试矩阵逐项核对完成（OAuth 两包无测试套件，作为缺口保留）
[x] 预计跟踪文件清单可审计：907 files、0 violation；与 Git 暂存集合逐项一致，无媒体/凭据候选
[x] 用户已授权安全扫描器输出的完整源文件范围
[x] `git init -b main` + 首个“V2 重构前源码基线”提交：`9a40cf3d33f85314bd6a322e8cd388fe7da747f9`
[x] 提交后工作树干净；907 tracked files；禁止路径 tracked count = 0
[ ] 私有远端 / main 保护属外部状态操作，须执行时再次获用户授权
判定：本地 Git Init Gate = PASS；私有远端与 main 保护尚未配置，不把本地通过表述为远端完成。
```

---

## 7. 已知缺口

- 副本为元数据快照，不含源码/测试；运行证据只能来自 Codex 在正式源码执行（已回填 §2）。
- mercado-ops 3 个真实集成模块依赖生产凭证，不在本次范围；S0 只运行离线/契约测试。
- mercado-oauth-callback 的 service/deployer 当前均没有测试文件；pytest 返回 5（`no tests ran`），需在后续对应模块改造前补测试，不伪装成 Stage 0 测试通过。
- 首次基线的 `git diff --cached --check` 会报告历史文件已有的尾随空格和 EOF 空行；本阶段不批量改写历史源码/文档，后续按模块修改时渐进清理。
- 统一平台组合根 `commerce-ops/` 尚不存在（S1 任务），本 PASS 不覆盖其尚未创建的代码。
- Runtime Gate PASS 不自动等同于 Stage 0 完成；Git Init Gate（§6.2）仍需 Codex 独立核验。

---

## 8. 未访问敏感路径声明

本代理未读取、复制、修改或输出：任意 `workspace/`、`workspace/secrets/`、`.env`、token/credential/认证缓存、正式 `workspace/state/` 业务数据、订单/买家信息、生产日志、原始商品图片/媒体；未访问副本外路径；未执行生产 API 写操作；未联网。§4 遗留 `run-20260903-105453` 已由 Codex 按授权精确删除，本代理未读取其内容。
