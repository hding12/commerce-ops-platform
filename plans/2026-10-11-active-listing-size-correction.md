# 活动刊登尺码受控更正

目标：原链接上纠正误填的尺码，保留单件 SKU、价格、库存、图片、渠道映射和不可变发布历史。

用户已批准接管并快速修正，确认真实均码及围度。此方案仅补充已有管理员更正 Application 的窄字段操作，不开发页面，不扩机器凭证，不执行删除或重复发布。

1. 只读完整家族、UP 与 listing 集合，核验店铺、产品 Revision、受保护字段和官方尺码表。尺码不是从围度推断成字母标签；平台必填筛选等效值与销售尺码分开。
2. 新增 `scripts/temporary/meli_size_correction.py` 与对应合成测试，复用现有维护 gate、SystemOperator/Admin、FileJournal、fingerprint、审计及 Adapter。仅修改根 attributes 的 SIZE、SIZE_GRID_ID、SIZE_GRID_ROW_ID。
3. 写前持久记录 started，逐项写后回读；UNKNOWN 不重发，已成功项目不重做。成员、Revision、受保护值或尺码表漂移则停止。reconcile 只读核对。
4. 尺码成功后，以既有 listing-copy 工具重新 preview/apply family_name 与 description。不能用改标题替代尺码更新，不能篡改原冻结发布计划。
5. 合成测试覆盖正常路径、归属/Revision/网格/成员漂移、维护模式、部分失败、超时、重放。Codex 审查后才上传管理员工具；不重启线上服务、不变更数据库 schema。
6. 最后逐条从官方与平台查询入口回读尺码、文案、价格、数量、单件事实及 SKU 映射。生产原始响应/操作清单保留在服务器权限受限目录，不进入测试或代码库。

官方依据：[本地 User Product 属性更新](https://developers.mercadolibre.com.ar/es_ar/api-docs-es/precio-variacion)、[尺码表验证](https://developers.mercadolivre.com.br/en_us/size-guide-validations)。请求被官方拒绝时不盲目另建链接或重复提交。

## 验收与兼容

- 新工具及既有 copy/material 工具合成屏障：33 项通过。补充官方返回表示兼容后，新工具 10 项通过；测试使用显式临时 data/secrets 根。
- 标签按唯一字符串集合排序，受保护属性按 ID 比较；不把响应数组重排视为业务变化。
- 尺码表比较仅排除 `conversion_type`、`template_id`、行 `validate_row` 三个不稳定辅助字段；保留所有真实尺码、测量值、品牌、性别、归属及域。
- 实际调用若写成功但回读因表示差异未通过，必须沿原 journal 对账确认，不能更换幂等身份重发。未发送请求的预览失效则重新预览。
- `FILTRABLE_SIZE` 若由官方类目标为 read_only，不得因销售尺码更正而直接强写；独立核对并如实报告平台派生筛选值状态。

本次授权案例的渠道尺码三字段更新已完成；家族文案更新经过 `reconcile` 确认 `completed`，无 pending/unresolved step，异步标题传播完成。原六条链接继续使用原 SKU 映射，未删除或新建刊登。真实操作指纹、逐项前后值及确认记录保存在受控操作 journal 与平台审计中，不复制到本仓库。全站服务未重启。
