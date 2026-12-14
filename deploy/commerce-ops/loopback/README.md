## HTTPS 主机的内层网关

外层 Caddy 提供公网 HTTPS。安全组不开放 TCP 8080。将 commerce-ops-loopback 安装到 /usr/local/libexec/（root 0755），95-loopback.conf 安装到 /etc/systemd/system/commerce-ops-caddy.service.d/（root 0644）。daemon-reload 后只重启 commerce-ops-caddy。服务每次启动从受管模板生成私有运行副本，保留 Host 匹配，仅在 :8080 块增加 bind 127.0.0.1；校验失败时不启动。不要直接 reload 未加 bind 的原文件。旧 8080 书签换用 HTTPS。回滚移走 drop-in 后重载并重启内层，保持安全组关闭。
