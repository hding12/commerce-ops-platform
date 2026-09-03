# state 与落盘规则

## state 规则
- `state` 用于识别一次授权请求与目标店铺。
- 服务只负责校验 `state` 是否存在、是否匹配、是否处于可接受状态。
- 本阶段只做基础校验，不展开复杂状态中心设计。

## 落盘规则
- 按店铺写入授权结果。
- 运行态文件统一放在 `runtime/state/authorizations/`。
- 每个店铺保留一个最新结果文件，必要时可补历史目录。

## 最小落盘字段
- `shop_key`
- `received_at`
- `status`
- `code` 或 `error`
- `state_id`
- `redirect_uri`

## 安全边界
- 不把 `client_secret` 写入浏览器可见内容。
- 不把授权结果写入源码目录。

