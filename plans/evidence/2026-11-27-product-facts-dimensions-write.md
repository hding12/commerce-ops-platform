# facts 与 dimensions 写入实现验收

2026-11-27，基线 `063ee6c9`，隔离分支 `codex/product-facts-dimensions-20261127`。用户授权实现 Product/Style facts 写入及正式变体 dimensions 原地更新。主代理审查后合入本地主线；本记录不代表生产部署或凭证签发。

## 结果及范围

- 新接口：POST `/api/v1/products/{product_key}/structure/facts`，机器别名 `/machine/v1/...`；13个 canonical facts key，严格请求对象、es-CL、Product/Style scope与Product Type TEXT约束。
- 新接口：POST `/api/v1/products/{product_key}/variants/{variant_id}/dimensions`，机器别名 `/machine/v1/...`；部分更新color/size，保留SKU、生成basis、variant身份及其它资料。
- 独立Admin scope `product.facts.write`、`product.dimensions.write`，旧scope不能到达新入口。已装配真实Web启动路径与capabilities schema。
- 全部写入复用MutationExecutor、锁内Revision CAS、幂等、维护门禁、原子审计和Revision持久化；无数据库迁移、无新依赖，无库存或渠道写入。
- 当前color/size与历史SKU basis分离，保留style_key一致性；扩尺码使用当前颜色生成新SKU依据。
- 图片分组变化遇到原组/目标组的共享详情图或任一版本共享主图绑定时返回 `shared_media_regroup_required`，整笔不写入。普通variant媒体绑定不因此阻断。预检和锁内均检查；已完成请求重放不重复读取后来变化的媒体状态。

## 验证证据

日志目录 `/private/tmp/facts-dimensions-20261127/`，临时证据不承诺永久保留。命令均从隔离仓库根执行，设置任务临时 `COMMERCE_OPS_DATA_ROOT`、`COMMERCE_OPS_SECRETS_ROOT` 与 `UV_CACHE_DIR`，仅使用自建合成商品/身份/媒体。

| 日志 | 定向测试范围 | 结果 |
| --- | --- | --- |
| integrated-final.log | facts服务/API、dimensions服务、机器入口、主代理持久化/越界/竞争回归 | 46 passed，退出0 |
| acceptance-final.log | 最终依赖校验补丁后的机器/主代理回归、完成后媒体变化重放、新增扩尺码颜色测试 | 24 passed，退出0 |
| machine-web-final.log | 机器入口、原text写入机器合同、machine identity、实际CLI Web装配 | 97 passed，退出0 |
| adjacent-tests.log | structure service/persistence、size variants/matrix、原text service | 79 passed，退出0；新增expand颜色用例另见acceptance-final |
| core-final.log | v2 models、product store、SKU生成依据集成barrier相关用例 | 159 passed，退出0 |
| security-tests.log | `python -m unittest discover -s scripts/security/tests -v` | 49 tests OK，退出0 |

平台测试前缀：`uv run --project commerce-ops pytest -q`，显式文件分别为 `commerce-ops/tests/test_product_facts_write.py`、`test_product_facts_write_api.py`、`test_product_variant_dimensions.py`、`test_product_fact_mutations_machine.py`、`test_product_fact_mutations_regressions.py` 等上述范围文件。核心命令：`uv run --project product-core/tool-src pytest -q product-core/tool-src/tests/test_v2_models.py product-core/tool-src/tests/test_v2_product_store.py product-core/tool-src/tests/test_v2_s2_01_integration_barrier.py::test_barrier_internal_sku_is_never_generated_nor_reverse_derived`。

主代理检查了真实机器handler落库、重新读取旧/新Revision、重复请求、不同payload冲突、维护模式、独立scope/角色、未知与额外字段、Product/Style归档、作用域、文本长度/locale、维度归一/空值/重复活动身份、锁内SKU/名称/媒体越界、共享媒体在预检后变化以及改色后扩尺码。scope与关键API/域合同没有未解释测试失败。仅有既有Starlette弃用警告。

`git diff --check`通过。facts代理最初错误使用大写VALUE、测试被stale Revision掩盖；dimensions初稿媒体repo方法/分组判定不正确，均由主代理指出并修复后重新验收，未进入生产。开发和测试未读取凭证正文、未访问或修改正式业务数据、未请求渠道API、未远端Git推送。

## 使用与限制

完整请求、权限及错误处理见 [合同与调用文档](../machine-access/2026-11-27-product-facts-dimensions-write.md)。这是API功能，没有页面改动；通过真实FastAPI handler HTTP测试，不宣称浏览器点击验收。

实现提交 `691644f3` 已部署；尚未签发包含新scope的生产机器凭证。首次维度纠正后，新Revision可能无法被旧的basis严格匹配版本读取，后续发布必须按文档处理回滚兼容性，不能任意回退旧代码或恢复旧备份覆盖业务数据。


## 生产发布验收（2026-11-27）

- 线上代码：`691644f3a23ab02aa2d1c4ec90b6e6a0da3061f7`；兼容回滚：`fcdd94b5fd5f5ed3d5ce4c9d1364c01580afae4a`。回滚保留旧功能，但可读取纠正维度后的Revision，且扩尺码使用当前颜色；核心159项与扩尺码1项测试通过。不得改用未适配旧版本。
- 按C类兼容代码发布：无schema迁移、无启动业务数据改写、无业务备份恢复、无生产商品测试写入、无渠道请求。主包与回滚包依赖和前端保持一致，保留旧哈希资源。
- 两份13维证据经原工具绑定候选；主包报告SHA256：`9bdf403cbb377e128ffb8def9484248e154ce1c2c0272bfb33629d3795483987`；回滚报告：`718dfbabfc9b7dbf46c1dc359332ebcb08b2f4f5b9a47001e7239608267f5640`。
- 首次维护审计COMMIT遇到SQLite锁竞争，自动回滚后仍受锁影响；停止Web/Worker后schema和pending检查恢复正常，通过原enable-writes恢复兼容版本，healthz正常。重试先暂停调度并停止占锁进程；deploy后暂停启动进程完成原enable-writes，再启动服务。未修改数据库、journal或授权表绕过门禁。
- 成功重试切换耗时124秒（不含此前构建、失败和恢复时间）；安装代码、healthz、启动后的write_enabled、4项system status及10项deploy doctor全部通过。Web/Worker零重启循环，广告和销售任务已恢复。安装包确认两个机器操作及Admin-only scope，检查不发送业务写入。
- 本次未签发/扩大任何生产机器凭证；调用方仍须显式获得`product.facts.write`、`product.dimensions.write`。
- 日志：服务器`/var/tmp/commerce-facts-release-20261127/switch-v2.log`、`switch-seconds`；证据bundle：`/var/lib/commerce-ops-release-evidence/691644f3/react`与`fcdd94b5/react`。仅清理本次未使用的中间构建`7cea6d01`，保留最终主包及兼容回滚包。
