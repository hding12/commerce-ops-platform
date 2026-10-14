# 包装标题与描述前置预览热修复

2026-10-14。根因已由线上安全错误记录确认：`packaging_title_too_long`；标题保存时补入包装标识后超过既有60字符约束，原页面未提前展示实际文本和限制。此前图片准备阶段误报已另行修复。

源码提交 b0d4ba6（主线02fd087）。仅部署 channel.js、channel.css、listing_plan.html 的增量；线上未部署历史资料复用功能，因此未应用该功能的 applyPublishedSource 回调 hunk，其余补丁严格 fuzz=0 匹配。未修改业务数据、API、权限或写入门禁。

交互：现有输入框预填包装文字并以“系统补充”高亮；输入时保留用户文字和光标，显示补入后字符数、字段旁错误；保存与图片准备前统一校验。单件维持旧限制。固定组合优先使用当前Revision正式字段；信息不足时保留服务端最终生成与校验，不新增未知阻断。

验收：完整前端合同65 passed；Node语法及diff检查通过。Codex通过CUA真实Chrome/IAB操作合成helper页，验证自动补入、长标题74/60提示、用户改短及固定组合切换38/60、清单不重复。该浏览器验收为合成组件交互，未真实保存生产草稿或调用渠道发布。线上基线应用后的JS亦通过语法检查。

部署：备份在服务器 `/var/lib/commerce-ops-evidence/packaging-copy-preview-20261014`。仅重启Web，Web/Worker/Caddy active；system status为write_enabled，schema46/46，无pending journal。实际应用127.0.0.1:8000发布页200、22541字节，包含新缓存版本及两个提示节点；JS200、410579字节。8081是机器Caddy网关，空200不作为Web页面验收证据。

线上SHA256：
- JS：001f508cd53ee690d0c8ee07c1857cd9e1b06910e1f4b3d66bd99466791d345d
- CSS：6acfac77d2cad64c7d48d2da41fe1f7dd4ca2efb1f7a575eed1706239ca2d862
- 模板：c8f17e42b911d2e37be56153a68396cdb01e0a05c4098a359604927a7af78662
