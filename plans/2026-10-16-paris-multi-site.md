# Paris 多站点定价合同

本合同将一次 Paris 商品发布扩展为一个或多个官方 store-price 站点。一次计划仍对应一个商品和一种 listing 模式；同站变体共用该商品在该站的价格，独立 SKU listing 可分别定价。

## 定价身份与兼容

`paris_pricing.store_price_id` 和 `price_type_id` 继续表示主站及官方价格类型。可选 `additional_store_price_ids` 只接受 `/v2/store-prices` 返回的记录 ID；不得把其关联 `channel.id` 当成 store-price ID。重复 ID、包含主站的附加列表、未知销售项、主站覆盖、非正整数及超出 32-bit CLP 范围的覆盖均拒绝。

`price_overrides` 的外层键是附加 store-price ID，内层键是当前计划的 `sale_key`，值是该销售项在该站的 CLP 正整数售价。没有显式覆盖时继承该销售项现有的计划价格；主站仍只由现有 member 价格决定。覆盖仅属于当前发布计划，不修改账号或渠道主价。

未提供附加站点的旧请求继续只发布主站。扩展字段为空时，公开 DTO 和旧内容快照省略扩展键，保留旧单站计划的序列化形状。已确认计划的冻结 payload 不会随之后的站点选项或价格修改而重编译。

## 编译与预检

每个目标商品的 `prices` 数组为主站加所选附加站点各一项，均使用同一官方 `price_type_id`。变体和库存数量只编译一次，不按站点复制；一个含多个变体的 listing 在每个站点都必须只有一个有效价格。`one_listing_per_sku` 则可对各销售项设置不同价格。

确认前预检重新查询官方 store-price 与 price-type 候选，验证所选全部 ID 仍存在，并验证共享变体 listing 在每站价格一致。官方接口未提供类目逐站资格查询，因此通过预检不代表每个站点均能成功审核或销售；渠道的 `channels` 读回只记录已观测到的关联站点名称和 ID，不推断逐站发布成功。缺少 `channels` 数据表示未知，不能解释为没有关联站点。

## 界面与机器请求

界面可在明确展示主站和附加站点后，为 Paris 新计划默认勾选官方候选 Paris 与 Easy，并允许逐站编辑价格；同价时附加站点继承主站当前销售项价格。机器请求仍由同一 Application 和同一校验合同处理，省略扩展字段就保持旧单站语义，不自动扩展账号范围或权限。

示例为合成值：

```json
{
  "store_price_id": "store-price-paris",
  "price_type_id": "price-type-normal",
  "additional_store_price_ids": ["store-price-easy"],
  "price_overrides": {"store-price-easy": {"sku-a": 12990}}
}
```
