# 渠道图片与紧凑状态展示交付

- 部署日期：2026-10-03；源码 `f93d95a14889dbe51addec2cfba8777c37f0160a`；release `channel-pictures-f93d95a`。
- 美客多只读查询保留图片 ID、HTTPS CDN 地址及各变体图片关联；最多保留每组 100 个有效 ID，截断明确标注。无图片数据时不使用本地图库代替。
- 状态和 SKU 信息紧凑排列；各变体展示自己的缩略图，可打开完整图集。单 SKU 链接展示其链接图片；技术信息折叠，失败后的旧图集标明历史快照。
- 修改范围：Mercado Adapter 的 rules.py、平台 product_channels.js/css、对应定向测试和合成夹具；没有 schema、认证、业务写入或渠道写接口变更。详细清单可查 `git diff 123b10a f93d95a --stat`。

## 验收

- Linux 定向 pytest：product_channels、channel_picture_observations、channel_read_services、v2_observed_fields、v2_adapter，共 **221 passed**，退出码 0。临时数据根和测试假凭证；未复制真实凭证。
- Linux 构建使用系统 Python 3.12；打包的 JS/CSS/Adapter 与源码逐字节一致，CLI 冒烟通过。
- 真实浏览器使用本地合成 Runtime/SQLite 和用户授权的美客多 CDN 地址：不同变体独立图集、顺序、弹窗/Escape/焦点、390px 无横向溢出、Paris 无错配、查询失败历史图集、图片加载失败、单 SKU 两张链接图加载成功。切换故障夹具时重置了静态时间戳快照冲突，没有修改生产记录。
- 部署 update、13 维绑定验收、enable-writes、restart 均退出 0。未受影响的安全/业务子系统复用上一版可追溯验收，未把本轮定向测试当作全量回归。
- 重启后三服务正常，`write_enabled`，状态检查 4 项、0 错误/警告；mingyue/dzk `can_write=true`。线上 2 个商品的 4 个链接查询全部成功，每链接 2 个图片 ID 与 HTTPS 地址；线上 JS/CSS 与源码一致。
- 正式验收包：`/var/lib/commerce-ops-evidence/channel-pictures-f93d95a`；最终核对：`/var/lib/commerce-ops-evidence/channel-pictures-final-check.json`。
- 授权报告哈希：`67ec8735102a0a7387e5db7c123168dd59d2f20acd096fee5088e077b8e27125`。
- 未读取原始 secrets、订单/买家数据、生产日志或媒体文件；生产核对只经既有 Application 查询与状态入口。没有执行渠道 API 写入。

## 限制与协作

美客多未返回图片地址时，界面明确提示缺少地址；不猜测链接。浏览器验收在本地夹具完成，线上通过真实只读查询与静态资源一致性核对。

子代理默认规则已在 `123b10a` 更新为原生 `gpt-6-luna`，本轮两个实施子代理已按新规则完成。尚无足够可比样本，不宣称资源节省比例。本轮 GitHub 未推送；用户原有未跟踪文件未修改。
