#!/usr/bin/env python3
"""One-time, narrowly scoped Mercado Libre belt correction.

This tool never edits local Product Revisions, Listing Plans, Submissions,
inventory, prices, pictures, or SKU mappings. Preview emits a private manifest
that binds two exact local Listing identities and their current remote state.
Apply accepts only that manifest and its fingerprint.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import stat
import sys
import tempfile
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Protocol, Sequence


SCHEMA_VERSION = 1
OPERATION = "channel.meli-material-correction"
OLD_PHRASES = (
    ("Cuero Sintético", "Poliéster"),
    ("Piel sintética", "poliéster"),
    ("cuero sintético", "poliéster"),
)
MAX_SPEC_BYTES = 64 * 1024
MAX_MANIFEST_BYTES = 256 * 1024


class CorrectionError(ValueError):
    """Safe, stable user-facing failure without response bodies or secrets."""


def canonical_json(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def sha256_json(value: object) -> str:
    return hashlib.sha256(canonical_json(value)).hexdigest()


def _exact_keys(value: object, expected: set[str], *, field: str) -> Mapping[str, Any]:
    if not isinstance(value, dict) or set(value) != expected:
        raise CorrectionError(f"invalid {field} shape")
    return value


def _text(value: object, *, field: str, maximum: int = 20000) -> str:
    if not isinstance(value, str) or not value or len(value) > maximum or any(ord(c) < 32 and c not in "\n\t\r" for c in value):
        raise CorrectionError(f"invalid {field}")
    return value


def _identity(value: object, *, field: str) -> str:
    token = _text(value, field=field, maximum=160)
    if token != token.strip() or any(ch.isspace() for ch in token):
        raise CorrectionError(f"invalid {field}")
    return token


def _replace_material_phrase(value: str) -> str:
    updated = value
    for old, new in OLD_PHRASES:
        updated = updated.replace(old, new)
    return updated


def _protected_projection(item: Mapping[str, Any]) -> dict[str, Any]:
    """Read-only snapshot of fields this operation is forbidden to change."""
    variations = item.get("variations")
    sku_projection = []
    if isinstance(variations, list):
        for variation in variations:
            if not isinstance(variation, dict):
                raise CorrectionError("remote variation data is malformed")
            sku_projection.append({
                "id": variation.get("id"),
                "seller_custom_field": variation.get("seller_custom_field"),
                "attributes": variation.get("attributes", []),
            })
    attrs = item.get("attributes")
    if not isinstance(attrs, list):
        raise CorrectionError("remote item attributes are unavailable")
    other_attributes = [node for node in attrs if isinstance(node, dict) and node.get("id") != "MATERIAL"]
    pictures = item.get("pictures", [])
    if not isinstance(pictures, list):
        raise CorrectionError("remote picture data is malformed")
    picture_ids = []
    for picture in pictures:
        if not isinstance(picture, dict) or not isinstance(picture.get("id"), (str, int)):
            raise CorrectionError("remote picture data is malformed")
        picture_ids.append(str(picture["id"]))
    return {
        "price": item.get("price"),
        "currency_id": item.get("currency_id"),
        "available_quantity": item.get("available_quantity"),
        "picture_ids": picture_ids,
        "sku_variations": sku_projection,
        "other_attributes": other_attributes,
        "category_id": item.get("category_id"),
    }


def _material_value(item: Mapping[str, Any]) -> tuple[int, str]:
    attributes = item.get("attributes")
    if not isinstance(attributes, list):
        raise CorrectionError("remote item attributes are unavailable")
    matches = [(i, node) for i, node in enumerate(attributes) if isinstance(node, dict) and node.get("id") == "MATERIAL"]
    if len(matches) != 1:
        raise CorrectionError("remote item must have exactly one MATERIAL attribute")
    index, node = matches[0]
    value = node.get("value_name")
    if not isinstance(value, str) or not value:
        raise CorrectionError("remote MATERIAL value is unavailable")
    return index, value


def _remote_snapshot(item: Mapping[str, Any], description: Mapping[str, Any]) -> dict[str, Any]:
    item_id = _identity(item.get("id"), field="item id")
    seller_id = item.get("seller_id")
    if type(seller_id) is not int or seller_id <= 0:
        raise CorrectionError("remote seller identity is unavailable")
    _index, material = _material_value(item)
    title = _text(item.get("title"), field="remote title")
    family_name = item.get("family_name")
    if family_name is not None:
        family_name = _text(family_name, field="remote family name")
    user_product_id = item.get("user_product_id")
    if user_product_id is not None:
        user_product_id = _identity(user_product_id, field="user product id")
    status = _text(item.get("status"), field="remote status", maximum=40)
    plain_text = _text(description.get("plain_text"), field="remote description")
    return {
        "item_id": item_id,
        "seller_id": seller_id,
        "user_product_id": user_product_id,
        "status": status,
        "title": title,
        "family_name": family_name,
        "material": material,
        "description": plain_text,
        "protected_projection": _protected_projection(item),
    }


def _desired(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    material = _replace_material_phrase(snapshot["material"])
    if material != snapshot["material"]:
        material = "Poliéster"
    if material == snapshot["material"] and "Poliéster" not in material and "poliéster" not in material:
        raise CorrectionError("MATERIAL does not contain an approved replacement phrase")
    user_product_id = snapshot["user_product_id"]
    if user_product_id:
        family_name = snapshot["family_name"]
        if not family_name:
            raise CorrectionError("user product is missing family_name")
        family_name = _replace_material_phrase(family_name)
        title = _replace_material_phrase(snapshot["title"])
    else:
        family_name = None
        title = _replace_material_phrase(snapshot["title"])
    description = _replace_material_phrase(snapshot["description"])
    if description == snapshot["description"] and "Poliéster" not in description and "poliéster" not in description:
        raise CorrectionError("description does not contain an approved replacement phrase")
    return {"material": material, "family_name": family_name, "title": title, "description": description}


def _manifest_fingerprint(manifest: Mapping[str, Any]) -> str:
    unsigned = dict(manifest)
    unsigned.pop("fingerprint", None)
    return sha256_json(unsigned)


def _safe_failure_details(exc: Exception) -> dict[str, Any]:
    """Return only bounded stable adapter diagnostics, never exception text/body."""
    name = type(exc).__name__
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9]{0,63}", name):
        name = "Exception"
    details: dict[str, Any] = {"type": name}
    from mercado_ops.adapters.v2.transport import HttpFailure, TransportFailure
    if isinstance(exc, HttpFailure):
        details["status"] = int(exc.status)
        from mercado_ops.adapters.v2.client import extract_error_cause_codes, extract_error_identifier
        identifier = extract_error_identifier(exc.body_bytes)
        if isinstance(identifier, str) and len(identifier) <= 96:
            details["error"] = identifier
        causes = extract_error_cause_codes(exc.body_bytes)
        if causes:
            details["cause_codes"] = [code for code in causes if len(code) <= 96]
    elif isinstance(exc, TransportFailure):
        reason = getattr(exc.reason, "value", None)
        if reason in {"timeout", "disconnect", "response_lost", "malformed_response"}:
            details["reason"] = reason
    return details


def load_private_json(path: str | Path, *, maximum: int) -> dict[str, Any]:
    candidate = Path(path)
    try:
        info = candidate.lstat()
        if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode) or info.st_size > maximum:
            raise CorrectionError("input file must be a regular bounded file")
        if info.st_mode & 0o077:
            raise CorrectionError("input file permissions must be private (0600)")
        raw = candidate.read_bytes()
        value = json.loads(raw)
    except CorrectionError:
        raise
    except Exception:
        raise CorrectionError("input file could not be read") from None
    if not isinstance(value, dict):
        raise CorrectionError("input must be a JSON object")
    return value


def write_private_json(path: str | Path, value: Mapping[str, Any]) -> None:
    target = Path(path)
    parent = target.parent
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if parent.is_symlink() or target.is_symlink():
        raise CorrectionError("manifest path may not traverse a symlink")
    fd, tmp_name = tempfile.mkstemp(prefix=".meli-material-", dir=parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(canonical_json(value) + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, target)
        dir_fd = os.open(parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass


class MeliClientPort(Protocol):
    def get_current_user(self, *, credential_ref: str) -> dict[str, Any]: ...
    def get_item(self, item_id: str, *, credential_ref: str) -> dict[str, Any]: ...
    def get_item_description(self, item_id: str, *, credential_ref: str) -> dict[str, Any]: ...
    def get_inventory_user_product_items(self, seller_id: int, user_product_id: str, *, credential_ref: str) -> dict[str, Any]: ...
    def put_item(self, item_id: str, payload_doc: Any, *, credential_ref: str) -> dict[str, Any]: ...
    def put_item_description(self, item_id: str, payload_doc: Any, *, credential_ref: str) -> dict[str, Any]: ...


class AuditPort(Protocol):
    def append(self, event: object) -> None: ...
    def get(self, event_id: str) -> object | None: ...


class JournalPort(Protocol):
    def get(self, operation_id: str) -> dict[str, Any] | None: ...
    def put(self, operation_id: str, document: Mapping[str, Any]) -> None: ...


class LocalReadPort(Protocol):
    def read_target(self, target: Mapping[str, Any]) -> Mapping[str, Any]: ...


@dataclass(frozen=True)
class Target:
    account_key: str
    listing_key: str
    product_key: str
    revision_id: str
    item_id: str

    @classmethod
    def parse(cls, value: object) -> "Target":
        row = _exact_keys(value, {"account_key", "listing_key", "product_key", "revision_id", "item_id"}, field="target")
        return cls(**{key: _identity(row[key], field=key) for key in row})

    def to_json(self) -> dict[str, str]:
        return {"account_key": self.account_key, "listing_key": self.listing_key,
                "product_key": self.product_key, "revision_id": self.revision_id, "item_id": self.item_id}


def parse_spec(document: object) -> tuple[Target, ...]:
    spec = _exact_keys(document, {"schema_version", "targets"}, field="spec")
    if spec["schema_version"] != SCHEMA_VERSION or not isinstance(spec["targets"], list) or len(spec["targets"]) != 2:
        raise CorrectionError("spec must authorize exactly two targets")
    targets = tuple(Target.parse(row) for row in spec["targets"])
    if len({target.item_id for target in targets}) != 2 or len({target.listing_key for target in targets}) != 2:
        raise CorrectionError("targets must identify two distinct listings")
    return targets


class MaterialCorrectionApplication:
    """Narrow Application use case; all writes are audited and resumable."""

    def __init__(self, *, local: LocalReadPort, client: MeliClientPort, gate: object,
                 audit: AuditPort, journal: JournalPort, context: object,
                 now=lambda: datetime.now(timezone.utc)) -> None:
        self.local, self.client, self.gate = local, client, gate
        self.audit, self.journal, self.context, self.now = audit, journal, context, now

    def _read_target(self, target: Target) -> tuple[Mapping[str, Any], dict[str, Any], dict[str, Any]]:
        local = self.local.read_target(target.to_json())
        account, listing, latest_revision = local.get("account"), local.get("listing"), local.get("latest_revision_id")
        if (getattr(getattr(account, "channel", None), "value", None) != "mercado_libre"
                or getattr(getattr(account, "status", None), "value", None) != "enabled"):
            raise CorrectionError("target account is unavailable")
        if account.channel_account_key != target.account_key or account.credential_ref == "":
            raise CorrectionError("target account identity changed")
        if (listing.listing_key != target.listing_key or listing.channel_account_key != target.account_key
                or listing.product_key != target.product_key or listing.external_listing_id != target.item_id
                or listing.lifecycle_status.value != "active"):
            raise CorrectionError("local listing identity changed")
        if latest_revision != target.revision_id:
            raise CorrectionError("product revision changed")
        user = self.client.get_current_user(credential_ref=account.credential_ref)
        seller_id = user.get("id") if isinstance(user, dict) else None
        if type(seller_id) is not int or seller_id <= 0:
            raise CorrectionError("seller identity could not be verified")
        item = self.client.get_item(target.item_id, credential_ref=account.credential_ref)
        if item.get("id") != target.item_id or item.get("seller_id") != seller_id:
            raise CorrectionError("remote item ownership or identity mismatch")
        description = self.client.get_item_description(target.item_id, credential_ref=account.credential_ref)
        snapshot = _remote_snapshot(item, description)
        if snapshot["seller_id"] != seller_id:
            raise CorrectionError("remote item owner mismatch")
        return local, snapshot, _desired(snapshot)

    def _user_product_links(self, targets: Sequence[Target], observations: Sequence[Mapping[str, Any]],
                            accounts: Sequence[object]) -> None:
        authorized = {target.item_id for target in targets}
        seen: dict[tuple[str, str], set[str]] = {}
        for target, snapshot, account in zip(targets, observations, accounts):
            up_id = snapshot["user_product_id"]
            if not up_id:
                continue
            key = (target.account_key, up_id)
            if key in seen:
                continue
            result = self.client.get_inventory_user_product_items(
                snapshot["seller_id"], up_id, credential_ref=account.credential_ref,
            )
            paging, raw_ids = result.get("paging"), result.get("results")
            if not isinstance(paging, dict) or type(paging.get("total")) is not int or not isinstance(raw_ids, list):
                raise CorrectionError("user product item list is incomplete")
            ids = [_identity(item_id, field="associated item id") for item_id in raw_ids]
            if paging["total"] != len(ids) or len(set(ids)) != len(ids) or not ids:
                raise CorrectionError("user product item list is incomplete")
            if not set(ids).issubset(authorized) or target.item_id not in ids:
                raise CorrectionError("user product has items outside the authorized target set")
            seen[key] = set(ids)

    def preview(self, spec_document: object) -> dict[str, Any]:
        targets = parse_spec(spec_document)
        rows, snapshots, desired, accounts = [], [], [], []
        for target in targets:
            local, snapshot, changes = self._read_target(target)
            rows.append({"target": target.to_json(), "before": snapshot, "desired": changes})
            snapshots.append(snapshot)
            desired.append(changes)
            accounts.append(local["account"])
        self._user_product_links(targets, snapshots, accounts)
        manifest: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "operation": OPERATION,
            "targets": rows,
            "created_at": self.now().isoformat(),
        }
        manifest["fingerprint"] = _manifest_fingerprint(manifest)
        return manifest

    def _audit_event(self, *, event_id: str, action: str, operation_id: str,
                     status: str, target_ids: Sequence[str], evidence: Mapping[str, Any]) -> object:
        from commerce_ops.application.audit.contracts import AuditEvent, AuditResult
        result = AuditResult.FAILURE if status in {"unknown", "failed", "needs_review"} else AuditResult.SUCCESS
        return AuditEvent.from_context(
            self.context, event_id=event_id, action=action,
            object_type="channel.correction", object_id=operation_id,
            result=result,
            change_summary={"status": status, "item_ids": list(target_ids),
                            "manifest_fingerprint": evidence.get("fingerprint"),
                            "evidence": evidence.get("targets", []),
                            "step_error": evidence.get("step_error")},
            occurred_at=self.now(),
        )

    def _record(self, operation_id: str, journal: dict[str, Any], *, action: str,
                status: str, item_ids: Sequence[str], step_key: str = "operation",
                evidence: Mapping[str, Any] | None = None) -> None:
        journal["updated_at"] = self.now().isoformat()
        self.journal.put(operation_id, journal)
        event_id = f"{operation_id}:{step_key}:{action.rsplit('.', 1)[-1]}:{status}"
        existing = self.audit.get(event_id)
        if existing is None:
            self.audit.append(self._audit_event(event_id=event_id, action=action,
                operation_id=operation_id, status=status, target_ids=item_ids,
                evidence=evidence or {"fingerprint": journal.get("fingerprint")}))

    def _refresh_one(self, target: Target, expected_before: Mapping[str, Any],
                     expected_after: Mapping[str, Any]) -> bool:
        local, observed, _desired_state = self._read_target(target)
        if observed == expected_after:
            return True
        if observed != expected_before:
            raise CorrectionError("remote target drifted from preview")
        return False

    def apply(self, manifest: Mapping[str, Any], *, confirmed_fingerprint: str) -> dict[str, Any]:
        lock = getattr(self.journal, "operation_lock", None)
        if lock is None:
            return self._apply_locked(manifest, confirmed_fingerprint=confirmed_fingerprint)
        with lock():
            return self._apply_locked(manifest, confirmed_fingerprint=confirmed_fingerprint)

    def _apply_locked(self, manifest: Mapping[str, Any], *, confirmed_fingerprint: str) -> dict[str, Any]:
        unsigned = dict(manifest)
        if unsigned.get("operation") != OPERATION or unsigned.get("schema_version") != SCHEMA_VERSION:
            raise CorrectionError("unsupported preview manifest")
        fingerprint = unsigned.get("fingerprint")
        if not isinstance(fingerprint, str) or fingerprint != _manifest_fingerprint(unsigned) or fingerprint != confirmed_fingerprint:
            raise CorrectionError("preview confirmation fingerprint mismatch")
        rows = unsigned.get("targets")
        if not isinstance(rows, list) or len(rows) != 2:
            raise CorrectionError("preview manifest must contain exactly two targets")
        targets = tuple(Target.parse(row.get("target")) for row in rows)
        if len({target.item_id for target in targets}) != 2:
            raise CorrectionError("preview target identity duplicated")
        if getattr(getattr(self.context, "source", None), "value", None) != "cli" or not callable(
                getattr(self.context, "has_capability", None)):
            raise CorrectionError("apply requires Admin CLI capability")
        from commerce_ops.application.contracts import Capability
        if not self.context.has_capability(Capability.ADMIN):
            raise CorrectionError("apply requires Admin CLI capability")
        for target, row in zip(targets, rows):
            if not isinstance(row, dict) or set(row) != {"target", "before", "desired"}:
                raise CorrectionError("preview target row shape is invalid")
            if row["target"] != target.to_json() or not isinstance(row["before"], dict):
                raise CorrectionError("preview target identity is invalid")
            if row["desired"] != _desired(row["before"]):
                raise CorrectionError("preview desired fields do not match the frozen before snapshot")
        operation_id = fingerprint
        from commerce_ops.application.channel.services import CHANNEL_WRITE_OPERATION
        self.gate.require_write_allowed(self.context, CHANNEL_WRITE_OPERATION)
        item_ids = [target.item_id for target in targets]
        journal = self.journal.get(operation_id)
        is_new = journal is None
        journal = journal or {
            "schema_version": SCHEMA_VERSION, "operation": OPERATION,
            "fingerprint": fingerprint, "steps": {}, "status": "prepared",
        }
        if journal.get("fingerprint") != fingerprint or journal.get("operation") != OPERATION:
            raise CorrectionError("journal does not match this preview")
        self._record(operation_id, journal, action="channel.material-correction.prepared",
                     status="prepared", item_ids=item_ids)

        # A new operation compares every read to the frozen preview before sending.
        # A resumed operation reconciles each durable step and never repeats a SEND.
        if is_new:
            current = self.preview({"schema_version": SCHEMA_VERSION, "targets": [t.to_json() for t in targets]})
            if current["targets"] != rows:
                raise CorrectionError("remote or local state changed after preview")

        # Only mutate the two allowlisted item fields, once per User Product.
        groups: dict[str, list[int]] = {}
        for index, row in enumerate(rows):
            before = row["before"]
            group = before["user_product_id"] or f"item:{targets[index].item_id}"
            groups.setdefault(group, []).append(index)
        for group, indices in groups.items():
            index = indices[0]
            target, row = targets[index], rows[index]
            before, desired = row["before"], row["desired"]
            item_step = f"item:{group}"
            step = journal["steps"].get(item_step, {})
            if step.get("status") in ("succeeded", "reconciled", "already_matched"):
                continue
            # A crash after the durable started marker is ambiguous. Read back once;
            # if the old state remains, stop for a human decision and never resend.
            if step.get("status") in ("started", "unknown"):
                if all(self._item_matches_after(targets[i], rows[i]) for i in indices):
                    step["status"] = "reconciled"
                    journal["steps"][item_step] = step
                    self._record(operation_id, journal, action="channel.material-correction.outcome",
                             status="reconciled", item_ids=[targets[i].item_id for i in indices], step_key=item_step)
                    continue
                raise CorrectionError("item update outcome remains unresolved; no resend was attempted")
            if any(not self._item_matches_before(targets[i], rows[i]) for i in indices):
                if all(self._item_matches_after(targets[i], rows[i]) for i in indices):
                    journal["steps"][item_step] = {"status": "reconciled", "payload_hash": sha256_json({})}
                    self._record(operation_id, journal, action="channel.material-correction.outcome",
                                 status="reconciled", item_ids=[targets[i].item_id for i in indices], step_key=item_step)
                    continue
                raise CorrectionError("remote item fields drifted from preview")
            if len(indices) > 1:
                expected_shared = {(rows[i]["desired"]["material"], rows[i]["desired"]["family_name"]) for i in indices}
                if len(expected_shared) != 1:
                    raise CorrectionError("authorized targets sharing a User Product disagree")
            payload: dict[str, Any] = {}
            if before["material"] != desired["material"]:
                payload["attributes"] = [{"id": "MATERIAL", "value_name": desired["material"]}]
            if before["user_product_id"]:
                if before["family_name"] != desired["family_name"]:
                    payload["family_name"] = desired["family_name"]
            elif before["title"] != desired["title"]:
                payload["title"] = desired["title"]
            if payload:
                local, _fresh, _ = self._read_target(target)
                if not self._item_matches_before(target, row):
                    raise CorrectionError("remote item fields drifted immediately before send")
                self._check_user_product_scope([targets[i] for i in indices])
                self.gate.require_write_allowed(self.context, CHANNEL_WRITE_OPERATION)
                step = {"status": "started", "payload_hash": sha256_json(payload)}
                journal["steps"][item_step] = step
                self._record(operation_id, journal, action="channel.material-correction.send-started",
                             status="started", item_ids=[targets[i].item_id for i in indices],
                             step_key=item_step, evidence={"fingerprint": fingerprint,
                             "targets": [{"before": rows[i]["before"], "desired": rows[i]["desired"]} for i in indices]})
                try:
                    response = self.client.put_item(target.item_id, payload,
                        credential_ref=local["account"].credential_ref)
                    if response.get("id") != target.item_id:
                        raise CorrectionError("item update response identity mismatch")
                except Exception as exc:
                    step["status"] = "unknown"
                    step["error"] = _safe_failure_details(exc)
                    journal["steps"][item_step] = step
                    self._record(operation_id, journal, action="channel.material-correction.outcome",
                                 status="unknown", item_ids=[targets[i].item_id for i in indices], step_key=item_step,
                                 evidence={"fingerprint": fingerprint, "step_error": step["error"]})
                    if all(self._item_matches_after(targets[i], rows[i]) for i in indices):
                        step["status"] = "reconciled"
                        journal["steps"][item_step] = step
                        self._record(operation_id, journal, action="channel.material-correction.outcome",
                                     status="reconciled", item_ids=[targets[i].item_id for i in indices], step_key=item_step)
                    else:
                        raise CorrectionError("item update outcome is unknown; no resend was attempted") from None
                else:
                    if not all(self._item_matches_after(targets[i], rows[i]) for i in indices):
                        step["status"] = "unknown"
                        journal["steps"][item_step] = step
                        self._record(operation_id, journal, action="channel.material-correction.outcome",
                                     status="unknown", item_ids=[targets[i].item_id for i in indices], step_key=item_step)
                        raise CorrectionError("item update readback differs from target")
                    step["status"] = "succeeded"
                    journal["steps"][item_step] = step
                    self._record(operation_id, journal, action="channel.material-correction.outcome",
                                 status="succeeded", item_ids=[targets[i].item_id for i in indices], step_key=item_step)
            else:
                journal["steps"][item_step] = {"status": "succeeded", "payload_hash": sha256_json({})}
                self._record(operation_id, journal, action="channel.material-correction.outcome",
                             status="already_matched", item_ids=[targets[i].item_id for i in indices], step_key=item_step)

        # Descriptions are per item, separately journaled and reconciled by GET.
        for target, row in zip(targets, rows):
            before, desired = row["before"], row["desired"]
            key = f"description:{target.item_id}"
            step = journal["steps"].get(key, {})
            if step.get("status") in ("succeeded", "reconciled"):
                continue
            if step.get("status") in ("started", "unknown"):
                if self._description_equals(target, desired["description"]):
                    step["status"] = "reconciled"
                    journal["steps"][key] = step
                    self._record(operation_id, journal, action="channel.material-correction.outcome",
                                 status="reconciled", item_ids=[target.item_id], step_key=key)
                    continue
                raise CorrectionError("description outcome remains unresolved; no resend was attempted")
            if not self._description_equals(target, before["description"]):
                if self._description_equals(target, desired["description"]):
                    journal["steps"][key] = {"status": "reconciled", "payload_hash": sha256_json({})}
                    self._record(operation_id, journal, action="channel.material-correction.outcome",
                                 status="reconciled", item_ids=[target.item_id], step_key=key)
                    continue
                raise CorrectionError("remote description drifted from preview")
            if before["description"] == desired["description"]:
                journal["steps"][key] = {"status": "succeeded", "payload_hash": sha256_json({})}
                continue
            local, _snapshot, _ = self._read_target(target)
            if not self._description_equals(target, before["description"]):
                raise CorrectionError("description drifted immediately before send")
            self._check_user_product_scope(targets)
            self.gate.require_write_allowed(self.context, CHANNEL_WRITE_OPERATION)
            journal["steps"][key] = {"status": "started", "payload_hash": sha256_json({"plain_text": desired["description"]})}
            self._record(operation_id, journal, action="channel.material-correction.send-started",
                         status="description_started", item_ids=[target.item_id], step_key=key,
                         evidence={"fingerprint": fingerprint, "targets": [{"before": before, "desired": desired}]})
            body = {"plain_text": desired["description"]}
            try:
                response = self.client.put_item_description(target.item_id, body,
                    credential_ref=local["account"].credential_ref)
                if response.get("item_id") not in (None, target.item_id):
                    raise CorrectionError("description response identity mismatch")
            except Exception as exc:
                journal["steps"][key]["status"] = "unknown"
                journal["steps"][key]["error"] = _safe_failure_details(exc)
                self._record(operation_id, journal, action="channel.material-correction.outcome",
                             status="unknown", item_ids=[target.item_id], step_key=key,
                             evidence={"fingerprint": fingerprint,
                                       "step_error": journal["steps"][key]["error"]})
                if self._description_equals(target, desired["description"]):
                    journal["steps"][key]["status"] = "reconciled"
                    self._record(operation_id, journal, action="channel.material-correction.outcome",
                                 status="reconciled", item_ids=[target.item_id], step_key=key)
                    continue
                raise CorrectionError("description update outcome is unknown; no resend was attempted") from None
            if not self._description_equals(target, desired["description"]):
                journal["steps"][key]["status"] = "unknown"
                self._record(operation_id, journal, action="channel.material-correction.outcome",
                             status="unknown", item_ids=[target.item_id], step_key=key)
                raise CorrectionError("description update readback differs from target")
            journal["steps"][key] = {"status": "succeeded", "payload_hash": sha256_json(body)}
            self._record(operation_id, journal, action="channel.material-correction.outcome",
                         status="succeeded", item_ids=[target.item_id], step_key=key)
        observed = []
        protected_changes = []
        for target, row in zip(targets, rows):
            local, snapshot, _ = self._read_target(target)
            if not self._item_fields_match_after(snapshot, row["before"], row["desired"]):
                raise CorrectionError("final remote item verification failed")
            description = self.client.get_item_description(target.item_id,
                credential_ref=local["account"].credential_ref)
            if description.get("plain_text") != row["desired"]["description"]:
                raise CorrectionError("final remote description verification failed")
            protected_before = row["before"]["protected_projection"]
            protected_after = snapshot["protected_projection"]
            if protected_before != protected_after:
                protected_changes.append({"item_id": target.item_id,
                    "before": protected_before, "observed": protected_after})
            observed.append({"item_id": target.item_id, "material": snapshot["material"],
                "family_name": snapshot["family_name"], "title": snapshot["title"],
                "description": description["plain_text"],
                "protected_projection": protected_after,
                "protected_projection_changed": protected_before != protected_after})
        status = "needs_review" if protected_changes else "completed"
        journal["status"] = status
        self._record(operation_id, journal, action="channel.material-correction.finalized",
                     status=status, item_ids=item_ids,
                     evidence={"fingerprint": fingerprint, "targets": observed})
        return {"operation_id": operation_id, "status": status, "item_ids": item_ids,
                "manifest_fingerprint": fingerprint, "observed": observed,
                "protected_changes": protected_changes}

    @staticmethod
    def _identity_matches(observed: Mapping[str, Any], expected: Mapping[str, Any]) -> bool:
        return all(observed.get(key) == expected.get(key)
                   for key in ("item_id", "seller_id", "user_product_id", "status"))

    def _item_matches_before(self, target: Target, row: Mapping[str, Any]) -> bool:
        try:
            observed = self._read_target(target)[1]
        except Exception:
            return False
        before = row["before"]
        return (self._identity_matches(observed, before)
                and observed["material"] == before["material"]
                and observed["title"] == before["title"]
                and observed["family_name"] == before["family_name"])

    def _item_matches_after(self, target: Target, row: Mapping[str, Any]) -> bool:
        try:
            observed = self._read_target(target)[1]
        except Exception:
            return False
        before, desired = row["before"], row["desired"]
        return self._item_fields_match_after(observed, before, desired)

    @staticmethod
    def _item_fields_match_after(observed: Mapping[str, Any], before: Mapping[str, Any],
                                 desired: Mapping[str, Any]) -> bool:
        title_ok = unicodedata.normalize("NFC", observed["title"]).casefold() == unicodedata.normalize("NFC", desired["title"]).casefold()
        material_ok = observed["material"].casefold().replace("é", "e") == desired["material"].casefold().replace("é", "e")
        return (MaterialCorrectionApplication._identity_matches(observed, before)
                and material_ok
                and observed["family_name"] == desired["family_name"]
                and title_ok)

    def _check_user_product_scope(self, targets: Sequence[Target]) -> None:
        snapshots, accounts = [], []
        for target in targets:
            local, snapshot, _ = self._read_target(target)
            snapshots.append(snapshot)
            accounts.append(local["account"])
        self._user_product_links(targets, snapshots, accounts)

    def _description_equals(self, target: Target, expected: str) -> bool:
        local = self.local.read_target(target.to_json())
        try:
            doc = self.client.get_item_description(target.item_id,
                credential_ref=local["account"].credential_ref)
            return doc.get("plain_text") == expected
        except Exception:
            return False


class FileJournal:
    """Small restrictive journal beside the operator-supplied private manifest."""

    def __init__(self, manifest_path: str | Path) -> None:
        manifest = Path(manifest_path)
        if manifest.is_symlink():
            raise CorrectionError("manifest path may not be a symlink")
        parent = manifest.parent.resolve(strict=True)
        self.directory = parent / ".meli-material-correction-journal"
        self.directory.mkdir(mode=0o700, parents=False, exist_ok=True)
        if self.directory.is_symlink() or not self.directory.resolve().is_relative_to(parent):
            raise CorrectionError("journal directory escaped the manifest directory")
        if self.directory.stat().st_mode & 0o077:
            raise CorrectionError("journal directory permissions are unsafe")

    @contextmanager
    def operation_lock(self):
        lock_path = self.directory / ".operation.lock"
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            os.fchmod(fd, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def _path(self, operation_id: str) -> Path:
        if len(operation_id) != 64 or any(ch not in "0123456789abcdef" for ch in operation_id):
            raise CorrectionError("invalid operation id")
        return self.directory / f"{operation_id}.json"

    def get(self, operation_id: str) -> dict[str, Any] | None:
        path = self._path(operation_id)
        if not path.exists():
            return None
        return load_private_json(path, maximum=MAX_MANIFEST_BYTES)

    def put(self, operation_id: str, document: Mapping[str, Any]) -> None:
        path = self._path(operation_id)
        write_private_json(path, document)


class RuntimeLocalRead:
    def __init__(self, runtime: object) -> None:
        from commerce_ops.adapters.product_core.revision_adapter import ProductCoreRevisionAdapter
        self.runtime = runtime
        self.products = ProductCoreRevisionAdapter(runtime.revision_files)

    def read_target(self, target: Mapping[str, Any]) -> Mapping[str, Any]:
        account = self.runtime.channel_store.get_account(target["account_key"])
        listing = self.runtime.channel_store.get_listing(target["account_key"], target["listing_key"])
        latest = self.runtime.revision_metadata_repository.latest(target["product_key"])
        if latest is None:
            raise CorrectionError("local product revision is unavailable")
        product = self.products.get(target["product_key"], latest.revision_id)
        if product is None:
            raise CorrectionError("local product is unavailable")
        return {"account": account, "listing": listing, "latest_revision_id": latest.revision_id,
                "product": product}


def _build_application(*, require_write: bool, manifest_path: str | Path | None = None) -> tuple[MaterialCorrectionApplication, object]:
    from commerce_ops.application.contracts import Capability, ExecutionContext, Role, Source, capabilities_for_role
    from commerce_ops.adapters.channel.credential_injection import MercadoStringTokenProvider
    from commerce_ops.cli.bootstrap import SystemClock, open_runtime, resolve_config
    from commerce_ops.infrastructure.caddy import SystemOperatorAuthorization
    from mercado_ops.adapters.v2.client import MeliClient

    authorization = SystemOperatorAuthorization()
    authorization.require_system_operator()
    actor = authorization.principal_username()
    if os.geteuid() == 0:
        sudo_user = os.environ.get("SUDO_USER", "")
        if re.fullmatch(r"[A-Za-z0-9._-]{1,64}", sudo_user):
            actor = sudo_user
    config = resolve_config()
    runtime = open_runtime(config)
    from commerce_ops.cli.channel_composition import _default_credential_resolver
    resolver = _default_credential_resolver(runtime)
    client = MeliClient(token_provider=MercadoStringTokenProvider(resolver))
    from commerce_ops.application.channel.services import CHANNEL_WRITE_OPERATION
    context = ExecutionContext(actor=actor, source=Source.CLI,
        capabilities=capabilities_for_role(Role.ADMIN), request_id="meli-material-correction")
    gate = runtime.maintenance_gate if require_write else _ReadOnlyGate()
    journal = FileJournal(manifest_path) if require_write and manifest_path is not None else None
    app = MaterialCorrectionApplication(local=RuntimeLocalRead(runtime), client=client,
        gate=gate, audit=runtime.audit_repository, journal=journal, context=context,
        now=SystemClock().now)
    return app, authorization


class _ReadOnlyGate:
    def require_write_allowed(self, context: object, operation: str) -> None:
        raise CorrectionError("preview never permits writes")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="受控预览/应用 Mercado Libre 皮带材质纠正")
    sub = parser.add_subparsers(dest="command", required=True)
    preview = sub.add_parser("preview", help="只读读取两个指定 listing 并生成私有确认清单")
    preview.add_argument("--spec", required=True)
    preview.add_argument("--manifest-out", required=True)
    apply = sub.add_parser("apply", help="使用冻结预览清单执行一次更新并 GET 回读")
    apply.add_argument("--manifest", required=True)
    apply.add_argument("--confirm-fingerprint", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "preview":
            app, auth = _build_application(require_write=False)
            auth.require_system_operator()
            manifest = app.preview(load_private_json(args.spec, maximum=MAX_SPEC_BYTES))
            write_private_json(args.manifest_out, manifest)
            print(json.dumps({"preview": True, "fingerprint": manifest["fingerprint"],
                "targets": manifest["targets"]}, ensure_ascii=False, sort_keys=True))
            return 0
        app, auth = _build_application(require_write=True, manifest_path=args.manifest)
        auth.require_system_operator()
        manifest = load_private_json(args.manifest, maximum=MAX_MANIFEST_BYTES)
        result = app.apply(manifest, confirmed_fingerprint=args.confirm_fingerprint)
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 0
    except CorrectionError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    except Exception:
        print(json.dumps({"error": "operation failed; inspect the local audit/journal before continuing"}), file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
