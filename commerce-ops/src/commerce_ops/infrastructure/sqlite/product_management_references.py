"""Product-scoped channel history reads for management archive blockers."""

from __future__ import annotations

import sqlite3
from typing import Any

from commerce_ops.application.contracts.errors import InvalidStateError

from .database import SQLiteDatabase


class SQLiteProductManagementReferenceQuery:
    """Read only the target product's plan/listing identities, never full payloads."""

    def __init__(self, database: SQLiteDatabase) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise TypeError("database must be a SQLiteDatabase instance")
        self._database = database

    def list_product_references(self, product_key: str) -> dict[str, tuple[dict[str, str], ...]]:
        if not isinstance(product_key, str) or not product_key:
            raise InvalidStateError("channel references are unavailable", details={"reason": "reference_store_invalid"})
        conn = self._database.connect()
        try:
            plan_rows = conn.execute(
                "SELECT plan_id, channel_account_key, product_key FROM listing_plans "
                "WHERE product_key = ? ORDER BY channel_account_key, plan_id",
                (product_key,),
            ).fetchall()
            listing_rows = conn.execute(
                "SELECT listing_key, channel_account_key, product_key FROM channel_listings "
                "WHERE product_key = ? ORDER BY channel_account_key, listing_key",
                (product_key,),
            ).fetchall()
            plans = tuple(self._row(row, "plan_id", product_key) for row in plan_rows)
            listings = tuple(self._row(row, "listing_key", product_key) for row in listing_rows)
            return {"plans": plans, "listings": listings}
        except sqlite3.Error as exc:
            raise InvalidStateError("channel references are unavailable", details={"reason": "reference_store_invalid"}) from exc
        finally:
            conn.close()

    @staticmethod
    def _row(row: Any, identity: str, expected_product_key: str) -> dict[str, str]:
        account_key = row["channel_account_key"]
        product_key = row["product_key"]
        record_id = row[identity]
        if (not isinstance(account_key, str) or not account_key or product_key != expected_product_key
                or not isinstance(record_id, str) or not record_id):
            raise InvalidStateError("channel references are unavailable", details={"reason": "reference_store_invalid"})
        return {"channel_account_key": account_key, "product_key": product_key, identity: record_id}


__all__ = ["SQLiteProductManagementReferenceQuery"]
