from __future__ import annotations

from typing import Any

from walmart_ops.runtime.paths import feeds_global_pilot_dir
from walmart_ops.runtime.store_state import json_exists, read_json, write_json


class GlobalPilotFeedStateStore:
    """Persistent store for isolated Walmart Global pilot feed state."""

    def __init__(
        self,
        store_key: str,
        environment: str | None = None,
        workspace_dir: str | None = None,
    ) -> None:
        self._store_key = store_key
        self._environment = environment
        self._workspace_dir = workspace_dir

    def _feed_path(self, product_key: str) -> Any:
        return (
            feeds_global_pilot_dir(
                self._store_key, self._environment, self._workspace_dir
            )
            / f"{product_key}.json"
        )

    def exists(self, product_key: str) -> bool:
        return json_exists(self._feed_path(product_key))

    def read(self, product_key: str) -> dict[str, Any]:
        path = self._feed_path(product_key)
        if not path.exists():
            raise FileNotFoundError(
                f"No global pilot feed state for {product_key} at {path}"
            )
        return read_json(path)

    def write(self, product_key: str, state: dict[str, Any]) -> None:
        write_json(self._feed_path(product_key), state)

    @staticmethod
    def new_submission(
        product_key: str,
        feed_type: str,
        feed_id: str | None = None,
    ) -> dict[str, Any]:
        return {
            "submission_mode": "global_pilot",
            "product_key": product_key,
            "feed_type": feed_type,
            "feed_id": feed_id,
            "status": "submitted" if feed_id else "draft",
            "errors": [],
            "status_checks": [],
        }
