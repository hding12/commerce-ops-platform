"""One explicitly acknowledged recovery attempt for a legacy Paris UNKNOWN plan."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone

from commerce_ops.application.contracts import Source
from commerce_ops.application.contracts.errors import ConflictError, InvalidArgumentError, InvalidStateError
from commerce_ops.application.channel.paris_content import (
    _admin, _bff_update_document, _digest, _patch, _public_plan, _readback_failure,
    _reason, _safe_diagnostic,
)


class ParisContentRecoveryService:
    def __init__(self, *, content_service):
        self._content = content_service

    def preview(self, ctx, account_key: str, plan_id: str, *, expected_version: int,
                reason: str, **unexpected):
        if unexpected:
            raise InvalidArgumentError("Manual recovery derives changes from the original plan", details={"reason": "recovery_changes_not_allowed"})
        context = self._cli_admin(ctx)
        self._content._validate_reason(reason)
        if not context.idempotency_key:
            raise InvalidArgumentError("idempotency key is required", details={"reason": "idempotency_key_required"})
        self._content._gate.require_write_allowed(context, "channel.write")
        with self._content._store.execution_guard(plan_id):
            plan = self._content._plan(account_key, plan_id)
            self._content._account(context, account_key)
            preview_fp = _digest({"action": "paris-content-manual-recovery-preview", "account_key": account_key,
                                  "plan_id": plan_id, "expected_version": expected_version, "reason": reason.strip()})
            replay = self._content._store.manual_recovery_preview_replay(context, plan_id, fingerprint=preview_fp)
            if replay is not None:
                return _public_plan(replay)
            self._version(expected_version)
            if plan["version"] != expected_version:
                raise ConflictError("Published content plan version changed", details={"reason": "version_conflict", "current_version": plan["version"]})
            row = self._source_row(plan)
            if row.get("transport", "public") != "public":
                raise InvalidStateError("Only a legacy Public UNKNOWN plan can be recovered", details={"reason": "recovery_source_invalid"})
            account = self._content._account(context, account_key)
            listing = self._content._listing(context, account_key, row["listing_key"])
            self._content._require_published_source(context, listing)
            if listing.external_listing_id != row["item_id"] or self._content._assert_binding(listing, {"product": row["remote_snapshot"]}) != row.get("binding_fingerprint"):
                raise ConflictError("Local Paris listing binding changed", details={"reason": "binding_stale"})
            live = self._content._read_remote_content(account, listing)
            if live.get("transport") != "bff" or not isinstance(live.get("bff_document"), dict) or not isinstance(live.get("bff_fingerprint"), str):
                raise InvalidStateError("Current Paris BFF context is incomplete", details={"reason": "bff_context_invalid"})
            binding = self._content._assert_binding(listing, live)
            document, diff = _patch(live, row["changes"])
            bff_document = _bff_update_document(live["bff_document"], document, live["product"], row["changes"], live["schema"])
            now = self._now()
            recovery_id = hashlib.sha256(f"{plan_id}\n{context.actor}\n{context.idempotency_key}".encode()).hexdigest()[:32]
            envelope = {"recovery_id": recovery_id, "status": "PREVIEW", "version": 1,
                "transport": "bff", "created_at": now.isoformat(), "expires_at": (now + timedelta(minutes=15)).isoformat(),
                "reason": reason.strip(), "row_id": row["row_id"], "changes_fingerprint": _digest(row["changes"]),
                "binding_fingerprint": binding, "public_fingerprint": _digest(live["product"]),
                "schema_fingerprint": _digest(live["schema"]), "bff_fingerprint": live["bff_fingerprint"],
                "before": [{key: value for key, value in item.items() if key != "after"} for item in diff],
                "after": [{key: value for key, value in item.items() if key != "before"} for item in diff],
                "diff": diff, "patch_document": document, "bff_patch_document": bff_document,
                "remote_snapshot": {"transport": "bff", "bff_document": bff_document}}
            saved = self._content._store.save_manual_recovery(context, plan_id, expected_version=expected_version,
                recovery=envelope, expected_status="ABSENT", now=now.isoformat(), write_gate=self._content._gate,
                preview_fingerprint=preview_fp)
            return _public_plan(saved)

    def confirm(self, ctx, account_key: str, plan_id: str, *, expected_version: int,
                accept_unknown_risk: bool, reason: str):
        context = self._cli_admin(ctx)
        self._content._validate_reason(reason)
        if not context.idempotency_key:
            raise InvalidArgumentError("idempotency key is required", details={"reason": "idempotency_key_required"})
        self._content._gate.require_write_allowed(context, "channel.write")
        with self._content._store.execution_guard(plan_id):
            plan = self._content._plan(account_key, plan_id)
            self._content._account(context, account_key)
            recovery = plan.get("manual_recovery")
            confirmation_fp = _digest({"action": "paris-content-manual-recovery-confirm", "account_key": account_key,
                "plan_id": plan_id, "expected_version": expected_version, "accept_unknown_risk": accept_unknown_risk,
                "reason": reason.strip()})
            replay = self._content._store.manual_recovery_confirmation_replay(context, plan_id, fingerprint=confirmation_fp)
            if replay is not None:
                return _public_plan(replay)
            self._version(expected_version)
            if accept_unknown_risk is not True:
                raise InvalidArgumentError("explicit UNKNOWN risk acknowledgement is required", details={"reason": "unknown_risk_ack_required"})
            if plan["version"] != expected_version:
                raise ConflictError("Published content plan version changed", details={"reason": "version_conflict", "current_version": plan["version"]})
            if not isinstance(recovery, dict) or recovery.get("status") != "PREVIEW":
                raise ConflictError("Manual recovery already has an outcome", details={"reason": "recovery_already_claimed"})
            if self._now().isoformat() >= recovery["expires_at"]:
                raise InvalidStateError("Manual recovery preview expired", details={"reason": "preview_expired"})
            row = self._source_row(plan)
            account = self._content._account(context, account_key)
            listing = self._content._listing(context, account_key, row["listing_key"])
            self._content._require_published_source(context, listing)
            try:
                live = self._content._read_remote_content(account, listing)
                binding = self._content._assert_binding(listing, live)
                fresh_doc, _ = _patch(live, row["changes"])
                fresh_bff = _bff_update_document(live["bff_document"], fresh_doc, live["product"], row["changes"], live["schema"])
                valid = (listing.external_listing_id == row["item_id"] and binding == recovery["binding_fingerprint"]
                    and live.get("transport") == "bff" and _digest(live["product"]) == recovery["public_fingerprint"]
                    and _digest(live["schema"]) == recovery["schema_fingerprint"]
                    and live.get("bff_fingerprint") == recovery["bff_fingerprint"]
                    and _digest(row["changes"]) == recovery["changes_fingerprint"]
                    and fresh_doc == recovery["patch_document"] and fresh_bff == recovery["bff_patch_document"])
            except Exception:
                valid = False
            if not valid:
                stale = dict(recovery, status="STALE", version=recovery["version"] + 1, updated_at=self._now().isoformat())
                return _public_plan(self._content._store.save_manual_recovery(context, plan_id, expected_version=expected_version,
                    recovery=stale, expected_status="PREVIEW", now=self._now().isoformat(), write_gate=self._content._gate,
                    confirmation_fingerprint=confirmation_fp))
            claim = dict(recovery, status="SENDING", version=recovery["version"] + 1, claimed_at=self._now().isoformat(), acknowledged_by=context.actor,
                         confirmation_key=context.idempotency_key, confirmation_reason=reason.strip(), risk_acknowledged=True)
            claimed = self._content._store.save_manual_recovery(context, plan_id, expected_version=expected_version,
                recovery=claim, expected_status="PREVIEW", now=self._now().isoformat(), write_gate=self._content._gate,
                confirmation_fingerprint=confirmation_fp)
            if claimed.pop("_recovery_replay", False):
                return _public_plan(claimed)
            try:
                self._content._gate.require_write_allowed(context, "channel.write")
                self._content._gateway.paris_content_update_write(account, listing, recovery["bff_patch_document"], recovery["bff_fingerprint"])
            except Exception as exc:
                status = "STALE" if _reason(exc) == "content_bff_snapshot_stale" else "UNKNOWN"
                finished = dict(claim, status=status, version=claim["version"] + 1, reason_code=_reason(exc), diagnostic=_safe_diagnostic(exc))
                saved = self._content._store.save_manual_recovery(context, plan_id, expected_version=claimed["version"], recovery=finished,
                    expected_status="SENDING", now=self._now().isoformat(), write_gate=self._content._gate)
                return _public_plan(saved)
            try:
                observed = self._content._gateway.paris_content_update_verify(account, listing, recovery["patch_document"], recovery["remote_snapshot"])
            except Exception as exc:
                observed = _readback_failure(exc)
            status = "SUCCEEDED" if isinstance(observed, dict) and observed.get("matches") is True else "UNKNOWN"
            finished = dict(claim, status=status, version=claim["version"] + 1, observed=observed,
                updated_at=self._now().isoformat())
            return _public_plan(self._content._store.save_manual_recovery(context, plan_id, expected_version=claimed["version"],
                recovery=finished, expected_status="SENDING", now=self._now().isoformat(), write_gate=self._content._gate))

    def reconcile(self, ctx, account_key: str, plan_id: str):
        context = self._cli_admin(ctx)
        self._content._gate.require_write_allowed(context, "channel.write")
        with self._content._store.execution_guard(plan_id):
            plan = self._content._plan(account_key, plan_id)
            self._content._account(context, account_key)
            recovery = plan.get("manual_recovery")
            if not isinstance(recovery, dict) or recovery.get("status") not in {"SENDING", "UNKNOWN"}:
                return _public_plan(plan)
            row = self._source_row(plan); account = self._content._account(context, account_key)
            listing = self._content._listing(context, account_key, row["listing_key"])
            try:
                self._content._require_published_source(context, listing)
                if listing.external_listing_id != row["item_id"] or self._content._assert_binding(listing, {"product": row["remote_snapshot"]}) != recovery["binding_fingerprint"]:
                    return _public_plan(plan)
                current = self._content._read_remote_content(account, listing)
                if current.get("transport") != "bff" or self._content._assert_binding(listing, current) != recovery["binding_fingerprint"]:
                    return _public_plan(plan)
            except Exception:
                return _public_plan(plan)
            try:
                observed = self._content._gateway.paris_content_update_verify(account, listing, recovery["patch_document"], recovery["remote_snapshot"])
            except Exception as exc:
                observed = _readback_failure(exc)
            status = "SUCCEEDED" if isinstance(observed, dict) and observed.get("matches") is True else "UNKNOWN"
            finished = dict(recovery, status=status, version=recovery["version"] + 1, observed=observed, updated_at=self._now().isoformat())
            return _public_plan(self._content._store.save_manual_recovery(context, plan_id, expected_version=plan["version"], recovery=finished,
                expected_status=recovery["status"], now=self._now().isoformat(), write_gate=self._content._gate))

    def _cli_admin(self, ctx):
        context = _admin(ctx)
        if context.source is not Source.CLI:
            raise InvalidArgumentError("Manual recovery is available only from Admin CLI", details={"reason": "cli_source_required"})
        return context

    def _source_row(self, plan):
        if len(plan.get("rows", [])) != 1 or plan["rows"][0].get("status") != "UNKNOWN":
            raise InvalidStateError("Only one legacy UNKNOWN row can be recovered", details={"reason": "recovery_source_invalid"})
        row = plan["rows"][0]
        if row.get("transport", "public") != "public" or not isinstance(row.get("changes"), dict):
            raise InvalidStateError("Only a legacy Public content plan can be recovered", details={"reason": "recovery_source_invalid"})
        return row

    @staticmethod
    def _version(value):
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise InvalidArgumentError("expected version must be a positive integer", details={"reason": "version_invalid"})

    def _now(self):
        return self._content._clock().astimezone(timezone.utc)


__all__ = ["ParisContentRecoveryService"]
