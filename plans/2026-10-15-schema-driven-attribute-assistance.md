# 渠道属性辅助：以官方 Schema 与运营任务为准

状态：2026-10-15已部署 fa86e78，集成与合成浏览器验收通过；用户要求真实商品分析由其自行验证，未执行真实模型对照。用户已批准移除内部字段白名单、固定材质词表和类型排除，目标是减少人工填写；无需重新确认已有方案。

## Impeccable critique 结论

任务是选择商品、核对渠道字段、发布。主要障碍不是缺少输入框，而是已知资料被过滤、建议无法应用，以及选中状态在重绘中丢失。

- 官方 PATTERN_NAME 与内部 PATTERN 名单不一致，使可见图案不能辅助；应由当前官方可写 Schema 驱动，不按固定字段名排除。
- number_unit 被排除，使已有尺寸不能利用；保留官方单位元数据，并从已知资料提取，不凭图片猜精确测量。
- 建议值列表被误用为封闭枚举；以 allow_custom_value 和官方类型为准，自定义材质与图案可输入、可预填、可通过建议合并。
- 初次全选仅存在于 DOM；默认选择应进入页面状态，后续渲染、主图变更和分析不能清空。人工取消与恢复草稿仍保留。

## 实施边界

1. 所有官方可写属性进入辅助候选，传递名称、类型、建议值、自定义能力、单位与长度限制；无依据的字段返回明确未填原因，不在模型调用前静默消失。
2. 正式商品/款式/变体事实经既有敏感与决策数据过滤后供辅助使用。原始描述仍只发送本次用户选中的短证据，不扩大原始资料外发范围。
3. 人工值保留；有依据推断标为待确认。条码/认证编号及未知精确测量不编造。价格、库存及包装组成由既有确定性操作决定。
4. 官方只读、封闭枚举、账号权限、发布确认与审计保持。不以 UI 简化删除渠道必要校验。
5. 使用现有输入框和来源提示，不新增独立向导。品牌默认继续沿用既有规则。

## 验收

合成资料覆盖任意新增官方字段、PATTERN_NAME、自定义材质、带单位尺寸、封闭枚举非法值、人工锁定、未知条码、未授权原始描述、SKU 默认全选与手动取消/草稿恢复。真实浏览器验证填写、重绘、建议应用；不对正式库存、渠道商品或发布计划做测试写入。

官方参考：https://developers.mercadolibre.com.ar/atributos （2026-10-15读取）。候选值不等于所有类型的强制枚举；number_unit 使用官方单位。

## 实施与验收记录

- 后端采用官方可写 Schema 全量候选；正式款式名称、商品事实与变体维度作为有范围的上下文。移除定性建议必须原文逐字相等的限制，推断标为待确认；款式名称不会直接硬写成图案。
- 显式尺寸文本及复合尺寸可提取原数值/单位；自定义值按官方能力接收。已有商品/SKU事实直接预填，人工值与手动清空保持。SKU初次全选，建议数量区分商品级和SKU级。
- 集成提交：后端 e982485，元数据 f9f807d；前端 3f8e9b9/c18ce3d/f7ffe5f/9a2c2e1；合成浏览器 fixture 85b4cec。无数据库迁移、权限、渠道写入或数据合同扩权。
- 定向集成：`test_channel_attribute_advisory.py`、`test_channel_attribute_advisory_boundaries.py`、`test_channel_attribute_context_evidence.py`、`test_channel_attribute_evidence.py`、`test_channel_optional_attributes.py`、`test_channel_optional_attributes_api.py`、`test_channel_optional_attribute_input.py`、`test_channel_attribute_settings.py`、`test_channel_content_prefill.py`、`test_channel_frontend_contracts.py` 共262通过（退出0）。日志 `/private/tmp/attribute-final-tests.log`。使用显式 `/private/tmp/attribute-integration-*` data/secrets 与临时uv缓存。
- 元数据合同及Bridge测试148通过；ML定向元数据测试11通过。`node --check` 与 `git diff --check`通过。
- 内置真实浏览器在合成fixture验证默认全选、人工取消后重绘、SKU颜色尺码预填、图案建议、自定义Microfibra、带单位尺寸、人工清空不被AI覆盖；保存合成草稿并刷新，材质/尺寸/图案/选中SKU保持。模型响应为fake，未发布、未上传渠道图片、未改变正式库存。
- 扩大回归发现 `test_channel_optional_attributes_frontend.py` 的18项旧提取式测试失败；在原基线6ee7628重跑同样18项失败，原因一致（旧测试缺少页面依赖变量或ES模块文件）。本轮未改写这些测试来掩盖失败。基线日志 `/private/tmp/attribute-baseline-frontend.log`，集成日志 `/private/tmp/attribute-integration-tests.log`。
- 后续上线后仍需用真实商品执行一次属性分析，确认模型实际覆盖率；合成回归不能证明真实模型会填写所有可填字段。本轮未读取凭证正文、未复制正式媒体或订单数据作测试。

## 上线记录

2026-10-15 15:54（上海时间）完成10个运行文件的基线哈希校验、备份和原子替换。Web/Worker/Caddy均active；mingyue、dzk发布页和账号读取成功，静态资源哈希匹配。Application `system status --json` 退出0，write_enabled、schema46，无pending恢复项。备份 `/var/lib/commerce-ops-evidence/attribute-fa86e78`。无迁移，无渠道业务写入；用户要求部署后自行验证，未调用真实属性模型。

## 第二轮修复（2026-10-15）

用户复核发现颜色重复、图案与主色空缺。确认三处链路问题：系统颜色预填被当作锁定值；共享商品事实未覆盖变体候选；未勾选字段的完整 SKU 建议未自动应用。

- 允许自定义的 COLOR 在同色同尺码、不同明确款式时使用原色与原款式名区分；不编编号，尊重字段长度和人工值。MAIN_COLOR 可从正式颜色匹配官方值。AI不覆盖已生成的区分标签。
- 共享正式商品事实及明确测量可用于当前请求列出的变体，仍保留精确 key、单位、人工锁定及原始描述边界；图案从明确主题提炼待确认建议。
- 所选 SKU 全部具有有效建议时自动选中并填写相应字段；人工取消和修改在重试时保持。
- 运行提交 `487224d`。定向测试176通过，最后补充标签保护断言后前端67通过；内置浏览器用合成fixture验证自动应用长度、颜色建议、手改颜色与取消字段在重试后保持。未调用真实模型，不将fake结果作为真实覆盖率证明。
- 5个运行文件完成基线校验、备份部署；Web/Worker/Caddy active，发布页面、账号读取和静态资源核验通过。备份为 `/var/lib/commerce-ops-evidence/attribute-487224d`。用户这次线上分析是否完成仍待其补充状态文字；只见证据预览成功不能判定模型实际返回内容。


## User Product 回填修复（3b0153b）

- 实际受控属性分析耗时约 71.4 秒，返回全部 12 款图案以及共用销售方式、长宽；未执行商品保存或渠道发布。缺值不能统一归因为原始资料不足。
- 统一 UP hierarchy 与传统 allow_variations 的前端回填判断；共用建议下传到已选 SKU 字段，显式选择 SKU 字段时沿用共用值；保留人工修改、清空和维度取消。包装件数使用确定配置。
- 定向测试 67 passed；合成数据真实浏览器验证 UP 图案、55/35 cm 共用值转 SKU、12 件包装 Pack/12、重试保留人工 60 cm 与清空值；控制台无错误。
- 已部署 3b0153b 两个运行态文件，基线哈希校验、备份、页面/账号与静态资源检查通过，Web/Worker/Caddy active。
- 旧请求未完成分析的具体触发点尚无完整浏览器证据，不能断言均由同一原因造成；本轮补齐请求前渲染异常处理。


## 属性默认选择与取消恢复（deccb12）

- Impeccable critique：取消选择不应删除输入；勾选 SKU 属性不应将官方可选项变成必填。代码与合成浏览器复现旧版 LENGTH 首次 55 cm、取消后再勾选为空。
- 新建计划类目就绪后默认勾选适用可写 SKU 字段，迁移共用值后辅助填写。取消值/source保存在本次编辑作用域缓存，不进提交内容；账号、商品、Revision、类目、模式、包装变化后缓存失效。已存草稿不强制覆盖选择。
- User Product 逐 SKU 可选空值省略，不要求所有 SKU 拥有相同可选属性集合；官方必填校验、传统变体完整性校验与生产业务门禁保持。
- 67 项定向测试通过；真实浏览器验证默认 8 属性全选、图案与长宽回填、60 cm/手动空值连续两轮取消恢复、重算保留取消选择、可选空值进入第3步、必填 SIZE 缺失留在第2步。测试全部合成数据，无正式业务变更。
- 部署 deccb12 两个运行态文件；基线哈希、备份、mingyue/dzk 页面与账号读取、静态哈希验收通过，Web/Worker/Caddy active。

## UP 包装锁定导致辅助整体失败（f16e04f）

- 实际 Application 请求复现 HTTP 400：`locked_variant_attributes / unknown_attribute`。前端按 UP hierarchy 将包装字段视为 SKU 属性，后端 AI 候选仍仅使用 `allow_variations`，导致合法包装锁定在模型调用前被拒绝。此前合成浏览器的 fake 响应没有覆盖真实 Application 入参校验。
- 后端通过既有账号只读检查确认发布模式；仅 UP 在 AI 内部投影 CHILD_PK/CHILD_DEPENDENT/ITEM，预览、锁定、候选和证据绑定共用投影。官方 schema、发布 payload、legacy/Paris 与原始描述授权边界保持。
- 三份定向测试 116 passed，退出0；覆盖真实服务预览→建议、锁定值、非法锁、共享测量向每 SKU 提供证据及传统模式隔离。无新增依赖或迁移。
- 已部署 f16e04f；运行文件基线哈希、备份、页面/账号读取通过；Web/Worker/Caddy active，system status 为 write_enabled、schema46，无待恢复项。备份 `/var/lib/commerce-ops-evidence/attribute-f16e04f`。
- 部署后通过正式 Application 执行带全部12个SKU包装锁定的真实模型辅助：HTTP200，约81.3秒；图案、长、宽均12/12返回，材质返回，包装锁未被覆盖。未保存商品或发布计划、未执行渠道发布或修改库存。
- 本次仅后端修改；内置浏览器打开正式地址被 ERR_BLOCKED_BY_CLIENT 阻止，未声称完成本次线上页面点击验收。前端已有合成真实浏览器证据，核心入参/模型链路本次以真实 Application 请求验证；用户页面仍需重新辅助以取得新结果。
