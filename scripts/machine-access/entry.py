#!/usr/bin/env python3
"""受控机器入口：自动复用隧道，不签发凭证或重试业务请求。"""
import fcntl
import json
import os
from pathlib import Path
import stat
import subprocess
import sys

PROFILES = {"ops": "ops.token", "channel-ops": "ops.token", "catalog-ops": "ops.token", "product-sizes-ops": "ops.token", "product-ops": "product.token", "product-text-ops": "product-text.token", "hero-ops": "hero.token"}

def checked_file(path):
    s = path.lstat()
    if not stat.S_ISREG(s.st_mode) or s.st_uid != os.getuid() or s.st_mode & 0o077:
        raise RuntimeError(f"文件须属于当前用户且为0600普通文件：{path.name}")
    return path

def ensure_connection(base, config, runner=subprocess.run):
    host = "commerce-machine@" + config["host"]
    common = ["ssh", "-F", "/dev/null", "-S", str(base / "tunnel.sock")]
    fd = os.open(base / "connect.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        if os.fstat(fd).st_uid != os.getuid(): raise RuntimeError("连接锁所有者不匹配")
        fcntl.flock(fd, fcntl.LOCK_EX)
        if runner(common + ["-O", "check", host], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5).returncode == 0: return
        key = checked_file(base / "catalog_ed25519")
        args = common + ["-4", "-M", "-N", "-f", "-o", "ExitOnForwardFailure=yes", "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=3", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=yes", "-o", "HostKeyAlias=" + config["host_key_alias"], "-i", str(key), "-L", "127.0.0.1:18081:127.0.0.1:8081", host]
        if runner(args, timeout=25).returncode: raise RuntimeError("隧道失败；检查网络、主机密钥和18081端口，不绕过认证")
    finally: os.close(fd)

def main(argv=None, base=None):
    argv = sys.argv if argv is None else argv
    base = Path(os.path.abspath(argv[0])).parent if base is None else Path(base)
    mode = Path(argv[0]).name
    if mode not in PROFILES and mode != "connect": raise RuntimeError("请使用安装后的 ops、product-ops、product-text-ops、hero-ops 或 connect")
    config = json.loads(checked_file(base / "connection.json").read_text())
    if mode == "connect":
        ensure_connection(base, config)
        print("机器隧道已连接：127.0.0.1:18081")
        return 0
    token = checked_file(base / PROFILES[mode])
    if not any(a in ("-h", "--help") for a in argv[1:]): ensure_connection(base, config)
    return subprocess.run([str(base / "client-venv/bin/commerce-ops"), "ops", "--base-url", "http://127.0.0.1:18081", "--token-file", str(token), *argv[1:]]).returncode

if __name__ == "__main__":
    try: sys.exit(main())
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
        print(f"机器入口错误：{exc}", file=sys.stderr)
        sys.exit(2)
