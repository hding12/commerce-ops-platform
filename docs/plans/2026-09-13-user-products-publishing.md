# Mercado User Products 发布适配实施计划

**目标：** 根据账号官方能力选择发布模型，复用每 SKU 的冻结提交与任务，恢复跨品类发布。

**架构：** 创建草稿时从账号检查读取 publishing_model，冻结到 account_config_snapshot。User Products 使用现有 one_listing_per_sku，标题输入作为共享 family_name，每 SKU 属性、图片、售价与数量独立；旧模型行为保留。未知能力阻断，Worker 不临时改写载荷。

**技术栈：** Python/FastAPI、现有 Channel Service、原生 JavaScript。

1. 后端能力 DTO 与 bridge 增加 legacy/user_product；服务在草稿创建探测并冻结，生产组合注入。
2. 编译器根据快照输出 family_name 或旧 title/variations；每SKU值覆盖商品共用属性；自动 MODEL 同family共享。
3. 前端读账号能力，提示官方按SKU发布和共享family名称，保留每SKU属性；显示所有任务并独立只读轮询。
4. 错误cause代码白名单留存及安全展示；旧失败Submission保持不可变。
5. 定向回归覆盖新旧模型、多个类目结构、单/多SKU、图片和颜色隔离、未知能力、重复确认及部分任务失败。使用临时数据根与假渠道。
6. 对当前失败冻结载荷调用官方仅校验接口验证修复，不自动发布。部署后用户完成真实发布检查。

泛化边界：官方类目Schema驱动必填/只读/允许值；账号能力驱动发布协议。特殊品类如尺码表和受限属性应在确认前给出具体阻断，不猜测真实参数。官方仍可能拒绝账号或商品专属条件，不承诺任意品类无条件成功。

官方依据：
- https://developers.mercadolibre.com.mx/en_us/tools/user-products ：用 user_product_seller 标记识别新模型；新模型不接受旧 title/variations。
- https://developers.mercadolibre.com.do/en_us/genexus/price-per-variation ：每 SKU 单独 item，family_name 共享，商品属性完整一致用于渠道分组。
- https://developers.mercadolivre.com.br/en_us/public-and-private-resources/listing-validator ：/items/validate 是发布前校验接口，不创建商品。

归组约束：系统以一个计划管理平铺变体，底层复用每 SKU 提交并不代表用户需要管理不相关商品。官方 PARENT_PK 值必须一致，CHILD_PK 属性集合保持一致；共同 family_name 只是条件之一，不能把多个 item 创建成功当作归组已验证。实际 family_id 需渠道写入成功后读取核对；本次不自动执行真实发布。
