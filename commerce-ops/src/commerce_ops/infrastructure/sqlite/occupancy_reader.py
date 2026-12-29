"""历史占用只读查询。"""
from __future__ import annotations

import sqlite3
from collections.abc import Sequence

from commerce_ops.application.inventory.allocation import (
    ChannelAllocation,
)

from .allocation_repository import (
    _allocation_rows_for_sku,
    _clean_key,
    _require_schema,
    _storage_error,
)
from .database import SQLiteDatabase
class SQLiteOccupancyReader:
    def __init__(self, database: SQLiteDatabase) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise TypeError("database must be a SQLiteDatabase instance")
        self._database = database

    # ------------------------------------------------------------ 只读

    def get_allocations(self, internal_sku: object) -> Sequence[ChannelAllocation]:
        """返回该 SKU 的全部占用行（channel_account_key 升序，确定性）。"""
        sku = _clean_key(internal_sku, field="internal_sku")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                return _allocation_rows_for_sku(conn, sku)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()
