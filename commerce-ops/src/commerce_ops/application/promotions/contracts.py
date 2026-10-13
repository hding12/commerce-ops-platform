"""Ports for promotion persistence and Mercado gateway."""

from typing import Any, ContextManager, Protocol


class PromotionsGateway(Protocol):
    def catalog(
        self, account: Any, cursor: str | None = None, limit: int = 20
    ) -> dict[str, Any]: ...
    def inspect(self, account: Any, item_id: str) -> dict[str, Any]: ...
    def write(
        self,
        account: Any,
        item_id: str,
        action: str,
        promotion: dict[str, Any],
        parameters: dict[str, Any],
    ) -> dict[str, Any]: ...


class PromotionsStore(Protocol):
    def execution_guard(self, plan_id: str) -> ContextManager[None]: ...

    def save_plan(
        self,
        context: Any,
        plan: dict[str, Any],
        *,
        actor: str,
        idempotency_key: str,
        fingerprint: str,
        write_gate: Any,
    ) -> dict[str, Any]: ...
    def get_plan(self, plan_id: str) -> dict[str, Any] | None: ...
    def list_history(
        self, account_key: str, limit: int = 50
    ) -> list[dict[str, Any]]: ...
    def confirm_plan(
        self,
        context: Any,
        plan_id: str,
        *,
        expected_version: int,
        idempotency_key: str,
        fingerprint: str,
        now: str,
        write_gate: Any,
    ) -> dict[str, Any]: ...
    def claim_next(
        self, context: Any, plan_id: str, *, now: str, write_gate: Any
    ) -> dict[str, Any] | None: ...
    def finish_row(
        self,
        context: Any,
        plan_id: str,
        row_id: str,
        *,
        state: str,
        reason: str | None,
        observed: dict[str, Any] | None,
        now: str,
        release_lock: bool,
        write_gate: Any,
    ) -> dict[str, Any]: ...
    def reconcile_row(
        self,
        context: Any,
        plan_id: str,
        row_id: str,
        *,
        state: str,
        reason: str | None,
        observed: dict[str, Any] | None,
        now: str,
        release_lock: bool,
        write_gate: Any,
    ) -> dict[str, Any]: ...
    def authorize_unknown_retry(
        self,
        context: Any,
        plan_id: str,
        row_id: str,
        *,
        expected_version: int,
        idempotency_key: str,
        fingerprint: str,
        fresh_fingerprint: str,
        observed: dict[str, Any],
        promotion: dict[str, Any],
        confirmed_at: str,
        reason: str,
        write_gate: Any,
    ) -> dict[str, Any]: ...
