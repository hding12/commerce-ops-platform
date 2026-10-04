# 渠道文本属性研究集成交付记录

日期：2026-10-04。初始基线 `bc175fc`，A/B/C 本地验收为 `8d2d725`。下列初次验收与后续 D 阶段分别记录，当前状态以末尾最新记录为准。研究原件保持只读。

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

## 初次 A/B/C 验收时尚未覆盖（后续进展见 D 阶段）

- 未运行封存泛化集或真实模型调用，不能把研究训练集分数当成本实现线上准确率。当前本地抽取比研究 C 证据集更保守，非明确短句、复杂成分比例、未知自由文本会留空。
- 不支持未知历史人工修改链，不能自动判定新旧原文的替代关系；显式表单人工修改仍优先。
- 未验证图片/150 KB 压缩或新品类视觉入库，本研究不构成替换入库模型的依据。
- 未部署、未推送 GitHub；未访问真实凭证、生产日志、业务数据或原始媒体，未进行生产渠道 API 写入。


## D 阶段实际模型验证与兼容修复（2026-10-04）

连接恢复后，在 Linux 上通过现有 CredentialResolver 调用 OpenRouter 的 `openai/gpt-6-luna`，仅发送独立合成短属性。9 个初始案例覆盖中西文性别/材质、包装、冲突、同色多尺码、当前事实、人工锁定、未授权原文、否定与无证据；追加 3 个新案例验证包装冲突、人工锁定与原文冲突、Unisex 同色多尺码。没有读取或发送真实商品、图片、订单及完整原始描述，也没有复制或显示凭证。

初次 I03 暴露兼容缺陷：模型正确返回空材质并引用两条冲突证据，适配器却把“空值附证据”整体拒绝。`a116ebc` 修复：只允许 `conflicting_evidence` 空值引用同作用域同字段、不同值的真实证据；其他无效引用仍拒绝。已确定的冲突在模型调用前隔离，保留无冲突字段继续生成。P2 提示词、schema 与参数未调优。先复现 2 个失败，再定向回归 77 passed。

实际请求记录：初轮 3 次（I01/I02 通过，I03 失败）；诊断 1 次（已得到相同失败，但临时诊断脚本误访问 `.issues` 而中止）；修正诊断脚本后 5 次（I03 失败，I04–I09 通过，其中 2 项按设计零调用）；修复后 I03 与 J01–J03 四项全部通过，共 4 次。总计 13 次真实请求，全部为合成文本；诊断脚本中止那次缺失 usage，不宣称完整费用统计。初次本机预检因研究临时凭证不存在而零请求，不能当作模型失败。每轮冻结代码、模型、参数、提示/schema/案例 hash，失败记录保留，不以最终结果抹去前期失败。

Linux 临时证据目录为 `/tmp/channel-attribute-live-evidence`、`channel-attribute-live-diagnostic`、`channel-attribute-live-diagnostic2`、`channel-attribute-live-final`；最终 4/4，先前 8 个无冲突案例的通过证据按未改动路径审查复用。固定温度 0.2、max_completion_tokens 16384、reasoning none/exclude true。提示 hash `cc24898993641872475075435227f900180f78d093536246d74867f2281773bf`。

真实 IAB 在当前修复源码的本地合成页面再次操作：勾选 Hombre 与 Algodón/Poliéster 两条冲突证据后，性别 Hombre、SKU Negro/M 正常补全，品牌 Genérica 保留；材质为空并显示“商品资料中的信息有冲突，请手动确认”。未保存真实商品或发布。

部署前检查另发现受管部署 env 尚不接受渠道模型两项配置；补齐解析、规范化落盘和 update/rollback 兼容后才允许启用。旧 env 缺省继续原模式，不写空开关，不影响入库模型及权限门禁。最终 Linux 测试、构建和运行态验收见后续记录。

## Linux 部署与最终运行态验收（2026-10-04）

运行源码已从 `7faf722` 切换至 `262157e18c495cdb3ead2ca3c5d6af0af45a4d6e`，release 为 `channel-attributes-262157e`。配置已显式启用 `text_p2` / `openai/gpt-6-luna`，部署脚本确认三项 Intake 配置逐字不变。

- `a116ebc` 冲突修复；`4624387` 实际验证记录与部署合同；`262157e` 受管配置补丁（代理原提交 `2caaa7e`）。代理只修改 6 个授权路径，主代理完成审查与合入。
- 配置定向回归：205 passed，exit 0。初次环境缺少源码 PYTHONPATH 与中途模板缺省断言问题均保留诊断，最终消除；模板只保留注释示例，不默认启用。
- Linux 集中验收：666 passed / 2 既有依赖弃用 warnings，exit 0，87.52s；涵盖属性/advisory/evidence/API/真实 Node 前端测试、Provider、配置、deploy/update/失败回滚与 `acceptance/security`。命令与临时根见 `/tmp/channel-attribute-linux-evidence/tests.json`；未以没有 Node 的早期 349 passed / 41 skipped 作为验收。
- 官方 `build-release.sh` 干净源码构建，`UV_PYTHON_PREFERENCE=only-system UV_NO_CACHE=1`，frozen/no-dev/no-editable。12 个变更的已安装源码文件与源码逐字一致，部署模板/README 一致；解释器 `/usr/bin/python3.12`，服务用户 `--version` 冒烟通过。
- 受控 `deploy update` exit 0，三项服务和 system/deploy doctor 在随后门禁组装时通过。13 个维度 passed，failed/unknown/missing/stale 均为 0；受影响领域采用当前测试，未变更的 media/inventory/compat 引用已审查的旧验收。最终 bundle 路径 `/var/lib/commerce-ops-evidence/channel-attributes-262157e`。
- 当前程序回退包为 `/tmp/channel-attribute-rollback-release-7faf722.tar.gz`（69 MB）；变更前非敏感 env 存于受管 backups 的 `channel-attribute-env-262157e/before.env`。不含或复制真实凭证。

最终授权期间曾出现 SSH/HTTP 建连超时；恢复连接后核实三服务 active、上一次授权命令没有执行，随后按受控 CLI 开启写入成功。报告 SHA-256 为 `0a30ec0cb9fe7c3f8a8f5fb34b69dfb6385f18d30826e789a7a5674a0c6de218`。`deploy restart` exit 0；首次紧接重启的 HTTP 核查早于监听就绪而 connection refused，未重复重启，稍后只读核查 exit 0：

- mode=`write_enabled`；系统 4 项检查 errors=0/warnings=0。
- mingyue/dzk 的只读能力查询均 `can_write=true`；未修改角色或密码。
- 未认证 HTTP 返回 401；线上 `channel.js` / `channel.css` 与当前源码逐字一致。
- 渠道模式 `text_p2`，模型 `openai/gpt-6-luna`；入库模型实测仍为 `qwen/qwen3.8-27b`。
- 最终结果 `/var/lib/commerce-ops-evidence/channel-attributes-final-262157e.json`；没有真实商品/SKU/库存更改或生产渠道 API 写入，没有推送 GitHub。

本轮已完成。模型评估仅代表这些合成文本案例，不能外推为所有品类准确率；复杂成分、无明确证据等仍留空。图片压缩与新品类视觉入库不属于本轮变更。
