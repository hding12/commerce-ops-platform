from __future__ import annotations

from oauth_callback_deployer.ssh import run_ssh


REMOTE_BOOTSTRAP = r"""
set -eu
export DEBIAN_FRONTEND=noninteractive
if command -v apt-get >/dev/null 2>&1; then
  sudo apt-get update -y
  sudo apt-get install -y python3 python3-venv python3-pip curl tar gzip unzip ca-certificates caddy
else
  echo "unsupported package manager"
  exit 1
fi
sudo mkdir -p /opt/mercado-oauth-callback/app
sudo mkdir -p /opt/mercado-oauth-callback/runtime/config/shops
sudo mkdir -p /opt/mercado-oauth-callback/runtime/state/authorizations
sudo mkdir -p /opt/mercado-oauth-callback/runtime/logs
sudo mkdir -p /opt/mercado-oauth-callback/runtime/tmp
sudo chown -R "$USER":"$USER" /opt/mercado-oauth-callback
python3 --version
caddy version || true
"""


def run(values: dict[str, str]) -> int:
    result = run_ssh(values, REMOTE_BOOTSTRAP)
    if result.stdout:
        print(result.stdout.strip())
    if result.returncode != 0:
        if result.stderr:
            print(result.stderr.strip())
        return result.returncode or 1
    return 0
