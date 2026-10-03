# 商品分类上线验收（2026-10-03）

源码 `09d27a2115dd09f4933f9d55d325a065ee1d81d3`，Linux release `catalog-taxonomy-09d27a2-r2`，SQLite schema 20。分类为独立运营元数据；原商品卡片保留，未知品类进入待分类，不阻塞入库或发布。

## 结果

- 43 个类目节点、7 个一级类目；经用户审核的 87 件商品通过正常 Application HTTP 一次原子批量归类。商品 Revision、SKU 数量、主图引用前后不变。
- 一级数量：家居纺织21、内衣袜类16、服装13、清洁2、帽饰19、箱包出行15、电子1。
- mingyue/dzk 接口实测均可写、不可管理类目、可见87件商品。Web、Worker、受管 Caddy 均 active。
- 正式验收 bundle 通过13项后启用写入并重启；07:52 UTC 最终 system status 为 write_enabled，schema20/20，4项检查零错误零警告。该 CLI 未配置 Caddy users 文件，账号权限结论来自独立 HTTP 核验。

## 验证与证据

- Linux 系统 Python3.12 定向测试251通过、2个弃用警告，退出0；命令与结果在服务器 `/tmp/catalog-taxonomy-d33c19a-evidence/tests.json`。
- 合成数据库19→20迁移：43张旧业务表及旧迁移校验和不变，integrity/外键通过，备份可恢复19。
- 真实 CUA 浏览器配合合成 Runtime/SQLite 覆盖多级筛选、搜索、图片、单/批量编辑、刷新持久化、并发冲突、回执丢失恢复、管理员树编辑、权限、接口失败及390px布局。
- 入库旧合成整页 fixture 存在 proposal definition 注册错误；只读分类建议使用实际 JS/API 与延迟渲染组件单独验证。线上浏览器连接超时，线上最终验收采用 HTTP 与服务检查，不宣称完成线上浏览器全流程。
- 本地浏览器/迁移/审查证据：`/private/tmp/catalog-taxonomy-deploy/evidence/`。
- 正式只读验收 bundle：`/var/lib/commerce-ops-evidence/catalog-taxonomy-09d27a2`；报告 SHA256 `0534d3c051475fefd637163981f561c75d79ad50d4193da6d9bc5aa49f0c946e`。启用后未改 bundle。
- 归类及权限最终检查：`/var/lib/commerce-ops-evidence/catalog-taxonomy-09d27a2-final-check.json`。
- schema19备份：`/var/backups/commerce-ops-catalog-09d27a2-schema19.sqlite3`，权限0600，已验证完整性并保留。

## 构建问题与边界

初版产物遇到用户目录 Python 对服务用户不可执行，以及 uv 缓存复用旧本地 wheel。使用 only-system、UV_NO_CACHE=1 重建，15个变更打包文件逐一匹配源码后，以新 release ID 部署并重新验收。操作规程已补充到部署 README；不声称构建器已自动修复。

清理本轮三个过期 release 副本，保留正确产物和备份。清理后磁盘可用3.1G、使用90%，未做无关清理。

代码隔离实施后由 Codex 审查合入；测试使用合成数据。生产商品元数据读取和归类在用户授权范围内；未读取真实凭证内容、未复制真实媒体、未执行渠道 API 写入。正式商品映射及请求保留私有运行目录，未提交 Git。未推送 GitHub。

## 导航折叠补充（同日）

源码 `6580c644a3e30251270c9ae57f47e72fa09057cf`，release `catalog-nav-6580c64`。仅修改 `catalog_classification.js` 与 `catalog.css`：默认一级，点击类目筛选并展开下一级，独立箭头/键盘收起，刷新选中子类时展开其路径。无业务数据写入或合同变更。

本机与 Linux 各33项相关测试通过（2个原有弃用警告）；本机首次采集因旧安装 core 失败，显式源码路径后通过；Linux 首次因 PATH 缺 Node 跳过3项，补齐现有 Node 路径后全部通过。真实 CUA 浏览器验证默认一级、两级展开、三级筛选、独立收起不改筛选、键盘、刷新路径和搜索保留折叠。线上浏览器连接超时；线上 HTTP 验证 JS/CSS 字节与源码一致、87件分类保持、mingyue/dzk 可写。部署与重启退出0，最终 write_enabled、4项状态检查零错误零警告。

复用未变更领域/安全/迁移证据并绑定当前版本：`/var/lib/commerce-ops-evidence/catalog-taxonomy-6580c64`，报告 SHA256 `0add4a402be866e2bacd67337234757dc0e95cd2688c764bd53f6a5e8ef11e8c`。最终检查 `/var/lib/commerce-ops-evidence/catalog-nav-6580c64-final-check.json`；本轮原始测试与浏览器记录 `/tmp/catalog-nav-evidence/`。未读取凭证内容，未修改商品、库存或渠道数据。
