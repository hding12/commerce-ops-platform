# 主图版本更新店铺验收记录

日期：2026-11-25。隔离分支 `codex/hero-shop-update`，基线 `a5c2b195`；补丁绑定为包含本文件的提交。尚未合入正式工作树、部署或执行生产渠道写入。

## 结果与范围

ML User Product / Paris 现有刊登主图更新已贯通 Application、SQLite、官方渠道 Adapter、FastAPI 与原 React 主图面板。只有回读核验成功才显示版本使用店铺；不依赖新版本的旧关联。同店多 listing 去重，部分成功独立记录，最新核验时间决定当前归属，原发布历史保留。来源 SKU/包装映射缺失及未决渠道操作被阻断，固定组合不替换组件主图。

## 验证

统一环境：`COMMERCE_OPS_DATA_ROOT=/private/tmp/hero-shop-update-20261125/data`，`COMMERCE_OPS_SECRETS_ROOT=/private/tmp/hero-shop-update-20261125/secrets`，`PYTHONDONTWRITEBYTECODE=1`；PYTHONPATH 显式指向本隔离工作树四个包的源码。Python 使用现有 commerce-ops 虚拟环境，pytest 路径均明确指定，禁用 cacheprovider。全部 fixture 自建，渠道为合成 peer。

| 检查 | 命令/范围 | 结果 |
| --- | --- | --- |
| 后端定向 | `python -m pytest -q -p no:cacheprovider commerce-ops/tests/test_hero_shop_update.py` | 22 passed，退出0 |
| 前端定向 | `npm test -- src/features/product-media/HeroShopUpdateControl.test.tsx src/features/product-media/HeroShopUsage.test.tsx src/features/product-media/ProductMediaPage.test.tsx` | 50 passed，退出0 |
| 仓储与内容回归 | hero 测试早期12项、published content repository、Paris content、machine Paris content | 50 passed，退出0；后续分类与呈现变化由定向测试覆盖 |
| API/CLI/公开图片装配 | `test_hero_shop_update.py test_cli_web_serve.py test_plan_public_media.py`（全部在 commerce-ops/tests） | 109 passed / 1 deselected，退出0；复用未再变化的装配证据 |
| TypeScript / 构建 | `npm run typecheck`、`npm run build` | 退出0 |
| ESLint | 9个新增/修改 TS/TSX 文件 | 退出0 |
| 差异检查 | `git diff --check` | 退出0 |

集成回归最初有一项既有 `test_module_import_has_zero_env_file_network_side_effects` 在 `python -I` 中加载旧安装的正式工作树包，缺少 `SizeMeasurementRecord` 导出；该子进程忽略 PYTHONPATH。没有把它当作补丁通过证据。显式向同样的 `python -I` 子进程提供当前四包绝对源码路径后，`commerce_ops.cli.web` 导入成功且未加载 web/FastAPI/Starlette/httpx/uvicorn，退出0。另两项 FastAPI/Starlette 弃用警告不影响结果。完整日志在临时证据目录，不抄入文档。

关键覆盖：同 UP 完整枚举与一次 PUT、详情顺序/价格/库存保护、异步传播、响应丢失、持久上传回执、不同计划互斥、幂等回放、分页/身份/传统刊登拒绝、local/remote CAS、包装正反例、历史 UNKNOWN 阻断、角色/CSRF/严格 JSON/machine 禁用、跨商品拒绝、公开图片权限和有效期、Paris 多尺码与 CDN 镜像证明、明确拒绝与408/429/5xx区别、部分成功与只读核验。

## 真实浏览器

Chromium 本地 HTTP 非安全上下文，真实 React ProductMediaPage 与样式、FastAPI 新路由、Application/SQLite 持久记录；外部 ML 为合成 peer。

1. 新主图尚无使用记录，选择店铺，预览2条；确认前零渠道写入。
2. 明确确认后1次图片上传、1次 item PUT；合成渠道延迟传播，因此显示待核验。
3. 刷新页面，待核验记录恢复；模拟平台传播后点击核对，仅 GET。
4. 显示2条已生效；「选择其他店铺」清空选择，不产生额外写入。
5. 再刷新，新版本显示1家店铺、2条刊登；最终仍只有1次上传、1次 PUT、零重发。
6. 1440px 与390px截图人工查看，无横向溢出或页面异常。

证据：`/private/tmp/hero-shop-update-20261125/browser-final.log`、`browser-final.mjs`、`browser-full-page.png`、`browser-mobile.png`。临时预览入口已从源码移除，服务已停止。早期验收遇到 Vite 缓存旧入口和临时页未导入商品工作区样式，重启并补齐真实样式后上述最终流程通过。

## 审查与限制

- 无新依赖、无新增数据库迁移；复用原持久互斥、CAS、幂等、审计及生产写门禁，未修改库存/价格合同、认证或旧机器权限。
- 未读取或修改真实凭证、生产日志、正式业务数据根或原始商品媒体。浏览器、CLI、API 与数据库验证仅使用上述合成临时范围。
- 没有用线上店铺测试真实写入，不能把本地验收当成平台实际生效或上线证据。Paris 若对源图重编码且无法以精确字节证明同图，保留待核验；不放宽成相似度确认。
- 当前归属是最近成功回读记录；平台后台之后自行换图不会主动同步。手工关联但无原计划/包装映射的刊登不自动猜测身份。

## 同日机机扩展

用户明确授权开放机机接口及部署。新增独立 hero 三 scope、6个共享 handler alias、严格 discover schema、受限 hero-ops 客户端配置；旧 scope 不扩权。`test_machine_hero_updates.py`、`test_hero_shop_update.py`、`test_machine_identity.py`、`test_machine_channel_api.py`、`test_machine_paris_content.py`、`test_channel_content_machine.py`、`test_ops_client.py`、`scripts/machine-access/test_entry.py` 合计119 passed（退出0，合成临时根），覆盖旧凭证拒绝、角色/scope拆分、显式确认、幂等、UNKNOWN 只读核对、跨商品拒绝和客户端边界。日志 `/private/tmp/hero-shop-update-20261125/machine-final.log`。部署结果另附，不将本段测试结果当作线上状态。
