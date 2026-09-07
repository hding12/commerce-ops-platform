# deploy/commerce-ops/tests（S7-01）

部署合同定向测试的**单一事实位置**是平台源码树的
`commerce-ops/tests/test_deploy_assets.py`（需要 pytest 与仓库内依赖，
不能在仅含本资产副本的安装机运行）：

```bash
cd <repo-root>
uv run --project commerce-ops pytest -q commerce-ops/tests/test_deploy_assets.py
```

本目录随资产安装到 `/opt/commerce-ops/share/deploy/tests/`，仅作定位说明；
安装机上的真实生命周期验收按 S7-01 合同 §6.3 使用注入面（临时前缀 + fake systemctl +
高位端口）执行，不在本目录放可执行测试。
