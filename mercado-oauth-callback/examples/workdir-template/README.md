# oauth-callback-work 模板

本目录是私密工作区模板，用于告诉你真实 `site.env` 应该放在哪里。

真实工作目录不要放进 Git 仓库。建议在仓库外单独创建，例如：

```text
$HOME/oauth-callback-work/
```

建议结构：

```text
oauth-callback-work/
  sites/
    meli-oauth-prod-01/
      site.env
      shops/
      logs/
      backups/
      generated/
  shared/
    ssh-keys/
    secrets/
```

当前仓库里的 [site.env.example](/Users/huangweiding/Documents/CodexProject/mercado-ops/mercado-oauth-callback/examples/site.env.example) 只是部署实例样例，不是你的真实配置文件。

店铺配置不写在 `site.env` 中，而应由服务运行态维护在：

```text
runtime/config/shops/{shop_key}.json
```

本地部署工作目录中，对应的店铺源配置建议维护在：

```text
oauth-callback-work/sites/<site-id>/shops/*.json
```
