# 活动错误诊断与日期格式修复

- 部署源码：`cfa4facd5d4475578e7caa71e83309ade2c98f1e`。PRICE_DISCOUNT 在网关将已校验纯日期序列化为官方示例的午夜时间格式；不改变用户选择的日期、时区和时长。
- 非2xx错误保存HTTP状态及有界官方错误标识；已知错误提供中文说明，不输出原始message/body。既有FAILED、UNKNOWN、持久claim与只读核对规则未变。
- 部署前发现既有文案进程锁未被备份器识别，补齐同等级严格校验；异常名称、非空、符号/硬链接和子目录仍拒绝。生产schema保持46。
- Linux活动与备份定向153项通过，安全49项通过；两个生产源码文件与release逐字节一致。备份、回滚release及证据包保留于服务端。最终13/13门禁通过，复核write_enabled；页面账号检查通过。
- 证据包：`/var/lib/commerce-ops-evidence/promotion-errors-cfa4fac`。历史失败响应正文缺失，不能把日期格式推断为已证实的原失败原因。真实运营只按用户明确授权逐项提交，UNKNOWN仅回读，不重发。
