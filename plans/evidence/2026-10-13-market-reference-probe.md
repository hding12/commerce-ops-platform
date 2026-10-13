# 市场参考只读探测

用户批准验证官方 API 与公开搜索可用性，明确停止登录浏览器采集。完整原始描述发送模型的授权仍未确认，本任务不调用模型。

## 实现与验收

代码 `abcd2cb`，4 个新增文件。Admin 系统操作员 CLI → Application → 固定官方 GET Adapter；无机器 scope 扩权、无通用 URL 透传、无重试、拒绝重定向、响应限长、输出白名单。仅复用凭证解析器，不输出凭证。隔离合成定向测试 21 passed；主代理审查代码、权限、路径、字段过滤与测试。无 Web 改动。

## 2026-10-13 实测

通过管理员 CLI 在服务器临时源码中运行，未替换线上 release、未重启服务、未修改正式商品/库存/渠道。

- `/categories/MLC429215` HTTP 200：Deportes y Fitness → Tenis, Pádel y Squash → Indumentaria → Conjuntos。
- `/categories/MLC48455` HTTP 200：Deportes y Fitness → Ski y Snowboard → Indumentaria → Conjuntos。
- `/categories/MLC28130` HTTP 200：Bebés → Vestuario para Bebés → Conjuntos。
- `/categories/MLC432303` HTTP 200：Deportes y Fitness → Fútbol → Indumentaria → Conjuntos。
- `/highlights/MLC/category/MLC429215` HTTP 403，当前授权调用被拒绝；不推断所有类目/所有应用均不可用，不重试绕过。
- 一个公开搜索得到的第三方 Listing 详情 HTTP 403。
- 一个公开目录商品详情 HTTP 200：能取得名称及图片；安全投影未提供价格或 buy_box_winner、permalink，不能组成完整报价卡。

撤回此前仅根据 MLC429215 支持 Niñas 而给出的通用女童套装候选建议；完整路径证明它属于专项运动，未修改用户发布草稿。

结论：完整路径链路可行；热销卡片五项齐全尚未打通。榜单权限拒绝不能解释为没有销量；相关搜索结果不能当销量排名。目录身份与 Listing 报价需分别标注，不混用。后续优先补类目路径和规则对比；市场参考允许字段缺失并标来源/时间，官方热销能力需权限支持后启用。暂不开放普通用户接口或新增抓取途径。

官方依据：https://developers.mercadolibre.com.ar/en_us/messaging-after-sale/best-sellers-in-mercado-libre 、https://developers.mercadolibre.com.ar/en_us/products-authentication-authorization/categories-and-attributes 。文档合同与当前应用实测权限分别记录。

## 无凭证收窄（用户后续决定）

`3bf43ed` 移除 item/highlights 入口和 token/users/me 链路，category/product 仅允许固定公共 GET、Accept 头，不允许 Authorization/Cookie，401/403 不重试、不以凭证回退；Admin CLI 和本地账号约束保留。22 项合成测试通过，主代理审查固定路径、脱敏与无重试约束。

本机经同一 Application 服务、合成本地账号上下文的真实公共请求（未读取正式账号/凭证）：MLC28130 类目 HTTP 200，完整路径可用；此前目录样本 MLC51912155 HTTP 401，停止读取。旧记录中目录 HTTP 200 是有凭证条件下结果，不能用于宣称无凭证可用。当前可确认公共类目信息可读，未打通完整竞品卡片；不显示虚构价格或销量。
