# Paris 刊登只读核对

2026-12-17 核对 [Cencosud 官方文档](https://developers.ecomm.cencosud.com/) 的 OpenAPI 定义 `GET /v2/products/search`。文档将 offset 定义为页码，REF_ID 对应商品 sellerSku，未保证索引变体 skuSeller。两店实测按变体查询返回空，按页读取可准确匹配已知刊登。

仅对授权计划内的 SKU 按店分页一次，精确匹配父商品或变体。每页最多 100 条，最多 20 页。遇到重复、结构异常、总数变化或分页未完成，标记查询不完整。完整仅表示读完本次可见目录，不证明平台无延迟或历史商品不存在。未命中不解除 UNKNOWN 或触发重发。
