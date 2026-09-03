from __future__ import annotations

import tarfile
from pathlib import Path
import shutil


def ensure_generated_dir(config_path: str) -> Path:
    site_dir = Path(config_path).resolve().parent
    generated_dir = site_dir / "generated"
    generated_dir.mkdir(parents=True, exist_ok=True)
    return generated_dir


def project_root() -> Path:
    return Path(__file__).resolve().parents[3]


def site_dir(config_path: str) -> Path:
    return Path(config_path).resolve().parent


def local_shops_dir(config_path: str) -> Path:
    return site_dir(config_path) / "shops"


def render_caddyfile(values: dict[str, str]) -> str:
    return f"""{values['DOMAIN']} {{
    encode gzip
    reverse_proxy 127.0.0.1:{values['SERVICE_PORT']}
}}"""


def render_systemd_unit(values: dict[str, str]) -> str:
    return f"""[Unit]
Description=Mercado OAuth Callback Service
After=network.target

[Service]
Type=simple
WorkingDirectory=/opt/mercado-oauth-callback/app
User=oauthcallback
Group=oauthcallback
ExecStart=/opt/mercado-oauth-callback/.venv/bin/oauth-callback serve --host 127.0.0.1 --port {values['SERVICE_PORT']} --runtime-dir /opt/mercado-oauth-callback/runtime
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
"""


def write_render_outputs(config_path: str, values: dict[str, str]) -> list[Path]:
    generated_dir = ensure_generated_dir(config_path)
    files: dict[str, str] = {
        "Caddyfile": render_caddyfile(values),
        "mercado-oauth-callback.service": render_systemd_unit(values),
        "summary.json": __import__("json").dumps(
            {
                "site_id": values["SITE_ID"],
                "domain": values["DOMAIN"],
                "public_base_url": values["PUBLIC_BASE_URL"],
                "service_port": values["SERVICE_PORT"],
                "runtime_shops_dir": "/opt/mercado-oauth-callback/runtime/config/shops",
            },
            ensure_ascii=False,
            indent=2,
        ),
    }
    shops_generated_dir = generated_dir / "shops"
    if shops_generated_dir.exists():
        shutil.rmtree(shops_generated_dir)
    shops_generated_dir.mkdir(parents=True, exist_ok=True)
    source_shops_dir = local_shops_dir(config_path)
    copied_shop_count = 0
    if source_shops_dir.exists():
        for path in sorted(source_shops_dir.glob("*.json")):
            shutil.copy2(path, shops_generated_dir / path.name)
            copied_shop_count += 1
    files["summary.json"] = __import__("json").dumps(
        {
            "site_id": values["SITE_ID"],
            "domain": values["DOMAIN"],
            "public_base_url": values["PUBLIC_BASE_URL"],
            "service_port": values["SERVICE_PORT"],
            "runtime_shops_dir": "/opt/mercado-oauth-callback/runtime/config/shops",
            "shops_count": copied_shop_count,
        },
        ensure_ascii=False,
        indent=2,
    )
    written: list[Path] = []
    for name, content in files.items():
        path = generated_dir / name
        path.write_text(content, encoding="utf-8")
        written.append(path)
    written.extend(sorted(shops_generated_dir.glob("*.json")))
    return written


def build_service_archive(config_path: str) -> Path:
    generated_dir = ensure_generated_dir(config_path)
    archive_path = generated_dir / "service-src.tar.gz"
    service_src_dir = project_root() / "service-src"
    with tarfile.open(archive_path, "w:gz") as tar:
        tar.add(service_src_dir, arcname="service-src")
    return archive_path
