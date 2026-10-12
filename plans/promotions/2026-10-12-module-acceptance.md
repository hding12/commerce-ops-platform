# 活动模块本地验收

基线 `221fc1b`，集成分支 `codex/promotions-plan`；后端并发保护提交 `e30aea2`。测试数据与假凭证仅位于 `/private/tmp/promotions-module-tests/`，没有读取真实凭证或修改正式业务数据。本记录不是部署证据。

## 自动验收

- 锁定依赖隔离环境运行 Promotions service/repository/gateway/end-to-end/composition，以及 bootstrap、Web composition、SQLite migrations、Ads Web：113 passed。日志 `/private/tmp/promotions-module-tests/integration-locked.log`。
- 加入跨进程执行/对账互斥后，定向 service/repository/end-to-end/composition/Web：38 passed，退出码 0。
- 同分支 research probe/census/write-probe：48 passed，退出码 0。
- JavaScript `node --check` 与 `git diff --check` 通过。
- 覆盖 Admin 边界、维护门禁、账号归属、已报名拒绝重复报名、CAS、幂等、部分成功、未知结果只读核对、数据库 41→42 升级和已有记录保留。

所有 pytest 显式传入 `commerce-ops/tests/test_promotions_*.py` 对应文件，使用隔离 venv，并设置临时 DATA_ROOT/SECRETS_ROOT；未扩大到其他项目测试。

## 真实浏览器（合成渠道）

- 24 个合成商品、5 类活动；展开商品有缩略图。已参加分区提供单件编辑和批量编辑，无再次报名入口。
- 单件普通价与第二档价格编辑、预览、管理员确认和平台回读通过。
- 3 件批量报名：两项成功、一项模拟写后超时；其他项继续完成。刷新后只读核对超时项，不重复报名。
- 批量折扣后单独修改一行，预览保留该行；勾选其他商品不覆盖输入。已参加 4 件批量修改预览通过。
- 1280px 桌面表格检查；390px 窄屏宽度不溢出，横向滚动局限于表格。表头及商品列使用固定定位，长标题可展开。
- 截图 `/private/tmp/promotions-module-tests/promotions-batch-edit.png`；仅合成商品。

## 边界

仅开放已核实活动合同；不支持直接改价的活动不自动退出重报。未新增机器凭证权限。未部署、未调用真实活动写接口、未改变真实成交条件。上线仍需按既有部署流程备份、升级数据库并验收。
