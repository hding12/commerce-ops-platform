# 财务 v1：手动同步与逐单核对

日期：2026-12-02。本文约束实现与验收，不代表已经部署，也不代表已经核对任何正式月份。

## 使用路径

主导航「财务」→ 选择月或年 → 点击「手动同步」。随后所有总览、分类、订单明细、刷新均读取统一 SQLite，不因打开页面、切换期间或店铺而调用 ML。没有财务定时任务。第一版只接 Mercado Libre / MLC。

默认呈现总收入、总支出、经营盈余。点击收入或支出查看分类，点击分类查看账单，点击订单查看该笔的收入、退款、平台费用与成交时商品成本。年份视图按月展开；尚未同步的月份显示无数据，不作为零计算。盈余卡展开收入减支出的核对关系。没有「优先检查」「损失去向」建议卡片。

建议验证顺序：

1. 提供测试月份 `YYYY-MM`，先手动同步该月。
2. 将总支出的平台费用与 ML 同账期账单对照，展开金额较大的分类核对明细与返还。
3. 选择一笔普通订单和一笔多件装订单，核对商品、件数、历史成本和贡献金额。
4. 刷新页面，确认金额和同步时间仍然存在；刷新不应再次同步平台。

## 金额口径

- 总收入 = 可核实的商品销售额 − 可核实的退款商品金额。确认从未收款的订单不记收入；不把整个取消订单金额再次计为费用。
- 总支出 = 已售商品历史成本 + 运费 + 佣金 + 广告费 + 其他平台费用 + 待分类平台费用，均扣除已经取得的对应费用返还。
- 经营盈余 = 总收入 − 总支出。按 CLP 原额计算，尚未拆分 IVA，也未纳入未录入的人工、房租等线下费用；不称为企业税后净利润或实际到账金额。
- 商品成本取已有成交历史成本快照。多件装及固定组合的 `line_cost_amount` 已是成交总成本，不再乘包装数量；不回写库存或采购成本。
- 单笔订单贡献只减能够明确关联到该订单的费用；店铺广告等公共费用保留在期间总支出，不按订单数量随意分摊。
- 「取消/退款相关费用」是总支出的分析子集，不能重复相加。退款商品是否回收、成本能否冲回尚未明确时，不虚构零成本或确定损失。
- 收入按智利 `America/Santiago` 的订单创建自然月查询，费用取所选平台账期。官方摘要若返回非自然月账期或期间不明，页面明确标记并暂不计算盈余；不能将不同期间的数据直接称为准确月利润。
- 未分类费用仍计入已取得的支出，保留原始费用标签。缺失历史成本、退款金额不明、来源不完整、账期不同等均有明确状态；未知不当作零，已确认小计单独保留。

## 同步与持久化

一次手动请求创建持久任务；账号和月份顺序读取。每月仅调用受控的 ML 官方 GET，不调用渠道写接口，不变更订单、退款、价格、库存或商品资料。同步过程不持有跨网络的 SQLite 事务。

任务以用户、幂等键和请求指纹去重，使用事务 claim。快照追加不可变版本，完整结果更新当前指针；不完整刷新保留上次完整快照，并保存本次尝试信息。每个本地写入经过维护门禁与同事务审计。没有自动重发平台写操作，因为此功能本身不执行平台写入。

每月设置读取时间与请求次数上限。遇到认证错误、限流或维护只读即停止剩余月份；没有紧密自动重试。浏览器断线只读取任务进度；刷新仍能找到同范围最近任务。服务器进程中断后不自动续跑；30 分钟 lease 到期后显示中断，下次明确点击同步才记录旧任务中断并创建新任务。

仅保存金额、账单/订单标识、商品行和成本引用等核对所需投影，不保存买家姓名、地址、昵称或完整原始渠道响应。

## 权限与接口

沿用销售模块账号可见范围：Editor 及以上可读，首版仅 Admin 可手动同步。Viewer 和机器身份均不访问本模块；不新增机器 scope、不扩大旧凭证。

| 接口 | 作用 |
| --- | --- |
| `GET /api/v1/finance/accounts` | 可见 ML 店铺与 `can_sync` |
| `GET /api/v1/finance/overview?period=YYYY-MM` | 本地月总览；`YYYY` 为年 |
| `GET /api/v1/finance/entries?period=YYYY-MM&category=shipping&page=1` | 本地费用/收入分页明细 |
| `GET /api/v1/finance/orders/{order_id}?period=YYYY-MM&account_key=...` | 本地单笔完整账目 |
| `POST /api/v1/finance/sync` | 显式创建同步任务，返回 202 |
| `GET /api/v1/finance/sync/latest?period=YYYY-MM` | 当前期间/店铺最近任务 |
| `GET /api/v1/finance/sync/{job_id}` | 本地进度 |

读接口可带 `account_key`，省略表示全部获准 ML 店铺。写请求遵守现有浏览器身份、CSRF 和 `Idempotency-Key`；body 为 `{period, account_key?, idempotency_key}`，body/header 键必须一致。金额以十进制字符串或 `null` 返回。

分类键：`gross`、`refunds`、`goods`、`shipping`、`commission`、`ads`、`other`、`unclassified`、`cancel`。总览指标 `income/expenses/surplus` 不是明细分类键。

## 发布边界

本次同时增加后端 Application、ML 读取器、SQLite schema 57 和 React 路由 `/finance`，属于包含数据库迁移的后端发布，不能使用纯前端发布通道。旧迁移不改写。发布继续遵循现有部署文档的数据库迁移门禁，不能仅因页面已构建就直接覆盖线上数据库；浏览器同步本身无需做一次部署或完整备份。

部署后首次进入为空；只有用户选定月份并明确触发才访问正式数据。此次实现验收只使用合成数据，不承诺 ML 当前账号权限或真实月份的账单完整性。真实月份验收时需要核对平台 summary 和逐条账单、收入、历史成本，以及当前接口返回的税费/账期结构。

## 官方依据与适用边界

查阅于 2026-12-02。以下使用可访问的官方搜索索引正文片段定位字段与规则，直接页面打开不可用；没有将索引结果声称为已读完整文档，也未通过实际账号探测补证。

- [账单接口使用建议](https://developers.mercadolibre.cl/es_cl/buenas-practicas-para-el-consumo-de-las-apis-de-reportes-de-facturacion)：摘要顺序读取、缓存本地、账单分页使用响应 `last_id`、206/429 不视为完整成功。
- [Provisiones](https://developers.mercadolibre.cl/provisiones)：账单详情身份、扣款/返还类型、订单关联和币种；已确认费用类型 CV/BV、CXD/BXD，未知类型保留待分类。不会用本地代码推断官方查询完整性。
- [Billing Reports](https://developers.mercadolibre.cl/en_us/trends/billing-reports)：摘要 `bill_includes` 的 charges/bonuses/total，PADS 广告费用，以及实际账期起止字段。账单扣费汇总不是卖家结算到账金额。
- [订单与 Packs](https://developers.mercadolibre.cl/es_ar/gestiona-ventas/gestion-packs)：订单付款和退款证据；退款含运费、替换支付等不明情况保留未知。

待真实月份确认：当前账号账单权限、summary 总额与逐项税费关系、非自然月账期、未覆盖费用类型和部分退款证据。不能以放宽来源校验解决这些未决项。

## 2026-12-03 联合发布：schema 56 → 57

本次 Paris 面单与 Family 接口本身不改变存储；财务新增三张独立表及索引、触发器，因此整体按 D 类。仅 SQLite 受影响，图片和 Revision 文件不变，不复制媒体库。

受控入口 `scripts/operations/finance_schema_upgrade.py` 使用现有 OS 管理员授权、CLI Admin、全局写锁、静止点检查、SQLite backup API 和原 migration registry。默认只做一致备份与隔离恢复演练；`--apply` 仅允许 maintenance_read_only 且当前版本恰为56。备份目录必须是数据根和凭证根外的新绝对目录，权限0700/0600。校验哈希、完整性、外键、原业务表定义与行数不变；迁移只执行57，写入原迁移台账与管理员审计。输出仅版本、计数及哈希，不含业务正文。

发布顺序：定向测试及浏览器验收 → 构建候选与兼容回滚包 → 停调度/写入者并进入维护 → 最终数据库备份、隔离恢复升级演练 → schema57升级 → 原deploy/dry-run/13维证据/enable-writes → 重启复验。旧56代码不能直接运行57数据库；代码回滚必须使用保留原业务代码但识别同一57注册表的兼容包，不用旧备份覆盖上线后业务数据。未恢复写入且确需恢复数据库时，也只能通过已核验备份及受控恢复流程。

```bash
# 由已授权服务账号、既有 EnvironmentFile、候选 Python 执行；路径为示例。
/path/to/candidate/venv/bin/python scripts/operations/finance_schema_upgrade.py \
  --output /path/to/restricted-backups/finance-schema57-final --apply
```

中断后先检查数据库版本与备份报告，不自动重跑；已经57则工具拒绝再次执行。旧运行时写授权不改写，仍经原 enable-writes 按候选真实绑定授权。财务业务同步须用户另指定测试月份，发布不自动同步。

### 2026-12-18 月度结算补充

从「财务 → 资金与账单」查看各店铺各账期的结清状态。全量手动同步同时保存 ML BILL 摘要。已有完整月快照时，管理员可选一个店铺和月份，点击「仅更新结算」（POST /api/v1/finance/refresh-bill，沿用同步请求、权限、幂等、维护与审计）。只读取该期 BILL 和已有相关释放报表，不生成报表、不付款、不刷新订单或成本。旧快照无摘要时显示待同步。

按渠道原符号计算，账单总额加交易扣款、贷项抵扣和付款应等于欠款，同时用账单总额加收款合计复核。单列 total_perception，不据此推算 IVA。结算不再抵减订单利润。平台账期与自然月分别显示。按智利日期，在账期结束至到期日间寻找唯一等额 payment 扣款，仅作旁证。缺流水、多笔同额、拆分或逾期付款均不自动认定凭证匹配。

参考 [ML 账单](https://vendedores.mercadolibre.cl/nota/descubre-todo-acerca-de-tus-facturas?suScope=prod) 和 [费用明细](https://vendedores.mercadolibre.cl/aprender/nota/como-revisar-el-detalle-de-mis-cargos?guideKeyId=GE19)。字段与符号依据既有接口实测，尚未核实可跨报表关联的付款编号。

### 2026-12-18 收益估算与智利税票

已核实订单贡献与全店收益分开。完整的订单净流水减已确认商品成本、账期广告和主页净费，得到全部回收场景；再减待核实的原始商品成本，得到全部损失场景。两者仅表示回收情况的影响。流水、商品关联或原始成本缺失时不估算。佣金、运费、已扣 IVA 和月度还款不再重复计入。销售按下单日、公共费用按账期，结果不代表自然月结账。

按 [ML 官方对账说明](https://developers.mercadolibre.com.ar/es_ar/administra-proyectos-aplicaciones/buenas-practicas-para-el-consumo-de-las-apis-de-reportes-de-facturacion)，手动同步和仅更新结算经已认证账号读取 documents 与 legal_document。只解析对应店铺与账期的智利 CLP 发票、电子小票和贷项 XML，核对净额、免税额、IVA 与合计后保存汇总，不保存票据正文。缺件或不平显示待核对，不按税率推算，不判断进项抵扣资格。仅更新结算后台执行，沿用原有任务进度查询。

### 资金流水独立补采与合单核对

允许通过 FinanceService.refresh_monthly_cash 单独补采已有月份的资金流水，沿用权限、任务和审计检查，按原快照版本条件保存。保持订单、成本和账单不变，已有核实结果不得退化。合单分批读取并检查覆盖范围，多付款按付款标识归集，共享运费只归属有证据的订单一次。付款归属、金额或流水不能闭合时保留待核对。账单文档读取遇到空响应体的 400 仅重试一次，缺失税额不得按零入账。

参考 [Mercado Pago 资金释放报告](https://www.mercadopago.cl/developers/es/docs/reports/released-money/introduction)（2026-12-18）。订单净到账与账单归集周期分别展示，已在到账中扣除的费用不再重复扣减。
