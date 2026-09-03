## publish 管线缺失能力与实施 TODO

### 问题来源
当前 `publish prepare` 完成了数据拷贝（product-core export → 工作稿），但之后的所有 Meli API 操作（创建商品、图片上传、尺码表创建、暂停、描述）均无 CLI 封装，每次上架需手写 curl 脚本。

4 次上架实测（披肩、打底裤、浴巾、地垫、披风）全部依赖手工脚本，每次至少 1 次 API 错误需要重试。

### 控制论根因
- 分层缺失：`publish prepare` 之后没有进一步的分层闭环（采集→验证→执行→落盘）
- 闭环断裂：Meli API 调用的结果不落盘，下次上架重复同样的错误
- 控制信息散落：payload 结构、错误码处理在每个脚本里重复

### 完成状态

#### P0：publish create — 创建商品 ✅ （2026-05-13 实现）

**实现内容：**
- 从 publish draft 读取基本信息
- 构建 attributes 数组（BRAND, MODEL, GENDER, MAIN_MATERIAL 等）
- 构建 variations 数组（COLOR × SIZE + variant_image 映射）
- `--dry-run` 模式预览 payload
- POST /items 并验证响应
- 落盘：完整响应 → listing-tests/create-response.json
- 报告：item_id, permalink, status
- 支持 `--color-map` 参数映射 variant_key → Meli COLOR 名称

**已知边界：**
- picture_ids 自动 capped 到 10（max_pictures_per_item_var 限制）
- 带 variant_key 的图片不进 listing 级 pictures（避免超 12 张上限）
- GENDER 通过 "niña" in model 自动推断，不要设 target_gender=female
- warranty 字段已废弃，自动从 payload 移除
- 上传阶段有进度日志：`[upload] [3/67] 2.5s id=xxx hero.png`

**扩展：**
- ✅ 发布后自动 sync-back：读取 Meli 实际值写回 product-core store
- ✅ 图片上传进度日志

#### P1：publish upload-images ✅ （嵌入 publish create 中）

图片上传已嵌入 publish create 流程，无需独立 CLI。支持：
- 跳过已上传图片（按 asset_key 去重）
- 单图失败不阻塞整批
- 进度日志输出

#### P1：publish create-size-chart ✅ （2026-05-11 实现）

支持 MLC-PONCHOS（CHEST_CIRCUMFERENCE）和 MLC-LEGGINGS（WAIST_CIRCUMFERENCE + HIP_CIRCUMFERENCE）。

#### P3：publish lifecycle

| 操作 | 状态 | 命令 |
|------|------|------|
| close | ✅ | `mercado-ops publish close --store-key --item-id` |
| description | ✅ | `mercado-ops publish description --store-key --item-id --text [--product-key]` |
| pause | ⏳ | 通过 `publish create --with-pause` 实现，无独立命令 |
| activate | ❌ | 暂无 |
| status | ⏳ | 暂无独立命令，可通过 GET /items 查看 |

#### P2：publish discover-category ❌ 未实现

#### P3：publish status ❌ 未实现

---

### 已知但未解决的问题

- [ ] publish activate CLI（目前通过 `publish create --with-pause` 绕过了暂停需求，但已暂停商品需激活）
- [ ] publish status CLI（快速查看 listing 当前状态）
- [ ] create-size-chart CLI 支持多行尺码表（当前只支持 1 行）
- [ ] publish_create 自动加入 IS_KIT 属性（pack 商品）
- [ ] --color-map 8次重复不便（可使用别名或默认策略）
