# Paris PDP 探针 WAF 阻断分析

日期：2026-07-02

## 结论

运营当前拿不到 Paris 前台商品链接，**主因不是商品没有前台 PDP，也不是探针路径本身失效，而是当前运行环境在到达 PDP 路由前就被 CloudFront / AWS WAF CAPTCHA 挡住了**。

这次实测说明：

- `https://www.paris.cl/` 首页也被挡
- `https://www.paris.cl/robots.txt` 也被挡
- `https://www.paris.cl/test-{parentSku}.html` 同样被挡

所以这不是“只有 test 探针被封”，而是**当前这条网络出口对整个 paris.cl 前台都处于 bot/captcha 拦截状态**。

## 2026-07-02 现场证据

### 1. 当前响应不是正常 302/404，而是 WAF CAPTCHA

实测返回特征：

- `HTTP/2 405`
- `server: CloudFront`
- `x-amzn-waf-action: captcha`
- body 标题：`Human Verification`
- body 中加载：
  - `challenge.js`
  - `token.awswaf.com`

这意味着请求在 CloudFront / AWS WAF 层就被 challenge，**还没进入真正的 PDP 解析逻辑**。

补充说明：

- 运营历史记录里也出现过 `403`
- 当前 `2026-07-02` 这次实测是 `405`
- 两者在这里都不应被解释成“商品前台不存在”，因为关键判据是同一层的 `x-amzn-waf-action: captcha` 和 challenge 页面，而不是状态码本身

### 2. 这不是 probe 路径独有问题

同一环境下：

| URL | 当前结果 |
|-----|----------|
| `https://www.paris.cl/` | WAF CAPTCHA |
| `https://www.paris.cl/robots.txt` | WAF CAPTCHA |
| `https://www.paris.cl/test-MKWIREPFEV.html` | WAF CAPTCHA |
| `https://www.paris.cl/test-MK12PC8DBO.html` | WAF CAPTCHA |

因此根因是：
- **环境/IP/指纹被前台站点视为自动化流量**
- 不是单独某个商品、某个 parent SKU、某条 test 路径的问题

## 2026-07-03 补充验证

2026-07-03 又补做了一轮更强对照，不再只看 Codex 内置浏览器或脚本，而是直接驱动本机真实 Chrome：

| URL | 本机 Chrome 结果 |
|-----|------------------|
| `https://www.paris.cl/` | `403 ERROR: The request could not be satisfied` |
| `https://www.paris.cl/calza-termica-mujer-con-almohadillas-rodillas-y-caderas-MKULL6DJH7.html` | `403 ERROR: The request could not be satisfied` |

这说明：

- **当前问题不是 Codex 内置浏览器特有问题**
- **也不是某条商品 PDP URL 单独失效**
- 而是这台机器当前网络出口访问 `www.paris.cl` 前台时，被 CloudFront 整站拦截

## 为什么“有订单”也照样查不到

订单接口和前台 PDP 是两条完全不同的链路：

- 订单接口：
  - 走 Paris 开发者 API / seller 认证链路
  - 已知当前凭据可正常读取
- 前台 PDP：
  - 走 `www.paris.cl` 消费者前台
  - 受 CloudFront / AWS WAF 保护

所以：

> “商品已有订单” 只能证明商品曾经在前台可售，不能证明当前这台机器能直接抓到前台 URL。

## 历史“成功经验”为什么会让运营误判

### 1. `workspace/state` 里没有稳定成功样本落盘，但会话原始日志里有历史命中

当前仓库内：
- 没有搜到 `found: true` 的 storefront 结果文件
- [pdp-links/latest.json](/Users/huangweiding/Documents/CodexProject/mercado-ops/paris-ops/workspace/state/mingzhao/pdp-links/latest.json) 里是空结果
- [storefront.json](/Users/huangweiding/Documents/CodexProject/mercado-ops/paris-ops/workspace/state/mingzhao/recreates-public-v2/chal-acrilico-blanco-negro-60x180-001/storefront.json) 里是 `404`

但回溯 `2026-06-09` 的原始会话日志后，已经确认历史上确实测通过：

- `MKULL6DJH7` →
  `https://www.paris.cl/calza-termica-mujer-con-almohadillas-rodillas-y-caderas-MKULL6DJH7.html`
- `MK12PC8DBO` →
  `https://www.paris.cl/poncho-nacional-hombre-acrilico-imitacion-cashmere-MK12PC8DBO.html`

对应证据见：

- [会话日志 2367 行](/Users/huangweiding/.codex/sessions/2026/06/09/rollout-2026-06-09T10-41-03-019eaa41-3f82-7c72-b1a8-de8b567dd995.jsonl:2367)
- [会话日志 2373 行](/Users/huangweiding/.codex/sessions/2026/06/09/rollout-2026-06-09T10-41-03-019eaa41-3f82-7c72-b1a8-de8b567dd995.jsonl:2373)

所以更准确的说法是：

- **状态目录里没有保留下来**
- **但历史会话里保留了真实成功证据**

### 2. 文档里的“真实验证通过”缺少配套持久化产物

[2026-06-09-Paris-接口清单与脚本映射.md](/Users/huangweiding/Documents/CodexProject/mercado-ops/paris-ops/design/02-接口编排/2026-06-09-Paris-接口清单与脚本映射.md) 把 storefront probe 记成了“真实验证通过”，但没有配套保存成功 URL 结果文件。

现在回溯后可知，这并不只是“猜测”：

- 当时确实在未被 WAF 拦截的环境里拿到过真实 URL
- 只是成功结果没有稳定沉淀进 `workspace/state`
- 后续才导致运营只记得“测通过”，但拿不到现成证据文件

不能等同于：
- 今天这台机器
- 今天这个 IP / 指纹
- 今天这条脚本链路

### 3. 旧脚本的成功判据本身也不稳

旧脚本 [paris_resolve_storefront_url.py](/Users/huangweiding/Documents/CodexProject/mercado-ops/paris-ops/workspace/tmp/paris_resolve_storefront_url.py) 之前是按：

- `HTTP 200`
- `parentSku in final_url`

来判定成功。

这条规则不够稳，因为真实 PDP 若跳到 slug URL，最终 URL **未必还带 parentSku**。

## 根因归纳

当前运营“找不到前台销售链接”，实际是三层问题叠加：

1. **环境层**
   - 当前出口流量被 `www.paris.cl` 的 CloudFront / AWS WAF 认定为需要 CAPTCHA
2. **链路层**
   - `test-{parentSku}.html` 是前台消费者路由，不是卖家 API
   - 它天然会受前台站点防爬策略影响
3. **工具层**
   - 旧脚本没有把 WAF CAPTCHA 明确识别出来
   - 旧脚本的“成功”判据也偏弱

## 现在应该怎么理解这个问题

更准确的说法不是：

> “PDP 探针坏了”

而是：

> “当前服务器 / 无头环境无法通过 Paris 前台的 WAF CAPTCHA，因此不能把 PDP 反查当成一个稳定的服务端接口使用。”

## 当前建议

### 对运营

如果要拿真实前台链接，当前更现实的路径是：

1. 用**真实浏览器**访问 `https://www.paris.cl/test-{parentSku}.html`
2. 在能通过 WAF challenge 的网络环境里拿到最终跳转 URL
3. 再把最终 URL 记录回运营表

更具体地说：
- 优先用有人类浏览历史的正常浏览器
- 优先用非机房、非自动化出口的网络
- 不要指望 `curl / urllib / 无代理 Browserbase` 直接拿到结果

### 对技术侧

不要再把这个探针当“API 能力”描述。

应该把它定义为：
- **前台探针技巧**
- 成功前提依赖：
  - 浏览器执行 JS
  - 通过 AWS WAF challenge
  - 当前 IP / 指纹未被高风险标记
