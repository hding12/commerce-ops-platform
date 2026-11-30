# Paris 交寄日期提醒验收

- 代码 `5a31ef44`（前端 `4691499d`），于北京时间2026-12-01发布；C类兼容发布，切换130秒，退出0，deploy doctor全通过，write_enabled恢复。
- 用户批准按America/Santiago自然日提醒：仅needs_action，今天due_soon、过去overdue、未来on_track、日期缺失/非法unknown；不是官方小时级SLA或违约判定。
- 查询筛选、汇总及行状态共享Python分类函数，SQLite只读UDF复用；账号范围、新鲜度未知与ML规则保持。无数据库迁移、业务写入或渠道请求。
- 15项后端定向/集成测试、40项前端测试、类型检查通过；真实Chromium验证列表、卡片、刷新、平台选择、新summary枚举及错误保留。旧SQL重复分类草案在主代理审查中被替换，未发布。
- 上线Application核对：全局待处理20，即将超时17；其中Paris待处理15、即将超时12，两店分别7与5；已逾期0。筛选total与summary逐项一致。此为上线时快照，按智利日期计算。
- 门禁报告SHA256：8e889813577f135e4f2b647d533ed925498ee06e3c7be7b6a336e3d9f829856c。保留实际旧后端4665d212与独立前端06ae005e代码回滚包，不回退业务数据。
- 证据：本地/private/tmp/paris-deadline-fix，服务器/var/tmp/paris-deadline-fix-20261130。生产核验经Application，仅输出计数；未读取凭证正文或复制业务数据作为fixture。
