# Commerce Ops Platform V2 S2-04C 迁移 Apply 实施细化

> 日期：2026-09-05
> 上位依据：`2026-09-02-commerce-ops-platform-v2-design.md`、`2026-09-02-commerce-ops-platform-v2-implementation.md`
> 状态：已实施并通过 Stage 2 Barrier；本文件只细化 S2-04C，不改变 V2 架构决策。

## 1. 目标

把 S2-04A 的只读源快照和 S2-04B 的确定性转换计划接成可恢复的非破坏迁移链路：

```text
显式旧 products 根
  -> 只读清单与源指纹
  -> 显式映射下的 ProductConversionReport
  -> 媒体逐字节复核并写入 content-addressed blobs
  -> Product + 首个 Revision + 全量 Variant SKU 原子 Apply
  -> 可审计迁移报告与重复运行幂等判定
```

S2-04C 只使用合成或脱敏 fixture，不读取正式运行态，不执行渠道 API，不开放生产写入。

## 2. 冻结决策

1. 旧源始终只读。Apply 前、媒体读取过程中和 Apply 后均依据 S2-04A 快照复核；源内容、条目或哈希变化立即 fail-closed。
2. 媒体 Blob 在创建 pending mutation 前写入。Blob 以内容哈希寻址、同内容幂等，进程中断最多留下不可见孤立 Blob，不会产生可读 Product 半状态。
3. Product 首次 Apply 使用专用 Product Apply intent。SKU 请求与普通 Mutation intent、pending journal 同事务持久化，供崩溃恢复确定性重建。
4. Revision metadata、完成 Audit、全量 SKU 分配和 journal `pending -> completed` 必须在同一 SQLite 事务完成。普通 Mutation finalize 不得绕过 Product Apply 专用终结路径。
5. Revision 文件仍沿用 S1 的 plan/stage/promote 协议。若进程在 promote 后、SQLite 完成事务前中断，启动恢复读取持久 Product Apply intent，一次事务补齐 SKU/Revision metadata/Audit/completed。
6. 单商品 Apply 原子；整树迁移为可恢复批处理，不声称跨全部商品单事务。目标始终保持 `MAINTENANCE_READ_ONLY`，只有全部商品成功、源/目标复核和 Stage 7 人工验收通过后才允许切换。
7. 首次运行只接受新的空目标根；重复运行只接受同一目标中的受控迁移身份与相同源指纹/转换计划。相同请求返回 `already_migrated`，任何漂移或部分未知状态阻断。
8. S2-04C 只提供 dry-run CLI；正式 Apply CLI、备份恢复、正式运行态读取授权和 `enable-writes` 仍属于 Stage 7。
9. 不扩展 `MAINTENANCE_READ_ONLY_ALLOWLIST`。普通 Product Apply 始终走维护门禁并在只读状态下拒绝；离线迁移只能在新空目标根上由不暴露给 Web/Worker/普通 Application 入口的迁移服务执行，且不改变目标运行模式。启动恢复只完成已持久化 pending 迁移，不能发起新写入。

## 3. 实施波次

### S2-04C1 源复核与媒体读取

- 在不访问目标根的前提下重新盘点源树并与既有报告比较。
- 通过 fd 锚定、`O_NOFOLLOW`、open 后 `fstat` 读取 product.json 和媒体内容。
- 每个媒体逐项核对相对路径、大小、SHA-256；读取前后再次核对商品快照。
- 输出只在内存持有的不可变 payload，不在公开报告中序列化媒体正文。

### S2-04C2 原子 Product Apply 内核

- 新增 Product Apply 请求、结果和 UoW Port。
- 追加不可变 `product_apply_intents` schema migration，保存可恢复的 canonical SKU 请求。
- 复用 SKU 生成/插入逻辑，在 Product Apply finalize 与恢复事务内原子写入 SKU、Revision metadata、Audit 和 completed journal。
- 普通 Product Apply executor 复用既有全局写锁、Capability、维护门禁、Revision plan/stage/promote 与幂等语义；它不是迁移入口。
- 专用原子 UoW 供普通 Product Apply 与后续离线迁移编排复用，但不得自行决定授权或运行模式。

### S2-04C3 迁移编排与运行证据

- 将源清单、逐商品转换、媒体 Blob、Product Apply 串联为显式 Application service。
- 离线迁移服务先验证 CLI Admin 上下文、新空目标、受控迁移身份与目标仍为维护只读，再调用专用原子 UoW；不得经普通 Product Apply 门禁伪装成业务写入，也不得导出到 Web/Worker。
- 追加迁移运行/逐商品证据，保存源指纹、转换计划哈希、目标 Revision/SKU 结果和终态。
- 相同输入重复运行不重复分配 SKU 或 Revision；漂移、blocked 商品、未知 pending/损坏证据均阻断整体验收。

### S2-04C4 dry-run CLI 与 Stage 2 Barrier

- 提供最小 dry-run CLI，只接受显式源根、空目标根和显式脱敏映射输入，不自动发现正式路径。
- 输出稳定 canonical JSON 和稳定退出码，不回显正文、媒体内容或异常路径。
- 合成旧商品覆盖成功、blocked、路径逃逸、坏 JSON、缺媒体、源变化、重复运行与关键中断点。
- 集中执行 `commerce-ops` 全量测试、product-core 相关回归和 Stage 0 安全扫描。

## 4. 串并行边界

- C1 与 C2 写集不重叠，可并行。
- C3 同时依赖 C1/C2，且独占迁移运行 schema 与编排入口，必须后置。
- C4 依赖 C3 的公开服务和报告合同；CLI/Barrier 串行收尾。
- 同一 SQLite migration、Mutation UoW、迁移 `__init__` 或 CLI 入口不得并行修改。

## 5. 完成门槛

- 源树在迁移前后 canonical 指纹完全一致，目标中不存在未解释实体或媒体引用。
- 每个成功商品同时存在首个 Product Revision、全量 SKU、完成 Audit 和 completed journal；不存在任一半状态。
- 相同迁移重复执行结果一致且不增加 Revision、SKU、审计或计数器；冲突输入 fail-closed。
- 关键进程中断经恢复后只能收敛为完整成功或明确 `needs_review`，不能静默跳过。
- 所有开发和测试只使用临时数据根与脱敏 fixture；正式数据、secrets、渠道 API 零接触。
