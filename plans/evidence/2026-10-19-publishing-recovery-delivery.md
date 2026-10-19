# 发布计划恢复交付证据

2026-10-19，运行补丁提交 3f365dc，隔离分支 codex/ads-analytics-integration。

已交付：计划级共同原因分组、受控重试/对账入口、Paris 保留资料的类目恢复草稿、来源差异确认、稳定计划地址。恢复范围锁定；成功项排除；UNKNOWN、Admin 核对声明、CAS、幂等及审计保持。

## 验证

- 五个定向测试文件：channel_services、channel_sqlite_repository、channel_api、channel_media_preparation_service、paris_payload_composer，339 passed，退出码 0。显式临时 data/secrets 根，日志 /private/tmp/recovery-v2-final-tests.log。
- channel_progress Node 测试 4 passed；channel.js 语法检查和 git diff --check 退出码 0。
- Web composition 初次 28 passed、2 个旧 DTO 断言失败；更新预期恢复字段后定向复测 2 passed。
- 内置真实浏览器，合成商品与 fake 渠道：来源 4 项中成功 1 项被排除；3 项恢复草稿保留模式、标题描述、价格数量和主图；修改具体类目后保存展示差异；6 张图片 READY；确认生成 3 项待执行任务；刷新原稳定地址仍显示计划与进度。没有向真实店铺创建商品。
- 验收截图：/private/tmp/publishing-recovery-v2-proof.png。

## 部署

部署前备份校验完成：3095/3095 文件，3,148,148,628 字节。13 个运行文件部署前后 SHA 校验通过；SQLite 官方迁移 50 → 51，运行写入模式保持不变。原活动服务均恢复 active。健康检查、页面、版本化脚本与实际来源计划 recovery 只读查询均 HTTP 200。部署没有自动重试正式计划。

本次开发测试仅使用临时合成数据；未查看凭证正文，未绕过 Application 修改正式业务数据。真实渠道是否最终审核通过不属于此次合成浏览器验收结论。
