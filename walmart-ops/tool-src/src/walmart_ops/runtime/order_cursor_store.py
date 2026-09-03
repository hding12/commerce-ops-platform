from __future__ import annotations

from typing import Any

from walmart_ops.runtime.paths import order_cursor_path
from walmart_ops.runtime.store_state import read_json, write_json, json_exists


class OrderCursorStore:
    """Persistent cursor for incremental order pulls.

    Tracks the last successful pull timestamp so subsequent pulls only
    fetch new orders created after that time.
    """

    def __init__(
        self,
        store_key: str,
        environment: str | None = None,
        workspace_dir: str | None = None,
    ) -> None:
        self._cursor_path = order_cursor_path(store_key, environment, workspace_dir)

    # ── Read / Write ───────────────────────────────────────────────────

    def read(self) -> dict[str, Any]:
        """Read the current cursor state.

        Returns a dict with at least ``last_pull_at``, or an empty
        dict if no cursor exists.
        """
        if not json_exists(self._cursor_path):
            return {}
        return read_json(self._cursor_path)

    def write(self, cursor: dict[str, Any]) -> None:
        write_json(self._cursor_path, cursor)

    def update_last_pull(self, timestamp: str) -> None:
        """Set the last pull timestamp and persist."""
        self.write({"last_pull_at": timestamp})

    def last_pull_at(self) -> str | None:
        """Return the last pull timestamp, or None."""
        state = self.read()
        return state.get("last_pull_at")
