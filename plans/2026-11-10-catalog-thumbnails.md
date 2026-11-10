# 商品库图片与首屏优化

用户批准列表低清缩略图与有界内存缓存；不修改或覆盖原图，不把正式媒体复制为测试资料。本轮已部署，发布验收见 `plans/evidence/2026-11-10-catalog-thumbnails-release.md`。

- 商品库封面使用方形固定容器、绝对定位contain，纵横图片完整显示。首张优先加载、其余lazy、异步解码；卡片预留空间。商品目录不等待分类/发布摘要；辅助失败和分类未知不显示假空结果，旧刷新响应不能覆盖新结果。
- 列表请求既有gallery URL的 `rendition=thumbnail`；无参数原图读取不变。固定最长边480px、WebP quality70/method4，不放大小图，处理EXIF方向并保留透明度。参数集中在 `commerce-ops/src/commerce_ops/infrastructure/media/thumbnail.py`，不开放任意尺寸转换。
- 每次经Application READ、商品存在和素材归属检查，再读取源bytes并核验SHA；转换器的进程内LRU只缓存衍生bytes，最多256项/16MiB，任一上限触发淘汰；转换串行，同源并发只编码一次。重启清空，不写磁盘/SQLite，无新清理任务。缓存命中仍读取和校验源图，首版优先减少传输及重复编码，不宣称消除了原图服务器IO。
- thumbnail返回WebP及衍生bytes ETag，`Cache-Control: private, no-store`；不新增浏览器持久缓存或304授权短路。原有身份、归属、原图和渠道发布合同不变。未配置转换器/坏图明确失败，不自动回退下载原图。
- 依据：2026-11-10查阅Pillow官方WebP文档 https://pillow.readthedocs.io/en/stable/handbook/image-file-formats.html#webp ，quality/method参数。图像安全沿用现有像素预算；新增源bytes上限、verify后重开load、动画/损坏拒绝与稳定错误。

## 验证

- 后端gallery/thumbnail/API/service/composition定向129项通过（exit0），日志 `/private/tmp/catalog-thumbnail-tests/pytest.log`。覆盖授权/归属在cache前、权限撤销、输出身份、原URL兼容、双限淘汰、LRU、并发、透明度、EXIF、小图、超预算/损坏拒绝。
- 前端定向24项、typecheck、build/stage均通过；独立工作树前后端写集无重叠，集成无冲突，未变依赖。未跑无关平台全量；上线须另行发布门禁。
- 真实Chromium：辅助接口延迟5秒，目录约0.48秒可见（仅合成环境）；纵向测试图上下边界完整、容器不溢出，390px与刷新正常，缩略图URL保留重试参数。证据 `/private/tmp/catalog-image-speed-tests/`。
- 真实Application+renderer+HTTP路由：合成JPEG 1600×1200/42350字节变为WebP 480×360/752字节，原图前后bytes/hash相同；浏览器截图 `/private/tmp/catalog-thumbnail-tests/comparison.png`。该图图案简单，压缩结果不代表真实商品平均值，也未测生产网络提速。
- 所有fixture仅临时合成媒体/内存repository及无效测试身份，未读取正式数据或凭证正文。未部署、未执行渠道写入。
