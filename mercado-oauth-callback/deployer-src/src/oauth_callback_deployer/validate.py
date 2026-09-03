from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path


REQUIRED_FIELDS = (
    "SITE_ID",
    "VPS_HOST",
    "SSH_USER",
    "SSH_PORT",
    "SSH_KEY_PATH",
    "DOMAIN",
    "PUBLIC_BASE_URL",
    "SERVICE_PORT",
)


@dataclass
class ValidationResult:
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


def validate_site_config(config_path: str, values: dict[str, str]) -> ValidationResult:
    result = ValidationResult()
    for key in REQUIRED_FIELDS:
        if not values.get(key):
            result.errors.append(f"缺少必填字段: {key}")

    _validate_port("SSH_PORT", values, result)
    _validate_port("SERVICE_PORT", values, result)

    callback_path = values.get("CALLBACK_PATH", "")
    if callback_path and not callback_path.startswith("/"):
        result.errors.append("CALLBACK_PATH 必须以 / 开头")

    public_base_url = values.get("PUBLIC_BASE_URL", "")
    if public_base_url and not public_base_url.startswith("https://"):
        result.errors.append("PUBLIC_BASE_URL 必须以 https:// 开头")

    ssh_key_path = values.get("SSH_KEY_PATH", "")
    if ssh_key_path and not Path(ssh_key_path).exists():
        result.errors.append(f"SSH_KEY_PATH 不存在: {ssh_key_path}")

    domain = values.get("DOMAIN", "")
    if domain and ":" in domain:
        result.warnings.append("DOMAIN 包含端口，建议独立服务器方案使用标准 443")

    site_id = values.get("SITE_ID", "")
    if site_id and "/" in site_id:
        result.errors.append("SITE_ID 不能包含 /")

    _validate_local_shops(config_path, result)

    return result


def ensure_ssh_key_permissions(values: dict[str, str]) -> str | None:
    path_str = values.get("SSH_KEY_PATH", "")
    if not path_str:
        return None
    path = Path(path_str)
    if not path.exists():
        return None
    current_mode = path.stat().st_mode & 0o777
    if current_mode == 0o600:
        return None
    path.chmod(0o600)
    return f"已自动修正 SSH 私钥权限为 600: {path}"


def _validate_port(key: str, values: dict[str, str], result: ValidationResult) -> None:
    value = values.get(key, "")
    if not value:
        return
    try:
        port = int(value)
    except ValueError:
        result.errors.append(f"{key} 不是有效端口: {value}")
        return
    if port < 1 or port > 65535:
        result.errors.append(f"{key} 超出有效端口范围: {value}")


def _validate_local_shops(config_path: str, result: ValidationResult) -> None:
    shops_dir = Path(config_path).resolve().parent / "shops"
    if not shops_dir.exists():
        result.warnings.append(f"未找到本地 shops 目录: {shops_dir}")
        return
    shop_files = sorted(shops_dir.glob("*.json"))
    if not shop_files:
        result.warnings.append(f"shops 目录为空: {shops_dir}")
        return
    required = {"shop_key", "shop_name", "site_id", "enabled", "redirect_path", "expected_state"}
    for path in shop_files:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            result.errors.append(f"店铺配置 JSON 非法: {path} ({exc})")
            continue
        missing = sorted(required - payload.keys())
        if missing:
            result.errors.append(f"店铺配置缺少字段 {missing}: {path}")
