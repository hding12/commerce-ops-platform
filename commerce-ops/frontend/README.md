# React 前端基础

此目录是 Commerce Ops Platform 的独立 React + TypeScript + Vite 前端源码。页面只提供工程预览，不替换旧页面，也不连接业务 API。生产构建静态资源 base 为 `/static/frontend/`，构建产物仍写入 `dist/`，manifest 位于 `dist/.vite/manifest.json`。FastAPI 预览壳通过 `app-base`、`app-build`、`app-actor`、`app-role` 和 `csrf-token` meta 注入页面上下文。

## 本地开发

环境基线：Node.js 24.14.1、npm 11.11.0。开发服务器固定监听 `127.0.0.1`，端口冲突时直接退出。项目依赖版本固定到精确版本并由 `package-lock.json` 锁定。

```sh
npm ci --cache /private/tmp/react-foundation/npm-cache
npm run dev
```

页面明确标注“开发预览”，显示当前页面来源、构建标识、业务 API 接入状态，以及服务端身份 meta 值。空身份是独立 Vite 预览的真实状态，不代表已登录运营账号。信息页 `/info` 用于验证导航、深链和刷新。

## 暂存构建

完成构建后可将静态产物暂存到一个已创建的临时目录。脚本只复制 `manifest.json` 与 `assets/`，保留目标中的其他文件，不改写源码静态目录或正式运行态：

```sh
mkdir -p /private/tmp/react-frontend-stage
npm run stage-build -- /private/tmp/react-frontend-stage
```

目标必须是系统临时目录下独立的普通目录；不能使用临时根目录、系统根目录、源码目录或符号链接。

## 请求与缓存边界

`src/shared/api/client.ts` 仅接受当前站点下 `/api/` 路径，使用浏览器同源凭证。写请求从服务端页面的 `meta[name="csrf-token"]` 读取令牌并放入 `X-CSRF-Token`；客户端不生成身份头、不刷新令牌、不重放请求。调用方可以显式传入幂等键，客户端不会自行生成或重用写入。

错误响应遵循 Web 的 `{error:{code,message,details}}` 合同，只暴露稳定 `code`、`details.reason`、`details.field`、状态码和格式合法的请求 ID。服务器动态 `message` 不展示。响应结构可通过 Zod schema 校验；未使用 schema 的调用保留 JSON 响应，非 JSON 成功响应会明确报错。跟随跳转到其他源的响应会被拒绝处理。

TanStack Query 的查询键须使用 `src/shared/query/queryKeys.ts`，将 actor、账号及适用的渠道、商品版本、类目、包装、SKU 集合和主图版本纳入键。SKU 集合会排序，因此同一资源集合不因显示次序分裂缓存。切换账号/上下文后，旧请求最多写入旧 key，不能命中新上下文的缓存。

React Hook Form 暂不加入依赖：当前没有实际编辑表单，等首个真实表单进入迁移时再一起引入 RHF 与相应校验器，避免基础壳携带未消费框架。

## 检查与构建

```sh
npm run typecheck
npm run lint
npm test
npm run build
```

测试只运行前端单元/组件用例，不启动后端、不读取运行数据。若在统一项目验收任务中执行命令，仍显式提供任务临时 `COMMERCE_OPS_DATA_ROOT` 和 `COMMERCE_OPS_SECRETS_ROOT`。需要验收真实业务路由时，应先完成后端静态资源集成与合成 Application 环境，再按交互验收手册使用真实浏览器。
