# React 商品浏览加载修复

用户反馈商品库和详情加载慢。本轮修复已于 2026-11-10 部署，线上版本 `1432cd3b-react`。重启后 `write_enabled`，Web/Worker/Caddy 均健康；发布证据见 [部署验收](evidence/2026-11-10-react-navigation-performance-release.md)。

- 已确认：详情原先等待detail/management/source/notes全部结束，随后lazy尺码模块又触发外层Suspense遮挡整页；列表分类等待发布摘要。现为核心资料先呈现、辅助区块各自更新，尺码使用局部Suspense。pending/error/空结果分开；管理版本未就绪禁写，保存仍等必要刷新，冲突刷新失败不宣称已读最新，辅助重试保留来源草稿与理由。
- React内容hash命名JS/CSS通过既有/static受控入口启用gzip与 `private, max-age=31536000, immutable`。非hash、manifest、HTML、API和媒体不套该策略；身份门禁保持。所有编码使用一致弱ETag；HEAD/条件请求/Range、gzip禁用或非法协商、404、符号链接逃逸均有反例。无新依赖、不改Caddy认证骨架、不引入商品数据缓存。
- 生产只读资源检查：负载约0.11、可用内存约1.2GB、磁盘约34GB，本机health约2ms；这不是商品API耗时证据。浏览器连接工具超时；现有机机凭证返回machine_credential_invalid，未扩权或绕过。未读取生产商品正文、媒体或凭证。列表全量解码是结构性风险，未据无计时证据将其归为本次主因，未改数据结构。
- 前端定向63项与typecheck通过，覆盖延迟/失败分块、尺码chunk延迟、冲突刷新及保存等待、来源草稿保留；日志 `/private/tmp/catalog-navigation-latency/vitest-final.log`、`typecheck-final.log`。静态/React壳/完整create_app Web基础54项通过，日志 `/private/tmp/catalog-latency-browser/backend.log`；并非平台全量回归。
- 最终构建真实Chromium对照：同为辅助接口延迟4秒、尺码chunk延迟3秒，旧版详情7.964秒可见，新版0.418秒，且两项均未完成时基础资料已显示；返回列表、390px、刷新通过。商品库首屏0.529/0.523秒，此次不宣称列表本体已获得同等提速。日志/截图 `/private/tmp/catalog-latency-browser/`。均为合成环境，不是线上实际平均耗时。
- 真实完整Application与Chromium静态传输验证：原主脚本356765字节，gzip传输110455字节；第二次访问transferSize=0，未登录401。使用上一版实际构建代码资源验证同一静态处理器，前端行为对照使用本轮最终构建，证据范围分别记录，不冒充生产浏览器验收。
- 测试仅临时合成身份/数据，浏览器与回环服务已停止；测试未执行业务写入。上线沿用既有分层门禁与发布复验合同，不重复无关项目回归，不复用已过期或不匹配的证据。
