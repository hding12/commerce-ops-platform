# React 与 main 本地整合（2026-11-02）

用户授权先整合分支，本轮不部署、不远程推送。独立分支 `codex/react-main-integration-20261102` 以 main `85e4bb8c` 为基础，合并 React `894f4cc1`（保留双方父历史），随后纳入 P72 未提交源码/测试和历史验收记录。原工作树未修改、未清理。

## 来源与取舍

- main 的 20 个独有提交完整保留，包括商品文本机器 API、Paris 内容修改及受控恢复；React 的 32 个独有提交保留。自动合并仅在 Web 组合根有交叉，最终同时装配两方功能。
- P72 的 56 个 tracked 修改和允许范围的新前端目录纳入。输入 patch SHA-256：`50e25b7a3754ce3d844d467793f866bf7077e59d6967b9aa10f316a9033ff1be`。不复制 node_modules、运行态或已构建资源。
- c02 后续导航、刷新失败保留、空态指引、维护只读与 CSRF 提示增量三方整合；保留 P72 滚动、分类和渠道路由。修正交叉补丁遗漏的 NavLink/within 导入。
- d29、acceptance-followup、g05/g06、g21 的主要功能修复已在 P72 中，不用旧文件覆盖新实现。新增 acceptance-fixtures 的三个合成夹具/文档/测试文件。
- c02 的旧计数台账不覆盖 P72；P72 历史“288/288”不提升为全站上线结论。当前仍缺 React 入库、销售、活动、文案维护及尺码表等流程，旧版入口保留。

## 验证

所有开发测试显式使用 `/private/tmp/react-integration-test/data`、`secrets`；Python 环境与 uv 缓存也在该目录。前端临时依赖与锁文件 SHA-256 一致，测试后移除依赖链接。

- `npm --prefix commerce-ops/frontend test`：36 个文件 / 416 项通过，App 因缺少导入导致 9 项失败；修复导入后只重跑 `src/app/App.test.tsx`，9/9 通过。最终覆盖 37 个文件、425 项，无未解释失败。日志 `/private/tmp/react-integration-frontend.log`、`react-integration-app-retest.log`。
- `npm --prefix commerce-ops/frontend run typecheck`：退出0。
- `npm --prefix commerce-ops/frontend run build -- --outDir /private/tmp/react-integration-browser/static/frontend`：生产模式构建退出0。
- `uv run --project commerce-ops pytest -q` 显式限定以下测试：`test_react_preview.py`、`test_react_acceptance_fixture.py`、`test_product_detail_json.py`、`test_channel_attribute_advisory_boundaries.py`、`test_channel_optional_attribute_tasks.py`、`test_channel_optional_attributes.py`、`test_mercado_payload_composer.py`、`test_product_management.py`、`test_product_text_fields.py`、`test_product_text_fields_machine.py`、`test_machine_paris_content.py`、`test_paris_content_recovery.py`、`test_release_builder.py`。243 passed，退出0，仅两项已知依赖弃用警告；日志 `/private/tmp/react-integration-backend.log`。
- `python3 -m unittest discover -s scripts/security/tests -v`：49 passed，退出0。
- Chrome 使用本次生产模式构建与合成 fixture，商品资料→顶栏商品库→搜索→刷新→深链重载通过；SKU/Revision 正确、搜索条件与1/2结果保留。只读 GET，无渠道写。夹具未装配分类API，分类区明确报不可用，本轮不宣称分类全链路复验。服务仅监听127.0.0.1:8896，验收后已停止并关闭临时标签。
- `git diff main --check`：退出0。未访问真实业务数据、凭证或生产渠道；没有改变生产路由、门禁、schema或部署状态。

## 后续边界

本次交付是统一开发基线，不是 React 与旧版全功能等价证明。生产切换仍需补齐或明确分批范围、核对未迁移入口、准备兼容发布包与回滚演练；现有历史验收证据按具体源码/夹具范围复用，不能机械累加计数。

## 部署预检发现的线上热修复补回

用户随后授权尝试部署。只读核对线上应用源码，发现 2026-10-21 类目输入边界热修复尚在 `react-migration-design` 未提交工作树，未进入合并提交。已核实 Python 与旧版 `channel.js` 文件 SHA-256 分别为 `4eaa556085f412095a9aabca2c950d86635ec0f825ee9fcba6e4f48875939419`、`28fc46aed52386a4cd1c6ec088d59d1461937720505cc5703acb3029ddfebde8`，与实际安装文件一致；原工作树保持不变。

本轮补回这两个源码文件的增量及两份直接测试，保留 2,000 字正式事实限制、1 MiB 总上下文限制、不发送内部原始描述、错误时终止后续批次及安全提示。修正旧恢复测试缺失的既有品牌预填/重绘依赖桩，不改变业务行为。

- 显式临时数据与 secrets 根沿用上文；`uv run --project commerce-ops pytest -q commerce-ops/tests/test_channel_category_recommendation.py`：35 passed，退出0。
- `node --test commerce-ops/tests/js/channel_publish_loading.test.mjs`：24 passed，退出0。首次执行暴露旧测试缺少品牌预填依赖，补齐测试桩后通过。
- 两份生产源码补回后与已安装版本逐字节一致。未修改真实业务数据、凭证或渠道；旧版入口继续保留。
