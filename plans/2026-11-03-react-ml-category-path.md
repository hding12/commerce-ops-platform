# React ML 发布按路径选择类目

目标：已知类目路径时能逐级浏览官方类目并明确采用，保留搜索/推荐，不依赖AI，不执行生产发布。

设计审查（ui-ux-pro-max / frontend-design）：沿用现有卡片、字体、颜色与焦点样式，新增按需展开的「按类目路径选择」。面包屑返回上级，子类目按钮逐级前进，显示完整路径；浏览不改草稿，可发布具体类目才可采用，复用现有choose和属性兼容确认。加载/空/不可发布/错误重试与disabled均明确；账号/渠道变化取消请求，拒绝晚响应。

冻结接口：GET `/api/v1/channel/mercado/categories/tree?channel_account_key=...&category_id=...`，根不传category_id。返回data含site_id、current_category（根null，节点含category_id/name/path_from_root:[{id,name}]/is_selectable）、children:[{category_id,name}]、retrieved_at。复用READ + channel.sync +账号归属；仅Mercado，不新增机器scope/操作。通过现有Application组合查询服务、bridge和Adapter，不由Web直连渠道；新增专用DTO/可选Port不强迫其他渠道实现。

根GET `/sites/{账号site_id}/categories`，详情GET `/categories/{id}`。站点不接受浏览器输入；严格验证节点/路径/子项属于账号站点，拒绝注入、错ID和坏响应。仅children_categories明确为空且settings.listing_allowed===true时允许采用，未知保守不可选，最终发布preflight保持原样。错误不泄漏远端正文，无平台写入或重试合同变化。

官方依据（2026-11-03）：https://developers.mercadolibre.cl/es_cl/categorias-y-atributos 官方搜索索引片段列明根/节点GET及path_from_root、children_categories；该页及CL英文、AR西文、BR葡文同主题正文打开均403。此为访问受阻，不是无文档，不宣称阅读全文或实时完整性/发布资格保证。只开发合成fixture，不探测生产接口、不试写。

实施：后端独立worktree交付窄查询和直接测试；前端独立worktree交付浏览组件与既有采用流程集成；Codex审查合并并做真实Chrome验收。定向覆盖根/分支/叶/不可发布/坏响应/跨站/权限/账号、晚响应、只浏览不改草稿、属性兼容二次确认及Paris原行为。所有测试显式临时data/secrets，不读取凭证或正式数据。当前任务先完成本地实现验收，不将旧版本部署授权解释为自动发布本次新功能。
