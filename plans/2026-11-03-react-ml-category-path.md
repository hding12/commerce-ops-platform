# React ML 发布按路径选择类目

目标：已知类目路径时能逐级浏览官方类目并明确采用，保留搜索/推荐，不依赖AI，不执行生产发布。

设计审查（ui-ux-pro-max / frontend-design）：沿用现有卡片、字体、颜色与焦点样式，新增按需展开的「按类目路径选择」。面包屑返回上级，子类目按钮逐级前进，显示完整路径；浏览不改草稿，可发布具体类目才可采用，复用现有choose和属性兼容确认。加载/空/不可发布/错误重试与disabled均明确；账号/渠道变化取消请求，拒绝晚响应。

冻结接口：GET `/api/v1/channel/mercado/categories/tree?channel_account_key=...&category_id=...`，根不传category_id。返回data含site_id、current_category（根null，节点含category_id/name/path_from_root:[{id,name}]/is_selectable）、children:[{category_id,name}]、retrieved_at。复用READ + channel.sync +账号归属；仅Mercado，不新增机器scope/操作。通过现有Application组合查询服务、bridge和Adapter，不由Web直连渠道；新增专用DTO/可选Port不强迫其他渠道实现。

根GET `/sites/{既有Adapter站点}/categories`，详情GET `/categories/{id}`。沿用现有组合根冻结站点MLC，不新增账号站点配置，站点不接受浏览器输入；严格验证节点/路径/子项属于既有Adapter站点，拒绝注入、错ID和坏响应。仅children_categories明确为空且settings.listing_allowed===true时允许采用，未知保守不可选，最终发布preflight保持原样。错误不泄漏远端正文，无平台写入或重试合同变化。

官方依据（2026-11-03）：https://developers.mercadolibre.cl/es_cl/categorias-y-atributos 官方搜索索引片段列明根/节点GET及path_from_root、children_categories；该页及CL英文、AR西文、BR葡文同主题正文打开均403。此为访问受阻，不是无文档，不宣称阅读全文或实时完整性/发布资格保证。只开发合成fixture，不探测生产接口、不试写。

实施：后端独立worktree交付窄查询和直接测试；前端独立worktree交付浏览组件与既有采用流程集成；Codex审查合并并做真实Chrome验收。定向覆盖根/分支/叶/不可发布/坏响应/跨站/权限/账号、晚响应、只浏览不改草稿、属性兼容二次确认及Paris原行为。所有测试显式临时data/secrets，不读取凭证或正式数据。当前任务先完成本地实现验收，不将旧版本部署授权解释为自动发布本次新功能。

## 本地验收（2026-11-03）

前端补丁 d3575fce（源 2fec01b0），后端补丁 e341f0ca；Codex 审查写集、跨包转换及已有权限入口。未读取真实凭证、正式业务数据，未发起渠道写入，未部署。

- 平台 API/read-services/跨包契约：180 passed，pytest 退出 0；日志 `/private/tmp/ml-category-api-tests/platform-targeted.log`。
- ML Adapter：153 passed，退出 0；日志 `/private/tmp/ml-category-api-tests/ml-targeted.log`。
- React PublishCategorySection/PublishDraftPage：48 passed；typecheck/build 均退出 0，日志 `/private/tmp/react-ml-category-tests/`。
- 所有自动测试使用显式临时 data/secrets 根；平台测试复用既有 venv、通过 PYTHONPATH 加载当前补丁。现有依赖弃用警告未改动；ML 首轮缓存目录权限警告不影响断言。
- 真实 Chrome 在本地合成 API 下操作实际组件：展开、逐级浏览、面包屑返回、浏览不改草稿、采用叶节点、属性兼容确认通过。截图 `/private/tmp/react-ml-category-browser/category-path.png`。刷新保留验证基于测试 harness sessionStorage，不宣称已验证生产草稿持久化。
- 本次未做真实渠道查询；官方正文访问受阻的限制如上。既有发布 preflight、角色及渠道写门禁保持不变。

## 部署验收（2026-11-03）

用户明确授权部署。发布提交 `b3434acc1bfdf7c9f9727a5b51a58172dfbee8e9`，release `react-ml-path-b3434acc`，页面版本 `b3434acc1bfd`；已整合本地主线，无远端推送。官方 clean build、服务账号 CLI smoke、deploy dry-run/update/postflight 均通过；安装包4149项文件哈希与候选一致，未变包与旧线上一致。

平台全量10926通过/2跳过，导入隔离与真实Caddy分别独立补跑1通过，共10928唯一用例；React全量431通过，typecheck、49安全工具测试、153 ML Adapter定向通过。均退出0。代理误启动的重复平台测试已终止，保留原始日志，不把中断运行作为通过证据。安全扫描98项旧告警无新增，仅既有合成测试常量行号随导入移动；扫描器原退出1如实保留。

首次备份因磁盘98%失败；只清理前两次发布的临时隔离恢复副本，保留正式数据、备份、证据和实际旧release。重试正式备份/verify/隔离restore成功：4212文件、5119617959字节、1603媒体引用、933版本引用，新旧release对恢复根system doctor均7项通过。恢复首次因目标父目录不存在受控拒绝，创建0700父目录后执行成功。正式数据未复制到开发机或测试fixture。

SSH直连途中超时；用户确认页面正常，AWS只读核对实例及系统状态ok。经本机既有代理恢复SSH，未改网络权限、未重启实例、未重发结果未明的恢复操作。通过原进程输出及落盘报告核实恢复成功。

候选13维报告SHA256 `81f78119f89b95538cc66339f517f95e764b806d1cd634e9a79740c3257d43c7`；回滚报告 `0eaaef6adf2db914c1c41d312734e35d260fb4871e095601e18941071e5caf84`。服务账号EvidenceBundleReader均通过。首次授权后重启发现source_commit漂移并正确降为只读；当前模块及源提交复核无误，服务启动完成后重新经官方enable-writes授权，服务账号同一Application复验通过，再次重启后UTC `2026-11-03T10:04:40.827301+00:00`为write_enabled、4项状态检查正常、deploy doctor全绿。初次漂移时序原因未进一步定论；未绕过任何门禁或修改绑定。

证据与完整命令日志：`/private/tmp/ml-path-release/`、`/private/tmp/ml-path-release-tests/`；服务器保留候选与回滚bundle及完整旧release。未读取凭证正文，未执行渠道业务写入。本地真实浏览器验收沿用本文件上节，生产页面按用户安排由用户验收：ML发布→类目→按类目路径选择。
