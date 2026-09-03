# Ripley Mirakl 接入探索与凭据获取

日期：2026-07-11

## 1. 目标

- 明确 `https://ripley-prod.mirakl.net/` 当前更像哪一类接入面。
- 明确后续实现所需的最小凭据集合。
- 给出一套可执行的 Ripley 凭据获取路径，避免后续开发在“没有 key / 不知道找谁开”上空转。

## 2. 当前判断

### 2.1 基线判断

当前优先按 **Ripley seller-side Mirakl portal** 处理。

原因：

- 域名形态 `*.mirakl.net` 与 Mirakl marketplace seller portal 一致。
- Mirakl 官方卖家侧文档公开了 seller REST APIs 的产品、报价、订单、消息、退货、层级和平台配置能力。
- 当前没有任何证据表明我们手上已经具备 operator 级 webhook / 后台管理权限。

### 2.2 这不是最终事实，只是当前最稳假设

若后续 Ripley 明确提供：

- operator API
- webhook 管理后台
- OAuth client
- 集成测试环境

则本项目应修正文档并调整架构，不继续沿用 seller-only 假设。

## 3. 后续实现所需的最小凭据集合

至少要拿到以下信息，才值得开始编码：

1. Ripley seller portal 登录账号
2. seller API key 或同等 API 访问凭据
3. 店铺标识
4. 站点 / 语言 / 币种等平台上下文
5. 凭据归属信息

建议记录为：

```text
shop_key=
portal_base_url=https://ripley-prod.mirakl.net
api_base_url=https://ripley-prod.mirakl.net
api_key=
shop_id=
shop_label=
currency=
locale=
owner_contact=
issued_at=
notes=
```

其中三类字段要区分：

- 平台真值：
  - `api_key`
  - `shop_id`
- 半平台、半本地：
  - `shop_label`
- 纯本地运维元数据：
  - `owner_contact`

## 4. 获取路径

### 4.1 路径 A：Portal 自助生成或查看 API key

这是最省事的路径，但 **是否开放取决于 Ripley 对卖家的权限配置**。

建议登录后按以下顺序查找：

1. 右上角用户菜单
2. `My account / Mi cuenta / User settings`
3. `API / Integrations / Security / Access keys`
4. 店铺设置或开发者设置页

如果页面里能看到：

- `API key`
- `Generate key`
- `Regenerate key`
- `Copy key`

则直接按 portal 规则生成，并立刻记录：

- key 的拥有者账号
- 创建时间
- 是否可见 shop code / shop id
- 是否显示权限范围

### 4.2 路径 B：Portal 没有 API key 入口

这在 Mirakl marketplace 里很常见。

此时不要继续猜 UI，直接向 Ripley marketplace support / 招商运营 / AM 申请：

- 为当前 seller 开通 API 访问
- 发放 seller API key
- 确认该 key 绑定的 shop id / shop code
- 确认是否有单独的 test shop 或仅有 production

### 4.3 路径 C：已经有登录账号，但 API 访问被关闭

如果 portal 能登录，但看不到 API 菜单或接口返回 `403/401`，大概率不是账号错误，而是 **seller API 权限未开通**。

此时同样应找 Ripley 开通，而不是在本地继续试错。

## 5. 我建议你现在就执行的凭据获取步骤

### 第 1 步：确认你是否能登录 portal

目标：

- 先确认是否已有卖家账号
- 确认登录后看到的是 seller portal，而不是招商页或帮助页

### 第 2 步：在 portal 内找 API / Integration / Security 入口

若找到，优先截图并记录：

- 页面名称
- 可生成还是只能查看
- 是否展示 shop id / seller id
- 是否展示店铺名称 / seller 名称

### 第 3 步：若找不到 API key 入口，立刻发起申请

不要继续在 portal 里盲找超过 10 分钟。

建议直接发这段申请：

```text
主题：申请 Ripley Mirakl seller API 接入凭据

我们需要为当前 Ripley Marketplace 店铺接入 Mirakl seller API，用于商品发布、订单同步、消息与退货自动化。

请协助提供或开通以下信息：
1. 当前 seller 的 API key
2. 该 API key 绑定的 shop id / shop code
3. API 访问基地址是否为 https://ripley-prod.mirakl.net
4. 当前 seller 可用的 API 范围（offers / orders / messages / returns / products）
5. 是否提供测试环境或仅有生产环境

如需由店铺管理员自行生成，也请告知 portal 中对应菜单路径。
```

### 第 4 步：拿到 key 后，先做最小探针

后续实现前，先验证至少三件事：

1. `/api/version`
2. `/api/platform/configuration`
3. 一个只读业务接口（优先 orders 或 offers）

只有这三步通过，才进入真正的 `ripley-ops` 开发。

### `RIPLEY_SHOP_LABEL` 怎么填

这个字段主要是为了让本地 `workspace/state/<shop_key>/`、日志和报表更容易读，不是 Mirakl API 的强依赖字段。

建议来源优先级：

1. portal 顶部或账号页显示的 seller / shop 名称
2. Ripley support / AM 邮件中的店铺名称
3. 若都没有，按本地约定填写，例如：
   - `Ripley Chile - Longsee`
   - `Ripley Chile - Official Store`

### `RIPLEY_OWNER_CONTACT` 怎么填

这个字段完全是本地运维字段，不参与任何 API 调用。

建议填写：

- 当前保管 API key 的人
- 或共享运维邮箱
- 或当前负责该店铺对接的运营负责人

常见写法：

- `name@example.com`
- `ops@example.com`
- `Alice / alice@example.com`

### `RIPLEY_SHOP_ID` 拿不到时怎么办

若你现在已经拿到 API key，但还没拿到正式 `shop_id / shop_code`，可以：

1. 先把 `RIPLEY_API_KEY` 配好
2. `RIPLEY_SHOP_ID` 临时填：
   - `pending_support_confirmation`
3. 跑最小只读 probe
4. 一旦 portal 响应或 support 邮件确认真实 shop id，再立即回填

也就是说，当前最不能错的是 `RIPLEY_API_KEY`；`RIPLEY_SHOP_LABEL` 和 `RIPLEY_OWNER_CONTACT` 不会阻塞第一轮探针。

## 6. 为什么不建议现在就直接写代码

Mirakl seller API 的能力面虽然公开，但 **每个 marketplace 是否开放、开放哪些资源、是否允许 seller 自助拿 key**，都由 marketplace operator 决定。

也就是说：

- 官方文档能证明“Mirakl 支持这些 API”
- 但不能证明“Ripley 已经给这个 seller 开通了这些 API”

所以当前最优先工作不是编码，而是拿到凭据并完成三条只读探针。

## 7. 当前建议落盘位置

后续真实凭据模板建议放：

```text
ripley-ops/workspace/secrets/<shop_key>/credentials.production.env
ripley-ops/workspace/secrets/<shop_key>/credentials.production.env.example
```

店铺状态探针建议放：

```text
ripley-ops/workspace/state/<shop_key>/probes/
```

## 8. 事实与推断边界

### 已有事实

- Ripley 入口域名为 `https://ripley-prod.mirakl.net/`
- Mirakl 官方公开 seller REST API 文档与 seller OpenAPI 下载入口
- 官方下载的 seller OpenAPI 不覆盖全部 product import 写链接口

### 当前推断

- 当前最可能走 seller API key 模式
- API key 是否能在 portal 自助生成，取决于 Ripley 的 marketplace 配置

## 9. 参考资料

- Mirakl Marketplace Platform docs:
  - <https://developer.mirakl.com/content/product/mmp>
- Mirakl Seller REST OpenAPI:
  - <https://developer.mirakl.com/specs/content/product/mmp/rest/seller/openapi3-download.json?download=>
- Mirakl Webhooks docs:
  - <https://developer.mirakl.com/content/product/mmp/webhooks/webhook>
- Ripley seller portal:
  - <https://ripley-prod.mirakl.net/>
