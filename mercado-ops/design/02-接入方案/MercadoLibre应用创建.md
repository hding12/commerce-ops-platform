# Mercado Libre 应用创建

## 目的
为内部运营工具申请 Mercado Libre 应用身份，作为后续授权、接口调用和通知订阅的基础。

## 当前规划
- 应用用途：内部自用，仅访问和管理公司自己的卖家账号数据。
- 应用形态：服务端应用。
- 接入站点：先按目标运营站点配置，后续保留扩展其他站点的空间。

## 需要准备的信息
- 应用名称。
- 应用简介。
- 公司或团队联系信息。
- 固定的 `redirect_uri`。
- 通知回调地址。
- 目标卖家所属站点与主账号信息。

## 当前约定
- 回调地址使用 HTTPS。
- 回调地址在应用配置中固定管理，不在工具运行时临时拼接。
- 本阶段只记录创建应用所需信息，不展开部署方案。

## 当前决定
- OAuth Flow 以 `Authorization Code` 为主流程。
- `Refresh Token` 需要启用，用于离线续期。
- `Client Credentials` 当前不启用。
- 回调地址改为公网 HTTPS 固定地址。
- 当前不再使用 `127.0.0.1` 作为 OAuth 回调目标。
- 当前建议回调路径模式为 `https://<public-domain>/callbacks/meli/<store_key>`。

## OAuth Flow 勾选建议

### `Authorization Code`
- 需要勾选。
- 这是卖家登录授权并为应用签发首个 `access_token` 的入口。
- 当前内部运营工具访问商品、库存、订单、销售数据，都属于“代表卖家访问其私有资源”的场景，必须依赖该流程。

### `Refresh Token`
- 需要勾选。
- 一期工具不是一次性脚本，而是要持续调用 API，因此需要在 `access_token` 过期后续签。
- 官方文档当前明确说明，`grant_type` 允许值为 `authorization_code` 和 `refresh_token`，并且启用 `offline_access` 后，授权成功会返回 `refresh_token`，后续刷新时还会轮换出新的 `refresh_token`。

### `Client Credentials`
- 当前不建议勾选。
- 该流程适用于“应用自身”取 token，而不是“代表某个卖家账号”访问私有资源。
- 我们当前目标是访问公司卖家账号下的商品、库存、订单和销售数据，这些能力本质上都依赖用户授权，不适合把 `Client Credentials` 当主流程。
- 官方当前认证文档的错误码说明中，`unsupported_grant_type` 允许值只有 `authorization_code` 和 `refresh_token`。基于这点，至少在当前阶段，不应把 `Client Credentials` 当成一期主接入路径。

## App 申请流程

### 1. 登录并进入应用管理
- 使用未来长期持有该应用的主账号登录 DevCenter。
- 不要使用临时个人账号或协作者账号创建应用，避免后续转移与授权问题。
- 官方权限文档明确建议，创建应用前应确认当前账号就是未来方案所有者，最好归属法人主体或正式团队账号。

### 2. 创建应用基础信息
- 填写应用名称。
- 填写应用简介。
- 选择内部自用、服务端集成方向。
- 记录创建完成后的 `APP_ID` 与 `CLIENT_SECRET`。

### 3. 配置认证与安全
- 在认证配置中填写固定 `redirect_uri`。
- 当前回调地址应改为公网 HTTPS 地址。
- 建议路径格式为 `https://<public-domain>/callbacks/meli/<store_key>`。
- 对当前店铺 `Longsee / longsee-mlc`，建议目标值为 `https://<public-domain>/callbacks/meli/longsee-mlc`。
- `redirect_uri` 必须与后续授权请求和换 token 请求中传入的值完全一致，且不能携带动态参数。
- 如果需要传递上下文信息，例如本次授权来自哪个环境或哪个操作人，统一放到 `state` 参数中，而不是拼到 `redirect_uri` 上。

### 4. 选择 OAuth Flows
- 勾选 `Authorization Code`。
- 勾选 `Refresh Token`。
- 不勾选 `Client Credentials`。

### 5. 配置 Functional Permissions
- 至少配置与一期范围对应的权限组。
- 当前建议优先开启：
- 商品发布与同步相关权限。
- 销售与发货相关权限。
- 业务指标相关权限。
- 如果后续需要站内消息、售后、退货，再补通信相关权限。

### 6. 配置通知
- 如果控制台要求填写通知地址，可先填预留 HTTPS 地址。
- 当前阶段通知的定位仅是“变更信号”，不在申请阶段深挖消费架构。
- 一期优先保证授权和 API 调用打通；通知可在 token 与基础 API 验证完成后再做第二轮配置核查。

### 7. 保存后立即核对
- `APP_ID` 是否已生成并可见。
- `CLIENT_SECRET` 是否已生成并妥善保存。
- `redirect_uri` 是否与计划值完全一致。
- OAuth Flow 是否为 `Authorization Code + Refresh Token`。
- 功能权限是否覆盖一期商品、库存、订单、销售数据。

## 店铺如何授权 App

### 适用场景
- 新店铺首次接入
- 旧 token 已失效且需要重新授权
- 新增其他国家站点店铺

### 前置条件
- App 已创建完成
- `redirect_uri` 已在 DevCenter 中保存
- 回调服务已上线并可访问
- 已为目标店铺准备单独的 `store_key`
- 已生成本次授权所需的 `state`、`code_challenge`、`code_verifier`

### 标准步骤
1. 在主项目中为目标店铺生成新的授权会话。
2. 在 OAuth 回调服务中为该店铺同步新的 `expected_state`。
3. 在浏览器中打开授权请求。
4. 使用目标店铺的卖家主账号或具备授权权限的管理账号登录。
5. 在授权确认页同意授权。
6. 等待 Mercado Libre 回跳到该店铺的固定 `redirect_uri`。
7. 从回调结果中读取 `code`，继续交换 token。

### 授权请求必须包含
- `response_type=code`
- `client_id=<APP_ID>`
- `redirect_uri=<固定 redirect_uri>`
- `scope=offline_access`
- `state=<本次授权唯一 state>`
- `code_challenge=<PKCE challenge>`
- `code_challenge_method=S256`

### 当前项目的多店铺约定
- 一个店铺对应一个固定 `store_key`
- 一个店铺对应一个固定 `redirect_uri`
- 一个授权会话对应一组新的 `state` / `code_verifier`
- 不要让多个店铺共用同一个 `state`

### 授权完成后的验收
- 回调服务返回成功页面
- `workspace/state/<store_key>/oauth-callback.json` 已写入
- `POST /oauth/token` 能成功返回 `access_token` 和 `refresh_token`
- `GET /users/me` 返回的 `site_id`、`user_id`、`company.brand_name` 与目标店铺一致

## 店铺如何解授权 App

### 适用场景
- 店铺不再使用当前 App
- 准备切换到新 App
- 怀疑 token 泄露，需要中止旧授权关系
- 需要让某个店铺完全重新走一遍授权链路

### 推荐处理顺序
1. 先在本地运行态标记或备份当前店铺 token。
2. 在 Mercado Libre 应用权限管理中移除该店铺对当前 App 的授权关系。
3. 删除或归档本地该店铺已有的 `meli-token.json`、`oauth-callback.json`、授权会话文件。
4. 如后续还要继续接入，再重新生成新的授权会话并重新授权。

### 人工解授权位置
- 优先从 DevCenter / 应用权限管理页进入
- 查看当前 App 已授权的用户或店铺
- 找到目标店铺后移除授权关系

### 解授权后的本地处理
- 不再继续使用旧 `access_token`
- 不再继续使用旧 `refresh_token`
- 将当前店铺状态切回“待重新授权”

### 风险说明
- 一旦解授权，旧 token 可能立即失效，也可能在短时间内变为不可用
- 不要在解授权后继续执行订单、库存、商品写操作
- 如果同一店铺要重新接入，必须重新生成新的 `state` 和新的 PKCE 参数

## 公网回调方案
- OAuth 回调统一改为公网 HTTPS 地址，不再依赖本地浏览器直接回跳到 `127.0.0.1`。
- 建议使用独立稳定路径，例如 `https://<public-domain>/callbacks/meli/<store_key>`。
- 该回调地址的职责只做三件事：
- 校验 `state`。
- 接收授权返回的 `code`。
- 将 `code`、`state`、时间戳和店铺标识写入运行态，供后续人工或工具换取 token。

## 公网回调设计原则
- 一个店铺固定一个静态 `redirect_uri`，不要让多个店铺共用同一路径。
- 回调服务必须返回可读的成功页面，明确提示“授权成功，可返回工具继续下一步”。
- 回调服务不直接在浏览器页面暴露 `client_secret`。
- 回调服务收到 `code` 后，优先服务端落盘，再决定是否立即换 token。
- 当前阶段先采用“接收 code 并落盘”的轻量模型，不要求回调服务在首轮就实现完整自动换 token。

## 公网回调落盘建议
- `workspace/state/<store_key>/oauth-callback.json`
- 保存内容建议包括：
- `store_key`
- `site_id`
- `code`
- `state`
- `received_at`
- `raw_query`

## 当前待确认项
- 具体公网域名。
- 最终 `redirect_uri` 完整值。
- 是否由现有业务域名承载该回调路径，还是单独准备 OAuth 专用子域名。

## 参考
- 创建 Mercado Libre 应用：
  [https://developers.mercadolibre.cl/es_ar/api-docs-es/crea-una-aplicacion-en-mercado-libre-es](https://developers.mercadolibre.cl/es_ar/api-docs-es/crea-una-aplicacion-en-mercado-libre-es)
- 认证与授权：
  [https://developers.mercadolibre.cl/es_ar/como-empezar/autenticacion-y-autorizacion](https://developers.mercadolibre.cl/es_ar/como-empezar/autenticacion-y-autorizacion)
- 功能权限：
  [https://developers.mercadolibre.cl/es_ar/como-empezar/permisos-funcionales](https://developers.mercadolibre.cl/es_ar/como-empezar/permisos-funcionales)
