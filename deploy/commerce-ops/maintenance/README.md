# HTTPS 维护计时

仅外层 Commerce Ops 站点使用。在该站点的兜底 handle 前 import /usr/local/share/commerce-maintenance/gateway.caddy。把 gateway.caddy 和 maintenance.html 安装在该目录，root 所有、0644。安装 commerce-maintenance 到 /usr/local/sbin（0755），maintenance.conf 到 /etc/systemd/system/commerce-ops-web.service.d/（0644）。先备份外层配置，caddy validate 通过后平滑 reload，systemctl daemon-reload。不要重启 Web 做测试。

正常发布持有 /opt/.commerce-ops-release.lock，停止 Web 时 ExecStop 自动生成标记。前端独立发布不停止 Web。发布锁释放后每五秒检查 Web、Worker、healthz、写授权及错误计数，最多约二十分钟。成功或成功回滚都清除自动标记。失败保留，超时后修复并手动关闭。标记存放在 /run，主机重启后消失。临时观测任务不修改业务数据。无发布锁的手动重启不会触发。

手动执行 sudo commerce-maintenance on、sudo commerce-maintenance status、sudo commerce-maintenance off。手动标记不由发布关闭。关闭同样要求服务可写和发布锁空闲。只处理浏览器 HTML 导航，机器接口、下载和回调保持原路由。页面不重放表单或写请求。

回滚时移除外层站点 import，校验、平滑 reload，移除对应 drop-in 并 daemon-reload。无需切换应用版本。
