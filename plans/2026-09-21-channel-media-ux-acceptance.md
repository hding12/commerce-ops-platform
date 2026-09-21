# 渠道规格与图片编辑交付记录

日期：2026-09-21。执行：Codex 主审与前端交互实现，Luna 分别实施渠道 UI、字段规则与图片编辑。基线：82c41e8；集成前序提交截至 f153b22。

## 实现边界

- 类目属性区区分必填、条件必填和可选，尊重官方自定义值能力；MLC158467 明确要求商品尺码表与每 SKU 行 ID。启用尺码表不直接推断所有品类必填。
- 查询已有尺码表及真实行，支持逐 SKU 选择、唯一尺码匹配空行；不会创建尺码表或猜测行 ID。
- 同色多尺码、按颜色组勾选、批量填价、错误定位与输入保留。新增内部 SKU 仍在商品款式与变体入口操作。
- 主图一键进入可编辑草稿，保留就绪历史；同一浏览器会话恢复既有编辑草稿，刷新失败后重试避免重复克隆。
- 详情图切换器使用最新就绪版本的变体缩略图，缺失显示占位；可直接复用素材库图片。
- legacy variation 的尺码行写入 variation.attributes；user_product 保持 item.attributes。

## 验证

全部自动测试显式使用临时数据与凭证目录，浏览器只操作合成 fixture，无生产渠道写入。

- Mercado adapter/contracts：130 passed；新增非法 category/grid 路径及相邻用例：6 passed。
- 平台 contracts/API/read services：224 passed；adapter bridge/Web composition：85 passed。
- 集成前端、可选属性、payload、图片 fixture 定向组合：205 passed。
- Mercado payload composer：42 passed。
- 最后交互微调后，channel frontend contracts、optional attributes frontend、media frontend contracts：106 passed；JS 语法与 git diff --check 通过。
- 实际 Chrome：同色 M/L 分别对应真实行，支持自定义品牌和颜色，批量售价保存后重新打开草稿；取消全部 SKU 后切换主图保持取消。
- 实际 Chrome：主图克隆、刷新后复用、绑定并保存就绪；注入克隆成功后读取 503，重试继续同一草稿；详情图按变体复用素材并刷新持久化。浏览器无未捕获页面异常。

## 发布状态

本记录仅证明本地隔离实现和合成环境验收，不代表远端构建、线上部署或生产写入门禁已完成；不作为生产 enable-writes 的全阶段门禁凭证。
