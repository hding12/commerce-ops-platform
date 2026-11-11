# 商品工作区与主图店铺关联发布验收

2026-11-11（Asia/Shanghai）完成用户授权部署。候选 `866d6b623d68b1bf9865423b635bc0b938fc50e2`，正式 release `866d6b62-react`。主代理独立完成，无子代理、无远端 Git 推送。

- 当前前端全量 66 文件 693 项通过；完整应用装配、渠道 API、商品关联投影与 React 入口共 111 项通过。已有 typecheck、变更文件 ESLint、生产 build 及真实 Chromium 九入口/主图店铺/编辑保护/四档布局证据经候选一致性复核使用。日志在 `/private/tmp/product-workspace-check/` 与 `/private/tmp/react-workspace-deploy-866d6b62/`。
- 后端唯一生产源码变化是既有商品渠道 GET 投影中的冻结主图引用字段；无 schema、锁文件、认证/scope、生产 gate 或部署工具变化。未变范围按分层门禁引用原绑定平台 10962 项、import purity 和既有安全证据，不声称本候选重跑后端全量或重新完成依赖漏洞查询。
- Linux React/legacy 独立完整包构建、逐文件源比较、本地与服务器前端资源 hash 一致性通过。备份 `ui-ux-866d6b62`、独立 verify、隔离 restore 全部通过：4333 文件/5839285418 字节核对完成；两包恢复 doctor 各 7 项、0 错误/警告，部署 doctor 10 项及双包 dry-run 通过。
- 当前绑定两份 13 维报告均通过。React 报告 SHA256：`f6f24de6da8cfb55ed0ad7afbce33dfe8fead0d536da6a14e19b1118d5e1b2f9`；legacy 报告 SHA256：`568d443d27f482fae030ebf4b234ed69cd4656c828aaf0008b842d5d793df497`。
- 经现有 deploy update、system enable-writes、deploy restart 完成上线；重启后 `write_enabled`，Web/Worker/Caddy active，部署诊断通过。安装后的前端 manifest/assets 与本地候选 hash 一致；7 个匿名业务入口保持 401，外部正式域名 `/products` 返回 401，认证保护正常。
- 服务器证据 `/var/lib/commerce-ops-release-evidence/866d6b62/`；React 与旧 UI 独立包及受控重新部署脚本保留在 `/opt/commerce-ops-ui-releases/866d6b62/`。旧 UI 回退走完整重新部署，不恢复业务数据。
- 本次 8 GiB 临时交换文件、隔离恢复副本和构建目录已清理，原交换空间保留。按既有用户授权只删除已超出最近三份的 `ui-ux-b44f2613`；保留 `ui-ux-866d6b62`、`ui-ux-71e36362`、`ui-ux-afc3dc4e`。清理后根盘可用约 37 GB、使用率 63%，三服务健康。
- 浏览器交互使用本地合成数据；线上登录后的视觉按用户既定分工由用户验收。未读取凭证正文，未将生产业务内容下载为 fixture/交付物，未执行业务或渠道写测试。主图店铺展示依据本地冻结发布关联，不冒充店铺后台图片的实时核验。
