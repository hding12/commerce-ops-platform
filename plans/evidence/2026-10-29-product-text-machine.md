# 商品文本 API 与机机维护验收

代码提交：`95c0348e`。主代理审查后本地快进合入，未推送远端。

- 实现已有 Product 层 TEXT 单字段修改与内部来源描述机器别名；独立 Admin scopes，旧凭证未扩权。正式事实查询补齐补充事实与尺码测量，仍不包含内部来源原文。
- 定向回归：`test_product_text_fields.py`、`test_product_text_fields_machine.py`、`test_product_atomic_machine_access.py`、`test_product_management.py`、`test_product_size_variants.py`，退出 0，64 passed。独立 `test_product_text_write_acceptance.py` 退出 0，2 passed；机器启动器 unittest 退出 0，4 passed。
- 测试使用显式临时数据与凭证根、合成商品和假身份；真实 Runtime/Mutation 与 TestClient 验证成功、历史保持、CAS、幂等、维护门禁、作用域、角色及严格输入。仅有已知依赖弃用警告。无 UI 修改，未以 TestClient 冒充浏览器交互验收。
- 生产部署逐文件校验旧/新 SHA-256，保留代码回滚备份，Web 与 Worker 恢复 active。客户端五个本地包同步为同一主线版本。新入口 `product-text-ops` 的 discover 仅返回事实读、来源读及两项文字写操作；旧入口仍不显示新增写操作。
- 用户授权的材质及来源文字修正已通过新机器入口各执行一次，绑定连续 Revision 和独立幂等键。写后分别回读，目标关键词零残留，其余正式事实逐项保持，来源原文仅发生指定替换。业务数据与请求响应仅用于受控运营核对，未复制到源码、文档或测试 fixture。
- 新凭证由管理员工具写入受限文件，经 SSH 加密传输到本机私有客户端；未查看或输出令牌正文，服务器临时明文副本已删除。未直接修改正式数据库、文件库或渠道 API；历史 Revision、渠道、库存及媒体未被该操作改写。

测试日志：`/private/tmp/product-text-tests/targeted.log`、`/private/tmp/product-text-acceptance.log`。本记录不保存真实商品内容或凭证。
