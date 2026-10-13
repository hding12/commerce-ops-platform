# 已发布渠道标题与描述编辑实施合同

目标：渠道全店目录及商品渠道页共用已发布文案编辑能力，界面/机器同校验。仅修改标题或描述，不改本地 Product、历史发布 payload、价格、库存、图片、类目或包装组成。

2026-10-13 用户确认：Editor 拟定，Publisher/Admin 明确确认执行；新增独立 `channel.content.read/draft/execute`，旧凭证不扩权。沿用现有 Channel 账号可见范围，不宣称新增凭证级账号隔离。每次操作固定一个账号，远端逐项核验 seller/site 归属。

## 官方合同与历史复用

- [官方价格按变体文档](https://developers.mercadolibre.com.ar/precio-variacion)：UP 模式由平台生成 title，不直接 PUT title。优先复用历史 `meli_listing_copy_correction.py` 的 `PUT /user-products-families/{family_id}`，只提交 `family_name`；此端点修改整个 Family，共享名称异步传播。先完整读取 Family、UP、所有 sales-condition item 成员；预览列出全部影响，不能因仅勾选一个链接隐去兄弟链接。KIT 家族不支持此端点，标题阻断，描述仍可独立操作。不同候选名称指向同 scope 时阻断。
- 不使用逐 item 改 family_name 的替代路径，避免无意重组 Family。传统模式 `PUT /items/{id}` 只提交 title；已有销量不允许改 title，不能据此阻断描述。
- [官方修改规则](https://developers.mercadolibre.com.ar/producto-sincroniza-modifica-publicaciones)及[描述文档](https://developers.mercadolibre.com.ar/es_ar/metricas/descripcion-de-articulos)：描述 `GET/PUT /items/{id}/description`、不存在时 POST。文档把描述绑定 item，UP共享属性列表不含描述，因此按item独立修改/回读，不假定自动同步。
- Family 更新文档与旧 item family_name 更新的销量限制不同，不把旧 item 路线的 sold_quantity=0 无差别套在 Family 端点；仍以官方响应为准，不尝试绕过拒绝。

## 交互

渠道 → 标题与描述：账号筛选，分页读取全店链接，父行有可放大缩略图。UP按 Family→User Product→链接，传统按链接→变体；传统变体共享item内容，不独立提交。商品渠道页提供同一页面的product筛选入口，限制本商品已关联链接。

最多50链接每批。读取后勾选明确修改字段，统一填写或逐项修改；未勾选字段不提交、空白不代表删除。预览标明旧值、新值、不可修改原因、共享影响，确认后显示逐字段结果。加载禁用所有操作，历史可恢复，UNKNOWN只读核对。

## 实现分工

1. Application/SQLite：`application/channel/published_content.py`、`infrastructure/sqlite/published_content_{repository,migration}.py`；独立计划/幂等/锁/永久审计表，schema46。持久claim先于网络调用；锁scope为账号+共享标题身份或item描述，结果未知保留锁。原始发布记录保持不可变。
2. Gateway：`infrastructure/published_content_gateway.py`，只允许上述固定路径/字段，回读Family及全部item传播。字段级指纹避免同计划标题变化误阻断描述；预览仍校验编辑时完整指纹。
3. 双入口及机机：`web/api/channel_content.py`、composition、machine operation registry；界面权限使用既有READ/PRODUCT_WRITE/CHANNEL_PUBLISH。新scope经显式签发。
4. 前端：`channel_content.html/js/css`、channel总览及product_channels入口。沿用既有字体/颜色/间距，紧凑可折叠表，固定表头；状态同时文本与颜色，键盘可达、焦点可见、loading/error/empty明确。

## 验收

先失败反例再实现。合成数据/fake transport覆盖传统/UP、scope去重与冲突、已有销量、缺描述、成员不全、并发CAS、重复确认、门禁/角色/scope、部分成功、超时/异步传播和刷新核对；真实浏览器操作两个入口及缩略图/树/勾选/预览/确认/历史；不向真实渠道写测试文案。分层定向回归及迁移完整性检查后由Codex合入。


## 本地验收（2026-10-13）

- 集成基线457087e；三个实施补丁为 e4b836a、db3e52e、bb010bc；主代理补齐官方Family gateway、schema46注册、实际HTTP集成测试及UI联调修正。
- 后端定向54项：服务、Repository、Gateway、实际HTTP、界面API和机机边界。相关组合根/CLI/身份/迁移回归95项通过；schema升级测试已更新为当前注册版本，并验证旧记录、备份及完整性。无真实渠道写入。
- 前端Node9项、安全扫描49项通过。命令：`uv run --project commerce-ops --offline pytest -q <上述定向测试路径>`；`node --test commerce-ops/tests/test_channel_content_frontend.js`；`python -m unittest discover -s scripts/security/tests -v`。临时根为 `/private/tmp/content-tests`，测试缓存和假数据均隔离。初次迁移断言仍期待45、后续新文案断言误套到Family场景，各已定向修正通过；保留Starlette弃用警告，不影响结果。
- Safari真实浏览器（8896合成服务）完成账号加载、选择Family、统一标题/描述、三项预览、明确确认、回读成功、刷新后历史恢复、Family展开与父级图片弹窗。商品筛选入口仅载入关联的一项；共享预览仍展示完整Family。Viewer无修改控件；Editor可预览但无确认按钮。窄窗口表格和长页滚动可操作。
- 未读取或修改正式凭证/业务运行态，未用真实渠道执行测试；本条不代表已部署或实际店铺文案已改动。机器能力及UI约束对照见 [操作说明](machine-access/2026-10-13-published-content.md)。
- 限制：平台传播可能异步，UNKNOWN仅核对；被官方限制的名称不绕过。同步批次可能超过客户端等待时间，必须查计划而非换key重发。
