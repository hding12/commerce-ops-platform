from __future__ import annotations

from oauth_callback_deployer.render import build_service_archive, ensure_generated_dir, write_render_outputs
from oauth_callback_deployer.ssh import run_scp, run_ssh


def run(values: dict[str, str], config_path: str) -> int:
    write_render_outputs(config_path, values)
    archive_path = build_service_archive(config_path)
    generated_dir = ensure_generated_dir(config_path)

    uploads = [
        (archive_path, "/tmp/service-src.tar.gz"),
        (generated_dir / "Caddyfile", "/tmp/mercado-oauth-callback.Caddyfile"),
        (generated_dir / "mercado-oauth-callback.service", "/tmp/mercado-oauth-callback.service"),
    ]
    for local_path, remote_path in uploads:
        result = run_scp(values, local_path, remote_path)
        if result.returncode != 0:
            if result.stderr:
                print(result.stderr.strip())
            return result.returncode or 1
        print(f"uploaded: {local_path} -> {remote_path}")

    shops_generated_dir = generated_dir / "shops"
    if shops_generated_dir.exists():
        for local_path in sorted(shops_generated_dir.glob("*.json")):
            remote_path = f"/tmp/{local_path.name}"
            result = run_scp(values, local_path, remote_path)
            if result.returncode != 0:
                if result.stderr:
                    print(result.stderr.strip())
                return result.returncode or 1
            print(f"uploaded: {local_path} -> {remote_path}")

    remote_apply = f"""
set -eu
if ! id -u oauthcallback >/dev/null 2>&1; then
  sudo useradd --system --home /opt/mercado-oauth-callback --shell /usr/sbin/nologin oauthcallback
fi
sudo mkdir -p /opt/mercado-oauth-callback/app
sudo mkdir -p /opt/mercado-oauth-callback/runtime/config/shops
sudo mkdir -p /opt/mercado-oauth-callback/runtime/state/authorizations
sudo mkdir -p /opt/mercado-oauth-callback/runtime/logs
sudo mkdir -p /opt/mercado-oauth-callback/runtime/tmp
rm -rf /tmp/service-src-unpacked
mkdir -p /tmp/service-src-unpacked
tar -xzf /tmp/service-src.tar.gz -C /tmp/service-src-unpacked
sudo rm -rf /opt/mercado-oauth-callback/app/*
sudo cp -R /tmp/service-src-unpacked/service-src/. /opt/mercado-oauth-callback/app/
for shop_file in /tmp/*.json; do
  case "$shop_file" in
    /tmp/mercado-oauth-callback.service|/tmp/mercado-oauth-callback.Caddyfile) ;;
    *)
      if [ -f "$shop_file" ]; then
        sudo cp "$shop_file" /opt/mercado-oauth-callback/runtime/config/shops/$(basename "$shop_file")
      fi
      ;;
  esac
done
sudo chown -R oauthcallback:oauthcallback /opt/mercado-oauth-callback
sudo -u oauthcallback python3 -m venv /opt/mercado-oauth-callback/.venv
sudo -u oauthcallback /opt/mercado-oauth-callback/.venv/bin/pip install --upgrade pip
sudo -u oauthcallback /opt/mercado-oauth-callback/.venv/bin/pip install /opt/mercado-oauth-callback/app
sudo cp /tmp/mercado-oauth-callback.service /etc/systemd/system/mercado-oauth-callback.service
sudo cp /tmp/mercado-oauth-callback.Caddyfile /etc/caddy/Caddyfile
sudo systemctl daemon-reload
sudo systemctl enable mercado-oauth-callback.service
sudo systemctl restart mercado-oauth-callback.service
sudo systemctl reload caddy
for i in 1 2 3 4 5 6 7 8 9 10; do
  if curl -fsS http://127.0.0.1:{values['SERVICE_PORT']}/healthz >/dev/null 2>&1; then
    break
  fi
  sleep 1
done
curl -fsS http://127.0.0.1:{values['SERVICE_PORT']}/healthz
for i in 1 2 3 4 5 6 7 8 9 10; do
  if curl -kfsS {values['PUBLIC_BASE_URL']}/healthz >/dev/null 2>&1; then
    break
  fi
  sleep 1
done
curl -kfsS {values['PUBLIC_BASE_URL']}/healthz
"""
    result = run_ssh(values, remote_apply)
    if result.stdout:
        print(result.stdout.strip())
    if result.returncode != 0:
        if result.stderr:
            print(result.stderr.strip())
        return result.returncode or 1
    return 0
