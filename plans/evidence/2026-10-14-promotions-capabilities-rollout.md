# 活动能力部署验收

2026-10-14 用户批准上线。复用 b69c685 记录的 81 项最终定向测试与真实 Chrome 合成链路验收；相关七个源码文件截至部署无后续修改。

仅部署活动 Application capability/service、gateway、Web API、JS/CSS/template 七文件。严格 patch fuzz=0，六个旧文件及回滚依据保留在 /var/lib/commerce-ops-evidence/promotions-capabilities-20261014；新能力文件此前不存在。无数据库迁移或业务写入，未执行真实报名/退出。

安装后四个 Python 模块导入成功；PRICE_MATCHING 支持 join/exit，PRICE_MATCHING_MELI_ALL 无写动作。Web/Worker/Caddy active；活动页返回新静态版本 20261014-promotion-capabilities-v1；七文件 SHA256 全部与主线一致。system status 为 write_enabled，schema 46/46，无 pending journal，0 errors/0 warnings。未读取凭证正文、未修改商品/库存/活动业务记录。
