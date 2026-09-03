# Ripley Ops 协作说明

## 工作区定位
- 当前目录是 Ripley Marketplace 渠道项目目录，目标平台基线为 Mirakl seller-side API。
- 稳定设计文档位于 `design/`，未来正式工具源码位于 `tool-src/`，运行态数据位于 `workspace/`。
- 当前目录不是 Git 仓库。

## 目录规则
- `design/` 只放中文方案、探索记录、接口结论，不放可执行源码。
- `tool-src/` 只放正式 CLI 工具源码和测试。
- `workspace/` 只放运行态文件，例如凭据模板、接口原始响应、导入结果、导出报表、临时实验文件。
- `workspace/secrets/` 只放本地凭据文件或模板，不把真实密钥写入文档。
- `workspace/state/` 只放稳定状态、探针结果、导入回执、错误报表和复盘证据。
- `workspace/tmp/` 只放一次性探索脚本，不放长期稳定工具。

## 工作方式
- 任何新增 Ripley / Mirakl 工作，先补 `design/`，再进入 `tool-src/`。
- 当前阶段先按 seller-side 集成设计，不提前假设 operator webhook 或内部管理权限。
- 所有写操作都必须配套写后验证与证据落盘，不能只看 HTTP 状态码。
- 通用商品主数据仍由同级 `../product-core/` 负责，`ripley-ops/` 只消费稳定渠道输入。

## 当前基线
- 渠道入口：`https://ripley-prod.mirakl.net/`
- 官方文档基线：Mirakl Marketplace Platform seller docs
- 凭据获取优先级：
  1. 先检查 seller portal 是否开放 API key 自助入口
  2. 若未开放，则通过 Ripley marketplace support / AM 申请 seller API 凭据

## 当前默认原则
1. 先 probe，再写入
2. 先落证据，再下结论
3. 先固化目录边界，再开始实现
