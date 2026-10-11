#!/usr/bin/env python3
"""Guarded preview/apply/reconcile for size-only local MLC User Products."""
from __future__ import annotations

import argparse
import copy
import json
import re
import sys
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from scripts.temporary import meli_material_correction as guards

SCHEMA_VERSION = 1
OPERATION = "channel.meli-size-correction"
MAX_TARGETS = 50
SIZE_FIELDS = frozenset({"SIZE", "SIZE_GRID_ID", "SIZE_GRID_ROW_ID"})


def _attrs(value: object, *, field: str) -> list[dict[str, Any]]:
    if not isinstance(value, list) or any(not isinstance(row, dict) or not isinstance(row.get("id"), str) for row in value):
        raise guards.CorrectionError(f"{field} are unavailable")
    ids = [row["id"] for row in value]
    if len(ids) != len(set(ids)):
        raise guards.CorrectionError(f"{field} contain duplicate attributes")
    return value


def _single_attr(attrs: Sequence[Mapping[str, Any]], aid: str, *, required: bool = True) -> Mapping[str, Any] | None:
    matches = [row for row in attrs if row.get("id") == aid]
    if len(matches) > 1 or (required and len(matches) != 1):
        raise guards.CorrectionError(f"official {aid} attribute is unavailable or ambiguous")
    return matches[0] if matches else None


def _values(attr: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    values = attr.get("values")
    if isinstance(values, list):
        if any(not isinstance(v, dict) for v in values):
            raise guards.CorrectionError("official size chart values are malformed")
        return values
    if attr.get("value_id") is not None or attr.get("value_name") is not None:
        return [{"id": attr.get("value_id"), "name": attr.get("value_name")}]
    return []


def _value_signature(attr: Mapping[str, Any] | None) -> set[tuple[str, str]]:
    if attr is None:
        return set()
    return {(str(v.get("id") or "").casefold(), str(v.get("name") or "").strip().casefold())
            for v in _values(attr) if v.get("id") is not None or v.get("name") is not None}


def _same_attribute_value(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    left_values, right_values = _values(left), _values(right)
    left_ids = {str(v.get("id")).casefold() for v in left_values if v.get("id") is not None}
    right_ids = {str(v.get("id")).casefold() for v in right_values if v.get("id") is not None}
    left_names = {str(v.get("name")).strip().casefold() for v in left_values if v.get("name") is not None}
    right_names = {str(v.get("name")).strip().casefold() for v in right_values if v.get("name") is not None}
    return bool((left_ids & right_ids) or (left_names & right_names))


def _site_domain(value: object, site: str) -> str:
    domain = guards._identity(value, field="domain id").upper()
    return domain.removeprefix(site + "-")


def _spec(document: object) -> tuple[tuple[guards.Target, ...], dict[str, str]]:
    row = guards._exact_keys(document, {"schema_version", "targets", "desired"}, field="spec")
    if row["schema_version"] != SCHEMA_VERSION or not isinstance(row["targets"], list):
        raise guards.CorrectionError("invalid spec")
    if not 1 <= len(row["targets"]) <= MAX_TARGETS:
        raise guards.CorrectionError("spec must contain 1 to 50 targets")
    targets = tuple(guards.Target.parse(target) for target in row["targets"])
    if (len({t.item_id for t in targets}) != len(targets)
            or len({t.listing_key for t in targets}) != len(targets)
            or len({t.account_key for t in targets}) != 1
            or len({t.product_key for t in targets}) != 1
            or len({t.revision_id for t in targets}) != 1):
        raise guards.CorrectionError("targets must be distinct listings for one account, product, and revision")
    desired_row = guards._exact_keys(row["desired"], {"size", "grid_id", "row_id"}, field="desired")
    desired = {
        "size": guards._text(desired_row["size"], field="desired size", maximum=80),
        "grid_id": guards._identity(str(desired_row["grid_id"]), field="desired grid id"),
        "row_id": guards._identity(desired_row["row_id"], field="desired row id"),
    }
    if not desired["grid_id"].isdecimal():
        raise guards.CorrectionError("desired size grid id must be numeric")
    if desired["row_id"].isdecimal():
        desired["row_id"] = desired["grid_id"] + ":" + desired["row_id"]
    if not desired["row_id"].startswith(desired["grid_id"] + ":"):
        raise guards.CorrectionError("desired size row must belong to the numeric size grid")
    return targets, desired


def _family_snapshot(document: Mapping[str, Any]) -> dict[str, Any]:
    family_id = guards._family_id(document.get("family_id"))
    user_id = document.get("user_id")
    if type(user_id) is not int or user_id <= 0:
        raise guards.CorrectionError("family owner is unavailable")
    domain_id = guards._identity(document.get("domain_id"), field="family domain id")
    family_name = guards._text(document.get("family_name"), field="family name", maximum=200)
    attrs = _attrs(document.get("attributes"), field="family attributes")
    return {"family_id": family_id, "user_id": user_id, "domain_id": domain_id,
            "family_name": family_name, "attributes": attrs}


def _normalize_chart(document: object) -> dict[str, Any]:
    if not isinstance(document, dict):
        raise guards.CorrectionError("official size chart is unavailable")
    chart = copy.deepcopy(document)
    chart.pop("conversion_type", None)
    chart.pop("template_id", None)
    rows = chart.get("rows")
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise guards.CorrectionError("size chart rows are unavailable")
    for row in rows:
        row.pop("validate_row", None)
    return chart


def _snapshot(item: Mapping[str, Any]) -> dict[str, Any]:
    item_id = guards._identity(item.get("id"), field="item id")
    seller_id = item.get("seller_id")
    if type(seller_id) is not int or seller_id <= 0:
        raise guards.CorrectionError("remote seller identity is unavailable")
    up_id = guards._identity(item.get("user_product_id"), field="user product id")
    family_id = guards._family_id(item.get("family_id"))
    status = guards._text(item.get("status"), field="remote status", maximum=40)
    site_id = guards._identity(item.get("site_id"), field="remote site id")
    if status != "active":
        raise guards.CorrectionError("only active local MLC listings can be corrected")
    if any(item.get(key) is not None for key in ("global_id", "global_item_id", "global_user_product_id", "siteless_user_product_id")):
        raise guards.CorrectionError("CBT and Global User Products are not supported")
    domain_id = guards._identity(item.get("domain_id"), field="remote domain id") if item.get("domain_id") else None
    tags = item.get("tags")
    if (not isinstance(tags, list) or any(not isinstance(tag, str) or not tag or tag != tag.strip()
            or re.fullmatch(r"[A-Za-z0-9_-]{1,80}", tag) is None for tag in tags)
            or len(tags) != len(set(tags)) or "user_product_listing" not in tags):
        raise guards.CorrectionError("target is not an ordinary User Product listing")
    tags = sorted(tags)
    attrs = _attrs(item.get("attributes"), field="remote item attributes")
    for aid in SIZE_FIELDS:
        _single_attr(attrs, aid)
    variations = item.get("variations", [])
    if not isinstance(variations, list) or variations:
        raise guards.CorrectionError("only single-item User Products without variations are supported")
    pictures = item.get("pictures")
    if not isinstance(pictures, list) or any(not isinstance(x, dict) or not isinstance(x.get("id"), (str, int)) for x in pictures):
        raise guards.CorrectionError("remote pictures are unavailable")
    title = item.get("title")
    if not isinstance(title, str) or not title:
        raise guards.CorrectionError("remote title is unavailable")
    return {
        "item_id": item_id, "seller_id": seller_id, "user_product_id": up_id,
        "family_id": family_id, "site_id": site_id, "domain_id": domain_id, "status": status, "title": title,
        "family_name": guards._text(item.get("family_name"), field="remote family name", maximum=200),
        "tags": tags,
        "attributes": attrs,
        "protected": {
            "price": item.get("price"), "currency_id": item.get("currency_id"),
            "available_quantity": item.get("available_quantity"),
            "pictures": [str(x["id"]) for x in pictures], "category_id": item.get("category_id"),
            "seller_sku": item.get("seller_custom_field"),
        },
    }


def _outside_size(attrs: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    return sorted((row for row in attrs if row.get("id") not in SIZE_FIELDS), key=lambda row: row["id"])


def _size_projection(attrs: Sequence[Mapping[str, Any]]) -> dict[str, Mapping[str, Any]]:
    return {aid: _single_attr(attrs, aid, required=False) for aid in SIZE_FIELDS}


def _row_attributes(row: Mapping[str, Any]) -> list[dict[str, Any]]:
    return _attrs(row.get("attributes"), field="size chart row attributes")


def _validate_chart(chart: Mapping[str, Any], *, grid_id: str, row_id: str, size: str,
                    seller_id: int, site_id: str, domain_id: str,
                    item_attrs: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    if str(chart.get("id")) != grid_id or str(chart.get("seller_id")) != str(seller_id):
        raise guards.CorrectionError("size chart identity or account owner mismatch")
    chart_sites = chart.get("names")
    chart_site = chart.get("site_id")
    if chart_site is not None and chart_site != site_id:
        raise guards.CorrectionError("size chart does not match listing site and domain")
    if chart_site is None and (not isinstance(chart_sites, dict) or site_id not in chart_sites):
        raise guards.CorrectionError("size chart does not match listing site and domain")
    if _site_domain(chart.get("domain_id"), site_id) != _site_domain(domain_id, site_id):
        raise guards.CorrectionError("size chart does not match listing site and domain")
    chart_attrs = _attrs(chart.get("attributes"), field="size chart attributes")
    item_brand = _single_attr(item_attrs, "BRAND")
    item_gender = _single_attr(item_attrs, "GENDER")
    for aid, item_attr in (("BRAND", item_brand), ("GENDER", item_gender)):
        chart_attr = _single_attr(chart_attrs, aid)
        if not _value_signature(item_attr) or not _same_attribute_value(item_attr, chart_attr):
            raise guards.CorrectionError(f"size chart {aid.lower()} does not match the listing")
    rows = chart.get("rows")
    if not isinstance(rows, list) or any(not isinstance(x, dict) for x in rows):
        raise guards.CorrectionError("size chart rows are unavailable")
    matches = [r for r in rows if _normalized_row_id(grid_id, r.get("id")) == row_id]
    if len(matches) != 1:
        raise guards.CorrectionError("desired row is not present in the official size chart")
    row_attrs = _row_attributes(matches[0])
    row_size_attr = _single_attr(row_attrs, "SIZE")
    row_sizes = {str(v.get("name") or v.get("id") or "").strip().casefold() for v in _values(row_size_attr)}
    if len(row_sizes) != 1 or size.strip().casefold() not in row_sizes:
        raise guards.CorrectionError("desired size does not match the official size chart row")
    return {"grid_id": grid_id, "row_id": row_id, "size": size, "chart": chart}


def _normalized_row_id(grid_id: str, raw_id: object) -> str:
    row_id = guards._identity(str(raw_id), field="size chart row id")
    if row_id.isdecimal():
        return f"{grid_id}:{row_id}"
    return row_id


class SizeCorrectionApplication:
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
        snap = _snapshot(item)
        description = self.client.get_item_description(target.item_id, credential_ref=account.credential_ref)
        snap["description"] = guards._text(description.get("plain_text"), field="remote description")
        if snap["seller_id"] != seller_id or snap["site_id"] != "MLC" or not target.item_id.startswith("MLC"):
            raise guards.CorrectionError("only account-owned local MLC items are supported")
        return local, snap

    def _state(self, targets: Sequence[guards.Target], desired: Mapping[str, str]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        rows, locals_ = [], []
        for target in targets:
            local, snap = self._read(target)
            rows.append({"target": target.to_json(), "before": snap})
            locals_.append(local)
        up_ids = [r["before"]["user_product_id"] for r in rows]
        family_ids = {r["before"]["family_id"] for r in rows}
        seller_ids = {r["before"]["seller_id"] for r in rows}
        if len(family_ids) != 1 or len(seller_ids) != 1 or len(set(up_ids)) != len(up_ids):
            raise guards.CorrectionError("targets must be distinct User Products in one owned family")
        family_id, seller_id = next(iter(family_ids)), next(iter(seller_ids))
        credential = locals_[0]["account"].credential_ref
        family = _family_snapshot(self.client.get_family(family_id, credential_ref=credential))
        if family["family_id"] != family_id or family["user_id"] != seller_id:
            raise guards.CorrectionError("family identity or owner mismatch")
        if any(row["before"]["domain_id"] is not None and
               _site_domain(row["before"]["domain_id"], "MLC") != _site_domain(family["domain_id"], "MLC")
               for row in rows):
            raise guards.CorrectionError("listing family domain mismatch")
        family_up_ids = sorted(guards._id_list(self.client.get_family_user_products(
            family_id, credential_ref=credential).get("user_products_ids")))
        if family_up_ids != sorted(up_ids):
            raise guards.CorrectionError("family membership differs from the authorized targets")
        for up_id in family_up_ids:
            result = self.client.get_inventory_user_product_items(seller_id, up_id, credential_ref=credential)
            paging, ids = result.get("paging"), result.get("results")
            if not isinstance(paging, dict) or type(paging.get("total")) is not int or not isinstance(ids, list):
                raise guards.CorrectionError("User Product item list is incomplete")
            normalized = [guards._identity(x, field="associated item id") for x in ids]
            if paging["total"] != len(normalized) or len(set(normalized)) != len(normalized):
                raise guards.CorrectionError("User Product item list is incomplete")
            expected_item = next((r["before"]["item_id"] for r in rows
                                  if r["before"]["user_product_id"] == up_id), None)
            # Each supported UP must contain exactly its one authorized local item.
            if len(normalized) != 1 or normalized[0] != expected_item:
                raise guards.CorrectionError("User Product has extra or missing associated items")
        for row in rows:
            row["desired"] = dict(desired)
        # The official chart is read and frozen in the operation manifest.
        chart = _normalize_chart(self.client.get_size_chart(desired["grid_id"], credential_ref=credential))
        _validate_chart(chart, grid_id=desired["grid_id"], row_id=desired["row_id"],
            size=desired["size"], seller_id=seller_id, site_id="MLC", domain_id=family["domain_id"],
            item_attrs=rows[0]["before"]["attributes"])
        for row in rows[1:]:
            _validate_chart(chart, grid_id=desired["grid_id"], row_id=desired["row_id"],
                size=desired["size"], seller_id=seller_id, site_id="MLC", domain_id=family["domain_id"],
                item_attrs=row["before"]["attributes"])
        return rows, {"family_id": family_id, "user_product_ids": family_up_ids,
                      "before": family, "chart": chart}

    def preview(self, spec_document: object) -> dict[str, Any]:
        targets, desired = _spec(spec_document)
        rows, family = self._state(targets, desired)
        manifest: dict[str, Any] = {"schema_version": SCHEMA_VERSION, "operation": OPERATION,
            "desired": desired, "family": family, "targets": rows, "created_at": self.now().isoformat()}
        manifest["fingerprint"] = guards._manifest_fingerprint(manifest)
        return manifest

    def _record(self, operation_id: str, journal: dict[str, Any], action: str, status: str,
                item_ids: Sequence[str], *, evidence: Mapping[str, Any] | None = None) -> None:
        journal["updated_at"] = self.now().isoformat()
        self.journal.put(operation_id, journal)
        tag = guards.sha256_json(list(item_ids))[:12]
        event_id = f"{operation_id}:{action.rsplit('.', 1)[-1]}:{status}:{tag}"
        if self.audit.get(event_id) is None:
            from commerce_ops.application.audit.contracts import AuditEvent, AuditResult
            result = AuditResult.FAILURE if status in {"unknown", "failed"} else AuditResult.SUCCESS
            self.audit.append(AuditEvent.from_context(self.context, event_id=event_id, action=action,
                object_type="channel.correction", object_id=operation_id, result=result,
                change_summary={"status": status, "item_ids": list(item_ids),
                    "manifest_fingerprint": journal["fingerprint"], "evidence": evidence or {}},
                occurred_at=self.now()))

    @staticmethod
    def _size_state(current_attrs: Sequence[Mapping[str, Any]], before_attrs: Sequence[Mapping[str, Any]],
                    desired: Mapping[str, str]) -> str:
        current = _size_projection(current_attrs)
        before = _size_projection(before_attrs)
        desired_values = {"SIZE": desired["size"], "SIZE_GRID_ID": desired["grid_id"],
                          "SIZE_GRID_ROW_ID": desired["row_id"]}
        if all(current[aid] is not None and current[aid].get("value_name") == desired_values[aid]
               for aid in SIZE_FIELDS):
            return "desired"
        if all(current[aid] == before[aid] for aid in SIZE_FIELDS):
            return "before"
        raise guards.CorrectionError("size fields drifted from preview")

    def _current_matches(self, target: guards.Target, before: Mapping[str, Any], desired: Mapping[str, str],
                         family_id: str) -> str:
        local, current = self._read(target)
        if (current["item_id"] != before["item_id"] or current["seller_id"] != before["seller_id"]
                or current["user_product_id"] != before["user_product_id"] or current["family_id"] != family_id
                or current["site_id"] != "MLC" or current["status"] != "active"
                or current["domain_id"] != before["domain_id"]
                or current["family_name"] != before["family_name"]
                or current["description"] != before["description"]
                or current["protected"] != before["protected"] or current["tags"] != before["tags"]
                or _outside_size(current["attributes"]) != _outside_size(before["attributes"])):
            raise guards.CorrectionError("protected listing state drifted")
        return self._size_state(current["attributes"], before["attributes"], desired)

    def apply(self, manifest: Mapping[str, Any], *, confirmed_fingerprint: str) -> dict[str, Any]:
        with self.journal.operation_lock():
            return self._apply_locked(manifest, confirmed_fingerprint=confirmed_fingerprint)

    def _apply_locked(self, manifest: Mapping[str, Any], *, confirmed_fingerprint: str) -> dict[str, Any]:
        fingerprint = manifest.get("fingerprint")
        if (manifest.get("operation") != OPERATION or manifest.get("schema_version") != SCHEMA_VERSION
                or fingerprint != guards._manifest_fingerprint(manifest) or fingerprint != confirmed_fingerprint):
            raise guards.CorrectionError("preview confirmation fingerprint mismatch")
        rows = manifest.get("targets")
        if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_TARGETS:
            raise guards.CorrectionError("invalid preview targets")
        targets = tuple(guards.Target.parse(r.get("target")) for r in rows)
        targets2, desired = _spec({"schema_version": SCHEMA_VERSION,
            "targets": [t.to_json() for t in targets], "desired": manifest.get("desired")})
        if targets != targets2 or any(set(r) != {"target", "before", "desired"} or r["desired"] != desired for r in rows):
            raise guards.CorrectionError("preview target or desired fields are inconsistent")
        if getattr(getattr(self.context, "source", None), "value", None) != "cli":
            raise guards.CorrectionError("apply requires Admin CLI capability")
        from commerce_ops.application.contracts import Capability
        if not self.context.has_capability(Capability.ADMIN):
            raise guards.CorrectionError("apply requires Admin CLI capability")
        from commerce_ops.application.channel.services import CHANNEL_WRITE_OPERATION
        self.gate.require_write_allowed(self.context, CHANNEL_WRITE_OPERATION)
        item_ids = [t.item_id for t in targets]
        journal = self.journal.get(fingerprint)
        if journal and (journal.get("fingerprint") != fingerprint or journal.get("operation") != OPERATION):
            raise guards.CorrectionError("journal does not match preview")
        if journal and journal.get("status") == "completed":
            return {"operation_id": fingerprint, "status": "completed", "item_ids": item_ids,
                    "manifest_fingerprint": fingerprint}
        journal = journal or {"schema_version": SCHEMA_VERSION, "operation": OPERATION,
            "fingerprint": fingerprint, "status": "prepared", "steps": {}}
        self._record(fingerprint, journal, "channel.meli-size-correction.prepared", "prepared", item_ids,
                     evidence={"family": manifest["family"], "targets": rows, "desired": desired})
        fresh_rows, fresh_family = self._state(targets, desired)
        if fresh_rows != rows or fresh_family != manifest["family"]:
            if not journal["steps"]:
                raise guards.CorrectionError("remote or local state changed after preview")
            # Resume allows only the exact size change already recorded for each completed/started step.
        family = manifest["family"]
        for target, row in zip(targets, rows):
            key = f"item:{target.item_id}"
            step = journal["steps"].get(key, {})
            state = self._current_matches(target, row["before"], desired, family["family_id"])
            local = self.local.read_target(target.to_json())
            credential = local["account"].credential_ref
            if step.get("status") in {"started", "unknown"}:
                if state != "desired":
                    raise guards.CorrectionError("item update outcome is unknown; no resend was attempted")
                step["status"] = "reconciled"
                journal["steps"][key] = step
                self._record(fingerprint, journal, "channel.meli-size-correction.outcome", "reconciled", [target.item_id])
                continue
            if step.get("status") in {"succeeded", "reconciled"}:
                if state != "desired":
                    raise guards.CorrectionError("size listing drifted after update; no resend attempted")
                continue
            if state == "desired":
                journal["steps"][key] = {"status": "reconciled", "payload_hash": guards.sha256_json({})}
                self._record(fingerprint, journal, "channel.meli-size-correction.outcome", "reconciled", [target.item_id])
                continue
            # Re-check every family member, revision, chart, and protected field immediately before sending.
            latest_rows, latest_family = self._state(targets, desired)
            for current_row, frozen_row in zip(latest_rows, rows):
                if (current_row["target"] != frozen_row["target"] or current_row["before"]["item_id"] != frozen_row["before"]["item_id"]
                        or current_row["before"]["seller_id"] != frozen_row["before"]["seller_id"]
                        or current_row["before"]["user_product_id"] != frozen_row["before"]["user_product_id"]
                        or current_row["before"]["family_id"] != frozen_row["before"]["family_id"]
                        or current_row["before"]["status"] != frozen_row["before"]["status"]
                        or current_row["before"]["domain_id"] != frozen_row["before"]["domain_id"]
                        or current_row["before"]["family_name"] != frozen_row["before"]["family_name"]
                        or current_row["before"]["description"] != frozen_row["before"]["description"]
                        or current_row["before"]["tags"] != frozen_row["before"]["tags"]
                        or current_row["before"]["protected"] != frozen_row["before"]["protected"]
                        or _outside_size(current_row["before"]["attributes"]) != _outside_size(frozen_row["before"]["attributes"])):
                    raise guards.CorrectionError("family listing scope or protected state drifted immediately before send")
                observed_size = self._size_state(current_row["before"]["attributes"],
                    frozen_row["before"]["attributes"], desired)
                prior_step = journal["steps"].get(f"item:{current_row['target']['item_id']}", {})
                if prior_step.get("status") in {"started", "unknown", "succeeded", "reconciled"} and observed_size != "desired":
                    raise guards.CorrectionError("previous size update is unresolved; no send attempted")
            if (latest_family["family_id"] != family["family_id"]
                    or latest_family["user_product_ids"] != family["user_product_ids"]
                    or latest_family["before"] != family["before"]
                    or guards.sha256_json(latest_family["chart"]) != guards.sha256_json(family["chart"])):
                raise guards.CorrectionError("family or size chart changed immediately before send")
            payload = {"attributes": [
                {"id": "SIZE", "value_id": None, "value_name": desired["size"]},
                {"id": "SIZE_GRID_ID", "value_id": None, "value_name": desired["grid_id"]},
                {"id": "SIZE_GRID_ROW_ID", "value_id": None, "value_name": desired["row_id"]},
            ]}
            self.gate.require_write_allowed(self.context, CHANNEL_WRITE_OPERATION)
            journal["status"] = "started"
            journal["steps"][key] = {"status": "started", "payload_hash": guards.sha256_json(payload)}
            self._record(fingerprint, journal, "channel.meli-size-correction.send-started", "started",
                         [target.item_id], evidence={"before": row["before"], "desired": desired})
            try:
                response = self.client.put_item(target.item_id, payload, credential_ref=credential)
                if response.get("id") != target.item_id:
                    raise guards.CorrectionError("item update response identity mismatch")
                if self._current_matches(target, row["before"], desired, family["family_id"]) != "desired":
                    raise guards.CorrectionError("item update readback differs from desired size")
            except Exception as exc:
                journal["status"] = "unknown"
                journal["steps"][key]["status"] = "unknown"
                journal["steps"][key]["error"] = guards._safe_failure_details(exc)
                self._record(fingerprint, journal, "channel.meli-size-correction.outcome", "unknown", [target.item_id])
                raise guards.CorrectionError("item update outcome is unknown; no resend was attempted") from None
            journal["steps"][key]["status"] = "succeeded"
            journal["status"] = "prepared"
            self._record(fingerprint, journal, "channel.meli-size-correction.outcome", "succeeded", [target.item_id])
        journal["status"] = "completed"
        self._record(fingerprint, journal, "channel.meli-size-correction.completed", "completed", item_ids)
        return {"operation_id": fingerprint, "status": "completed", "item_ids": item_ids,
                "manifest_fingerprint": fingerprint}

    def reconcile(self, manifest: Mapping[str, Any], *, confirmed_fingerprint: str) -> dict[str, Any]:
        with self.journal.operation_lock():
            fingerprint = manifest.get("fingerprint")
            if (manifest.get("operation") != OPERATION or fingerprint != confirmed_fingerprint
                    or fingerprint != guards._manifest_fingerprint(manifest)):
                raise guards.CorrectionError("preview confirmation fingerprint mismatch")
            journal = self.journal.get(fingerprint)
            if not journal or journal.get("operation") != OPERATION or journal.get("fingerprint") != fingerprint:
                raise guards.CorrectionError("no matching operation journal exists")
            targets = tuple(guards.Target.parse(row["target"]) for row in manifest["targets"])
            desired = manifest["desired"]
            _current_rows, current_family = self._state(targets, desired)
            frozen_family = manifest["family"]
            if (current_family["family_id"] != frozen_family["family_id"]
                    or current_family["user_product_ids"] != frozen_family["user_product_ids"]
                    or current_family["before"] != frozen_family["before"]
                    or guards.sha256_json(current_family["chart"]) != guards.sha256_json(frozen_family["chart"])):
                raise guards.CorrectionError("family or size chart changed since preview")
            unresolved, pending = [], []
            for target, row in zip(targets, manifest["targets"]):
                key = f"item:{target.item_id}"
                step = journal.get("steps", {}).get(key, {})
                state = self._current_matches(target, row["before"], desired, manifest["family"]["family_id"])
                if step.get("status") in {"started", "unknown"}:
                    if state == "desired":
                        step["status"] = "reconciled"
                        journal["steps"][key] = step
                    else:
                        unresolved.append(target.item_id)
                elif step.get("status") in {"succeeded", "reconciled"}:
                    if state != "desired":
                        unresolved.append(target.item_id)
                else:
                    pending.append(target.item_id)
            status = "unknown" if unresolved else "ready_to_resume" if pending else "completed"
            journal["status"] = status
            item_ids = [t.item_id for t in targets]
            self._record(fingerprint, journal, "channel.meli-size-correction.reconciled", status, item_ids,
                         evidence={"unresolved_items": unresolved, "pending_items": pending})
            return {"operation_id": fingerprint, "status": status, "unresolved_items": unresolved,
                    "pending_items": pending, "item_ids": item_ids}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="受控预览/应用普通 MLC User Product 尺码纠正")
    sub = parser.add_subparsers(dest="command", required=True)
    preview = sub.add_parser("preview", help="只读核验完整 family、User Product、官方尺码表并冻结清单")
    preview.add_argument("--spec", required=True)
    preview.add_argument("--manifest-out", required=True)
    apply = sub.add_parser("apply", help="按确认指纹逐条更新三项尺码属性并回读")
    apply.add_argument("--manifest", required=True)
    apply.add_argument("--confirm-fingerprint", required=True)
    reconcile = sub.add_parser("reconcile", help="只读核对未知结果，不自动重发")
    reconcile.add_argument("--manifest", required=True)
    reconcile.add_argument("--confirm-fingerprint", required=True)
    args = parser.parse_args(argv)
    try:
        base, auth = guards._build_application(require_write=args.command == "apply",
            manifest_path=args.manifest if args.command == "apply" else None)
        if args.command == "reconcile":
            base.journal = guards.FileJournal(args.manifest)
        app = SizeCorrectionApplication(local=base.local, client=base.client, gate=base.gate,
            audit=base.audit, journal=base.journal, context=base.context, now=base.now)
        auth.require_system_operator()
        if args.command == "preview":
            spec = guards.load_private_json(args.spec, maximum=guards.MAX_SPEC_BYTES)
            manifest = app.preview(spec)
            guards.write_private_json(args.manifest_out, manifest)
            print(json.dumps({"preview": True, "fingerprint": manifest["fingerprint"],
                "family": {"family_id": manifest["family"]["family_id"],
                           "user_product_ids": manifest["family"]["user_product_ids"]},
                "targets": [{"target": row["target"], "desired": row["desired"]} for row in manifest["targets"]]},
                ensure_ascii=False, sort_keys=True))
            return 0
        manifest = guards.load_private_json(args.manifest, maximum=guards.MAX_MANIFEST_BYTES)
        result = (app.reconcile(manifest, confirmed_fingerprint=args.confirm_fingerprint)
                  if args.command == "reconcile" else
                  app.apply(manifest, confirmed_fingerprint=args.confirm_fingerprint))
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
