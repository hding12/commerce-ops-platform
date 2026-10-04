# 渠道文本属性研究集成交付记录

日期：2026-10-04。基线 `bc175fc`。A/B/C 本地验收通过；未部署、未启用线上文本模型。研究原件保持只读。

## 已实现

- 独立渠道属性配置，固定 P2 与证据协议；`text_p2` 仅声明 TEXT 能力，不读取图片，不改变入库、类目模型或生产写门禁。默认继续既有视觉属性流程。
- 新增本地证据预览：只从原始描述中抽取有限明确的性别、材质、颜色、尺码和每包件数短句，按官方字段及商品/变体作用域过滤。复选框默认未选，逐次确认准确性及用途后才发送所选规范化值，不发送整段原文。
- 当前商品字段不伪造来源：作者、历史修改链未知，`confirmed=false`；仅允许受限精确值/已知规范化。原文与当前字段相同值去重，冲突不按顺序挑选。
- 建议严格校验完整字段、实际变体、枚举/自定义类型及证据引用；返回数组可重排。同色不同尺码可使用相同颜色。人工填写及清空不覆盖，过期/切换上下文拒绝旧结果，无可用证据或全锁定时不调用模型。
- 预览绑定用户、商品、Revision、类目 schema、模型配置、证据与签发时间；15 分钟有效。只修改时间不能延长旧预览。它是当前快照一致性标识，不替代身份、CSRF 或权限校验。
- 保留 Genérica 既有确定性默认。必填候选只增 GENDER，不放开所有必填字段。不创建 SKU、不改库存、不自动保存或发布。

主要提交：`130e2eb` 独立配置；`42cf11f` 受控输入/API/合同；`e32430d` 页面接入；`be510cb` 后端初版；`fd7d4f0` 后端边界修正。最后的主代理验收补丁包含 TEXT 能力限制、时间及作用域绑定、中文证据标签和独立反例测试。

## 验证与可追溯证据

测试使用显式临时 `COMMERCE_OPS_DATA_ROOT=/private/tmp/research-integration-data` 与 `COMMERCE_OPS_SECRETS_ROOT=/private/tmp/research-integration-secrets`，无真实数据。执行器为 `/private/tmp/channel-research-acceptance/venv/bin/python`，隔离 `.pth` 指向本次 worktree 源码与已安装依赖；未修改正式 venv。未因 uv 缓存权限/下载问题新增依赖。

命令统一前缀：`PYTHONDONTWRITEBYTECODE=1 COMMERCE_OPS_DATA_ROOT=/private/tmp/research-integration-data COMMERCE_OPS_SECRETS_ROOT=/private/tmp/research-integration-secrets /private/tmp/channel-research-acceptance/venv/bin/python -m pytest -q -p no:cacheprovider`，后接下列显式测试路径（均在 `commerce-ops/tests/`）。

| 范围 | 结果与证据 |
| --- | --- |
| advisory、evidence、独立 boundaries、optional_attributes、optional_attribute_input、API、frontend、settings、web_composition、cli_web_serve、ai_suggestions | 初次联合运行 289 passed / 1 failed；唯一失败为新增标签 helper 未注入 Node 测试 harness，已修复。`/private/tmp/channel-research-acceptance/final-tests.log` |
| `test_channel_optional_attributes_frontend.py`（修正 harness 后） | 20 passed，exit 0；`frontend-final.log` |
| `test_channel_attribute_advisory.py`、`test_channel_attribute_evidence.py`、`test_channel_attribute_advisory_boundaries.py`、`test_channel_optional_attributes.py`、`test_channel_optional_attribute_input.py`、`test_channel_optional_attributes_api.py` | 时间/作用域修正后 110 passed，exit 0；`advisory-final.log` |
| advisory、evidence、boundaries（最后无效证据免调用修正后） | 26 passed，exit 0；`advisory-boundaries-final.log` |
| `test_channel_frontend_contracts.py` | 53 passed，exit 0；`frontend-contracts.log`，后续变化仅证据标签与局部样式，相应前端 20 项已复验 |
| Git 边界 | `git diff --check` exit 0；原始研究及正式运行配置未修改，无依赖/锁文件变更 |

除第一条全路径外，日志均位于 `/private/tmp/channel-research-acceptance/`。时间篡改和商品级颜色误作变体证据先以失败测试复现，再修复；失败日志为 `ttl-before.log`、`scope-before.log`。最终无未解释的测试失败；既有第三方弃用警告未升级依赖。

真实 IAB 浏览器通过本地 8937 合成服务器验收，使用 `commerce-ops/tests/fixtures/channel/browser_fixture.py` 加本次临时 `/private/tmp/channel-research-acceptance/server.py`，模型与渠道均为 fake：

1. 原始证据默认不选、不调用属性模型；仅用商品资料时，性别/材质仍空，SKU Negro/M 能填入。
2. 明确确认后 GENDER 补成 Mujer/Hombre，来源标“文本辅助建议”，品牌 Genérica 保留。
3. 同色 SKU 分别填 Rojo/M 和 Rojo/L；手动清空 GENDER 再调用仍为空且标人工修改。
4. 确认两条矛盾材质后，即使 fake 模型选第一条，后端仍令材质留空，页面黄色提示“商品资料中的信息有冲突，请手动确认”。截图目检证据区、按钮、冲突提示排版通过。
5. 保存合成草稿并刷新，GENDER、品牌和各 SKU 属性均保留；证据授权复选框重新未选。未点击上传图片或发布。
6. 测试环境曾遗漏无端口 allowed host，导致浏览器 Origin 拒绝；仅修正临时 fixture。未削弱生产校验。fixture 的账号查询宣称 User Products、冻结配置却未带相同标志，导致刷新后组合标签不同；属于旧合成 fixture 不一致，本次核对了持久化属性，未据此修改真实发布逻辑。

最终时间/作用域补丁不改变页面交互，使用上述定向边界回归验收；真实模型网络兼容性不在 fake 浏览器结果内。

## 启用及回退

完成 D 阶段的独立脱敏泛化案例、真实 Provider 请求格式与参数兼容验证后，在受控部署配置中设置：

```text
CHANNEL_ATTRIBUTE_AI_MODE=text_p2
CHANNEL_ATTRIBUTE_AI_MODEL=openai/gpt-6-luna
```

prompt/schema/task type 使用代码固定默认，不必重复配置。Provider、endpoint、凭证引用及参数沿用既有经过校验的配置；部署时必须确认该 endpoint 实际支持模型与参数，不能据此记录推断线上可用。开关仅影响渠道属性，不会启用系统写权限。

回退时移除全部 `CHANNEL_ATTRIBUTE_AI_*` 覆盖并按既有流程重启，恢复原视觉属性流程。未知模式、不完整配置或协议版本不匹配会拒绝启动。

## 尚未覆盖

- 未运行封存泛化集或真实模型调用，不能把研究训练集分数当成本实现线上准确率。当前本地抽取比研究 C 证据集更保守，非明确短句、复杂成分比例、未知自由文本会留空。
- 不支持未知历史人工修改链，不能自动判定新旧原文的替代关系；显式表单人工修改仍优先。
- 未验证图片/150 KB 压缩或新品类视觉入库，本研究不构成替换入库模型的依据。
- 未部署、未推送 GitHub；未访问真实凭证、生产日志、业务数据或原始媒体，未进行生产渠道 API 写入。
