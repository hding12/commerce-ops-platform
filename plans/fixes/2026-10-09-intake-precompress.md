# 入库图片压缩时机修复

用户批准快速修复并上线，尽可能减少影响。仅调整 Intake AI 输入准备：读取一张、验证原始哈希与单图限制、复用现有150000字节压缩规则生成内存副本，再构造总请求。保持 media_id、顺序及原始素材 metadata，不写原图。64MiB 总请求、64张数量、单图与像素防护不变。Provider 复用相同 helper，避免重复有损压缩。

反例：30张合成PNG原始总量72952710字节，压缩后可小于模型限制，但原先在AiRunRequest构造阶段被提前拒绝。验收须覆盖此例、压缩后sha/MIME一致、原始metadata保留、失败不发送、既有Provider/Intake回归。测试不使用正式图片或模型API。

发布隔离于销售归档分支；数据库schema28不变。Linux构建、定向测试及产物比对在维护前完成；备份原release、短暂维护更新、门禁验收后恢复写入。保留回滚release与部署证据。

## 上线验收

2026-10-09 已部署源码 `97f083c90cf97119341584faf98a9b6012af7e99`，release `intake-precompress-97f083c`。本地126项定向测试通过；Linux AI合同、Service、Provider、Intake输入与workflow共416项通过，安全49项通过，2个生产模块产物逐字节一致。检查无正在运行的Intake AI/渠道Job后进入维护；受控deploy update成功，schema28保持不变，13维门禁全部通过后Admin显式恢复write_enabled。Web/Worker/Caddy/sales-sync.timer均active，mingyue/dzk入库页面HTTP200，安装模块与修复源码哈希一致。运行状态仅代表本次检查快照。

受控证据 `/var/lib/commerce-ops-evidence/sales-97f083c`，构建记录 `/tmp/intake-precompress-rollout/evidence`；回滚release `/var/lib/commerce-ops-evidence/intake-precompress-rollback-97f083c/release`。未向正式模型发送测试图片，不重跑或Apply历史入库，不修改商品/库存/渠道。销售完整归档分支未随本次部署。
