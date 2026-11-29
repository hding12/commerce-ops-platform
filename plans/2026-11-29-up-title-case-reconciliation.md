# UP 标题大小写对账修复

用户于 2026-11-29 批准实施、部署、只读核对原 UNKNOWN 计划，再更新被锁定商品的标题。

依据：沿用 `plans/2026-11-28-ml-up-title-eligibility.md` 所列官方 Family 更新合同；官方网页本次仍403，未发现可引用的大小写转换保证。用户回报及受控 Application 只读回读确认三组名称仅 ASCII `con` / `Con` 不同。此补丁是用户批准的限定结果等价规则，不声称官方承诺。

仅在 UP 标题结果 verify 中使用 ASCII A-Z/a-z 大小写等价，Family 和所有成员均需匹配。非ASCII字符（包括重音）、空格、标点、数字、词序严格保留。不修改冻结 after、提交前 CAS/指纹、Family及成员一致性、查询完整性、描述或传统标题；UNKNOWN仍只读对账，无重发。成功沿用原事务更新状态、审计和释放锁。

回归覆盖网关等价与反例、关联范围及完整性、传统/描述不放宽，以及真实Service/Gateway/SQLite链路的 UNKNOWN→只读reconcile→解锁→新计划成功；对账无渠道写，原计划after保留，重复对账无额外写。

属于C类兼容代码发布：无schema、依赖、前端或数据迁移；保留原13维证据、deploy update和enable-writes。回滚代码，不恢复业务数据库。
