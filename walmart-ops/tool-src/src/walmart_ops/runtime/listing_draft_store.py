from __future__ import annotations

from typing import Any

from walmart_ops.runtime.paths import listing_drafts_dir
from walmart_ops.runtime.store_state import read_json, write_json, json_exists


class ListingDraftStore:
    """Persistent store for Walmart listing drafts.

    Drafts live under ``workspace/state/<store_key>/``.
    When *environment* is given, scoped per environment
    (``listing-drafts/<environment>/``) so prod/sandbox never collide.
    """

    def __init__(
        self,
        store_key: str,
        environment: str | None = None,
        workspace_dir: str | None = None,
    ) -> None:
        self._store_key = store_key
        self._environment = environment
        self._workspace_dir = workspace_dir

    # ── Draft paths ───────────────────────────────────────────────────

    def _draft_path(self, product_key: str) -> Any:
        return listing_drafts_dir(self._store_key, self._environment, self._workspace_dir) / f"{product_key}.json"

    # ── CRUD ───────────────────────────────────────────────────────────

    def exists(self, product_key: str) -> bool:
        return json_exists(self._draft_path(product_key))

    def read(self, product_key: str) -> dict[str, Any]:
        path = self._draft_path(product_key)
        if not path.exists():
            raise FileNotFoundError(f"No listing draft for {product_key} at {path}")
        return read_json(path)

    def write(self, product_key: str, draft: dict[str, Any]) -> None:
        path = self._draft_path(product_key)
        write_json(path, draft)

    def list_keys(self) -> list[str]:
        drafts_dir = listing_drafts_dir(self._store_key, self._environment, self._workspace_dir)
        if not drafts_dir.exists():
            return []
        return sorted(
            f.stem for f in sorted(drafts_dir.iterdir()) if f.suffix == ".json"
        )
