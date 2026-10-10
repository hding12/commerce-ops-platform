# 销售包装上线验收

2026-10-10 19:01（上海）复核：已部署 `8a9f0faca9a6d4e45b941defe50e7a09576ab9f6`，schema 36/36，重启后仍为 `write_enabled`。Web、Worker、Caddy、销售同步 timer 正常，用户配置一致，无遗留 mutation journal。状态仅代表检查时点。

## 实现与验证

- 商品「销售包装」可输入件数、选择活动 SKU 和已有主图版本；保留实物 SKU，共享底层库存。每计划一种包装，新发布售价手填。
- 类目无合法包装属性时，标题及描述标记 `Pack de N unidades`；只发送支持的包装属性。最终确认验证类目证据、包装文本及字段一致性，实际平台拒绝仍阻断。
- 按链接和包装核算基础占用，保留 CAS、幂等、UNKNOWN、先减后增；销售显示购买套数与应配件数，冻结组成与成交时有效单件成本，未知不补造。
- 界面与机器能力对照见[合同](../machine-access/2026-10-10-sales-packaging.md)。旧凭证未扩权，本轮没有签发新凭证。
- 全平台基线回归：9645 passed、8 failed、2 skipped；8项陈旧测试/fixture已逐项修正。最终提交受影响回归384 passed。没有声称最终重新跑过全量。
- 最终Linux系统Python3.12.3环境：947项相关pytest、49项安全扫描通过；60个变更运行文件与安装内容字节一致。
- 实际Chrome（独立临时profile、localhost合成数据）验证配置、刷新、独立主图选择、390px窄屏、库存展开、配货与打印、手填3/5件装价格。无包装字段的fake类目成功确认3件装计划，submission queued、job pending；没有真实渠道发布或真实媒体字节上传。实测提交154be81，后续仅增加“类目检查必须成功”的拒绝条件及测试/文档；已核对实测检查满足条件。

## 部署及恢复记录

备份后执行33→36迁移，完整性、外键、schema定义和全部旧业务列哈希一致；没有用正式库存、订单、商品或渠道写入做测试。历史数据未因迁移被覆盖。

首次程序切换失败并回退程序：构建用户私有Python不可供服务账号执行。随后仅换解释器出现旧标准库路径混用，未成功切换；最终以系统Python完整重建，复验并部署成功。以后Linux构建应设置 `UV_PYTHON_PREFERENCE=only-system UV_PYTHON_DOWNLOADS=never`，核对 `pyvenv.cfg` 的 `home=/usr/bin` 和服务账号实际执行能力，不能只改解释器符号链接。

最终13维授权包通过。重启检查曾因新证据目录只有root可读而自动降级；已保留root所有权，仅给予服务组目录750/文件640只读访问，重新授权并重启确认持续可写。没有跳过门禁。

受限证据在服务器 `/var/lib/commerce-ops-evidence/sales-packaging-8a9f0fa-final/`；备份位于独立备份盘的 `sales-packaging-8a9f0fa/schema33.sqlite3`。本地完整合成测试和部署汇总位于 `/private/tmp/sales-packaging-rollout/`。未推送GitHub。
