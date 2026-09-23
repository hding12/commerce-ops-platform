# 商品工作台交付（2026-09-23）

部署源码：`9904bf03e4bc56905a4e1b022964b305a929891e`。后续本文件为文档提交，不改变已部署源码。

- 品牌缺省：类型支持的品牌字段缺失或明确空值时填 `Genérica`，保留已填品牌；类型解析后本地补齐，不增加模型调用。不向无品牌字段的类型强塞未知字段，也不批量改写历史商品。
- 商品库：使用最近完成的 READY 主图版本、首个有效活动变体的首图，显示版本名，无 READY 使用占位。
- 页面命名：全量页「商品库」，详情页「商品工作台」。
- 渠道链接与状态：按已关联渠道标签分组，默认渠道进入即查，切换、重进及刷新自动查询；展示链接、状态/子状态、价格/币种、库存观测和 SKU 对应关系。失败明确历史时间；未发布不请求外部渠道；本版只读，不包含额外审核详情接口。

## 验证与运行态

Linux 定向回归 `488 passed, 2 warnings`，退出码 0；两个警告是既有测试依赖弃用提示。测试均用临时数据/凭证根与合成媒体、fake 服务。发布包在 Linux 用系统 Python 3.12 和正式 builder 构建；443 个安装源码/页面文件与提交一致。

Safari 真实操作：商品库封面→工作台；编辑合成原始描述、保存、刷新持久化；进入渠道默认查询、美客多/Paris 切换、离开重进和刷新；暂停及零库存、历史快照提示、未发布状态。未执行生产渠道写入。

正式部署 `deploy update` 成功、postflight 通过。13 项验收门禁通过、无失败/未知/缺失/过期；Admin 按用户授权执行 `system enable-writes`。随后 status 与 doctor 均为 `write_enabled`；doctor 7 项零错误/零警告，三服务 active。指定两个运营账号均启用且角色 publisher，授权身份访问商品库 HTTP 200、页面写入标志为 1。未读取密码或令牌、未用生产业务写操作验证权限。

服务器证据：

- `/var/lib/commerce-ops-evidence/product-workspace-9904bf0/final-gate-report.json`
- 同目录 `artifacts/workspace-tests-run.json`、`workspace-tests.xml`、`workspace-browser-evidence.json`、`workspace-content.json`、`workspace-review.json`
- `/var/lib/commerce-ops-evidence/product-workspace-9904bf0-postflight.json`
- 授权报告 SHA-256：`3258c1e2ce4c5131066b9dccc5c74ef3f068684c9e557403d9db879953eb2964`

代码在独立工作树实施与集成，Codex 审查后快进合入。原有两个未跟踪渠道 uv.lock 未变。生产凭证仅由既有受控服务解析；本次只读运行健康、账号状态及页面检查，未输出业务资料或凭证。发布后清理本轮临时 release 副本，保留已安装版本、回滚版本、正式数据和验收证据。
