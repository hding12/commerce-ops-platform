from __future__ import annotations

from oauth_callback_deployer.ssh import run_ssh


REMOTE_DIAGNOSE = r"""
set -eu
echo "user=$(whoami)"
echo "hostname=$(hostname)"
echo "kernel=$(uname -sr)"
if command -v sudo >/dev/null 2>&1; then
  echo "sudo=yes"
else
  echo "sudo=no"
fi
if command -v python3 >/dev/null 2>&1; then
  echo "python3=$(python3 --version 2>&1)"
else
  echo "python3=missing"
fi
if command -v caddy >/dev/null 2>&1; then
  echo "caddy=$(caddy version 2>/dev/null || true)"
else
  echo "caddy=missing"
fi
ss -lnt '( sport = :80 or sport = :443 )' || true
"""


def run(values: dict[str, str]) -> int:
    result = run_ssh(values, REMOTE_DIAGNOSE)
    if result.stdout:
        print(result.stdout.strip())
    if result.returncode != 0:
        if result.stderr:
            print(result.stderr.strip())
        return result.returncode or 1
    return 0
