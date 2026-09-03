# 2026-06-08 Cloudinary 最短链路设计

## 目标
- 先在 `falabella-ops/` 内打通图片托管链路。
- 不改 `product-core` 商品文件。
- 让 Falabella 上架流程可以直接消费公网图片 URL。

## 约束
- 凭据只放本地 `workspace/secrets/`。
- 上传结果只写入 `falabella-ops/workspace/state/`。
- 后续可整体抽离为独立 `cloudinary-ops/`，因此目录和状态格式保持清晰。

## 目录
- `workspace/secrets/cloudinary/`：Cloudinary 本地凭据模板与说明。
- `workspace/state/cloudinary/uploads/<product_key>/<run_id>/`：单次上传原始结果。
- `workspace/state/cloudinary/manifests/<product_key>.json`：当前最新可消费 manifest。
- `workspace/tmp/cloudinary_upload.py`：一次性上传脚本。

## 数据流
1. 从 `product-core/workspace/state/products/<product_key>/product.json` 读取 `media_assets`。
2. 遍历每个 `source_path`，上传到 Cloudinary。
3. 保存 Cloudinary 返回的 `secure_url`、`public_id`、格式、尺寸等元数据。
4. 生成按 `product_key` 聚合的 manifest。
5. 后续 Falabella 只读取 manifest，不直接读取本地图片路径。

## 当前边界
- 当前只做图片托管，不做 Falabella 创建逻辑耦合。
- 当前只上传图片，不做删除、变换、裁剪和重命名策略优化。
- 当前每个 asset 使用稳定 `public_id`，便于后续覆盖重传。
