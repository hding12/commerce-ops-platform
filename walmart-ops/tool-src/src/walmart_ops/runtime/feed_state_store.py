from __future__ import annotations

from typing import Any

from walmart_ops.runtime.paths import feeds_dir
from walmart_ops.runtime.store_state import read_json, write_json, json_exists


class FeedStateStore:
    """Persistent store for Walmart feed submission state.

    Each feed submission has its own state file under
    ``workspace/state/<store_key>/feeds/<product_key>.json``.
    When *environment* is given, scoped per environment
    (``feeds/<environment>/``) so prod/sandbox never collide.

    The state tracks feed lifecycle:
    ``draft → submitted → received → in_progress → processed/error``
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

    # ── Path ───────────────────────────────────────────────────────────

    def _feed_path(self, product_key: str) -> Any:
        return feeds_dir(self._store_key, self._environment, self._workspace_dir) / f"{product_key}.json"

    # ── CRUD ───────────────────────────────────────────────────────────

    def exists(self, product_key: str) -> bool:
        return json_exists(self._feed_path(product_key))

    def read(self, product_key: str) -> dict[str, Any]:
        path = self._feed_path(product_key)
        if not path.exists():
            raise FileNotFoundError(f"No feed state for {product_key} at {path}")
        return read_json(path)

    def write(self, product_key: str, state: dict[str, Any]) -> None:
        path = self._feed_path(product_key)
        write_json(path, state)

    def list_keys(self) -> list[str]:
        fd = feeds_dir(self._store_key, self._environment, self._workspace_dir)
        if not fd.exists():
            return []
        return sorted(f.stem for f in sorted(fd.iterdir()) if f.suffix == ".json")

    # ── Convenience builders ───────────────────────────────────────────

    @staticmethod
    def new_submission(
        product_key: str,
        feed_type: str,
        feed_id: str | None = None,
    ) -> dict[str, Any]:
        """Create a new feed state dict.

        Start with ``submitted`` status; update as polling progresses.
        """
        return {
            "product_key": product_key,
            "feed_type": feed_type,
            "feed_id": feed_id,
            "status": "submitted" if feed_id else "draft",
            "errors": [],
            "item_status": None,
            "status_checks": [],
        }
