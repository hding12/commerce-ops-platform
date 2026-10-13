"""Costing ports and immutable result contracts."""

from __future__ import annotations

from typing import Any, Protocol


class CostingGatewayError(Exception):
    """A safe external quote failure; it carries no URL, credential or response body."""


class CostingGateway(Protocol):
    def quote(self, account: Any, inputs: dict[str, Any]) -> dict[str, Any]: ...


class CostingStore(Protocol):
    def list_rules(self, account_key: str) -> dict[str, Any] | None: ...
    def save_rules(self, **kwargs: Any) -> dict[str, Any]: ...
    def save_calculation(self, **kwargs: Any) -> dict[str, Any]: ...
    def latest(self, account_key: str, subject_key: str, scenario: str) -> dict[str, Any] | None: ...
    def history(self, account_key: str, subject_key: str, scenario: str, limit: int) -> list[dict[str, Any]]: ...
    def listing_estimates(self, account_key: str, item_ids: list[str]) -> list[dict[str, Any]]: ...


class CostSourceResolver(Protocol):
    def resolve(self, context: Any, account: Any, subject: dict[str, Any], inputs: dict[str, Any]) -> dict[str, Any]: ...
    def validate_current(self, context: Any, account: Any, snapshot: dict[str, Any]) -> bool: ...


__all__ = ["CostingGateway", "CostingGatewayError", "CostingStore", "CostSourceResolver"]
