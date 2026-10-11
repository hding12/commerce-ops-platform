"""Admin-only, one-contract Promotions write verification workflow.

This module deliberately does not model Promotions as a Channel Listing submission.
It records a permanent intent before a single outbound call and never repeats a claim.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping, Protocol

from commerce_ops.application.audit import AuditEvent, AuditResult
from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import (
    ConflictError, InvalidArgumentError, InvalidStateError, PermissionDeniedError,
)

_IDENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_ITEM = re.compile(r"MLC[0-9]{1,24}\Z")
_SELLER = re.compile(r"[0-9]{1,24}\Z")
_STEPS = ("join", "modify", "exit")
_WRITE_OPERATION = "promotions.test.write"


@dataclass(frozen=True, slots=True)
class PromotionTestContract:
    channel_account_key: str
    seller_id: str
    item_id: str
    promotion_id: str
    promotion_type: str
    original_price: int
    join_price: int
    modify_price: int
    valid_until: datetime
    contract_hash: str
    run_id: str

    @classmethod
    def from_mapping(cls, value: object, *, now: datetime | None = None) -> "PromotionTestContract":
        keys = {"version", "channel_account_key", "seller_id", "item_id", "promotion_id",
                "promotion_type", "original_price", "join_price", "modify_price", "valid_until"}
        if not isinstance(value, Mapping) or set(value) != keys or value.get("version") != 1:
            raise InvalidArgumentError("authorization contract schema is invalid", details={"reason": "contract_schema_invalid"})
        account, seller, item, promotion = (value.get(k) for k in ("channel_account_key", "seller_id", "item_id", "promotion_id"))
        if not isinstance(account, str) or not _IDENT.fullmatch(account):
            raise InvalidArgumentError("authorization contract identity is invalid", details={"field": "channel_account_key", "reason": "invalid_value"})
        if not isinstance(seller, str) or not _SELLER.fullmatch(seller):
            raise InvalidArgumentError("authorization contract identity is invalid", details={"field": "seller_id", "reason": "invalid_value"})
        if not isinstance(item, str) or not _ITEM.fullmatch(item):
            raise InvalidArgumentError("authorization contract identity is invalid", details={"field": "item_id", "reason": "invalid_value"})
        if not isinstance(promotion, str) or not re.fullmatch(r"P-MLC[0-9]{1,24}", promotion):
            raise InvalidArgumentError("authorization contract identity is invalid", details={"field": "promotion_id", "reason": "invalid_value"})
        if value.get("promotion_type") != "DEAL":
            raise InvalidArgumentError("only DEAL promotions are supported", details={"field": "promotion_type", "reason": "unsupported_value"})
        prices = [value.get(k) for k in ("original_price", "join_price", "modify_price")]
        if any(isinstance(p, bool) or not isinstance(p, int) or not 1 <= p <= 10_000_000 for p in prices):
            raise InvalidArgumentError("authorization prices are invalid", details={"field": "prices", "reason": "invalid_value"})
        original, joined, modified = prices
        if not original > joined > modified:
            raise InvalidArgumentError("authorized prices must decrease at each step", details={"field": "prices", "reason": "invalid_sequence"})
        raw_expiry = value.get("valid_until")
        if not isinstance(raw_expiry, str):
            raise InvalidArgumentError("authorization expiry is invalid", details={"field": "valid_until", "reason": "invalid_value"})
        try:
            expiry = datetime.fromisoformat(raw_expiry.replace("Z", "+00:00"))
        except ValueError as exc:
            raise InvalidArgumentError("authorization expiry is invalid", details={"field": "valid_until", "reason": "invalid_value"}) from exc
        if expiry.tzinfo is None or expiry.utcoffset() is None:
            raise InvalidArgumentError("authorization expiry is invalid", details={"field": "valid_until", "reason": "invalid_value"})
        canonical = json.dumps(dict(value), ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode()
        digest = hashlib.sha256(canonical).hexdigest()
        return cls(account, seller, item, promotion, "DEAL", original, joined, modified,
                   expiry, digest, "pt-" + digest[:24])


class Accounts(Protocol):
    def get_account(self, key: str) -> Any: ...


class AuditRepository(Protocol):
    def get(self, event_id: str) -> AuditEvent | None: ...
    def append(self, event: AuditEvent) -> None: ...


class Gateway(Protocol):
    def inspect(self, contract: PromotionTestContract, account: Any) -> Mapping[str, Any]: ...
    def write(self, contract: PromotionTestContract, account: Any, step: str) -> int: ...


class PromotionsWriteProbe:
    def __init__(self, *, accounts: Accounts, audit: AuditRepository, write_gate: object,
                 gateway: Gateway, clock: object | None = None) -> None:
        for dependency, methods in ((accounts, ("get_account",)), (audit, ("get", "append")),
                                    (write_gate, ("require_write_allowed",)),
                                    (gateway, ("inspect", "write"))):
            if any(not callable(getattr(dependency, method, None)) for method in methods):
                raise TypeError("invalid Promotions write probe dependency")
        self._accounts, self._audit, self._gate, self._gateway = accounts, audit, write_gate, gateway
        self._clock = clock if callable(clock) else lambda: datetime.now(timezone.utc)

    def execute(self, context: ExecutionContext, contract: PromotionTestContract, step: str,
                *, confirm: bool) -> dict[str, Any]:
        self._require_admin_cli(context)
        if not isinstance(contract, PromotionTestContract):
            raise InvalidArgumentError("authorization contract is invalid", details={"reason": "contract_invalid"})
        if step not in _STEPS:
            raise InvalidArgumentError("unsupported Promotions step", details={"field": "step", "reason": "invalid_value"})
        if confirm is not True:
            raise PermissionDeniedError("explicit confirmation is required", details={"reason": "confirmation_required"})
        self._gate.require_write_allowed(context, _WRITE_OPERATION)
        account = self._accounts.get_account(contract.channel_account_key)
        if account is None or getattr(getattr(account, "channel", None), "value", None) != "mercado_libre" or getattr(getattr(account, "status", None), "value", None) != "enabled":
            raise InvalidArgumentError("authorized Mercado Libre account is unavailable", details={"reason": "account_not_enabled"})
        configured_seller = (getattr(account, "config_profile", None) or {}).get("seller_id")
        if configured_seller is not None and str(configured_seller) != contract.seller_id:
            raise InvalidArgumentError("authorized seller does not match account configuration", details={"reason": "account_identity_mismatch"})
        prior = self._step_outcome(contract, step)
        if prior is not None:
            return {"run_id": contract.run_id, "step": step, "state": prior, "replayed": True}
        if step in {"join", "modify"} and contract.valid_until <= self._clock():
            raise InvalidArgumentError("authorization contract is expired", details={"field": "valid_until", "reason": "expired"})
        if self._event(contract, step, "intent") is not None:
            raise InvalidStateError("this Promotions step was already claimed; reconcile before proceeding", details={"reason": "claim_already_exists"})
        compensation_exit = step == "exit" and self._allow_compensation_exit(contract)
        self._require_prior_success(contract, step, compensation_exit=compensation_exit)
        snapshot = self._safe_snapshot(self._gateway.inspect(contract, account), contract)
        self._verify_precondition(contract, step, snapshot, compensation_exit=compensation_exit)
        request = {"step": step, "target_price": self._target_price(contract, step),
                   "item": contract.item_id, "promotion": contract.promotion_id,
                   "promotion_type": contract.promotion_type}
        request_hash = _hash(request)
        expected_fingerprint = _hash(_critical(snapshot))
        intent = self._event_doc(context, contract, step, "intent", AuditResult.SUCCESS,
            {"state": "SENDING", "contract_hash": contract.contract_hash,
             "request_hash": request_hash, "expected_remote_fingerprint": expected_fingerprint,
             "target_price": request["target_price"]})
        try:
            self._audit.append(intent)
        except ConflictError:
            raise InvalidStateError("this Promotions step was already claimed; reconcile before proceeding", details={"reason": "claim_already_exists"}) from None

        # Recheck the persistent gate immediately before the external request. If it
        # closes after claim, record a known no-send outcome; never invoke the API.
        try:
            self._gate.require_write_allowed(context, _WRITE_OPERATION)
        except Exception:
            self._append_result(context, contract, step, "FAILED", "maintenance_gate_closed_before_send", None, request_hash)
            return {"run_id": contract.run_id, "step": step, "state": "FAILED", "no_remote_side_effect": True}
        try:
            status = self._gateway.write(contract, account, step)
        except Exception as exc:
            details = getattr(exc, "details", {})
            status = getattr(exc, "http_status", None)
            if status is None and isinstance(details, Mapping):
                status = details.get("http_status")
            no_effect = getattr(exc, "known_no_effect", False) or (isinstance(status, int) and 400 <= status < 500)
            state = "FAILED" if no_effect else "UNKNOWN"
            code = getattr(exc, "safe_code", None) or ("platform_permission_denied" if status in (401, 403) else "http_error" if no_effect else "request_outcome_unknown")
            self._append_result(context, contract, step, state, code, status, request_hash)
            return {"run_id": contract.run_id, "step": step, "state": state, "http_status": status, "error_code": code}
        # A 2xx is only a transport fact. A write is successful after independent GET verification.
        try:
            observed = self._safe_snapshot(self._gateway.inspect(contract, account), contract)
            self._verify_postcondition(contract, step, observed)
        except Exception:
            observed = None
            state, code = "UNKNOWN", "post_write_verification_failed"
        else:
            state, code = "SUCCEEDED", "verified"
        observed_hash = _hash(_critical(observed)) if observed is not None else None
        try:
            self._append_result(context, contract, step, state, code, status, request_hash, observed_hash)
        except Exception:
            # Durable intent remains SENDING. A later invocation can only reconcile.
            return {"run_id": contract.run_id, "step": step, "state": "UNKNOWN", "http_status": status,
                    "error_code": "result_audit_unavailable"}
        return {"run_id": contract.run_id, "step": step, "state": state, "http_status": status,
                "error_code": None if state == "SUCCEEDED" else code}

    def reconcile(self, context: ExecutionContext, contract: PromotionTestContract, step: str) -> dict[str, Any]:
        self._require_admin_cli(context)
        if not isinstance(contract, PromotionTestContract) or step not in _STEPS:
            raise InvalidArgumentError("reconciliation request is invalid", details={"reason": "invalid_value"})
        intent = self._event(contract, step, "intent")
        if intent is None:
            raise InvalidStateError("Promotions step has no persisted send intent", details={"reason": "intent_not_found"})
        current = self._step_outcome(contract, step)
        if current == "SUCCEEDED":
            return {"run_id": contract.run_id, "step": step, "state": "SUCCEEDED", "replayed": True}
        try:
            account = self._accounts.get_account(contract.channel_account_key)
            if account is None:
                raise InvalidStateError("authorized account is unavailable", details={"reason": "account_not_enabled"})
            snapshot = self._safe_snapshot(self._gateway.inspect(contract, account), contract)
            self._verify_postcondition(contract, step, snapshot)
            state, code = "SUCCEEDED", "reconciled_verified"
        except Exception:
            snapshot = None
            state = "UNKNOWN"
            code = "reconciliation_unresolved"
        fingerprint = _hash(_critical(snapshot)) if snapshot is not None else "unavailable"
        phase = "reconcile-success" if state == "SUCCEEDED" else "reconcile-not-applied" if code == "reconciled_not_applied" else "reconcile-" + fingerprint[:16]
        event = AuditEvent.from_context(context, event_id=self._event_id(contract, step, phase), action=f"promotions.test.{step}.reconcile",
            object_type="promotions.test", object_id=contract.run_id,
            result=AuditResult.SUCCESS if state == "SUCCEEDED" else AuditResult.FAILURE,
            change_summary={"step": step, "state": state, "contract_hash": contract.contract_hash,
                            "observed_fingerprint": fingerprint, "safe_code": code},
            reason="read-only remote state reconciliation", occurred_at=self._clock())
        try:
            self._audit.append(event)
        except ConflictError:
            pass  # same observed state has already been durably recorded
        return {"run_id": contract.run_id, "step": step, "state": state, "observed_fingerprint": fingerprint}

    def _require_prior_success(self, contract: PromotionTestContract, step: str, *, compensation_exit: bool = False) -> None:
        index = _STEPS.index(step)
        if index == 0:
            return
        if step == "exit" and compensation_exit:
            if self._step_outcome(contract, "join") != "SUCCEEDED":
                raise InvalidStateError("verified join is required before cleanup exit", details={"reason": "step_order_blocked"})
            return
        if self._step_outcome(contract, _STEPS[index - 1]) != "SUCCEEDED":
            raise InvalidStateError("previous authorized Promotions step is not verified", details={"reason": "step_order_blocked"})

    def _allow_compensation_exit(self, contract: PromotionTestContract) -> bool:
        if self._step_outcome(contract, "join") != "SUCCEEDED":
            return False
        if self._event(contract, "modify", "intent") is None:
            return True
        if self._step_outcome(contract, "modify") != "FAILED":
            return False
        if self._event(contract, "modify", "reconcile-not-applied") is not None:
            return True
        result = self._event(contract, "modify", "result")
        summary = result.change_summary if result is not None else None
        return (isinstance(summary, Mapping) and summary.get("state") == "FAILED"
                and summary.get("safe_code") in {"http_error", "platform_permission_denied", "maintenance_gate_closed_before_send"}
                and summary.get("http_status") in (None, 400, 401, 403, 404, 409, 422))

    @staticmethod
    def _matches_joined_state(contract: PromotionTestContract, snapshot: Mapping[str, Any]) -> bool:
        return (snapshot["promotion_item_present"] is True
                and snapshot["promotion_price"] == contract.join_price
                and snapshot["sale_price"] == contract.join_price)

    def _step_outcome(self, contract: PromotionTestContract, step: str) -> str | None:
        result = self._event(contract, step, "result")
        if result is not None:
            summary = result.change_summary
            if isinstance(summary, Mapping) and summary.get("state") in {"SUCCEEDED", "FAILED", "UNKNOWN"}:
                if summary["state"] != "UNKNOWN":
                    return str(summary["state"])
        reconciled = self._event(contract, step, "reconcile-success")
        if reconciled is not None:
            return "SUCCEEDED"
        if self._event(contract, step, "reconcile-not-applied") is not None:
            return "FAILED"
        return None

    def _event(self, contract: PromotionTestContract, step: str, phase: str) -> AuditEvent | None:
        return self._audit.get(self._event_id(contract, step, phase))

    def _event_id(self, contract: PromotionTestContract, step: str, phase: str) -> str:
        return f"promotions-test-{contract.contract_hash[:32]}-{step}-{phase}"

    def _event_doc(self, context: ExecutionContext, contract: PromotionTestContract, step: str,
                   phase: str, result: AuditResult, summary: Mapping[str, Any]) -> AuditEvent:
        return AuditEvent.from_context(context, event_id=self._event_id(contract, step, phase),
            action=f"promotions.test.{step}.{phase}", object_type="promotions.test",
            object_id=contract.run_id, result=result, change_summary=summary,
            reason=f"authorized one-time Promotions {step} request", occurred_at=self._clock())

    def _append_result(self, context: ExecutionContext, contract: PromotionTestContract, step: str,
                       state: str, code: str, status: int | None, request_hash: str,
                       observed_hash: str | None = None) -> None:
        event = self._event_doc(context, contract, step, "result", AuditResult.SUCCESS if state == "SUCCEEDED" else AuditResult.FAILURE,
            {"state": state, "safe_code": code, "http_status": status, "request_hash": request_hash,
             "contract_hash": contract.contract_hash, "observed_fingerprint": observed_hash})
        self._audit.append(event)

    @staticmethod
    def _safe_snapshot(value: object, contract: PromotionTestContract) -> Mapping[str, Any]:
        if not isinstance(value, Mapping):
            raise InvalidStateError("Promotions snapshot is invalid", details={"reason": "snapshot_invalid"})
        required = {"seller_id", "site_id", "item_seller_id", "item_site_id", "item_status",
                    "item_price", "sale_price", "promotion_id", "promotion_type",
                    "promotion_status", "promotion_start", "promotion_end", "promotion_item_present", "promotion_price",
                    "candidate", "min_discounted_price", "max_discounted_price"}
        if not required.issubset(value):
            raise InvalidStateError("Promotions snapshot is incomplete", details={"reason": "snapshot_incomplete"})
        if not isinstance(value["candidate"], bool) or not isinstance(value["promotion_item_present"], bool):
            raise InvalidStateError("Promotions membership state is unknown", details={"reason": "promotion_state_unknown"})
        if (str(value["seller_id"]) != contract.seller_id or value["site_id"] != "MLC"
                or str(value["item_seller_id"]) != contract.seller_id or value["item_site_id"] != "MLC"
                or value["promotion_id"] != contract.promotion_id or value["promotion_type"] != "DEAL"):
            raise InvalidStateError("remote account, item or promotion identity changed", details={"reason": "remote_identity_mismatch"})
        return {key: value[key] for key in required}

    def _verify_precondition(self, contract: PromotionTestContract, step: str, s: Mapping[str, Any], *, compensation_exit: bool = False) -> None:
        end = s["promotion_end"]
        start = s["promotion_start"]
        if step != "exit" and (not isinstance(start, str) or not isinstance(end, str) or not end):
            raise InvalidStateError("promotion end time is unavailable", details={"reason": "promotion_state_unknown"})
        if step != "exit":
            try:
                start_at = datetime.fromisoformat(start.replace("Z", "+00:00"))
                end_at = datetime.fromisoformat(end.replace("Z", "+00:00"))
            except ValueError as exc:
                raise InvalidStateError("promotion end time is invalid", details={"reason": "promotion_state_unknown"}) from exc
            if start_at.tzinfo is None or start_at.utcoffset() is None or end_at.tzinfo is None or end_at.utcoffset() is None:
                raise InvalidStateError("promotion period is invalid", details={"reason": "promotion_state_unknown"})
            if start_at > self._clock():
                raise InvalidStateError("promotion has not started", details={"reason": "promotion_not_started"})
            if end_at <= self._clock():
                raise InvalidStateError("promotion has ended", details={"reason": "promotion_ended"})
        active_promotion_states = {"started", "active"} | ({"candidate"} if step == "join" else set())
        if s["item_status"] != "active" or (step != "exit" and s["promotion_status"] not in active_promotion_states):
            raise InvalidStateError("item or promotion is not active", details={"reason": "promotion_not_active"})
        if step == "join":
            if (s["candidate"] is not True or s["item_price"] != contract.original_price
                    or s["sale_price"] != contract.original_price or s["promotion_item_present"] is True):
                raise ConflictError("item price or promotion membership changed", details={"reason": "precondition_changed"})
            _price_within(s, contract.join_price)
        elif step == "modify":
            if s["promotion_item_present"] is not True or s["promotion_price"] != contract.join_price:
                raise ConflictError("joined promotion state changed", details={"reason": "precondition_changed"})
            # Enrolled DEAL records omit candidate limits. The single contract
            # still fixes the user-approved lower price; Mercado Libre validates
            # its current rules on PUT. Validate limits when they are returned.
            if s["min_discounted_price"] is not None or s["max_discounted_price"] is not None:
                _price_within(s, contract.modify_price)
        elif step == "exit":
            allowed_price = contract.join_price if compensation_exit else contract.modify_price
            if (s["promotion_item_present"] is not True or s["promotion_price"] != allowed_price
                    or s["sale_price"] != allowed_price):
                raise ConflictError("modified promotion state changed", details={"reason": "precondition_changed"})

    @staticmethod
    def _verify_postcondition(contract: PromotionTestContract, step: str, s: Mapping[str, Any]) -> None:
        expected = PromotionsWriteProbe._target_price(contract, step)
        if step == "exit":
            if s["promotion_item_present"] is not False or s["sale_price"] != contract.original_price:
                raise InvalidStateError("promotion exit and restored item price were not verified", details={"reason": "postcondition_unverified"})
        elif s["promotion_item_present"] is not True or s["promotion_price"] != expected or s["sale_price"] != expected:
            raise InvalidStateError("promotion price change was not verified", details={"reason": "postcondition_unverified"})

    @staticmethod
    def _target_price(contract: PromotionTestContract, step: str) -> int | None:
        return {"join": contract.join_price, "modify": contract.modify_price, "exit": None}[step]

    @staticmethod
    def _require_admin_cli(context: object) -> None:
        if not isinstance(context, ExecutionContext) or context.source is not Source.CLI or not context.has_capability(Capability.ADMIN) or context.actor.startswith("machine:"):
            raise PermissionDeniedError("Promotions write probe requires an Admin CLI context", details={"reason": "admin_cli_required"})


def _price_within(snapshot: Mapping[str, Any], price: int) -> None:
    minimum, maximum = snapshot["min_discounted_price"], snapshot["max_discounted_price"]
    if (isinstance(minimum, bool) or not isinstance(minimum, int)
            or isinstance(maximum, bool) or not isinstance(maximum, int)
            or not minimum <= price <= maximum):
        raise InvalidStateError("authorized price is outside the live promotion range", details={"reason": "price_outside_allowed_range"})


def _critical(value: Mapping[str, Any] | None) -> Mapping[str, Any] | None:
    if value is None:
        return None
    return {key: value.get(key) for key in ("seller_id", "site_id", "item_seller_id", "item_site_id",
        "item_status", "item_price", "sale_price", "promotion_id", "promotion_type",
        "promotion_status", "promotion_start", "promotion_end", "promotion_item_present", "promotion_price",
        "candidate", "min_discounted_price", "max_discounted_price")}


def _hash(value: object) -> str:
    data = json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


__all__ = ["PromotionTestContract", "PromotionsWriteProbe"]
