"""Environment variable loading from credentials.production.env.

Loads PARIS_API_KEY / PARIS_BASE_URL / PARIS_PIM_BFF_API_KEY (and optionally
PARIS_PIM_BFF_BASE_URL) from the store's credentials env file (旧 store 模式).

源码不包含固定凭证值：PIM BFF API key 一律从 ``PARIS_PIM_BFF_API_KEY`` 读取并
纳入必填校验。V2 显式注入构造路径（base_url/api_key 直传 client）不经过本模块；
本模块只服务旧 store 构造入口与既有 CLI 兼容。
"""

import os
import re
from pathlib import Path
from typing import Optional

from paris_ops.runtime.paths import credentials_path

# Store credentials env keys (旧 store credentials.production.env)。
PARIS_API_KEY_ENV = "PARIS_API_KEY"
PARIS_BASE_URL_ENV = "PARIS_BASE_URL"
PARIS_PIM_BFF_API_KEY_ENV = "PARIS_PIM_BFF_API_KEY"
PARIS_PIM_BFF_BASE_URL_ENV = "PARIS_PIM_BFF_BASE_URL"

# 默认 PIM BFF 端点（端点非凭证；可用 PARIS_PIM_BFF_BASE_URL 覆盖，V2 组合应
# 显式注入 base_url）。
PIM_BFF_BASE_URL_DEFAULT = (
    "https://ps-cencopim-api-cl-cenco-pim-service-bff-v2.ecomm.cencosud.com"
)


def _parse_env_file(path: Path) -> dict[str, str]:
    """Parse a .env file into a dict (simple parser, no shell)."""
    env: dict[str, str] = {}
    if not path.exists():
        return env
    text = path.read_text(encoding="utf-8")
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = re.match(r'^(export\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$', line)
        if m:
            key = m.group(2)
            val = m.group(3).strip()
            # Strip surrounding quotes
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
                val = val[1:-1]
            env[key] = val
    return env


def load_store_env(store: str) -> dict[str, str]:
    """Load environment variables from store credentials.

    Returns a dict with keys like PARIS_API_KEY, PARIS_BASE_URL, etc.

    Raises:
        FileNotFoundError: if credentials file does not exist.
    """
    path = credentials_path(store)
    if not path.exists():
        raise FileNotFoundError(
            f"Credentials file not found: {path}\n"
            f"Create {path} with {PARIS_API_KEY_ENV} and {PARIS_BASE_URL_ENV}."
        )
    env = _parse_env_file(path)

    required = [PARIS_API_KEY_ENV, PARIS_BASE_URL_ENV]
    missing = [k for k in required if not env.get(k)]
    if missing:
        raise ValueError(
            f"Missing required env vars in {path}: {', '.join(missing)}"
        )

    return env


def get_env(store: str, key: str, default: Optional[str] = None) -> Optional[str]:
    """Get a single env var for a store."""
    env = load_store_env(store)
    return env.get(key, default)


def get_paris_api_key(store: str) -> str:
    """Get the PARIS_API_KEY for a store (from the store credentials env file)."""
    val = get_env(store, PARIS_API_KEY_ENV)
    if not val:
        raise ValueError(f"PARIS_API_KEY not found for store '{store}'")
    return val


def get_paris_base_url(store: str) -> str:
    """Get the PARIS_BASE_URL for a store (from the store credentials env file)."""
    val = get_env(store, PARIS_BASE_URL_ENV)
    if not val:
        raise ValueError(f"PARIS_BASE_URL not found for store '{store}'")
    return val


def get_pim_bff_apikey(store: str) -> str:
    """Get the PIM BFF apikey for a store.

    PIM BFF API key 不再是平台级固定常量：必须从 store 的 credentials env 文件
    的 ``PARIS_PIM_BFF_API_KEY`` 读取，缺失即报错（纳入必填校验）。
    """
    path = credentials_path(store)
    env = load_store_env(store)
    val = env.get(PARIS_PIM_BFF_API_KEY_ENV)
    if not val:
        raise ValueError(
            f"{PARIS_PIM_BFF_API_KEY_ENV} not found for store '{store}': {path}\n"
            f"Add {PARIS_PIM_BFF_API_KEY_ENV}=<pim_bff_api_key> to {path}."
        )
    return val


def get_pim_bff_base_url(store: str) -> str:
    """Get the PIM BFF base URL for a store.

    Precedence: ``PARIS_PIM_BFF_BASE_URL`` in the store credentials env file,
    otherwise the documented default endpoint. 端点非凭证；默认值仅服务旧 store
    兼容，V2 组合应显式注入 base_url。
    """
    env = load_store_env(store)
    return env.get(PARIS_PIM_BFF_BASE_URL_ENV) or PIM_BFF_BASE_URL_DEFAULT
