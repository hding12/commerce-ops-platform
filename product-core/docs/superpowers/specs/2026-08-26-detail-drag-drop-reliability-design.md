# Detail 图片拖拽可靠性设计

状态：最终验收基线，第三轮桌面 Mouse / Touch-Pen Pointer 分流已完成
日期：2026-08-26
适用范围：product-core detail 图片排序与既有自动替换交互

## 1. 目标

1. 桌面鼠标使用 Mouse 唯一路径：mousedown 启动，document mousemove 实时移动，document mouseup 收口。
2. pointerType 为 mouse 的 pointerdown 不改变排序状态，由后续 mousedown 处理桌面手势。
3. Touch 和 Pen 使用 Pointer 路径：pointerdown 启动，document pointermove 实时移动，document pointerup 保存，document pointercancel 回滚。
4. 生产代码禁止所有 pointer capture API：setPointerCapture、releasePointerCapture、hasPointerCapture，以及 lostpointercapture。
5. item 只允许绑定 pointerdown 和 mousedown；move、up、cancel 只能由 document 级监听处理。
6. 图片本体和顶部 .drag-handle 都是有效拖拽来源，替换、删除及可编辑控件不是来源。

## 2. 非目标

1. 不改变 detail reorder API、请求字段、服务端排序语义或产品数据格式。
2. 不改动 hero、size chart、Add Detail、文件替换和删除的业务语义。
3. 不引入第三方依赖，不保留 HTML5 DnD，不恢复 ▲/▼ 移动按钮或键盘 fallback。
4. 不对正式 workspace 商品数据做迁移、重排、补写或运行态初始化。
5. 不把 Pointer 和 Mouse 两条链同时用于同一个已建立手势。

## 3. 页面结构与事件模型

### 3.1 Detail DOM

detail-sortable 是排序容器。
每个 detail item 使用 media-item-wrap 和 data-asset-key。
图片保留 draggable=false，仅用于禁止浏览器原生图片拖动。
.drag-handle 位于图片顶部，用作第二个明确的启动区域。
Add Detail 使用 detail-add-card 和 data-detail-add-card，始终位于所有 detail item 之后。
替换仍使用原有 media-replace-form 和 auto-submit-replace 文件输入。

### 3.2 桌面 Mouse 链

桌面真实序列是 pointerdown(pointerType mouse)、mousedown、pointermove(mouse)、mousemove、pointerup(mouse)、mouseup。
pointerType mouse 的 pointerdown 入口立即返回，不记录 dragged、不改 DOM、不请求 API。
mousedown 在图片或 .drag-handle 上建立 mouse 手势。
document mousemove 负责阈值判断和实时排序。
document mouseup 负责最终坐标计算、同序判断和唯一一次持久化。
Mouse 链不依赖 Pointer 的专有能力；Pointer 事件存在但没有投递 pointerdown 时，Mouse 链仍然可用。

### 3.3 Touch-Pen Pointer 链

Touch 或 Pen 的 pointerdown 在有效来源上建立 pointer 手势并记录 pointerId。
document pointermove 只接受当前 pointerId，达到阈值后实时改动 DOM。
document pointerup 以释放坐标做最后一次计算并保存。
document pointercancel 在未提交时恢复拖动开始顺序。
window blur 对未提交手势走同一恢复流程。
生产代码禁止 pointer capture 和 lostpointercapture，卡片外事件依赖 document 监听完成。

## 4. 状态机

### 4.1 状态与不变量

状态变量包括 dragged、gestureType、gestureId、startX、startY、dragOriginalKeys、active、finishing、submitted。
Idle 状态没有 dragged，所有结束事件直接忽略。
Pressed 状态已经记录来源和原序，但距离小于 5px，不改变 DOM，不阻止默认行为，不请求。
Dragging 状态距离达到或超过 5px，添加 pointer-dragging，document move 允许 preventDefault 并移动真实 item。
Submitting 状态已确定顺序变化并发出请求，submitted 和 busy 阻止新的手势、重复收口和恢复。
Finishing 防止 up、cancel、blur 或其他输入事件在同一收口期间重入。

### 4.2 启动

启动前检查主按钮、当前 busy、已有 dragged 和 finishing。
事件目标必须位于当前 item 内，并且最终来源是 img 或 .drag-handle。
input、button、select、textarea、label、form、a 和任意 contenteditable 目标全部排除。
启动只记录输入类型、输入标识、起点坐标和 dragOriginalKeys，不改变 DOM。
pointerType mouse 的 pointerdown 只返回；Touch-Pen pointerdown 和 Mouse mousedown 分别进入对应链。

### 4.3 移动

每次 document move 都读取当前非 dragged item 的最新矩形，不缓存上次索引。
距离使用 Math.hypot，严格小于 5px 不激活，精确 5px 激活。
激活后按卡片中线决定插入位置，左半区在卡片前，右半区在卡片后，间隙落入相邻位置。
首项左侧、末项右侧、容器外和 Add Detail 区域都按当前 clientX 计算。
真实 dragged item 直接插入目标前方，Add Detail 永远是尾部锚点。
移动阶段只改变内存 DOM 预览，不调用 API，不改变 hash。

### 4.4 收口和取消

document up 先检查输入类型、输入标识、dragged、finishing、submitted 和 busy。
未达到阈值的 up 只清理状态，保持点击语义。
有效 up 使用本次释放坐标重新计算，不依赖最后一次 move。
Add Detail 缺失时恢复原序，不执行空引用插入，不请求。
最终顺序与 dragOriginalKeys 逐项相同则保持原序并执行零 fetch。
顺序变化才标记 submitted 并执行一次持久化。
document pointercancel 和 window blur 在未提交时恢复原序、移除视觉状态并清理。
提交后到 API 收口前的迟到事件不得恢复 DOM 或发起第二次请求。

## 5. 持久化与自动替换

排序请求继续使用 POST /api/products/{product_key}/media/reorder-variant。
FormData 保留 style_key、variant_key、role=detail 和完整 asset_keys 顺序。
请求前调用既有 selection 记录逻辑，保持 style、variant 和当前 hash 语义。
成功显示 Order saved，清除 busy 和 submitting，保留当前 DOM，成功路径 0 reload。
非 2xx、网络异常或解析异常时恢复 dragOriginalKeys，显示 Save failed. Order restored.，清除 busy。
失败路径 0 reload，Add Detail 仍在末尾，后续拖拽可以重新开始。
payload 只包含 detail asset keys，不包含 Add Detail 节点、文本或空值。
自动替换仍由 file change 立即调用 requestSubmit()，成功后继续既有替换流程。
排序成功不得复用自动替换的整页 reload；两种业务的 busy 仍共用既有互斥状态。

## 6. 安全与兼容

style、variant、product 和 asset key 继续使用模板转义或 URL 编码。
动态 key 不能生成属性逃逸、脚本属性或额外 HTML 节点。
detail 排序不接受控件事件，不抢占文件输入、删除按钮和可编辑内容。
Mouse 与 Pointer 的迟到事件由 gestureType、gestureId、finishing、submitted 共同过滤。
正式 workspace 数据结构和文件内容不属于本设计的写入范围。

## 7. 测试矩阵与证据

Node 事件测试直接读取并执行实际模板中的排序脚本片段，不复制一份替代实现。
测试覆盖图片和手柄、Mouse 唯一路径、Touch-Pen、document move/up/cancel、控件排除和 5px 阈值。
测试覆盖首尾、左右半区、间隙、容器外、Add Detail、快速释放、同序零请求和唯一请求。
测试覆盖 busy、pending、失败回滚、blur、pointercancel、错误输入标识和自动替换契约。
静态页面测试覆盖 item/document 监听边界、无 capture/lost、无 HTML5 DnD、无 ▲/▼ 和转义。
验收证据为 Node31、app121（1 warning）、tool552+1 skipped（6 warnings）。
8020 已完成手柄/图片单次成功、交替20/20、0 console error、reload持久验证。
8000 PID16970 只读加载最新脚本，未修改正式顺序。
当前风险仅为 Touch/Pen 尚未进行实体设备手测；事件级测试已覆盖其状态路径。

## 8. 失败历史

1. HTML5 DnD 不可靠：快速释放、卡片外释放和最后一次 dragover 缺失会导致没有可用 drop。
2. capture/重复监听：早期实现把能力异常当作失败，并在多个层级重复监听，造成手势丢失或重复收口。
3. Pointer 存在禁 Mouse：只注册 Pointer 链时，运行环境虽声明 Pointer 却不投递 pointerdown，桌面排序完全无响应。
4. 500ms：用时间窗抑制合成 mouse 会误吞下一次真实鼠标手势，或在延迟事件下失效。
5. desktop pointer 抢 Mouse：桌面 pointerdown 抢先建立错误链路，20 次操作约 2 次出现透明失败。

## 9. 完成标准

Node、app-src 和 tool-src 指定测试全部通过，既有非阻断 warning 单独记录。
生产 Mouse/Pointer 分流与测试契约一致，禁止清单中没有 capture/lost 残留。
成功排序 1 fetch、0 reload；no-op 0 fetch；失败、busy、cancel、blur 均可恢复。
自动替换 file change 立即 requestSubmit，页面不增加第二个 Replace 按钮。
不修改后端/API、依赖、正式 workspace 数据结构或运行态商品顺序。
8020 真实页面手柄/图片、重复交替和控制台检查完成。
Touch/Pen 实体手测作为唯一未完成 TODO，不影响桌面 Mouse 验收结论。
当前目录无 Git 元数据，不能提供 Git diff 或 commit id。
