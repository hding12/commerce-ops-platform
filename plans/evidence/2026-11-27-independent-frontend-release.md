# 独立前端发布验收（2026-11-27）

## 交付与范围

发布工具及风险分级文档提交`fc04d758`，前端修复来源`1854be05b480e5e25e40e2399f4f0ff53d8b6a04`。正式后端保持`8b6a3d8406c7856847cc50c6f02389e3f5707aaa`，无Python、schema、配置或业务数据改写。前端本地库存/成本加载与渠道快照等待解耦。

正式切换时间：2026-11-26 17:20 UTC（北京时间11月27日01:20）。部署记录`1795713618645227914-a6bf5eadb5cf`。manifest SHA为`53dc60aca53599d1a7e3f963a27dc2568bf81fcdae7fd65450a93588a461b0f4`；artifact SHA为`cc162fc84d1ed5a5a640848b159eeb302cb52ce411c171ff86e8553ddedf12ff`。

## 验证

- `python3 -m unittest discover -s deploy/commerce-ops/tests -p test_frontend_release.py -v`：14项通过，退出0。覆盖真实Git范围、独立构建调用、hash/CAS、路径、冲突、锁、回滚与多个中断点恢复。
- 临时数据根及secrets根下`uv run --project commerce-ops pytest -q commerce-ops/tests/test_release_evidence_tool.py`：9项通过，退出0；含真实binding probe与完整13维合成报告验证。
- `python -m unittest discover -s scripts/security/tests -v`：49项通过，退出0。
- 独立工具`build`实际完成npm ci、类型检查及Vite构建，退出0，不构建Python。完整证据保留于本机`/private/tmp/frontend-release-validation/build.log`。
- 复用同一前端补丁的15项定向测试，以及Chrome合成数据真实浏览器验证：渠道接口延迟120秒，本地库存先显示，盘点和采购成本预览可操作。证据`/private/tmp/inventory-release-20261127/browser-validation.md`；未提交正式业务数据。
- 正式apply预检通过；首次execute因旧安装目录775、清单664安全拒绝，无pending无切换。只收紧四处代码目录/清单组写权限后执行成功。
- Web PID56766、Worker PID58077切换前后一致；healthz200；原写入模式保持write_enabled，system status错误0、警告0；Web、Worker、广告同步和销售timer均active。
- 服务用户调用既有`frontend_entry()`确认读取新manifest，build_id为`53dc60aca53599d1`。未经认证的页面/静态资源请求仍受认证保护，未声称完成线上登录态浏览器验收。

## 运维边界

本次未新建业务备份、未进入维护、未重启进程、未读取凭证正文或修改正式商品/订单/库存。此前完整发布的备份耗时且恢复空间预检失败，已恢复旧版可写后停止该流程；不把该失败记作成功恢复证据。

前端管理工具安装在`/opt/commerce-ops-release-tools/fc04d758/`，产物在`/opt/commerce-ops-frontend-releases/1854be05/`。旧哈希资源与回滚journal保留。操作命令及回滚见部署README；兼容后端流程已测试并文档化，本次没有执行一次新的后端代码发布。
