# 广告指标及完整导出验收

部署源码：`ab2d3bf203b250067f1451cbee3106eba00179c2`。

- 默认查询智利时区最近 14 个完整自然日，截止昨日；Campaign 按创建时间倒序，未知时间置后。
- health 展示 API 返回的 impression_share、top_impression_share、lost_impression_share_by_budget、lost_impression_share_by_ad_rank、acos_benchmark，不计算评分，不猜测单位。
- Campaign 下展示商品及区间指标；JSON 按附件 schema 2 输出广告主、Campaign、广告组、商品状态，以及 Campaign/广告组/商品逐日指标。保留 CSV。
- 原始响应正文不导出，raw_responses 为空并明确标记；请求审计经过白名单投影，不包含凭证、请求头或原始错误。
- 导出仅 GET，逐请求及下载前复核授权，支持进度和取消；并发 2、请求 10000、时长 30 分钟、单响应 8MiB、累计 64MiB 上限。

## 验证

Linux 基线 `2174731`：257 项定向测试通过；最终补丁 `ab2d3bf`：15 项导出测试通过。发布产物 10 个变更源码文件与提交逐一比对一致，服务账号可执行。新增反例覆盖广告组 current_advertiser_id 为 0、明确归属当前账号的合法响应；缺少归属或其他账号仍拒绝。

真实浏览器使用临时合成数据验证日期、排序、health 零值/缺失、商品展开、JSON 下载/进度/取消、切换账号和刷新。生产只读 API 验证：列表和详情 fresh，无 warnings；完整单日导出 SUCCESS，233 次请求，7 类 observation 均存在。不将单日生产抽验声称为生产 14 日完整导出验收。

无数据库升级、无广告写操作、无机器权限扩展。测试使用显式临时数据/凭证根；真实 API 验证使用已授权账号及现有凭证注入，不输出秘密或商品明细。部署通过既有维护、发布、验收、恢复写入流程。
