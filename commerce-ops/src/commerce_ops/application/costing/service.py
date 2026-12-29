"""Admin-managed rules and immutable cost estimate snapshots."""

from __future__ import annotations
from commerce_ops.application.api_usage import metered

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Callable

from commerce_ops.application.audit import AuditEvent, AuditResult
from commerce_ops.application.costing.contracts import CostingGatewayError
from commerce_ops.application.channel.accounts import Channel, ChannelAccountStatus
from commerce_ops.application.contracts import Capability, ExecutionContext, PermissionDeniedError, Source
from commerce_ops.application.contracts.errors import ConflictError, InvalidArgumentError, NotFoundError

_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,199}\Z")
_MAX_CLP = Decimal("1000000000000")
_ALLOWED_SUBJECT = frozenset({"kind", "plan_id", "sale_key", "internal_sku", "packaging_id", "packaging_version", "association_id", "item_id", "variation_id", "scenario"})
_ALLOWED_INPUTS = frozenset({"price_clp", "category_id", "listing_type_id", "shipping", "scenario", "item_id", "condition"})
_ALLOWED_SHIPPING = frozenset({"mode", "logistic_type", "condition", "free_shipping", "dimensions"})


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False, default=str).encode()).hexdigest()


def _decimal(value: object, field: str, *, minimum: Decimal = Decimal(0), maximum: Decimal = _MAX_CLP) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, str, Decimal, float)):
        raise InvalidArgumentError("Cost input is invalid", details={"field": field, "reason": "invalid_type"})
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise InvalidArgumentError("Cost input is invalid", details={"field": field, "reason": "invalid_value"}) from None
    if not amount.is_finite() or not minimum <= amount <= maximum:
        raise InvalidArgumentError("Cost input is outside the supported range", details={"field": field, "reason": "out_of_range"})
    return amount


def _clp(value: Decimal) -> int:
    return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _integer_clp(value: object, field: str, *, minimum: Decimal = Decimal(0)) -> Decimal:
    result = _decimal(value, field, minimum=minimum)
    if result != result.to_integral_value():
        raise InvalidArgumentError("CLP values must be whole pesos", details={"field": field, "reason": "fractional_clp"})
    return result


def _token(value: object, field: str) -> str:
    if not isinstance(value, str) or _KEY.fullmatch(value) is None:
        raise InvalidArgumentError("Cost identity is invalid", details={"field": field, "reason": "invalid_value"})
    return value


class CostingService:
    """Application boundary. Network quotes run before persistence transactions."""

    __slots__ = ("_accounts", "_grants", "_gateway", "_store", "_write_gate", "_clock", "_resolver", "_market_archive")

    def __init__(self, accounts: Any, grants: Any, gateway: Any, store: Any, write_gate: Any,
                 clock: Callable[[], datetime] | None = None, source_resolver: Any = None, market_archive=None) -> None:
        self._market_archive = market_archive
        self._accounts, self._grants, self._gateway, self._store = accounts, grants, gateway, store
        self._write_gate, self._clock, self._resolver = write_gate, clock or (lambda: datetime.now(timezone.utc)), source_resolver
        required = ((accounts, ("list_accounts", "get_account")), (grants, ("can_access",)),
                    (gateway, ("quote",)), (store, ("list_rules", "save_rules", "save_calculation", "latest", "history", "listing_estimates")),
                    (write_gate, ("require_write_allowed_in_transaction",)))
        if any(not callable(getattr(dep, method, None)) for dep, methods in required for method in methods):
            raise InvalidArgumentError("Costing dependency is invalid", details={"reason": "dependency_invalid"})
        if source_resolver is None or not callable(getattr(source_resolver, "resolve", None)) or not callable(getattr(source_resolver, "validate_current", None)):
            raise InvalidArgumentError("Cost source resolver is required", details={"reason": "dependency_invalid"})

    def accounts(self, context: ExecutionContext) -> list[dict[str, Any]]:
        self._interactive(context)
        rows = []
        for account in self._accounts.list_accounts():
            key = getattr(account, "channel_account_key", None)
            if getattr(account, "channel", None) != Channel.MERCADO_LIBRE or getattr(account, "status", None) != ChannelAccountStatus.ENABLED:
                continue
            try:
                self._authorize(context, account)
            except PermissionDeniedError:
                continue
            rows.append({"account_key": key, "label": getattr(account, "display_name", key)})
        return rows

    def rules(self, context: ExecutionContext, account_key: object) -> dict[str, Any]:
        account = self._account(context, account_key)
        return self._store.list_rules(account.channel_account_key) or {
            "account_key": account.channel_account_key, "revision": 0, "rules": [],
        }

    def save_rules(self, context: ExecutionContext, account_key: object, rules: object,
                   expected_revision: object, idempotency_key: object) -> dict[str, Any]:
        self._admin(context)
        account = self._account(context, account_key)
        if not isinstance(expected_revision, int) or isinstance(expected_revision, bool) or expected_revision < 0:
            raise InvalidArgumentError("expected_revision is invalid", details={"field": "expected_revision", "reason": "invalid_value"})
        idem = _token(idempotency_key, "idempotency_key")
        normalized = self._normalize_rules(rules)
        fingerprint = _digest({"account_key": account.channel_account_key, "rules": normalized, "expected_revision": expected_revision})
        now = self._now()
        event = AuditEvent.from_context(
            context, event_id=f"cost-rule-{_digest([context.actor, idem])[:40]}",
            action="costing.rules.update", object_type="costing.account_rules", object_id=account.channel_account_key,
            result=AuditResult.SUCCESS, occurred_at=now,
            change_summary={"account_key": account.channel_account_key, "expected_revision": expected_revision,
                            "rule_count": len(normalized), "rules": normalized},
        )
        return self._store.save_rules(context=context, account_key=account.channel_account_key, rules=normalized,
            expected_revision=expected_revision, idempotency_key=idem, fingerprint=fingerprint,
            event=event, occurred_at=now, write_gate=self._write_gate)

    @metered("成本测算", "测算费用")
    def calculate(self, context: ExecutionContext, account_key: object, subject: object,
                  inputs: object, idempotency_key: object) -> dict[str, Any]:
        account = self._account(context, account_key)
        normalized_subject = self._normalize_subject(subject)
        normalized_inputs = self._normalize_inputs(inputs)
        idem = _token(idempotency_key, "idempotency_key")
        resolved = self._normalize_resolved(self._resolver.resolve(context, account, normalized_subject, normalized_inputs))
        effective_inputs = resolved["inputs"]
        if "price_clp" not in effective_inputs:
            raise InvalidArgumentError("Resolved cost inputs must include a price", details={"field": "price_clp", "reason": "missing"})
        price = _integer_clp(effective_inputs["price_clp"], "price_clp", minimum=Decimal(1))
        effective_inputs["price_clp"] = _clp(price)
        scenario = effective_inputs.get("scenario", normalized_subject.get("scenario", "regular"))
        if scenario not in {"regular", "promotion"}:
            raise InvalidArgumentError("Resolved scenario is invalid", details={"field": "scenario", "reason": "invalid_value"})
        if normalized_subject.get("scenario") is not None and normalized_subject["scenario"] != scenario:
            raise InvalidArgumentError("Subject and input scenario disagree", details={"field": "scenario", "reason": "mismatch"})
        effective_inputs["scenario"] = scenario
        rules_row = self._store.list_rules(account.channel_account_key) or {"revision": 0, "rules": []}

        quote = self._quote(account, effective_inputs)

        components = resolved["components"]
        known_cost = sum((
            Decimal(str(row["purchase_cost"]["amount"])) * row["units"]
            for row in components if row["purchase_cost"] is not None
        ), start=Decimal(0))
        cost_complete = bool(components) and all(row["purchase_cost"] is not None for row in components)
        cost_total = _clp(known_cost) if cost_complete else None
        custom_fees = self._custom_fees(price, rules_row.get("rules", []))
        listing, shipping = quote["listing"], quote["shipping"]
        listing_amount = _clp(Decimal(listing["amount"])) if listing["amount"] is not None else None
        shipping_amount = _clp(Decimal(shipping["amount"])) if shipping["amount"] is not None else None
        known_fees = sum((Decimal(str(fee["amount_clp"])) for fee in custom_fees), start=Decimal(0))
        if listing["amount"] is not None:
            known_fees += Decimal(listing_amount)
        if shipping["amount"] is not None:
            known_fees += Decimal(shipping_amount)
        known_subtotal = _clp(known_fees + known_cost)
        quote_complete = listing["amount"] is not None and shipping["amount"] is not None
        total = known_subtotal if cost_complete and quote_complete else None
        gross = _clp(price - Decimal(total)) if total is not None else None
        margin = str((Decimal(gross) / price * Decimal(100)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)) if gross is not None else None
        subject_key = self._subject_key(normalized_subject)
        now = self._now()
        # Idempotency describes the submitted request, not time-varying remote/source facts.
        # Replaying an accepted key therefore returns its original immutable snapshot.
        fingerprint = _digest({"account_key": account.channel_account_key, "subject_key": subject_key,
                               "subject": normalized_subject, "scenario": scenario, "inputs": normalized_inputs})
        calculation_id = f"cost-{_digest([fingerprint, context.actor, idem])}"
        snapshot = {
            "calculation_id": calculation_id, "account_key": account.channel_account_key,
            "subject": normalized_subject, "subject_key": subject_key, "scenario": scenario,
            "price_clp": _clp(price), "rule_revision": int(rules_row.get("revision", 0)),
            "inputs": effective_inputs,
            "fees": {
                "listing": self._fee_record(listing, listing_amount),
                "shipping": self._fee_record(shipping, shipping_amount),
            },
            "custom_fees": custom_fees,
            "cost": {"status": "known" if cost_complete else "missing",
                     "known_subtotal_clp": _clp(known_cost), "total_clp": cost_total, "components": components},
            "totals": {"known_subtotal_clp": known_subtotal, "total_clp": total,
                       "gross_profit_clp": gross, "margin_percent": margin},
            "source_fingerprint": resolved["source_fingerprint"], "source": resolved.get("source", {}),
            "calculated_at": now.isoformat(), "quote_observed_at": now.isoformat(),
            "staleness": {"status": "fresh", "reasons": [], "remote_verification": "not_rechecked"},
        }
        event = AuditEvent.from_context(
            context, event_id=f"cost-calc-{_digest([context.actor, idem])[:40]}",
            action="costing.estimate.create", object_type="costing.estimate", object_id=calculation_id,
            result=AuditResult.SUCCESS, occurred_at=now,
            change_summary={"account_key": account.channel_account_key, "subject_key": subject_key,
                            "scenario": scenario, "price_clp": _clp(price), "rule_revision": snapshot["rule_revision"]},
        )
        # Recheck local ownership/mapping/cost and authorization immediately before commit.
        current_account = self._account(context, account_key)
        if self._resolver.validate_current(context, current_account, snapshot) is not True:
            raise ConflictError("Cost source changed during calculation", details={"reason": "source_changed"})
        return self._store.save_calculation(context=context, account_key=account.channel_account_key,
            subject_key=subject_key, scenario=scenario, snapshot=snapshot, idempotency_key=idem,
            fingerprint=fingerprint, occurred_at=now, write_gate=self._write_gate, event=event,
            expected_rule_revision=snapshot["rule_revision"])

    def latest(self, context: ExecutionContext, account_key: object, subjects: object) -> list[dict[str, Any]]:
        account = self._account(context, account_key)
        if not isinstance(subjects, list) or len(subjects) > 200:
            raise InvalidArgumentError("subjects must be a list of at most 200 items", details={"field": "subjects", "reason": "invalid_value"})
        rules = self._store.list_rules(account.channel_account_key) or {"revision": 0}
        rows = []
        for source in subjects:
            subject = self._normalize_subject(source)
            key = self._subject_key(subject)
            scenarios = [subject["scenario"]] if "scenario" in subject else ["regular", "promotion"]
            for scenario in scenarios:
                row = self._store.latest(account.channel_account_key, key, scenario)
                if row is None:
                    continue
                rows.append(self._mark_stale(context, account, row, rules))
        return rows

    def listing_estimates(self, context: ExecutionContext, account_key: object, item_ids: object) -> list[dict[str, Any]]:
        """Read existing latest snapshots for channel item IDs without calling the gateway."""
        account = self._account(context, account_key)
        if not isinstance(item_ids, list) or not 1 <= len(item_ids) <= 200:
            raise InvalidArgumentError("item_ids must contain 1 to 200 items", details={"field": "item_ids", "reason": "out_of_range"})
        ids = list(dict.fromkeys(self._item_id(value) for value in item_ids))
        rules = self._store.list_rules(account.channel_account_key) or {"revision": 0}
        rows = self._store.listing_estimates(account.channel_account_key, ids)
        found = {(row.get("subject", {}).get("item_id"), row.get("subject", {}).get("variation_id"), row.get("scenario"))
                 for row in rows}
        list_subjects = getattr(self._resolver, "listing_subjects", None)
        if callable(list_subjects):
            for candidate in list_subjects(context, account, ids):
                if not isinstance(candidate, dict) or set(candidate) != {"item_id", "variation_id", "subject"}:
                    continue
                item_id, variation_id = candidate["item_id"], candidate["variation_id"]
                if item_id not in ids or (variation_id is not None and not isinstance(variation_id, str)):
                    continue
                try:
                    source_subject = self._normalize_subject(candidate["subject"])
                except InvalidArgumentError:
                    continue
                if source_subject.get("kind") != "plan":
                    continue
                source_key = self._subject_key(source_subject)
                for scenario in ("regular", "promotion"):
                    if (item_id, variation_id, scenario) in found:
                        continue
                    estimate = self._store.latest(account.channel_account_key, source_key, scenario)
                    if estimate is None:
                        continue
                    projected = dict(estimate)
                    projected["source_subject"] = projected.get("subject")
                    projected["subject"] = {"kind": "listing", "item_id": item_id,
                                             **({"variation_id": variation_id} if variation_id is not None else {})}
                    rows.append(projected)
                    found.add((item_id, variation_id, scenario))
        return [self._mark_stale(context, account, row, rules) for row in rows]

    def history(self, context: ExecutionContext, account_key: object, subject: object) -> list[dict[str, Any]]:
        account = self._account(context, account_key)
        normalized = self._normalize_subject(subject)
        scenario = normalized.get("scenario", "regular")
        return self._store.history(account.channel_account_key, self._subject_key(normalized), scenario, 100)

    def _mark_stale(self, context: ExecutionContext, account: Any, row: dict[str, Any], rules: dict[str, Any]) -> dict[str, Any]:
        reasons = []
        if int(row.get("rule_revision", -1)) != int(rules.get("revision", 0)):
            reasons.append("rules_changed")
        if self._resolver.validate_current(context, account, row) is not True:
            reasons.append("source_changed")
        try:
            quoted_at = datetime.fromisoformat(row["quote_observed_at"])
            if quoted_at.tzinfo is None or quoted_at.utcoffset() is None or self._now() - quoted_at > timedelta(hours=24):
                reasons.append("quote_expired")
        except (TypeError, ValueError, KeyError):
            reasons.append("quote_time_unknown")
        row["staleness"] = {"status": "stale" if reasons else "fresh", "reasons": reasons,
                            "remote_verification": "not_rechecked"}
        return row

    @staticmethod
    def _item_id(value: object) -> str:
        if not isinstance(value, str) or re.fullmatch(r"MLC[0-9]{1,30}", value) is None:
            raise InvalidArgumentError("item_id is invalid", details={"field": "item_ids", "reason": "invalid_value"})
        return value

    def authorized_ml_account(self, context, account_key):
        return self._account(context, account_key)

    def market_trends(self):
        from ..market_trends import MarketTrends
        return MarketTrends(self, self._accounts, self._gateway, self._market_archive, self._clock)

    def _account(self, context: ExecutionContext, account_key: object) -> Any:
        self._interactive(context)
        from ..system.product_access import CostingGrantContext
        if isinstance(context, CostingGrantContext) and context.account_key != account_key:
            raise PermissionDeniedError("Costing account access denied")
        key = _token(account_key, "channel_account_key")
        account = self._accounts.get_account(key)
        if account is None or getattr(account, "channel", None) != Channel.MERCADO_LIBRE or getattr(account, "status", None) != ChannelAccountStatus.ENABLED:
            raise NotFoundError("Costing account was not found", details={"reason": "account_not_found"})
        self._authorize(context, account)
        return account

    def _authorize(self, context: ExecutionContext, account: Any) -> None:
        if context.has_capability(Capability.ADMIN):
            return
        key = getattr(account, "channel_account_key", None)
        if not context.has_capability(Capability.READ) or not self._grants.can_access(context.actor, key):
            raise PermissionDeniedError("Costing account access denied", details={"reason": "account_access_denied"})

    @staticmethod
    def _interactive(context: ExecutionContext) -> None:
        from ..system.product_access import CostingGrantContext
        if (isinstance(context, CostingGrantContext) and context.source == Source.WEB
                and context.actor.startswith("machine:grant:mg_") and context.has_capability(Capability.ADMIN)):
            return
        if not isinstance(context, ExecutionContext) or context.source not in (Source.WEB, Source.CLI) or context.actor.startswith("machine:"):
            raise PermissionDeniedError("Costing is unavailable to machine identities", details={"reason": "machine_identity_forbidden"})

    @staticmethod
    def _admin(context: ExecutionContext) -> None:
        CostingService._interactive(context)
        if not context.has_capability(Capability.ADMIN):
            raise PermissionDeniedError("Admin role is required", details={"reason": "admin_required"})

    @staticmethod
    def _normalize_rules(value: object) -> list[dict[str, Any]]:
        if not isinstance(value, list) or len(value) > 50:
            raise InvalidArgumentError("rules must be a list of at most 50 items", details={"field": "rules", "reason": "invalid_value"})
        result = []
        seen = set()
        for row in value:
            if not isinstance(row, dict) or set(row) - {"kind", "value", "label"}:
                raise InvalidArgumentError("cost rule is invalid", details={"field": "rules", "reason": "invalid_shape"})
            kind, label = row.get("kind"), row.get("label")
            if kind not in {"percent", "fixed_clp"} or not isinstance(label, str) or not label.strip() or len(label) > 80:
                raise InvalidArgumentError("cost rule is invalid", details={"field": "rules", "reason": "invalid_value"})
            value = (_decimal(row.get("value"), "rules.value", maximum=Decimal(100))
                     if kind == "percent" else _integer_clp(row.get("value"), "rules.value"))
            normalized_label = label.strip()
            if normalized_label.casefold() in seen:
                raise InvalidArgumentError("cost rule labels must be unique", details={"field": "rules.label", "reason": "duplicate"})
            seen.add(normalized_label.casefold())
            result.append({"kind": kind, "value": str(value), "label": normalized_label})
        return result

    @staticmethod
    def _normalize_subject(value: object) -> dict[str, Any]:
        if not isinstance(value, dict) or set(value) - _ALLOWED_SUBJECT:
            raise InvalidArgumentError("Cost subject is invalid", details={"field": "subject", "reason": "invalid_shape"})
        kind = value.get("kind")
        if kind == "plan":
            result = {"kind": "plan", "plan_id": _token(value.get("plan_id"), "plan_id")}
            if value.get("sale_key") is not None:
                result["sale_key"] = _token(value["sale_key"], "sale_key")
        elif kind == "listing":
            result = {"kind": "listing", "item_id": _token(value.get("item_id"), "item_id")}
            if value.get("variation_id") is not None:
                result["variation_id"] = _token(str(value["variation_id"]), "variation_id")
            if value.get("association_id") is not None:
                result["association_id"] = _token(value["association_id"], "association_id")
        else:
            raise InvalidArgumentError("Cost subject kind is unsupported", details={"field": "subject.kind", "reason": "invalid_value"})
        for key in ("internal_sku", "packaging_id"):
            if value.get(key) is not None:
                result[key] = _token(value[key], key)
        version = value.get("packaging_version")
        if version is not None and (not isinstance(version, int) or isinstance(version, bool) or version < 1):
            raise InvalidArgumentError("packaging_version is invalid", details={"field": "packaging_version", "reason": "invalid_value"})
        if version is not None:
            result["packaging_version"] = version
        scenario = value.get("scenario")
        if scenario is not None and scenario not in {"regular", "promotion"}:
            raise InvalidArgumentError("scenario is invalid", details={"field": "scenario", "reason": "invalid_value"})
        if scenario is not None:
            result["scenario"] = scenario
        return result

    @staticmethod
    def _normalize_inputs(value: object, *, authoritative: bool = False) -> dict[str, Any]:
        if not isinstance(value, dict) or set(value) - _ALLOWED_INPUTS:
            raise InvalidArgumentError("Cost inputs contain unsupported fields", details={"field": "inputs", "reason": "invalid_shape"})
        if not authoritative and set(value) & {"item_id", "condition"}:
            raise InvalidArgumentError("Remote identity must come from the saved source", details={"reason": "unsupported_input"})
        result = dict(value)
        if "price_clp" in result:
            result["price_clp"] = int(_integer_clp(result["price_clp"], "price_clp", minimum=Decimal(1)))
        for key in ("category_id", "listing_type_id"):
            if key in result:
                result[key] = _token(result[key], key)
        if "item_id" in result:
            if not isinstance(result["item_id"], str) or re.fullmatch(r"MLC[0-9]{1,30}", result["item_id"]) is None:
                raise InvalidArgumentError("item_id is invalid", details={"field": "item_id", "reason": "invalid_value"})
        if "condition" in result:
            result["condition"] = _token(result["condition"], "condition")
        if "shipping" in result:
            shipping = result["shipping"]
            if not isinstance(shipping, dict) or set(shipping) - _ALLOWED_SHIPPING:
                raise InvalidArgumentError("Shipping inputs are invalid", details={"field": "shipping", "reason": "invalid_shape"})
            result["shipping"] = dict(shipping)
        if "scenario" in result and result["scenario"] not in {"regular", "promotion"}:
            raise InvalidArgumentError("scenario is invalid", details={"field": "scenario", "reason": "invalid_value"})
        return result

    @classmethod
    def _normalize_resolved(cls, value: object) -> dict[str, Any]:
        required = {"inputs", "purchase_cost", "components", "source_fingerprint"}
        if not isinstance(value, dict) or not required.issubset(value) or set(value) - required - {"source"}:
            raise InvalidArgumentError("Cost source could not be verified", details={"reason": "source_invalid"})
        source_cost = value["purchase_cost"]
        if source_cost is not None:
            if not isinstance(source_cost, dict) or set(source_cost) - {"amount", "currency", "source_record_id", "effective_at"}:
                raise InvalidArgumentError("Purchase cost source is invalid", details={"reason": "source_invalid"})
            if source_cost.get("currency") != "CLP":
                raise InvalidArgumentError("Purchase cost currency is unsupported", details={"reason": "source_invalid"})
            _integer_clp(source_cost.get("amount"), "purchase_cost")
        inputs = cls._normalize_inputs(value["inputs"], authoritative=True)
        if not isinstance(value["components"], list):
            raise InvalidArgumentError("Cost components are invalid", details={"reason": "source_invalid"})
        components = []
        for component in value["components"]:
            if not isinstance(component, dict) or set(component) != {"internal_sku", "units", "purchase_cost"}:
                raise InvalidArgumentError("Cost component is invalid", details={"reason": "source_invalid"})
            units = component["units"]
            if not isinstance(units, int) or isinstance(units, bool) or not 1 <= units <= 10000:
                raise InvalidArgumentError("Cost component units are invalid", details={"reason": "source_invalid"})
            cost = component["purchase_cost"]
            if cost is not None:
                if not isinstance(cost, dict) or set(cost) - {"amount", "currency", "source_record_id", "effective_at"}:
                    raise InvalidArgumentError("Purchase cost source is invalid", details={"reason": "source_invalid"})
                amount = _integer_clp(cost.get("amount"), "purchase_cost")
                if cost.get("currency") != "CLP":
                    raise InvalidArgumentError("Purchase cost currency is invalid", details={"reason": "source_invalid"})
                cost = {**cost, "amount": str(amount)}
            components.append({"internal_sku": _token(component["internal_sku"], "internal_sku"), "units": units, "purchase_cost": cost})
        fingerprint = value["source_fingerprint"]
        if not isinstance(fingerprint, str) or re.fullmatch(r"[0-9a-f]{64}", fingerprint) is None:
            raise InvalidArgumentError("Cost source fingerprint is invalid", details={"reason": "source_invalid"})
        source = value.get("source", {})
        source_fields = {"kind", "id", "plan_id", "product_key", "source_revision_id", "item_id", "variation_id",
                         "packaging_id", "packaging_version", "revision", "updated_at", "sale_key", "listing_key", "mapping_status", "association_id"}
        if not isinstance(source, dict) or set(source) - source_fields:
            raise InvalidArgumentError("Cost source projection is invalid", details={"reason": "source_invalid"})
        return {"inputs": inputs, "purchase_cost": value["purchase_cost"], "components": components,
                "source_fingerprint": fingerprint, "source": dict(source)}

    def _quote(self, account: Any, inputs: dict[str, Any]) -> dict[str, Any]:
        try:
            value = self._gateway.quote(account, inputs)
        except CostingGatewayError:
            return {key: {"amount": None, "currency": None, "status": "unknown", "evidence": {"reason": "quote_unavailable"}}
                    for key in ("listing", "shipping")}
        if not isinstance(value, dict) or set(value) != {"listing", "shipping"}:
            raise InvalidArgumentError("Cost quote is invalid", details={"reason": "quote_invalid"})
        return {key: self._quote_part(value[key]) for key in ("listing", "shipping")}

    @staticmethod
    def _quote_part(value: object) -> dict[str, Any]:
        if not isinstance(value, dict) or set(value) - {"amount", "currency", "status", "evidence"} or value.get("status") not in {"known", "unknown"}:
            raise InvalidArgumentError("Cost quote is invalid", details={"reason": "quote_invalid"})
        amount = None if value.get("amount") is None else str(_decimal(value["amount"], "quote.amount"))
        if (value["status"] == "known") != (amount is not None):
            raise InvalidArgumentError("Cost quote status and amount disagree", details={"reason": "quote_invalid"})
        currency = value.get("currency")
        if amount is not None and currency != "CLP":
            raise InvalidArgumentError("Cost quote currency is unsupported", details={"reason": "currency_unsupported"})
        evidence = value.get("evidence", {})
        if not isinstance(evidence, dict):
            raise InvalidArgumentError("Cost quote evidence is invalid", details={"reason": "quote_invalid"})
        return {"amount": amount, "currency": currency, "status": value["status"], "evidence": evidence}

    @staticmethod
    def _custom_fees(price: Decimal, rules: list[dict[str, Any]]) -> list[dict[str, Any]]:
        result = []
        for rule in rules:
            value = Decimal(str(rule["value"]))
            amount = _clp(price * value / Decimal(100)) if rule["kind"] == "percent" else _clp(value)
            result.append({"label": rule["label"], "kind": rule["kind"], "value": str(value), "amount_clp": amount, "currency": "CLP"})
        return result

    @staticmethod
    def _fee_record(part: dict[str, Any], amount: int | None) -> dict[str, Any]:
        return {"amount": amount, "currency": part["currency"],
                "status": part["status"], "evidence": part["evidence"]}

    @staticmethod
    def _subject_key(subject: dict[str, Any]) -> str:
        # Keep identity canonical: caller-supplied association hints are not SKU identity.
        if subject["kind"] == "plan":
            return _digest({"kind": "plan", "plan_id": subject["plan_id"], "sale_key": subject.get("sale_key") or subject.get("internal_sku")})
        else:
            names = ("kind", "item_id", "variation_id")
        identity = {key: subject[key] for key in names if key in subject}
        return _digest(identity)

    def _now(self) -> datetime:
        value = self._clock()
        if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
            raise InvalidArgumentError("Costing clock must return an aware datetime", details={"reason": "invalid_clock"})
        return value


__all__ = ["CostingService"]
