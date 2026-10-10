#!/usr/bin/env python3
"""Preview and apply a one-family Mercado Libre listing copy correction.

This deliberately supports only family_name and listing descriptions. It freezes
all remote identity and protected item fields into a private, fingerprinted
manifest, then uses the existing material-correction tool's gate, audit, journal,
and local listing reader.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from scripts.temporary import meli_material_correction as guards

SCHEMA_VERSION = 1
OPERATION = "channel.meli-listing-copy-correction"
MAX_TARGETS = 50


def _family_snapshot(document: Mapping[str, Any]) -> dict[str, Any]:
    family_id = guards._family_id(document.get("family_id"))
    user_id = document.get("user_id")
    if type(user_id) is not int or user_id <= 0:
        raise guards.CorrectionError("family owner is unavailable")
    domain_id = guards._identity(document.get("domain_id"), field="family domain id")
    family_name = guards._text(document.get("family_name"), field="family name", maximum=200)
    attrs = document.get("attributes")
    if not isinstance(attrs, list) or any(not isinstance(x, dict) for x in attrs):
        raise guards.CorrectionError("family attributes are unavailable")
    return {"family_id": family_id, "user_id": user_id, "domain_id": domain_id,
            "family_name": family_name, "attributes": attrs}


def _spec(document: object) -> tuple[tuple[guards.Target, ...], dict[str, str]]:
    row = guards._exact_keys(document, {"schema_version", "targets", "desired"}, field="spec")
    if row["schema_version"] != SCHEMA_VERSION or not isinstance(row["targets"], list):
        raise guards.CorrectionError("invalid spec")
    if not 1 <= len(row["targets"]) <= MAX_TARGETS:
        raise guards.CorrectionError("spec must contain 1 to 50 targets")
    targets = tuple(guards.Target.parse(target) for target in row["targets"])
    if len({t.item_id for t in targets}) != len(targets) or len({t.listing_key for t in targets}) != len(targets):
        raise guards.CorrectionError("targets must identify distinct listings")
    if len({(t.account_key, t.product_key, t.revision_id) for t in targets}) != 1:
        raise guards.CorrectionError("all targets must belong to one account, product, and revision")
    desired_row = guards._exact_keys(row["desired"], {"family_name", "description"}, field="desired")
    desired = {
        "family_name": guards._text(desired_row["family_name"], field="desired family name", maximum=200),
        "description": guards._text(desired_row["description"], field="desired description"),
    }
    return targets, desired


def _snapshot(item: Mapping[str, Any], description: Mapping[str, Any]) -> dict[str, Any]:
    item_id = guards._identity(item.get("id"), field="item id")
    seller_id = item.get("seller_id")
    if type(seller_id) is not int or seller_id <= 0:
        raise guards.CorrectionError("remote seller identity is unavailable")
    up_id = guards._identity(item.get("user_product_id"), field="user product id")
    family_id = guards._family_id(item.get("family_id"))
    status = guards._text(item.get("status"), field="remote status", maximum=40)
    family_name = guards._text(item.get("family_name"), field="remote family name", maximum=200)
    plain_text = guards._text(description.get("plain_text"), field="remote description")
    attrs = item.get("attributes")
    variations = item.get("variations")
    pictures = item.get("pictures")
    if not isinstance(attrs, list) or any(not isinstance(x, dict) for x in attrs):
        raise guards.CorrectionError("remote item attributes are unavailable")
    if not isinstance(variations, list) or any(not isinstance(x, dict) for x in variations):
        raise guards.CorrectionError("remote variation data is unavailable")
    if not isinstance(pictures, list) or any(not isinstance(x, dict) or not isinstance(x.get("id"), (str, int)) for x in pictures):
        raise guards.CorrectionError("remote picture data is unavailable")
    return {
        "item_id": item_id, "seller_id": seller_id, "user_product_id": up_id,
        "family_id": family_id, "status": status, "family_name": family_name,
        "description": plain_text,
        "protected": {
            "price": item.get("price"), "currency_id": item.get("currency_id"),
            "available_quantity": item.get("available_quantity"),
            "pictures": [str(x["id"]) for x in pictures],
            "variations": [{"id": x.get("id"), "seller_custom_field": x.get("seller_custom_field"),
                            "attributes": x.get("attributes", [])} for x in variations],
            "attributes": attrs, "category_id": item.get("category_id"),
        },
    }


class ListingCopyCorrectionApplication:
    def __init__(self, *, local: Any, client: Any, gate: Any, audit: Any, journal: Any,
                 context: object, now=lambda: datetime.now(timezone.utc)) -> None:
        self.local, self.client, self.gate = local, client, gate
        self.audit, self.journal, self.context, self.now = audit, journal, context, now

    def _read(self, target: guards.Target) -> tuple[Mapping[str, Any], dict[str, Any]]:
        local = self.local.read_target(target.to_json())
        account, listing = local.get("account"), local.get("listing")
        if (getattr(getattr(account, "channel", None), "value", None) != "mercado_libre"
                or getattr(getattr(account, "status", None), "value", None) != "enabled"
                or account.channel_account_key != target.account_key or not account.credential_ref):
            raise guards.CorrectionError("target account is unavailable or changed")
        if (listing.listing_key != target.listing_key or listing.channel_account_key != target.account_key
                or listing.product_key != target.product_key or listing.external_listing_id != target.item_id
                or listing.lifecycle_status.value != "active"):
            raise guards.CorrectionError("local listing identity changed")
        if local.get("latest_revision_id") != target.revision_id:
            raise guards.CorrectionError("product revision changed")
        user = self.client.get_current_user(credential_ref=account.credential_ref)
        seller_id = user.get("id") if isinstance(user, dict) else None
        if type(seller_id) is not int or seller_id <= 0:
            raise guards.CorrectionError("seller identity could not be verified")
        item = self.client.get_item(target.item_id, credential_ref=account.credential_ref)
        if item.get("id") != target.item_id or item.get("seller_id") != seller_id:
            raise guards.CorrectionError("remote item ownership or identity mismatch")
        description = self.client.get_item_description(target.item_id, credential_ref=account.credential_ref)
        snapshot = _snapshot(item, description)
        return local, snapshot

    def _state(self, targets: Sequence[guards.Target]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        rows, accounts = [], []
        for target in targets:
            local, snap = self._read(target)
            rows.append({"target": target.to_json(), "before": snap})
            accounts.append(local["account"])
        family_ids = {r["before"]["family_id"] for r in rows}
        if len(family_ids) != 1:
            raise guards.CorrectionError("targets span multiple families")
        family_id = next(iter(family_ids))
        seller_ids = {r["before"]["seller_id"] for r in rows}
        if len(seller_ids) != 1:
            raise guards.CorrectionError("targets span multiple sellers")
        credential = accounts[0].credential_ref
        family = self.client.get_family(family_id, credential_ref=credential)
        family_before = _family_snapshot(family)
        if family_before["family_id"] != family_id or family_before["user_id"] != next(iter(seller_ids)):
            raise guards.CorrectionError("family identity or owner mismatch")
        family_up_ids = sorted(guards._id_list(self.client.get_family_user_products(
            family_id, credential_ref=credential).get("user_products_ids")))
        target_up_ids = sorted({r["before"]["user_product_id"] for r in rows})
        if family_up_ids != target_up_ids:
            raise guards.CorrectionError("family membership differs from the authorized targets")
        expected_items: set[str] = set()
        for up_id in family_up_ids:
            result = self.client.get_inventory_user_product_items(next(iter(seller_ids)), up_id,
                credential_ref=credential)
            paging, ids = result.get("paging"), result.get("results")
            if not isinstance(paging, dict) or type(paging.get("total")) is not int or not isinstance(ids, list):
                raise guards.CorrectionError("User Product item list is incomplete")
            normalized = [guards._identity(x, field="associated item id") for x in ids]
            if paging["total"] != len(normalized) or len(set(normalized)) != len(normalized):
                raise guards.CorrectionError("User Product item list is incomplete")
            expected_items.update(normalized)
        target_items = {t.item_id for t in targets}
        if expected_items != target_items:
            raise guards.CorrectionError("targets do not cover the complete family")
        return rows, {"family_id": family_id, "user_product_ids": family_up_ids,
                      "before": family_before}

    def preview(self, spec_document: object) -> dict[str, Any]:
        targets, desired = _spec(spec_document)
        rows, family = self._state(targets)
        for row in rows:
            row["desired"] = {"description": desired["description"]}
        manifest: dict[str, Any] = {"schema_version": SCHEMA_VERSION, "operation": OPERATION,
            "desired": desired, "family": family, "targets": rows,
            "created_at": self.now().isoformat()}
        manifest["fingerprint"] = guards._manifest_fingerprint(manifest)
        return manifest

    def _record(self, operation_id: str, journal: dict[str, Any], action: str,
                status: str, item_ids: Sequence[str], *, evidence: Mapping[str, Any] | None = None) -> None:
        journal["updated_at"] = self.now().isoformat()
        self.journal.put(operation_id, journal)
        item_tag = guards.sha256_json(list(item_ids))[:12]
        event_id = f"{operation_id}:{action.rsplit('.', 1)[-1]}:{status}:{item_tag}"
        if self.audit.get(event_id) is None:
            from commerce_ops.application.audit.contracts import AuditEvent, AuditResult
            result = AuditResult.FAILURE if status in {"unknown", "failed"} else AuditResult.SUCCESS
            event = AuditEvent.from_context(self.context, event_id=event_id, action=action,
                object_type="channel.correction", object_id=operation_id, result=result,
                change_summary={"status": status, "item_ids": list(item_ids),
                    "manifest_fingerprint": journal["fingerprint"], "evidence": evidence or {}},
                occurred_at=self.now())
            self.audit.append(event)

    def apply(self, manifest: Mapping[str, Any], *, confirmed_fingerprint: str) -> dict[str, Any]:
        with self.journal.operation_lock():
            return self._apply_locked(manifest, confirmed_fingerprint=confirmed_fingerprint)

    def _apply_locked(self, manifest: Mapping[str, Any], *, confirmed_fingerprint: str) -> dict[str, Any]:
        if (manifest.get("operation") != OPERATION or manifest.get("schema_version") != SCHEMA_VERSION
                or manifest.get("fingerprint") != guards._manifest_fingerprint(manifest)
                or manifest.get("fingerprint") != confirmed_fingerprint):
            raise guards.CorrectionError("preview confirmation fingerprint mismatch")
        rows = manifest.get("targets")
        if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_TARGETS:
            raise guards.CorrectionError("invalid preview targets")
        targets = tuple(guards.Target.parse(r.get("target")) for r in rows)
        if len({t.item_id for t in targets}) != len(targets):
            raise guards.CorrectionError("duplicate preview target")
        desired = guards._exact_keys(manifest.get("desired"), {"family_name", "description"}, field="desired")
        family = guards._exact_keys(manifest.get("family"), {"family_id", "user_product_ids", "before"}, field="family")
        if not all(isinstance(r, dict) and set(r) == {"target", "before", "desired"} for r in rows):
            raise guards.CorrectionError("invalid preview row")
        scoped_targets, _desired_copy = _spec({"schema_version": SCHEMA_VERSION,
            "targets": [row["target"] for row in rows], "desired": dict(desired)})
        if scoped_targets != targets or any(row["desired"] != {"description": desired["description"]} for row in rows):
            raise guards.CorrectionError("preview target or desired fields are inconsistent")
        if getattr(getattr(self.context, "source", None), "value", None) != "cli":
            raise guards.CorrectionError("apply requires Admin CLI capability")
        from commerce_ops.application.contracts import Capability
        if not self.context.has_capability(Capability.ADMIN):
            raise guards.CorrectionError("apply requires Admin CLI capability")
        from commerce_ops.application.channel.services import CHANNEL_WRITE_OPERATION
        self.gate.require_write_allowed(self.context, CHANNEL_WRITE_OPERATION)
        operation_id, fingerprint = confirmed_fingerprint, confirmed_fingerprint
        item_ids = [t.item_id for t in targets]
        journal = self.journal.get(operation_id)
        if journal and (journal.get("fingerprint") != fingerprint or journal.get("operation") != OPERATION):
            raise guards.CorrectionError("journal does not match preview")
        if journal and journal.get("status") == "completed":
            return {"operation_id": operation_id, "status": "completed", "item_ids": item_ids,
                    "manifest_fingerprint": fingerprint}
        journal = journal or {"schema_version": SCHEMA_VERSION, "operation": OPERATION,
                              "fingerprint": fingerprint, "status": "prepared", "steps": {}}
        self._record(operation_id, journal, "channel.listing-copy-correction.prepared", "prepared", item_ids,
                     evidence={"family": family, "targets": rows, "desired": dict(desired)})
        if not journal["steps"]:
            fresh = self.preview({"schema_version": SCHEMA_VERSION, "targets": [t.to_json() for t in targets],
                                  "desired": dict(desired)})
            if fresh["targets"] != rows or fresh["family"] != family:
                raise guards.CorrectionError("remote or local state changed after preview")

        # Update the family once. Started/unknown is durable before send and never resent.
        family_key = "family"
        account = self.local.read_target(targets[0].to_json())["account"]
        family_step = journal["steps"].get(family_key, {})
        current_family = _family_snapshot(self.client.get_family(family["family_id"], credential_ref=account.credential_ref))
        family_protected_matches = all(current_family.get(key) == family["before"].get(key)
                                       for key in ("user_id", "domain_id", "attributes"))
        if family_step.get("status") in {"started", "unknown"}:
            if current_family["family_name"] != desired["family_name"] or not family_protected_matches:
                raise guards.CorrectionError("family outcome unresolved; no resend attempted")
            family_step["status"] = "reconciled"
            journal["steps"][family_key] = family_step
            journal["status"] = "prepared"
            self._record(operation_id, journal, "channel.listing-copy-correction.outcome", "family-reconciled", item_ids)
        elif family_step.get("status") in {"succeeded", "reconciled"}:
            if current_family["family_name"] != desired["family_name"] or not family_protected_matches:
                raise guards.CorrectionError("family drifted after update; no resend attempted")
        else:
            current_rows, current_full_family = self._state(targets)
            if (current_full_family != family
                    or current_rows != [{"target": row["target"], "before": row["before"]} for row in rows]):
                raise guards.CorrectionError("family or listing drifted immediately before send")
            payload = {"family_name": desired["family_name"]}
            self.gate.require_write_allowed(self.context, CHANNEL_WRITE_OPERATION)
            journal["status"] = "started"
            journal["steps"][family_key] = {"status": "started", "payload_hash": guards.sha256_json(payload)}
            self._record(operation_id, journal, "channel.listing-copy-correction.send-started", "started",
                         item_ids, evidence={"step": family_key, "before": family["before"],
                                             "desired": {"family_name": desired["family_name"]}})
            try:
                response = self.client.put_family_name(family["family_id"], desired["family_name"],
                                                       credential_ref=account.credential_ref)
                response_family_id = response.get("family_id")
                if response_family_id is not None and guards._family_id(response_family_id) != family["family_id"]:
                    raise guards.CorrectionError("family update response identity mismatch")
                current_family = _family_snapshot(self.client.get_family(family["family_id"], credential_ref=account.credential_ref))
                if (current_family["family_name"] != desired["family_name"]
                        or not all(current_family.get(key) == family["before"].get(key)
                                   for key in ("user_id", "domain_id", "attributes"))):
                    raise guards.CorrectionError("family update readback differs; no resend attempted")
            except Exception as exc:
                journal["status"] = "unknown"
                journal["steps"][family_key]["status"] = "unknown"
                journal["steps"][family_key]["error"] = guards._safe_failure_details(exc)
                self._record(operation_id, journal, "channel.listing-copy-correction.outcome", "unknown", item_ids)
                raise guards.CorrectionError("family update outcome is unknown; no resend was attempted") from None
            journal["steps"][family_key]["status"] = "succeeded"
            journal["status"] = "prepared"
            self._record(operation_id, journal, "channel.listing-copy-correction.outcome", "family-succeeded", item_ids)

        for target, row in zip(targets, rows):
            key = f"description:{target.item_id}"
            # Current snapshot verifies owner, SKU/pictures/attributes/price/quantity and family link.
            local, snap = self._read(target)
            before = row["before"]
            if not (snap["item_id"] == before["item_id"] and snap["seller_id"] == before["seller_id"]
                    and snap["user_product_id"] == before["user_product_id"]
                    and snap["family_id"] == family["family_id"] and snap["status"] == before["status"]
                    and snap["protected"] == before["protected"]):
                raise guards.CorrectionError("protected listing state drifted")
            actual_description = self.client.get_item_description(target.item_id,
                credential_ref=local["account"].credential_ref).get("plain_text")
            description_step = journal["steps"].get(key, {})
            if description_step.get("status") in {"started", "unknown"}:
                if actual_description != desired["description"]:
                    raise guards.CorrectionError("description outcome unresolved; no resend attempted")
                description_step["status"] = "reconciled"
                journal["steps"][key] = description_step
                continue
            if description_step.get("status") in {"succeeded", "reconciled"}:
                if actual_description != desired["description"]:
                    raise guards.CorrectionError("description drifted after update; no resend attempted")
                continue
            if actual_description not in {before["description"], desired["description"]}:
                raise guards.CorrectionError("description drifted from preview")
            if actual_description == desired["description"]:
                journal["steps"][key] = {"status": "reconciled"}
                continue
            fresh_rows, fresh_family = self._state(targets)
            if (fresh_family["family_id"] != family["family_id"]
                    or fresh_family["user_product_ids"] != family["user_product_ids"]
                    or fresh_family["before"]["user_id"] != family["before"]["user_id"]
                    or fresh_family["before"]["domain_id"] != family["before"]["domain_id"]
                    or fresh_family["before"]["attributes"] != family["before"]["attributes"]):
                raise guards.CorrectionError("family scope changed immediately before description update")
            for fresh_row, manifest_row in zip(fresh_rows, rows):
                fresh_item = fresh_row["before"]
                frozen_item = manifest_row["before"]
                if (fresh_item["item_id"] != frozen_item["item_id"]
                        or fresh_item["seller_id"] != frozen_item["seller_id"]
                        or fresh_item["user_product_id"] != frozen_item["user_product_id"]
                        or fresh_item["family_id"] != family["family_id"]
                        or fresh_item["protected"] != frozen_item["protected"]
                        or fresh_item["description"] not in {frozen_item["description"], desired["description"]}):
                    raise guards.CorrectionError("family listing scope drifted immediately before description update")
            body = {"plain_text": desired["description"]}
            self.gate.require_write_allowed(self.context, CHANNEL_WRITE_OPERATION)
            journal["status"] = "started"
            journal["steps"][key] = {"status": "started", "payload_hash": guards.sha256_json(body)}
            self._record(operation_id, journal, "channel.listing-copy-correction.send-started", "description-started",
                         [target.item_id], evidence={"step": key, "before": before["description"],
                                                    "desired": desired["description"]})
            try:
                self.client.put_item_description(target.item_id, body, credential_ref=local["account"].credential_ref)
            except Exception as exc:
                journal["status"] = "unknown"
                journal["steps"][key]["status"] = "unknown"
                journal["steps"][key]["error"] = guards._safe_failure_details(exc)
                self._record(operation_id, journal, "channel.listing-copy-correction.outcome", "unknown", [target.item_id])
                raise guards.CorrectionError("description outcome is unknown; no resend was attempted") from None
            if not self._description_equal(target, desired["description"]):
                journal["status"] = "unknown"
                journal["steps"][key]["status"] = "unknown"
                self._record(operation_id, journal, "channel.listing-copy-correction.outcome", "unknown", [target.item_id])
                raise guards.CorrectionError("description readback differs; no resend attempted")
            journal["steps"][key]["status"] = "succeeded"
            journal["status"] = "prepared"
            self._record(operation_id, journal, "channel.listing-copy-correction.outcome", "description-succeeded", [target.item_id])

        # Final exact family membership and full item projections, including descriptions.
        final_rows, final_family = self._state(targets)
        if final_family["family_id"] != family["family_id"] or final_family["user_product_ids"] != family["user_product_ids"]:
            raise guards.CorrectionError("final family membership verification failed")
        if _family_snapshot(self.client.get_family(family["family_id"], credential_ref=account.credential_ref))["family_name"] != desired["family_name"]:
            raise guards.CorrectionError("final family name verification failed")
        for target, snap in zip(targets, final_rows):
            before = next(r["before"] for r in rows if r["target"] == target.to_json())
            if snap["before"]["protected"] != before["protected"] or snap["before"]["family_id"] != family["family_id"]:
                raise guards.CorrectionError("protected listing fields changed")
            if not self._description_equal(target, desired["description"]):
                raise guards.CorrectionError("final description verification failed")
        propagation_pending = any(snap["before"]["family_name"] != desired["family_name"] for snap in final_rows)
        final_status = "pending_propagation" if propagation_pending else "completed"
        journal["status"] = final_status
        self._record(operation_id, journal, "channel.listing-copy-correction.finalized", final_status, item_ids)
        return {"operation_id": operation_id, "status": final_status, "item_ids": item_ids,
                "manifest_fingerprint": fingerprint}

    def _description_equal(self, target: guards.Target, expected: str) -> bool:
        local = self.local.read_target(target.to_json())
        try:
            result = self.client.get_item_description(target.item_id, credential_ref=local["account"].credential_ref)
            return result.get("plain_text") == expected
        except Exception:
            return False

    def reconcile(self, manifest: Mapping[str, Any], *, confirmed_fingerprint: str) -> dict[str, Any]:
        """Read-only verification of uncertain writes and family propagation."""
        with self.journal.operation_lock():
            return self._reconcile_locked(manifest, confirmed_fingerprint=confirmed_fingerprint)

    def _reconcile_locked(self, manifest: Mapping[str, Any], *, confirmed_fingerprint: str) -> dict[str, Any]:
        fingerprint = manifest.get("fingerprint")
        if (manifest.get("operation") != OPERATION or manifest.get("schema_version") != SCHEMA_VERSION
                or fingerprint != guards._manifest_fingerprint(manifest) or fingerprint != confirmed_fingerprint):
            raise guards.CorrectionError("preview confirmation fingerprint mismatch")
        rows = manifest.get("targets")
        if not isinstance(rows, list) or not rows:
            raise guards.CorrectionError("invalid preview targets")
        targets = tuple(guards.Target.parse(row.get("target")) for row in rows)
        family = guards._exact_keys(manifest.get("family"), {"family_id", "user_product_ids", "before"}, field="family")
        desired = guards._exact_keys(manifest.get("desired"), {"family_name", "description"}, field="desired")
        journal = self.journal.get(fingerprint)
        if journal is None or journal.get("fingerprint") != fingerprint or journal.get("operation") != OPERATION:
            raise guards.CorrectionError("no matching operation journal exists")
        item_ids = [target.item_id for target in targets]
        first_local = self.local.read_target(targets[0].to_json())
        current_family = _family_snapshot(self.client.get_family(family["family_id"],
            credential_ref=first_local["account"].credential_ref))
        family_identity_ok = (current_family["family_id"] == family["family_id"]
            and current_family["user_id"] == family["before"]["user_id"]
            and current_family["domain_id"] == family["before"]["domain_id"]
            and current_family["attributes"] == family["before"]["attributes"])
        family_ok = family_identity_ok and current_family["family_name"] == desired["family_name"]
        unresolved: list[str] = []
        family_step = journal.get("steps", {}).get("family", {})
        if family_step.get("status") in {"started", "unknown"}:
            if family_ok:
                family_step["status"] = "reconciled"
                journal["steps"]["family"] = family_step
            else:
                unresolved.append("family")
        elif family_step.get("status") in {"succeeded", "reconciled"} and not family_ok:
            unresolved.append("family")
        pending: list[str] = []
        for target, row in zip(targets, rows):
            key = f"description:{target.item_id}"
            step = journal.get("steps", {}).get(key, {})
            actual = self.client.get_item_description(target.item_id,
                credential_ref=self.local.read_target(target.to_json())["account"].credential_ref).get("plain_text")
            if step.get("status") in {"started", "unknown"}:
                if actual == desired["description"]:
                    step["status"] = "reconciled"
                    journal["steps"][key] = step
                else:
                    unresolved.append(key)
            elif step.get("status") in {"succeeded", "reconciled"} and actual != desired["description"]:
                unresolved.append(key)
            elif step.get("status") not in {"started", "unknown", "succeeded", "reconciled"}:
                pending.append(key)
        observed_rows, _current_family_state = self._state(targets)
        for target, manifest_row, observed in zip(targets, rows, observed_rows):
            before = manifest_row.get("before", {})
            current = observed["before"]
            item_matches = (current.get("item_id") == before.get("item_id")
                and current.get("seller_id") == before.get("seller_id")
                and current.get("user_product_id") == before.get("user_product_id")
                and current.get("family_id") == family["family_id"]
                and current.get("protected") == before.get("protected"))
            if not item_matches:
                unresolved.append(f"listing:{target.item_id}")
        propagation_pending = any(row["before"]["family_name"] != desired["family_name"]
                                  for row in observed_rows)
        if unresolved:
            status = "unknown"
        elif pending:
            status = "ready_to_resume"
        elif propagation_pending:
            status = "pending_propagation"
        else:
            status = "completed"
        journal["status"] = status
        self._record(fingerprint, journal, "channel.listing-copy-correction.reconciled", status, item_ids,
            evidence={"family_name": current_family["family_name"], "family_matches": family_ok,
                      "pending_steps": pending, "unresolved_steps": unresolved,
                      "user_product_family_names": [row["before"]["family_name"] for row in observed_rows]})
        return {"operation_id": fingerprint, "status": status, "item_ids": item_ids,
                "pending_steps": pending, "unresolved_steps": unresolved,
                "family_name": current_family["family_name"], "propagation_pending": propagation_pending}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="受控预览/应用单商品家族文案修正")
    sub = parser.add_subparsers(dest="command", required=True)
    preview = sub.add_parser("preview", help="只读检查完整家族并生成私有确认清单")
    preview.add_argument("--spec", required=True)
    preview.add_argument("--manifest-out", required=True)
    inspect = sub.add_parser("inspect", help="只读列出家族成员、描述和全部商品属性")
    inspect.add_argument("--spec", required=True)
    apply = sub.add_parser("apply", help="按冻结清单修正文案")
    apply.add_argument("--manifest", required=True)
    apply.add_argument("--confirm-fingerprint", required=True)
    reconcile = sub.add_parser("reconcile", help="只读核对 UNKNOWN 与 family 异步传播")
    reconcile.add_argument("--manifest", required=True)
    reconcile.add_argument("--confirm-fingerprint", required=True)
    args = parser.parse_args(argv)
    try:
        base, auth = guards._build_application(require_write=args.command == "apply",
            manifest_path=args.manifest if args.command == "apply" else None)
        if args.command == "reconcile":
            base.journal = guards.FileJournal(args.manifest)
        app = ListingCopyCorrectionApplication(local=base.local, client=base.client, gate=base.gate,
            audit=base.audit, journal=base.journal, context=base.context, now=base.now)
        auth.require_system_operator()
        if args.command in {"preview", "inspect"}:
            spec = guards.load_private_json(args.spec, maximum=guards.MAX_SPEC_BYTES)
            manifest = app.preview(spec)
            if args.command == "preview":
                guards.write_private_json(args.manifest_out, manifest)
                output = {"preview": True, "fingerprint": manifest["fingerprint"], "family": manifest["family"],
                          "targets": manifest["targets"]}
            else:
                output = {"family": manifest["family"], "targets": manifest["targets"]}
            print(json.dumps(output, ensure_ascii=False, sort_keys=True))
            return 0
        manifest = guards.load_private_json(args.manifest, maximum=guards.MAX_MANIFEST_BYTES)
        if args.command == "reconcile":
            result = app.reconcile(manifest, confirmed_fingerprint=args.confirm_fingerprint)
        else:
            result = app.apply(manifest, confirmed_fingerprint=args.confirm_fingerprint)
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 0
    except guards.CorrectionError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    except Exception:
        print(json.dumps({"error": "operation failed; inspect the local audit/journal before continuing"}), file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
