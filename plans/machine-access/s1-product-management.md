# S1 商品管理开放清单

2026-12-21 · 基线 `99124035` · 当前讨论 [S1.1 商品查询](s1-query-access.md)。后续逐项记录决策，保留原编号。以下是代码核查快照，未改变权限。

[33 个机器接口及最低授权角色](s1-routes.csv)中，27 个使用商品组的 18 个 scope，其余 6 个依赖 channel.read。条目按运营动作拆分，跨场景可重复，不能按条目数计算接口覆盖率。

可复用表示有受控机器入口。待补齐表示部分可用、权限耦合或只有后台能力。待建设表示未发现完整操作。暂缓表示跨阶段或建议保留限制。均不代表已上线。初次核查使用工作区 product-core 源码，8 个定向测试文件共 88 项通过。本机 discover 返回 machine_credential_invalid，生产可用性未确认。

建议顺序为查询 → 资料与分类 → 结构、尺码与包装 → 图片 → 入库 → 跨商品合并。合并虽高频，仍须先核对来源、目标、库存、成本、图片及关联。结果不明时停止归档并对账。

依据包括[授权清单](../../commerce-ops/src/commerce_ops/application/system/grant_admin.py)、[操作注册表](../../commerce-ops/src/commerce_ops/application/system/machine_operations.py)、[目录路由](../../commerce-ops/src/commerce_ops/web/security/machine.py)、[商品原子操作合同](2026-10-09-product-operations-v1.md)、[尺码合同](2026-10-07-product-sizes-v1.md)和[正式事实合同](2026-11-27-product-facts-dimensions-write.md)。

## S1.1 商品查询

| 编号 | 能力 | 基线 | 范围或缺口 |
|---|---|---|---|
| 01 | 商品列表 | 可复用 | catalog.read，按名称或键搜索、分类过滤，单页最多 100 条 |
| 02 | 名称搜索 | 可复用 | catalog.read，按名称或键搜索、分类过滤，单页最多 100 条 |
| 03 | Product Key 搜索 | 可复用 | catalog.read，按名称或键搜索、分类过滤，单页最多 100 条 |
| 04 | 导航分类筛选 | 可复用 | catalog.read，按名称或键搜索、分类过滤，单页最多 100 条 |
| 05 | 分页查询 | 可复用 | catalog.read，按名称或键搜索、分类过滤，单页最多 100 条 |
| 06 | SKU 精确反查 | 待补齐 | 现有目录未提供该查询条件 |
| 07 | 商品状态筛选 | 待补齐 | 现有目录未提供该查询条件 |
| 08 | 商品完整详情 | 待补齐 | 需组合目录、事实、结构、图片和包装，缺统一详情 |
| 09 | 正式商品属性 | 可复用 | product.facts.read，当前 Revision，不含来源备注 |
| 10 | 款式、变体与 SKU 结构 | 可复用 | product.structure.read 查询选项，完整字段另需 product.facts.read |
| 11 | 原始来源描述 | 可复用 | product.source.read，内部数据单独授权 |
| 12 | 商品图片查询 | 待补齐 | 已有媒体接口，依赖 channel.read |
| 13 | 尺码测量数据 | 可复用 | product.facts.read 中的 size_measurements |
| 14 | 销售包装 | 可复用 | product.packaging.read |
| 15 | 批量商品详情 | 待补齐 | 当前逐商品调用 |
| 16 | 商品修改历史 | 待补齐 | 已有 Revision，缺机器历史列表 |
| 17 | 历史版本差异比较 | 待建设 | 未见完整差异查询 |
| 18 | 渠道刊登 | 暂缓 | S2 |
| 19 | 库存、成本、售价 | 暂缓 | S3 |
| 20 | 销量、利润、表现 | 暂缓 | S4 至 S6 |

## S1.2 商品资料编辑

| 编号 | 能力 | 基线 | 范围或缺口 |
|---|---|---|---|
| 21 | 正式名称 | 待补齐 | management 有 edit，机器只允许 archive |
| 22 | 商品主描述 | 待补齐 | management 有 edit，机器只允许 archive |
| 23 | 商品文本属性 | 可复用 | product.text.write，已有商品级 TEXT 字段 |
| 24 | 商品正式事实 | 可复用 | product.facts.write，13 个白名单字段，单次设一个值 |
| 25 | 款式正式事实 | 可复用 | product.facts.write，13 个白名单字段，单次设一个值 |
| 26 | 变体颜色 | 可复用 | product.dimensions.write，保留 SKU 身份 |
| 27 | 变体尺码 | 可复用 | product.dimensions.write，保留 SKU 身份 |
| 28 | 内部来源备注 | 可复用 | product.source.write，独立内部备注 |
| 29 | 补充事实 | 待补齐 | 事实单字段设值不含补充事实、清空、继承或批量操作 |
| 30 | 清空属性值 | 待补齐 | 事实单字段设值不含补充事实、清空、继承或批量操作 |
| 31 | 恢复款式属性继承 | 待补齐 | 事实单字段设值不含补充事实、清空、继承或批量操作 |
| 32 | 批量修改多个字段 | 待补齐 | 事实单字段设值不含补充事实、清空、继承或批量操作 |
| 33 | 纠正 Product Type | 待补齐 | 有 type_correction 服务，缺机器入口 |
| 34 | 商品归档 | 可复用 | product.archive |
| 35 | 取消归档 | 待补齐 | 后台 restore / resume 未加入机器动作 |
| 36 | 恢复运营状态 | 待补齐 | 后台 restore / resume 未加入机器动作 |
| 37 | 永久删除 | 暂缓 | 保留禁止永久删除限制 |
| 38 | 恢复历史版本 | 待建设 | 需独立恢复合同 |

## S1.3 商品分类管理

| 编号 | 能力 | 基线 | 范围或缺口 |
|---|---|---|---|
| 39 | 导航分类树 | 可复用 | catalog.read |
| 40 | 商品分类归属 | 可复用 | catalog.read |
| 41 | 分类建议 | 可复用 | catalog.read |
| 42 | 单个商品分类 | 可复用 | catalog.classify，人工分类优先 |
| 43 | 批量商品分类 | 可复用 | catalog.classify，人工分类优先 |
| 44 | 创建导航类目 | 可复用 | catalog.manage，按 ID 新建或更新，校验分类树版本 |
| 45 | 修改类目名称 | 可复用 | catalog.manage，按 ID 新建或更新，校验分类树版本 |
| 46 | 调整上下级 | 可复用 | catalog.manage，按 ID 新建或更新，校验分类树版本 |
| 47 | 调整排序 | 可复用 | catalog.manage，按 ID 新建或更新，校验分类树版本 |
| 48 | 删除导航类目 | 待建设 | 当前分类合同未提供 |
| 49 | 合并导航类目 | 待建设 | 当前分类合同未提供 |
| 50 | 查询 Product Type 定义 | 待补齐 | 结构选项不足以替代完整类型定义 |
| 51 | 查询完整字段约束 | 待补齐 | 结构选项不足以替代完整类型定义 |
| 52 | 维护 Product Type 定义 | 暂缓 | 保留管理员配置边界 |
| 53 | 渠道类目查询 | 暂缓 | S2 |

## S1.4 商品结构与合并

| 编号 | 能力 | 基线 | 范围或缺口 |
|---|---|---|---|
| 54 | 查询款式与变体 | 可复用 | 见 10 |
| 55 | 新增 Style | 可复用 | product.structure.write，追加结构，校验维度与 SKU 唯一性 |
| 56 | 新增 Variant | 可复用 | product.structure.write，追加结构，校验维度与 SKU 唯一性 |
| 57 | 随结构创建内部 SKU | 可复用 | product.structure.write，追加结构，校验维度与 SKU 唯一性 |
| 58 | 修改款式名称 | 待补齐 | 缺独立机器操作 |
| 59 | 修改款式属性 | 可复用 | 见 25 |
| 60 | 修改变体维度 | 可复用 | 见 26、27 |
| 61 | 批量生成尺码 SKU | 可复用 | product.sizes.write，旧 SKU 归档受库存与渠道占用约束 |
| 62 | 尺码调整时归档旧 SKU | 可复用 | product.sizes.write，旧 SKU 归档受库存与渠道占用约束 |
| 63 | 独立归档款式 | 待补齐 | 缺独立机器操作 |
| 64 | 独立归档变体 | 待补齐 | 缺独立机器操作 |
| 65 | 修改内部 SKU 编码 | 暂缓 | 保留 SKU 身份 |
| 66 | 删除内部 SKU | 暂缓 | 保留 SKU 身份 |
| 67 | 合并预览 | 待建设 | 缺统一预览 |
| 68 | 商品卡合并执行 | 待补齐 | 需分步重建和核对，无跨商品原子事务 |
| 69 | 合并冲突检查 | 待补齐 | 需分步重建和核对，无跨商品原子事务 |
| 70 | 跨商品迁移款式 | 待补齐 | 需分步重建和核对，无跨商品原子事务 |
| 71 | 合并图片 | 待补齐 | 需分步重建和核对，无跨商品原子事务 |
| 72 | 合并成本 | 待补齐 | S3 可另记目标成本，不迁改历史 |
| 73 | 非零库存合并迁移 | 待建设 | 现行合同必须停止，禁止自动清零 |
| 74 | 合并渠道关联 | 待补齐 | 与 S2 联合处理 |
| 75 | 商品拆分 | 待建设 | 未见完整拆分操作 |
| 76 | 合并记录及结果追踪 | 待补齐 | 有绑定及归档证据，缺全程查询 |
| 77 | ML 商品族合并 | 暂缓 | S2 |

## S1.5 图片管理

| 编号 | 能力 | 基线 | 范围或缺口 |
|---|---|---|---|
| 78 | 图片工作区 | 待补齐 | channel.read，需独立授权及素材归属校验 |
| 79 | 图库列表 | 待补齐 | channel.read，需独立授权及素材归属校验 |
| 80 | 读取商品原图 | 待补齐 | channel.read，需独立授权及素材归属校验 |
| 81 | 单图上传 | 可复用 | product.media.write，单图上传 |
| 82 | 批量上传 | 待补齐 | 当前逐图上传 |
| 83 | 主图版本列表 | 待补齐 | 现有读取依赖 channel.read |
| 84 | 主图版本详情 | 待补齐 | 现有读取依赖 channel.read |
| 85 | 新建主图版本 | 可复用 | create_draft |
| 86 | 复制主图版本 | 待补齐 | 后台 clone_draft / rename_draft |
| 87 | 版本改名 | 待补齐 | 后台 clone_draft / rename_draft |
| 88 | 绑定变体主图 | 可复用 | set_binding |
| 89 | 按款色组绑定 | 待补齐 | 后台组绑定及解除，禁止逐 SKU 写入模拟共享 |
| 90 | 解除主图绑定 | 待补齐 | 后台组绑定及解除，禁止逐 SKU 写入模拟共享 |
| 91 | 主图版本定稿 | 可复用 | promote，要求完整覆盖 |
| 92 | 归档主图版本 | 待补齐 | 后台 archive / delete_draft |
| 93 | 删除主图草稿 | 待补齐 | 后台 archive / delete_draft |
| 94 | 设置详情图顺序 | 待补齐 | 后台 set_ordered、set_shared_ordered、replace_at、move、apply_source_to_all |
| 95 | 设置共享详情图 | 待补齐 | 后台 set_ordered、set_shared_ordered、replace_at、move、apply_source_to_all |
| 96 | 替换指定详情图 | 待补齐 | 后台 set_ordered、set_shared_ordered、replace_at、move、apply_source_to_all |
| 97 | 移动详情图位置 | 待补齐 | 后台 set_ordered、set_shared_ordered、replace_at、move、apply_source_to_all |
| 98 | 详情图应用到其他变体 | 待补齐 | 后台 set_ordered、set_shared_ordered、replace_at、move、apply_source_to_all |
| 99 | 更新渠道主图 | 暂缓 | S2 独立渠道主图权限 |
| 100 | 永久删除正式素材 | 暂缓 | 保留正式素材与历史引用 |

## S1.6 尺码与测量

| 编号 | 能力 | 基线 | 范围或缺口 |
|---|---|---|---|
| 101 | 当前尺码 | 可复用 | 见 10、13 |
| 102 | 测量数据查询 | 可复用 | 见 10、13 |
| 103 | 新增尺码 | 可复用 | product.sizes.write |
| 104 | 批量配置尺码 | 可复用 | product.sizes.write |
| 105 | 修改现有尺码 | 可复用 | product.dimensions.write |
| 106 | 无尺码转多尺码 | 可复用 | 见 61、62，新 SKU 初始库存为零 |
| 107 | 归档被替代尺码 | 可复用 | 见 61、62，新 SKU 初始库存为零 |
| 108 | 录入测量数据 | 待补齐 | 已有 size_measurements 服务，缺机器写入 |
| 109 | 修改测量数据 | 待补齐 | 已有 size_measurements 服务，缺机器写入 |
| 110 | 批量更新测量数据 | 待补齐 | 需核实批量写合同 |
| 111 | ML 尺码表查询 | 暂缓 | S2 |
| 112 | ML 尺码表创建与发布 | 暂缓 | S2 |
| 113 | 关联渠道尺码表 | 暂缓 | S2 |

## S1.7 销售包装与组合商品

| 编号 | 能力 | 基线 | 范围或缺口 |
|---|---|---|---|
| 114 | 查询销售包装 | 可复用 | product.packaging.read |
| 115 | 创建多件装 | 可复用 | product.packaging.write，保存及启停校验版本 |
| 116 | 创建固定组合 | 可复用 | product.packaging.write，保存及启停校验版本 |
| 117 | 修改销售包装 | 可复用 | product.packaging.write，保存及启停校验版本 |
| 118 | 设置组合 SKU 与数量 | 可复用 | product.packaging.write，保存及启停校验版本 |
| 119 | 设置包装主图版本 | 可复用 | product.packaging.write，保存及启停校验版本 |
| 120 | 启用包装 | 可复用 | product.packaging.write，保存及启停校验版本 |
| 121 | 停用包装 | 可复用 | product.packaging.write，保存及启停校验版本 |
| 122 | 包装渠道刊登 | 暂缓 | S2 |
| 123 | 包装可售库存 | 暂缓 | S3 |
| 124 | 包装售价与成本核算 | 暂缓 | S3、S6 |

## S1.8 商品入库

| 编号 | 能力 | 基线 | 范围或缺口 |
|---|---|---|---|
| 125 | 创建入库会话 | 可复用 | intake.write，手工 multipart 会话 |
| 126 | 提交来源描述 | 可复用 | intake.write，手工 multipart 会话 |
| 127 | 初次上传图片 | 可复用 | intake.write，手工 multipart 会话 |
| 128 | 查询会话状态 | 可复用 | intake.read，可能含原始输入 |
| 129 | 读取会话素材 | 可复用 | intake.read，可能含原始输入 |
| 130 | 创建手工候选 | 可复用 | intake.write，限定六种审核动作 |
| 131 | 编辑候选字段 | 可复用 | intake.write，限定六种审核动作 |
| 132 | 修改候选颜色 | 可复用 | intake.write，限定六种审核动作 |
| 133 | 修改候选尺码 | 可复用 | intake.write，限定六种审核动作 |
| 134 | 分配主图 | 可复用 | intake.write，限定六种审核动作 |
| 135 | 批量分配详情图 | 可复用 | intake.write，限定六种审核动作 |
| 136 | 入库校验 | 可复用 | intake.write，校验、确认及 Apply |
| 137 | 确认写入正式商品库 | 可复用 | intake.write，校验、确认及 Apply |
| 138 | 追加图片 | 待补齐 | 后台已支持，机器未开放 |
| 139 | 启动 AI 入库 | 待补齐 | 后台已支持，机器未开放 |
| 140 | 取消 AI 任务 | 待补齐 | 后台已支持，机器未开放 |
| 141 | 切换候选 Product Type | 待补齐 | 后台已支持，机器未开放 |
| 142 | 恢复异常会话 | 待补齐 | 后台已支持，机器未开放 |
| 143 | 历史入库任务列表 | 待补齐 | 现有入口按会话 ID 查询 |
| 144 | 批量入库任务 | 待建设 | 未见完整批次或查重流程 |
| 145 | 重复商品识别及合并建议 | 待建设 | 未见完整批次或查重流程 |
