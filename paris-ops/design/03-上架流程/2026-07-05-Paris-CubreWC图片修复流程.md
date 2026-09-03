# Paris Cubre WC 图片修复流程

日期：`2026-07-05`

> 2026-07-11 注：本文是 `MK9UA948GZ` 的生产修复案例，不作为默认通用 SOP。通用流程见 [2026-07-11-Paris-BFF-PATCH-标准流程.md](/Users/huangweiding/Documents/CodexProject/mercado-ops/paris-ops/design/03-上架流程/2026-07-11-Paris-BFF-PATCH-标准流程.md)。

## 适用场景

适用于：
- Paris 已有 listing
- 变体图片方向错误、主图挂错、方图不合规
- 明确要求 **不新建 listing，只修原商品**

不适用于：
- 新建商品首次上架
- public `PATCH /v2/products/{id}`
- 用 Seller Center 和 API 同时改同一批变体做试错

## 这次案例

- 商品：`MK9UA948GZ`
- 名称：`Cubre WC 50x40 cm Poliéster U Shape`
- 修复目标：`MK9UA948GZ-2 / -4 / -6 / -7`
- 原问题：图片方向错误，存在侧图/非纵向图

## 2026-07-05 生产事实

本次重新查询生产 API，并下载 Paris CDN 线上 hero 图核验，当前事实如下：

| 对象 | 当前状态 |
|------|----------|
| 父商品 `MK9UA948GZ` | `status=ENABLED`，`statusApproval=approved` |
| `MK9UA948GZ-2` | `status=LOCKED`，`statusApproval=pending`，`medias=5`，`rejectionReasons=0`，hero=`1448x1600` |
| `MK9UA948GZ-4` | `status=LOCKED`，`statusApproval=pending`，`medias=5`，`rejectionReasons=0`，hero=`1330x1600` |
| `MK9UA948GZ-6` | `status=LOCKED`，`statusApproval=pending`，`medias=5`，`rejectionReasons=0`，hero=`1448x1600` |
| `MK9UA948GZ-7` | `status=LOCKED`，`statusApproval=pending`，`medias=5`，`rejectionReasons=0`，hero=`1448x1600` |

结论：
- 图片修复已经真实落到 Paris CDN
- 父商品已处于 `approved`
- 这 4 个修复变体当前无拒因、图已正确，但 API 里仍显示 `pending`
- 因此后续要区分两件事：
  - **图片修复是否成功**
  - **变体审核是否已经最终切到 approved**

## 根因复盘

这次被证实的根因不是“BFF 完全不能传图”，而是三层问题叠加：

1. 早期修法错把 `IMRTV_1` 理解成“旋转成竖图”
2. 旧验证方法只看 `HTTP 200 / medias=5 / timestamp`
3. Paris BFF 对不同 SKU 接受的 PATCH 形状不完全一致

被推翻的旧结论：
- `HTTP 200` 就算成功
- `medias=5` 就算成功
- `timestamp` 不变就一定失败
- 只能重建 listing
- 只能 Seller Center 手工修

## 正确修法

### 1. 只处理一个 SKU

一次只修一个目标 SKU，不要把多个待验证变体混在一个 PATCH 里试。

原因：
- 不同 SKU 可能吃不同 payload 形状
- 混改后很难判断到底哪个 SKU 真正落图

### 2. 必须回到原始素材

素材来源固定为 `product-ingest` 原始 PNG。

不要使用：
- 当前 Paris CDN 上已经错误的 JPEG
- 之前旋转过的临时图
- 之前补成方图的返修图

### 3. 生成“正向纵图”

目标不是“视觉上竖起来”，而是：
- 内容保持正向
- 画布满足 `height > width`

正确做法：
- 上下补白边
- 输出 JPEG

错误做法：
- 把产品主体 `90°` 旋转
- 补成方图

### 4. 先走 `full-context`，失败再走 `minimal`

这次生产验证的真实结果：

| SKU | 最终成功路径 |
|-----|--------------|
| `MK9UA948GZ-2` | `full-context` 第二轮 |
| `MK9UA948GZ-4` | `full-context` 第二轮 |
| `MK9UA948GZ-6` | `minimal` |
| `MK9UA948GZ-7` | `minimal` |

因此 SOP 固化为：
1. 单 SKU
2. `full-context`
3. 不成功再回退 `minimal`
4. 每轮都重新下载实图验证

### 5. 最终必须下载 Paris 实图验证

不能只看回包。

必须确认：
1. 线上 hero 图仍存在
2. hero 图尺寸为纵向
3. 线上内容与本地目标图一致

## 已固化脚本

脚本：
- [fix_mk9ua948gz_portrait_patch.py](/Users/huangweiding/Documents/CodexProject/mercado-ops/paris-ops/workspace/tmp/scripts-2026-07-01/fix_mk9ua948gz_portrait_patch.py)

脚本说明：
- 从原始 PNG 生成纵向白边 JPEG
- 支持 `full / minimal / auto`
- `auto` 默认顺序：先 `full`，失败再 `minimal`
- 自动下载线上 hero 图做验证

使用前先加载生产凭据：

```bash
set -a
source paris-ops/workspace/secrets/mingzhao/credentials.production.env
set +a
```

默认推荐：

```bash
python3 paris-ops/workspace/tmp/scripts-2026-07-01/fix_mk9ua948gz_portrait_patch.py --skus MK9UA948GZ-2
```

强制单一路径：

```bash
python3 paris-ops/workspace/tmp/scripts-2026-07-01/fix_mk9ua948gz_portrait_patch.py --skus MK9UA948GZ-6 --mode minimal
```

## 成功标准

脚本和人工都按同一标准判断：

1. `portrait = true`
2. `meanAbsDiff <= 10`
3. 目标变体 `medias` 数量正常

其中：
- `portrait` 用来排除侧图和方图
- `meanAbsDiff` 用来排除“看起来换图了，其实还是旧图”的假成功

## 运营操作口径

以后遇到 Paris 已有 listing 的图片方向问题，统一按下面口径执行：

> 不重建 listing。  
> 一次只修一个 SKU。  
> 用原始 PNG 生成正向纵向白边图。  
> 先跑 BFF `full-context`，失败再跑 `minimal`。  
> 最后必须下载 Paris CDN 实图验证，不能只看接口回包。

## 绝对不要做的事

- 不要再用 public `PATCH /v2/products/{id}` 修已有商品图片
- 不要把产品本体旋转 `90°`
- 不要把图补成方图
- 不要拿错误 CDN 图返修
- 不要把多个未验证 SKU 混在一个 PATCH 里
- 不要把 `HTTP 200 / medias=5 / timestamp` 当成最终成功
