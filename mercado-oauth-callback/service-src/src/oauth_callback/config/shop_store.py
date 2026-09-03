from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from pydantic import BaseModel


class ShopConfig(BaseModel):
    shop_key: str
    shop_name: str
    site_id: str
    enabled: bool
    redirect_path: str
    expected_state: str
    updated_at: str | None = None


def _shops_dir(runtime_dir: Path) -> Path:
    return runtime_dir / "config" / "shops"


def _shop_path(runtime_dir: Path, shop_key: str) -> Path:
    return _shops_dir(runtime_dir) / f"{shop_key}.json"


def load_shop_config(runtime_dir: Path, shop_key: str) -> ShopConfig:
    path = _shop_path(runtime_dir, shop_key)
    if not path.exists():
        raise FileNotFoundError(f"shop config not found: {shop_key}")
    return ShopConfig.model_validate_json(path.read_text(encoding="utf-8"))


def save_shop_config(runtime_dir: Path, config: ShopConfig) -> Path:
    path = _shop_path(runtime_dir, config.shop_key)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = config.model_copy(update={"updated_at": datetime.now(timezone.utc).isoformat()})
    path.write_text(json.dumps(payload.model_dump(), ensure_ascii=False, indent=2), encoding="utf-8")
    return path
