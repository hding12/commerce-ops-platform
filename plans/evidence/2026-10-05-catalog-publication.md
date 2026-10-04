# 商品卡片发布状态、入库排序与根计数验收

状态：2026-10-05 已部署。源码 `aea3581f6daf89cf0d8c4909115eec43dc3459c5`，release `card-publication-aea3581`，schema 21 未变。未推送 GitHub。

## 结果与边界

保留原商品卡片，在卡片上展示尚未发布、结果待核实或已发布；全部已发布渠道直接显示，账号按渠道合并。点击渠道后才读取所选渠道的实时状态，失败明确展示历史快照和时间；本地发布记录不等同于当前在线。列表阶段仅一次本地摘要请求。

各分类层级、搜索下的卡片统一按首次系统入库时间倒序；同刻按商品标识稳定排列，缺失时间排后。首次时间取最小 revision_number 对应 created_at，后续修改不改变位置。通过可选批量只读 Port 获取，不逐商品查询历史；原活动 Revision、目录 JSON 与机器分页顺序保持兼容。左侧导航原位显示“全部 N”，不受过滤影响；空库为 0，读取失败为 —。

[已确认方案](../catalog/2026-10-05-card-publication.md)及[界面/机器对照](../machine-access/catalog-ui-machine-parity.md)已更新。机器白名单未扩展；本次无商品、库存、SKU 或渠道 API 写入，无依赖/认证/生产门禁变更。

## 验收

- Codex 审查两个隔离 worktree 的允许写集、公开投影、未知发布结果、异步取消、外链、首次时间来源、稳定排序及兼容性。子代理使用原生 gpt-6-luna，主代理完成浏览器和上线验收。
- 本地子任务定向证据：发布语义/前端等 16 passed；长名称补丁后前端 1 passed；排序/目录页面/分类 41 passed。批次重叠，不累计宣称独立总数。
- Linux 同一提交、frozen/no-editable 官方构建，8 个变更生产文件逐字核对；显式临时数据/凭证根执行 `pytest -q -p no:cacheprovider`，**161 passed，2 个第三方弃用 warning，exit 0，18.35s**。范围：`test_product_catalog.py`、`test_product_catalog_web.py`、`test_catalog_publication.py`、`test_catalog_publication_frontend.py`、`test_product_channels.py`、`test_channel_api.py`、`test_user_products_backend.py`、`test_user_products_frontend.py`、`test_catalog_classification_ui.py`、`test_machine_catalog_api.py`。
- 真实浏览器使用合成 SQLite/fake Adapter：三种卡片状态、多渠道、选中渠道查询、失败旧快照、关闭/Escape/焦点返回、搜索刷新、390px无横向溢出均通过。合并后发布区域与根计数共同显示。
- 另一真实 SQLite 合成 fixture 验证根/一级/二级/三级顺序、较早入库但最近修改的商品仍排后、筛选到1件时根计数仍为全部4及刷新持久化。两个 fixture 分别缺省分类/渠道服务，相关不可用提示属于合成装配限制；正式只读检查两者均正常。

## 部署与运行

官方维护 → deploy update → 13维验收报告 → Admin enable-writes → 重启。复用上一版本未受影响维度的可追溯验收，当前变更由上述测试/浏览器/安装文件证据覆盖。上线后只读验证 HTML 全量排序与首次时间一致、根总数一致、本地发布摘要成功、静态资源字节一致；`write_enabled`、系统0 errors/0 warnings，mingyue/dzk `can_write=true`，Web/Worker/Caddy全部 active，未登录公网仍401。模型配置未变。

验收 bundle：`/var/lib/commerce-ops-evidence/card-publication-aea3581`；报告 SHA256 `1ff1371f2fa39038e74440562b068fc5000fe9e9f39cf591957c76b8559f3570`。上线检查及作业证据：同目录后缀 `-operations`；旧程序和非秘密配置回滚材料：后缀 `-rollback`。本次无数据库迁移或数据覆盖。

已清理本次远端源码/测试venv/候选包/传输文件，保留正式程序和必要证据/回滚材料；根盘剩余约2.7GB（91%使用）。未读取订单、生产日志或正式原图；仅按任务授权查询商品目录/发布汇总和账号写权限，凭证内容未输出或进入Git。用户原有 research/ 与未跟踪锁文件保留。
