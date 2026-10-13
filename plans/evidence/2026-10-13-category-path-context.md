# 类目完整路径增量验收

范围：沿用既有官方类目搜索、选择与属性服务，增加经身份及末节点验证的路径；不改变类目推荐或尺码生成规则。

主代理在独立 worktree 审查两端 DTO、桥接、固定官方详情读取、候选上限、错误降级及搜索代次控制。修正空路径/错误末节点不得自行补全的问题，并要求非法 ID 与重复候选反例在上限截断前实际执行。

真实浏览器使用 `/private/tmp/attribute-assistance-browser/category_harness.py`、回环端口 8958；所有商品、账号、属性和 AI 结果均为合成 fixture，未启动发布 Worker，未调用真实模型或修改正式数据。

浏览器已验证：
- 同名 Conjuntos 分别显示婴儿服装和网球服装完整路径；缺路径候选明确提示。
- 搜索期间出现旋转提示与“正在查询官方类目路径…”，候选 radio 全部禁用。
- 选择候选后正常加载既有属性流程；窄屏长路径正常换行。
- 人工 MAIN_MATERIAL=Algodón、所选 MLC28130 在重新搜索、修改搜索词取消旧响应后均保留；新搜索词不被覆盖。

合成 fixture 不证明真实模型准确性或市场数据完整性。线上未部署本切片。详情读取沿用现有超时，最多八项、默认三并发；慢渠道仍可能产生较长等待。

代码提交 `6b9151a`。代理定向测试：`mercado-ops/tool-src/tests/test_v2_contracts.py tests/test_v2_adapter.py` 150 passed；平台 `test_channel_contracts.py`、`test_channel_adapter_bridges.py`、`test_channel_read_services.py`、`test_channel_frontend_contracts.py` 282 passed、2 skipped（Paris 未加入代理 PYTHONPATH）。主代理补齐 Paris 路径后单独运行两项 wiring 测试，2 passed；所有命令退出码 0。Node 语法检查、Git diff 检查通过。主代理复用相同补丁的定向证据，未重复无关全量测试。
