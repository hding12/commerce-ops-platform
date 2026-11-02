# S01 React 商品与渠道发布浏览器场景

此 fixture 提供合成的 `calzas-rojas` 商品、正式 `create_app` API、现有渠道
Application/SQLite/fake Adapter 与 React 静态构建目录。渠道 API 不连接真实平台；
演示账号与凭证均为无效合成值。HTTP 服务只绑定 `127.0.0.1` 或 `::1`，数据和
secrets 根由 fixture 自建临时目录提供。

启动命令（从仓库根执行；将构建目录替换为主代理提供的 React 暂存构建目录）：

```sh
FIXTURE_TMP=$(mktemp -d)
export COMMERCE_OPS_DATA_ROOT="$FIXTURE_TMP/data"
export COMMERCE_OPS_SECRETS_ROOT="$FIXTURE_TMP/secrets"
export UV_CACHE_DIR="$FIXTURE_TMP/uv-cache"
uv run --project commerce-ops python commerce-ops/tests/support/react_acceptance_fixture.py \
  --static-dir /private/tmp/react-s01-acceptance/static/frontend --port 8892 --actor peter
```

P01 从 `/preview/react/products/calzas-rojas` 查看商品详情；P02 打开渠道计划新建页，选定
Mercado Libre 账号和该商品；P03 进入页面打印的计划地址继续真实页面流程。
发布向导直达地址为：

`http://127.0.0.1:8892/preview/react/channel/plans/new?channel_account_key=ml-account-01&product_key=calzas-rojas`

演示账号 `peter` 是 fixture 内 Publisher。可用的另一个 Mercado Libre 合成账号为
`ml-account-02`。商品 `calzas-rojas` Revision `rev-rojas` 包含以下活动 SKU：

| 合成 SKU | 颜色 | 尺码 |
| --- | --- | --- |
| `CAL-0001-STD` | rojo | S |
| `CAL-0001-ROJ` | rojo | M |
| `CAL-0001-RECOVERY` | azul | S |
| `ZZZ-CAL-0001-RECOVERY-QUEUED` | azul | M |

商品正式描述为 `Calzas deportivas de compresión para entrenamiento. Tejido elástico de poliéster con cintura alta.`
每个 SKU 有合成平铺测量（厘米）；本地图片可通过
`/fixture-assets/calzas-rojas.png` 独立读取；图片尚未挂入 Gallery 投影，页面不保证显示。
包装 API 返回空 `items`，表示默认单件销售，没有额外销售包装。测试覆盖商品目录、
详情身份、测量读取、包装读取、媒体工作区、渠道账号列表、图片响应和 React shell/静态资源。
它验证 fixture 的 API 合同与
数据装配，不替代真实浏览器验收，也不代表任何发布 P 项通过。

关闭服务后临时数据目录可删除。不得将该 fixture 接到正式数据根或真实凭证。
