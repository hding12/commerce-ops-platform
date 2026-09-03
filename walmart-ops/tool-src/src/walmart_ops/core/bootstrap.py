from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from walmart_ops.runtime.paths import (
    app_secret_path,
    store_state_dir,
    listing_drafts_dir,
    feeds_dir,
    remote_items_dir,
    inventory_sync_dir,
    price_sync_dir,
    orders_dir,
    order_cursor_path,
    reports_dir,
    spec_cache_dir,
)
from walmart_ops.runtime.store_state import write_json


def bootstrap_state_dir(store_key: str, workspace_dir: str | None = None) -> dict[str, Any]:
    """Create the full workspace state directory tree for *store_key*.

    Returns a dict describing what was created.
    """
    created: list[str] = []

    subdirs = [
        ("secrets", store_secrets_dir := app_secret_path(store_key, workspace_dir).parent),
        ("state-root", store_state_dir(store_key, workspace_dir)),
        ("listing-drafts", listing_drafts_dir(store_key, workspace_dir=workspace_dir)),
        ("feeds", feeds_dir(store_key, workspace_dir=workspace_dir)),
        ("remote-items", remote_items_dir(store_key, workspace_dir)),
        ("inventory-sync", inventory_sync_dir(store_key, workspace_dir=workspace_dir)),
        ("price-sync", price_sync_dir(store_key, workspace_dir=workspace_dir)),
        ("orders", orders_dir(store_key, workspace_dir=workspace_dir)),
        ("cursors", order_cursor_path(store_key, workspace_dir=workspace_dir).parent),
        ("reports", reports_dir(store_key, workspace_dir)),
        ("spec-cache", spec_cache_dir(store_key, workspace_dir)),
        ("specs", spec_cache_dir(store_key, workspace_dir) / "specs"),
    ]

    for label, path in subdirs:
        path.mkdir(parents=True, exist_ok=True)
        created.append(str(path))

    # Write a README for the state directory
    _write_state_readme(store_key, workspace_dir)

    return {
        "store_key": store_key,
        "workspace_dir": str(store_state_dir(store_key, workspace_dir).parent.parent),
        "directories_created": created,
    }


def _write_state_readme(store_key: str, workspace_dir: str | None = None) -> None:
    """Write the README.md inside the state directory."""
    readme_path = store_state_dir(store_key, workspace_dir) / "README.md"
    content = f"""# `state/{store_key}` — walmart-ops 运行状态

此目录存储 Walmart Chile 渠道运行时的所有持久化状态。

## 目录结构

- `walmart-token.json` 或 `walmart-token.<environment>.json` — 缓存的 OAuth2 access token（按环境隔离）
- `listing-drafts/` — 渠道上架草稿
- `feeds/` — feed 提交记录与状态快照
- `remote-items/` — Walmart 平台侧 item 状态
- `inventory-sync/` — 库存同步记录
- `price-sync/` — 价格同步记录
- `orders/` — 订单拉取与 acknowledge 记录
- `cursors/` — 增量拉取游标
- `reports/` — 诊断报告与审计日志
- `spec-cache/` 或 `spec-cache/<environment>/` — taxonomy 树与 spec 文档缓存（按环境隔离）

## 使用原则

- 所有状态文件都是可读、可回放、可审计的 JSON。
- 不应手工编辑 token 缓存文件，使用 `walmart-ops auth token` 刷新。
- 不应手工删除状态文件而不先确认对应渠道状态。
"""
    readme_path.parent.mkdir(parents=True, exist_ok=True)
    if not readme_path.exists():
        readme_path.write_text(content, encoding="utf-8")
