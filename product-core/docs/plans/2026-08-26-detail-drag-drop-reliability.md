# Detail 图片拖拽可靠性实施记录

状态：已完成实施与最终验收记录
日期：2026-08-26
范围：第三轮桌面 Mouse / Touch-Pen Pointer 分流及文档一致性收口

## 1. 最终结论

detail 图片排序已从旧 HTML5 DnD 方案切换为 Mouse / Pointer 分流。
桌面鼠标使用 mousedown、document mousemove、document mouseup 唯一路径。
pointerType 为 mouse 的 pointerdown 被忽略，不改变状态、不移动 DOM、不请求。
Touch 和 Pen 使用 pointerdown、document pointermove、document pointerup、document pointercancel。
生产实现禁止所有 pointer capture API 和 lostpointercapture。
item 仅有 pointerdown、mousedown；document 承担 move、up、cancel。
功能最终验收已通过，文档在本记录中同步为最终事实。

## 2. 实施步骤状态

- [x] 固定 detail 图片、顶部 .drag-handle 和 Add Detail DOM 契约。
- [x] 移除 wrapper draggable=true、HTML5 DnD 监听和旧 ▲/▼ 控件。
- [x] 建立 Mouse 唯一路径，过滤 pointerType mouse 的 pointerdown。
- [x] 建立 Touch-Pen Pointer 路径，结束事件统一放在 document。
- [x] 禁止全部 pointer capture/lostpointercapture 相关生产能力。
- [x] 实现图片/手柄来源过滤、控件排除和精确 5px 阈值。
- [x] 实现实时 DOM 排序、首尾、左右半区、间隙和 Add Detail 尾部锚点。
- [x] 实现 no-op 零请求、busy 防重入、失败回滚、blur 和 pointercancel。
- [x] 保持成功 1 fetch、0 reload、hash 和当前页面上下文。
- [x] 保留 auto-submit-replace file change 立即 requestSubmit。
- [x] 完成 Node、app-src、tool-src 测试和 8020 页面验收。
- [x] 整体重写设计文档和本实施记录。

## 3. 修改文件清单

第三轮功能实现只涉及以下五个 app-src 文件：

1. app-src/src/product_core_app/web/templates/base.html
2. app-src/src/product_core_app/web/templates/product_detail.html
3. app-src/tests/test_detail_drag_sort.mjs
4. app-src/tests/test_browser_pages.py
5. app-src/tests/test_integration_browser_flow.py

最终文档一致性修复涉及以下两份文档：

1. docs/superpowers/specs/2026-08-26-detail-drag-drop-reliability-design.md
2. docs/plans/2026-08-26-detail-drag-drop-reliability.md

没有修改后端路由、API 合同、依赖清单、tool-src 生产代码或正式 workspace。

## 4. 已完成行为记录

图片本体和顶部 .drag-handle 均可启动排序。
桌面真实序列中的 Pointer mouse 事件不建立手势，Mouse 链完成唯一收口。
Pointer 存在但没有投递 pointerdown 时，mousedown 仍可启动 document Mouse 链。
Touch-Pen 手势使用 Pointer 链，错误 pointerId 不影响当前手势。
move、up、cancel 只由 document 级处理，item 不绑定对应结束事件。
小于 5px 不排序、不阻止默认行为、不请求；精确 5px 进入排序态。
每次移动和最终 up 都按最新矩形计算，真实 DOM 即时更新。
Add Detail 不进入候选项和 payload，始终位于 detail item 之后。
同序为 0 fetch；成功为 1 fetch、0 reload，并显示 Order saved。
busy 或 pending 阶段阻止重入；失败恢复原序并清理状态。
blur 和 pointercancel 在未提交时恢复原序；提交后迟到事件不覆盖结果。
无 HTML5 DnD、无 ▲/▼、无第二个 Replace 按钮。
auto replace 保留 file change 立即 requestSubmit 行为。

## 5. 验证证据

Node 命令：
node --test app-src/tests/test_detail_drag_sort.mjs
结果：Node31，全部通过。

app-src 命令：
cd app-src && ../.venv/bin/python -m pytest -q
结果：app121，全部通过，1 warning。

tool-src 命令：
cd tool-src && ../.venv/bin/python -m pytest -q
结果：tool552 通过，1 skipped，6 warnings。

8020 页面验收已完成：
手柄单次成功，图片单次成功。
手柄/图片交替20/20，均成功。
0 console error。
reload持久，排序结果刷新后保持。

8000 页面记录：
PID16970 只读加载最新脚本。
未修改正式排序，未写入正式商品数据。
该记录仅用于确认旧运行态页面与最新脚本边界，不作为正式 workspace 写入操作。

## 6. 失败历史摘要

1. HTML5 DnD 不可靠，快速释放和卡片外释放可能没有有效 drop。
2. capture/重复监听曾造成能力异常即 reset，以及多层监听重复收口。
3. Pointer 存在时禁用 Mouse，导致未投递 pointerdown 的桌面环境完全无响应。
4. 500ms 去重窗口会吞掉下一次真实鼠标手势，且无法可靠处理延迟事件。
5. desktop pointer 抢 Mouse，约 20 次操作出现 2 次透明失败。

## 7. 范围与数据安全

后端 API endpoint、方法、字段和响应语义不变。
没有新增依赖，没有修改 pyproject 或运行时依赖。
正式 workspace 的商品数据结构、文件数量和运行态顺序不作为实施输入。
功能验证使用测试临时目录和既有隔离页面；8000 仅做只读最新脚本确认。
本轮文档写入不访问、不修改正式 workspace 商品数据。
当前目录无 Git 元数据，未提交，也没有可用 commit id 或 Git diff。

## 8. 回滚记录

本轮没有执行回滚。
若需要回滚，只允许恢复上述五个功能文件和两份文档。
回滚不得触碰后端/API、依赖或正式 workspace。
没有 Git 元数据时，回滚依据是实施前文件副本、变更清单和测试结果。
回滚后必须重新执行 Node、app-src 和 tool-src 三组测试。
回滚后不得用正式 workspace 作为试验数据或排序目标。

## 9. 完成标准核对

- [x] 桌面 Mouse 唯一路径和 Touch-Pen Pointer 路径清晰分流。
- [x] 生产禁止清单无 pointer capture/lostpointercapture。
- [x] item/document 监听边界与测试契约一致。
- [x] 图片、手柄、阈值、实时 DOM、Add Detail 和首尾规则完成。
- [x] no-op、busy、pending、失败、blur、pointercancel 完成。
- [x] 成功 1 fetch、0 reload，失败恢复原序。
- [x] auto replace hook 和现有 requestSubmit 流程保持。
- [x] HTML5 DnD、▲/▼ 和第二个 Replace 按钮未恢复。
- [x] Node31、app121、tool552+1 skipped 证据已记录。
- [x] 8020 手柄/图片、交替20/20、console 和 reload 持久证据已记录。
- [x] 正式 workspace 未写入，未改正式顺序。

## 10. 唯一未完成项

唯一 TODO 是使用真实 Touch/Pen 设备进行实体手测。
Node 事件测试已覆盖 Touch/Pen 的 pointerdown、move、up、cancel 状态路径。
该 TODO 不改变桌面 Mouse 的最终验收结论。
除 Touch/Pen 实机外，没有高或中严重度未决项。
