# 正式商品事实与变体维度写入

2026-11-27 用户明确要求快速实现 facts 写权限及 dimensions 原地更新。本文为实施合同及可复制调用说明；部署与凭证签发状态以验收记录为准。

## 设计及实施计划

使用两个窄 Application Mutation 服务，浏览器和机器路由复用同一 handler，不开放通用 JSON PATCH。先补失败用例，再实现字段/维度校验、锁内 CAS、幂等、Revision 及原子审计；装配真实 Web runtime 和 capability discovery，最后做权限、持久化和相邻尺码配置回归。无数据库迁移、无新增依赖、无自动修改渠道或库存。

1. `application/product/facts_write.py`、`web/api/product_facts_write.py` 和直接测试：单事实写入。
2. `application/product/variant_dimensions.py`、`web/api/product_variant_dimensions.py`、core v2 models 和直接测试：维度修改保留 SKU 生成快照；后续尺码扩展使用当前颜色。
3. `cli/product_fact_mutations_composition.py`、Web 装配、机器 scope/operation/schema 和机器边界测试：端到端共享受控入口。
4. 定向测试及核心域回归、文档与补丁审查。该任务只增加 API，不改页面。

## 实际连接地址与开通前提

2026-11-27 用户授权开放公网HTTPS机器API，现已启用。直接HTTP调用使用：

```bash
BASE_URL='https://commerce-ops.hding.uk'
```

公网`/machine/v1/*`经外层TLS代理转发至原回环机器代理，继续校验Bearer、角色、scope、幂等和写门禁；不使用网页登录Cookie或Basic Auth。旧SSH隧道`http://127.0.0.1:18081`仍可用，公网HTTP 8080不开放机器入口。现有`commerce-ops ops`命令仍限制回环URL；公网请使用curl或自己的HTTP客户端。

接口部署不扩权现有Token。调用者需要一枚明确授权签发的Admin机器凭证，仅完成本页读写时需要`product.facts.read`、`product.facts.write`、`product.dimensions.write`三个scope。Admin角色本身不能替代scope；capabilities按凭证权限过滤，缺少两个写操作不代表代码未部署。新增凭证的签发结果和安全保存路径以实际交付为准，不能用部署记录代替签发记录。

## 权限与共同要求

- Web `/api/v1` 沿用已登录身份、PRODUCT_WRITE、CSRF/Origin 与幂等门禁。
- 机器 `/machine/v1` 使用 Bearer 认证，新增独立 Admin-only scopes：`product.facts.write`、`product.dimensions.write`。旧 scope（包括 `product.text.write`、`product.structure.write`）不扩大能力，旧凭证不自动增加权限。
- 读取用 `product.facts.read`；结构选项用 `product.structure.read`。
- 所有写入带 `Idempotency-Key`、`expected_revision_id` 和非空 `change_reason`。每次成功使用返回的新 revision_id继续操作。
- 连接中断用原请求和原幂等键重试；CAS冲突则先重新读取核对，不机械换幂等键重发。
- 归档商品/目标拒绝修改；其他事实、媒体、SKU、库存、渠道链接不随操作改变。

## facts 写入

`POST /machine/v1/products/{product_key}/structure/facts`

```json
{
  "expected_revision_id": "<当前revision_id>",
  "target": "product",
  "key": "material",
  "state": "value",
  "value": {"value": "Algodón", "locale": "es-CL"},
  "change_reason": "Corrección confirmada por el proveedor"
}
```

修改款式时将 target 改为 `style`，并增加 `style_id`。Product目标禁止带style_id。仅设置单字段 VALUE，不支持清空、INHERIT、补充事实或任意JSON对象；所有文本须通过FormalText和当前Product Type的长度/作用域约束。

允许的13个canonical key：`categoria`、`estructura`、`color`、`medidas`、`funcion`、`logo_texto`、`embalaje_accesorios`、`parametros_usuario`、`informacion_desconocida`、`hechos_inmutables`、`descripcion_factual`、`material`、`material_visual`。这不是任意Product Type的兜底：该字段仍须在商品当前类型/版本注册为对应作用域TEXT，并允许VALUE。通用类型categoria仅Product级。已注册但尚未填写的字段可以写入，历史别名不作为本接口key。

facts `color` 只修改文字事实，不修改变体维度；facts `medidas` 也不等于 dimensions.size。不得从视觉纹理推断成分。本接口不验证事实真实性，调用者提供确认后的事实。

## 原地更新 dimensions

`POST /machine/v1/products/{product_key}/variants/{variant_id}/dimensions`

```json
{
  "expected_revision_id": "<当前revision_id>",
  "dimensions": {"color": "azul marino", "size": "m"},
  "change_reason": "Corrección de dimensiones del mismo artículo"
}
```

- dimensions仅接受color和size，至少一个键；省略的维度保留，显式null清除，空字符串或其他类型拒绝。值沿用域规则做NFKC、空白合并、casefold归一，如 `Azul marino` → `azul marino`、`M` → `m`；只允许既有规范字符集，均码使用已有 `one_size`。
- 使用同一个variant_id，不新增变体，不重命名variant_key或internal_sku，不调整库存或既有渠道刊登。
- SKU basis是首次生成时的快照，原样保留；当前维度在新Revision中修改，旧Revision不改。域模型不再要求当前color/size与历史basis相同，但style_key一致性、DEFAULT限制、维度校验和同款活动身份唯一约束仍保留。
- 这是同一实物商品的资料纠正；不是用现有SKU替换另一种实物库存。实物换货/库存重分类仍走原流程。
- 2026-11-27 用户要求的A3共享详情图自动拆组：改色时保留目标变体当前有效详情图的全部引用和顺序，原共享组及其他变体不变。新颜色没有共享图集时，详情图成为该变体独立引用，`shared_detail_media=false`；不复制图片文件、不重新上传。若目标颜色已有共享图且列表完全一致，沿用目标组；若目标组或同色活动变体的图片列表不同，409 `shared_media_target_conflict`，整笔不写入。
- 共享主图保护仍保留：任何主图版本在原组/目标组存在共享绑定时，409 `shared_media_regroup_required`。此次仅处理共享详情图，不修改主图版本或店铺图片。普通按variant_id绑定的主图不受影响。
- 组合、按variant_id绑定的主图等稳定引用保留；旧发布计划快照保持冻结，渠道内容不会自动更新。当前维度变更会使依赖旧Product Revision的计划需要重新核对。

## 机器调用示例

以下变量由调用环境安全配置，勿把真实令牌写入文档或聊天。`request.json` 使用上面对应请求。

```bash
curl --fail-with-body --silent --show-error \
  "$BASE_URL/machine/v1/products/$PRODUCT_KEY/structure/facts" \
  -H "Authorization: Bearer $COMMERCE_OPS_TOKEN" \
  -H 'Content-Type: application/json' \
  -H "Idempotency-Key: $IDEMPOTENCY_KEY" \
  --data-binary @request.json
```

改维度时将URL替换为 `$BASE_URL/machine/v1/products/$PRODUCT_KEY/variants/$VARIANT_ID/dimensions`。

执行前从 `GET /machine/v1/products/{product_key}/structure/facts` 获取 revision_id、style_id及variant_id；通过 `GET /machine/v1/capabilities` 核对操作 `products.facts_update` / `products.variant_dimensions_update` 与输入schema。403先检查角色/scope；400检查字段、locale、维度和作用域；409按返回reason重新核对Revision或重复身份。不要通过新增变体规避纠错失败。

## 发布兼容性

代码不迁移或重写已有数据。但首次成功维度纠正后，当前维度可能不同于SKU生成basis，本次之前的严格校验版本不能读取这样的新Revision。因此不能将后续回滚视作任意旧代码的兼容回滚；发布时须保留支持此快照语义的回滚代码，或先制定受控前向修复，不得用旧备份覆盖新业务数据。本次实现提交不等于已上线或已给现有机器凭证新增scope。


## 已有共享详情图的改色调用

仍使用上述dimensions POST及`product.dimensions.write`，不需要新增scope或先调用detail-media/actions。单次Mutation同时保存维度和保留后的详情图引用，CAS/幂等/审计/维护门禁不变。每次成功读取新的revision_id后再修改下一变体。颜色组身份仍按款式与颜色计算；本次没有增加永久独立分组字段，也不提供A1单独detach接口。

```json
{
  "expected_revision_id": "<最新revision_id>",
  "dimensions": {"color": "azul marino"},
  "change_reason": "Corrección de color conservando las imágenes actuales"
}
```

不会自动重跑之前失败的业务请求。只有安装此补丁的服务才支持上述自动保留行为；部署验收记录与代码提交分开记录。
