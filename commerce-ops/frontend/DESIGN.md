---
version: alpha
colors:
  background: "#f4f3ee"
  surface: "#ffffff"
  text: "#1f2430"
  muted: "#6b6f76"
  primary: "#0f766e"
  border: "#e3e0d6"
typography:
  body:
    fontFamily: '"Noto Sans SC", "Source Han Sans SC", "PingFang SC", "Microsoft YaHei", Arial, sans-serif'
  utility:
    fontFamily: 'ui-monospace, monospace'
rounded:
  DEFAULT: "8px"
spacing:
  small: "8px"
  medium: "16px"
  large: "24px"
---
# 商品运营工作台

## Overview
面向维护服装商品的中文运营人员。页面像能直接整理货品的工作台：先看到图片、颜色尺码和待处理对象，再选择操作。避免把内部领域模型和技术状态当成操作前提。延续现有中文字体与青绿主题，不新增字体、插画或装饰性仪表盘。

## Colors
唯一运行时色彩来源是 `src/shared/styles/theme.css`：background→--bg，surface→--surface，text→--ink，muted→--muted，primary→--primary，border→--border。警告与错误仍使用该文件的语义变量；不将未开始配置显示为错误。

## Typography
正文与标题共用现有中文字体，层级用字号和字重表达。技术编号使用 utility 字体，放在可展开详情。正式商品名称与属性值保留西班牙语。

## Layout
商品身份持续存在；六个任务入口为概况、颜色尺码、图片、销售方式、库存、店铺。图片四个子入口只在图片任务中展示。页面自然滚动，移动导航横向滚动并让当前项可见。图片完整 contain，不裁剪；具体规格与其操作相邻。

## Elevation & Depth
商品工作区使用平面分隔、单层容器；静态卡片无投影。弹窗沿用项目遮罩与焦点管理。

## Shapes
普通容器8px，控件沿用现有4–8px半径；状态不依赖颜色单独表达。

## Components
复用原生 button/link/select/details；选择框接受平台弹出层几何，不能只为统一外观引入新组件库。共享工作区负责标题、导航、控件密度；表单和业务校验仍归各模块。行为约束见 UX-CONTRACT.md。

## Do's and Don'ts
avoid unnecessary secondary labels and descriptions. let the layout do the explaining

仅在操作后果、未知状态、权限或恢复需要时解释。危险操作收进对象详情，最终确认仍清楚。用图片与尺码组成呈现销售方式；主图定稿不称渠道发布。
