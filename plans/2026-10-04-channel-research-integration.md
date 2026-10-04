# 渠道属性研究集成准备方案

日期：2026-10-04。状态：A/B/C 已验收；D 已完成独立合成真实模型验证、Linux 测试及部署（`262157e`），最终写入授权及重启后账号复核通过（write_enabled，mingyue/dzk 可写）。初始代码基线：`bc175fc`。最新事实见交付记录末尾。

**目标：** 将已验证的文本属性研究转成受控的渠道辅助填写能力，减少人工补填，同时保留人工值、SKU、库存和发布门禁。

**架构：** 沿用 Application → AI Service 的只读建议流程，建立独立属性模型配置、受控证据输入和严格输出适配层。建议仍由现有表单确认保存，不让模型直接修改商品或渠道。

**技术栈：** Python / FastAPI、现有 AI Provider Port、JavaScript 渠道表单、pytest 与真实浏览器。

## 1. 研究依据与适用范围

研究任务 `v2-research`（`01a0cc35-6c56-7ce0-a943-00dd0068d7f1`）于 2026-10-03 收尾。成果位于独立研究工作树的 `plans/research/channel-attributes-2026-09-25-prompt-study/`，尚未提交；必须保持原件只读，实施前冻结选用的提示词和脱敏 fixture，不能整树合并。

推荐候选为 `openai/gpt-6-luna + P2 + C`：13 个文本训练案例、26 个可靠断言中通过 24 个（92.3%），报告中的可填字段端到端正确率 100%，冲突召回率仅 50%。报告中单次请求延迟中位数 3.31 秒。不能将训练集指标解释为线上准确率。

备选 `google/gemma-4-31b-it + P1 + C` 的冲突召回较高（75%），但不设置为自动失败重试模型。任何模型切换均需显式配置与相同验收。

本轮没有图片输入，没有验证 150 KB 图片压缩路径，也没有验证入库视觉识别。不能据此替换入库模型或宣称解决图片颜色、款式和套装识别。封存泛化集未参与选型；手工修改保护没有真实案例覆盖，必须补合成回归和浏览器验收。

本次只运行离线 `offline_eval.py --validate-only`，退出码 0：13 cases、43 assertions、50 evidence references；这是数据引用有效性验证，不是重新调用模型或复现上述成绩。

研究文件 SHA-256：

| 文件 | SHA-256 |
| --- | --- |
| README.md | 3cd403e6d1fa05ba52a83b8fd8309e53341104977a2c4831cfec697ff844e9a9 |
| RUN-REPORT.md | 05d7b42eda557582f5fb41200983a12f1ff9c0a28185e7dc1713a2f12afca0f6 |
| PROMPT-CANDIDATES.md | 3f7289d7f28e9223f25eeb0de95df1c42a7fd5df4b70db0c4c822a32d45aa751 |
| INPUT-OUTPUT-CONTRACT.md | 2f67eee0670272614314a4f14ea2c0f0e2e6f80e632d3c95266b06baee53caf7 |

## 2. 当前代码缺口

| 位置 | 已核实问题 | 集成方向 |
| --- | --- | --- |
| `commerce-ops/src/commerce_ops/application/channel/optional_attributes.py` | 商品候选排除所有 required 字段；输出是扁平属性及变体映射，不能直接接研究输出 | 对 GENDER 等明确授权字段扩充候选；增加严格适配与诊断 |
| `commerce-ops/src/commerce_ops/adapters/channel/optional_attribute_input.py` | 输入包含当前事实、款式、尺寸和图片映射，没有 source_description；缺少完整原始溯源 | 独立构建证据集合；未知溯源标未知，不冒充人工确认 |
| `commerce-ops/src/commerce_ops/cli/web.py`、`commerce-ops/src/commerce_ops/cli/channel_composition.py` | 渠道 profile 从入库 profile 继承模型等配置 | 属性任务专用覆盖，不影响入库和分类任务 |
| `commerce-ops/src/commerce_ops/web/static/js/channel.js` | 已有人工值、人工清空、异步上下文保护；当前只识别旧输出 | 保留保护，适配证据、冲突和留空原因，避免旧请求覆盖新编辑 |

BRAND 的 `Genérica` 确定性兜底已存在，应保留并回归，不重新交给模型猜测。SKU 批量配置后的属性继承是独立问题，本研究没有证明它已经解决。

## 3. 分阶段实施

### A. 独立配置与严格适配（可先做，不外发原始描述）

1. 为现有属性服务增加失败测试：合法研究输出转换为现有建议；未知属性、未知变体、非法枚举、伪造 evidence_id、冲突却给值、空值覆盖均拒绝应用。
2. 固定 P2 版本和 schema 版本；将研究数组输出适配成现有表单建议，额外返回可解释诊断。`blank`、`conflict`、`manual_value_locked` 不生成覆盖建议。
3. 官方 schema 决定合法字段和取值，不作为商品事实。保留字段类型、列表、自定义规则和作用域；仅用明确 allowlist 扩充必填候选，不能放开全部 required 字段。
4. 属性模型配置独立；无覆盖时保持兼容，不默默改变分类与入库模型。模型不支持请求格式时给明确错误，不自动换模型。
5. 现有视觉流程保持不变。文本候选试验通过独立配置/入口验证，不将当前有图辅助悄悄改成无图辅助。

直接测试文件：`test_channel_optional_attributes.py`、`test_channel_ai_suggestions.py`、`test_channel_web_composition.py`，均位于 `commerce-ops/tests/`。

### B. 受控来源证据 C（用户已确认）

V2 设计合同第 145 行和根 AGENTS.md 明确 `source_description` 不自动进入 AI。用户已在本方案后明确同意；本次实施将把受控例外同步写入权威合同与相关 AGENTS.md。

推荐允许用户预览并确认本次可发送的属性证据片段；不自动外发整段原始描述。过滤必须发生在本地：只允许材质、适用人群、颜色、尺码、包装等相关片段；排除账号、联系人、订单、买家信息、凭证、价格、成本、库存和无关文本。仅按关键字删除不足以保证安全，无法确认的片段不发送。

每条 claim 分配 evidence_id，保留来源版本、作用域、是否人工编辑/确认、替代关系；发送不含内部路径和账号信息的临时引用。日志只记录允许的元数据，不保存整段原文。翻译和 AI 改写共享来源，不计为多份独立证据。没有历史记录的字段不可编造作者、确认或 supersedes。

例：原始输入“女款，棉”，后续用户明确改为“材质改为聚酯”并确认替代，则材质采用新值；若同段同时写“棉”和“聚酯”且没有替代说明，材质留空并说明冲突。模型顺序、措辞强弱和重复次数不能消解冲突。研究 A14 尚未稳定解决，必须有确定性保护。

先写输入过滤、缺失溯源、同源重复、跨变体范围、人工替代和冲突留空测试，再实现证据构建。直接测试：`test_channel_optional_attribute_input.py`；接口测试：`test_channel_optional_attributes_api.py`。新增预览交互实施前按仓库要求做 UI 设计审查。

### C. 表单接入与验收

保留已有值及人工清空；请求发出后用户修改、切换商品/类目/版本或离开页面，旧结果不得覆盖。未知布尔值不能变为“否”。不创建 SKU、不改库存、不自动保存或发布。

真实浏览器覆盖：空 GENDER 可按证据建议、品牌枚举/自定义兜底、不同变体作用域、人工编辑和清空、迟到响应、冲突原因、失败后重试、保存后刷新。测试文件：`test_channel_optional_attributes_frontend.py`，并保留真实交互证据。

运行定向测试时必须显式临时 DATA_ROOT 与 SECRETS_ROOT：

```sh
COMMERCE_OPS_DATA_ROOT=/private/tmp/channel-research-test-data COMMERCE_OPS_SECRETS_ROOT=/private/tmp/channel-research-test-secrets uv run --project commerce-ops pytest -q commerce-ops/tests/test_channel_optional_attributes.py commerce-ops/tests/test_channel_optional_attribute_input.py commerce-ops/tests/test_channel_optional_attributes_api.py commerce-ops/tests/test_channel_optional_attributes_frontend.py commerce-ops/tests/test_channel_ai_suggestions.py commerce-ops/tests/test_channel_web_composition.py
```

测试目录只使用自建假数据和假凭证。实施按小功能先复现失败、最小修复、定向测试、审查提交；不修改研究原件。

### D. 模型验证与发布

冻结候选后，用未参与选型的脱敏渠道案例验证，再进行经授权的小批量只读建议试验；不能拿训练案例重复跑作为泛化验收。若希望继续用同一模型处理图片，必须另补真实压缩路径、图片顺序和变体映射评估。现有研究不覆盖这一步。

硬门禁：结构非法或证据不存在不得应用；人工值不得覆盖；冲突不得自动填；SKU/库存/渠道状态不得改变。完整统计成功、失败、解析错误、留空和冲突，不能只计算 HTTP 200。

部署前核对实时配置与依赖能力，完成相关验收；独立开关逐步启用，保留原配置回退。部署和启用另按已有生产门禁执行；本准备稿未授权渠道 API 写入。

## 4. 下一步与待决事项

用户已确认按 A → B/C 实施，包括“预览并确认后发送属性证据片段”这一受控方式。未经确认可使用现有合规商品事实做接口与适配验证，但不能宣称已完整集成输入 C 或达到研究指标。

实现与验收见 [交付记录](evidence/2026-10-04-channel-research-integration.md)。研究原件未修改；后续 D 阶段仅通过现有 CredentialResolver 调用合成文本模型，部署时启用非敏感独立配置，未读取真实商品/媒体或调用平台写 API。正式工作树原有两个未跟踪 uv.lock 和 research/ 均保留。
