from __future__ import annotations

from oauth_callback_deployer.ssh import run_ssh


def run(values: dict[str, str]) -> int:
    remote_status = f"""
set -eu
echo "== systemd =="
sudo systemctl --no-pager --full status mercado-oauth-callback.service || true
echo "== ports =="
ss -lntp '( sport = :80 or sport = :443 or sport = :{values["SERVICE_PORT"]} )' || true
echo "== local health =="
curl -fsS http://127.0.0.1:{values["SERVICE_PORT"]}/healthz || true
echo
echo "== public health =="
curl -kfsS {values["PUBLIC_BASE_URL"]}/healthz || true
echo
"""
    result = run_ssh(values, remote_status)
    if result.stdout:
        print(result.stdout.strip())
    if result.returncode != 0:
        if result.stderr:
            print(result.stderr.strip())
        return result.returncode or 1
    return 0
