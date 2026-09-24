# 品牌修复与渠道属性诊断交付

2026-09-25。代码提交91e0461，部署源码69e3e9e295bac3d3922c9da027918448fd798a20。

运行代码仅修改commerce-ops/src/commerce_ops/web/static/js/channel.js的品牌预填及注释；直接测试test_channel_content_prefill.py。有限别名按Genérica、Generic、Genérico顺序匹配官方原值；无匹配且允许自定义时填Genérica；已有真实品牌优先、人工值与清空保护不变。不修改SKU、库存、渠道分配、认证或生产gate。

## 验收

- 新增反例修复前1 failed / 15 passed；修复后本地与Linux同范围86 passed，退出0。范围：test_channel_content_prefill.py、test_channel_optional_attributes_frontend.py、test_channel_frontend_contracts.py。使用显式临时data/secrets根及合成数据。
- 真实浏览器：localhost:8931假Adapter，进入发布内容→搜索calzas→选择MLC1051，品牌自动Generic；手改Acme→查询尺码表触发重绘，Acme仍保留且标人工修改。基线相同Schema品牌为空。
- Linux frozen release构建、deploy update退出0；安装内容444文件零差异；在线channel.js与提交一致。
- 13门禁通过，复用前一部署未受影响的门禁证据，附本次增量审查、Linux测试及浏览器证据；Admin enable-writes退出0，运行模式write_enabled；mingyue/dzk均publisher、启用、页面can_write=true，三服务active。
- 远端证据：/var/lib/commerce-ops-evidence/channel-brand-69e3e9e，报告哈希e37bc61fc536f82294bb34e785b3bb802a1fb4ba8ae7ac835c815254f142f3db。测试完整命令、退出码、临时根及源码提交见artifacts/brand0925-tests-run.json；构建/浏览器/content/审查同目录；postflight.json为最终写入状态。

## 调查交付与边界

[独立提示词任务](../research/channel-attributes-2026-09-25/TASK.md)包含14商品、19计划、116快照的脱敏材料及32项问题/反例。原始渠道VLM请求/响应未恢复，不用最终发布字段冒充模型输出。GENDER候选、受控原文接入、新尺码SKU属性继承尚未实施；不宣称提示词已优化上线。

本轮按用户授权读取限定商品业务资料和过滤日志统计；没有读取/输出真实凭证或订单/买家数据，没有渠道生产写操作。业务写测试均为合成fixture。未修改用户research目录与未跟踪锁文件。普通代码使用Codex隔离worktree小修复例外；只读诊断由Luna协助，最终审查由Codex完成。
