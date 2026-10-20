# React 迁移执行索引

依据：[迁移方案](../2026-10-20-react-frontend-migration-design.md)、[交互验收手册](../2026-10-20-react-interaction-acceptance.md)。

## E01：快速 Git 开工准备

- 开始：2026-10-20T10:59:58Z。
- 旧工作树分支：`main`；基线 SHA：`bf950a450b2a99cbc9757a1920651093b203198e`。
- 已建立旧版保留分支：`codex/frontend-legacy-baseline-20261020`，指向该 SHA。
- 已建立隔离实现分支：`codex/react-migration`。
- 实现目录：`/Users/huangweiding/.codex/worktrees/react-migration-design/mercado-ops`。
- 正式工作树原有未跟踪项 `mercado-ops/tool-src/uv.lock`、`paris-ops/tool-src/uv.lock`、`research/` 未纳入基线、未删除、未修改。
- 本记录证明源码基线已保留，不证明当前正式部署与该提交一致，也不证明回滚包已经实测可运行；这些在首次生产切换前完成。
- 未修改正式业务数据、凭证、服务或发布任务。
- 结束：2026-10-20T11:04:13Z（两条分支创建的 Git reflog 时间）；Git 准备总历时：4 分 15 秒。后续方案同步与 E02 拆分不冒充已经实现的代码。

## 后续步骤

E02 工程基础已开始：2026-10-20T13:19:01Z（隔离实施分支创建时间）。在独立 `codex/react-foundation` 工作区实施前端构建与请求基础，尚未验收或上线。E03–E11 未开始。按用户最新指令，不等待全站基线审计或回滚演练才开始 E02。
