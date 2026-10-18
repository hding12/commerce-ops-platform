"""One-shot, Admin-only size-measurement append for an existing Paris listing."""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

from commerce_ops.application.contracts import Capability, ExecutionContext, PermissionDeniedError, Source
from commerce_ops.application.contracts.errors import ConflictError, InvalidArgumentError, InvalidStateError, NotFoundError
from commerce_ops.application.channel.accounts import Channel
from commerce_ops.application.channel.submissions import SubmissionOperation, SubmissionStatus

SCHEMA = "paris.description_append.v1"
_MAX_DESCRIPTION = 12000
_HTML_BREAK = re.compile(r"<br ?/?>", re.IGNORECASE)


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _normalize_description_linebreaks(value: str) -> str:
    """Treat plain line endings and the three HTML BR forms as equivalent only."""
    normalized = value.replace("\r\n", "\n").replace("\r", "\n")
    return _HTML_BREAK.sub("\n", normalized)


def _admin(ctx: object) -> ExecutionContext:
    if (not isinstance(ctx, ExecutionContext) or ctx.source is not Source.CLI
            or not ctx.has_capability(Capability.ADMIN) or ctx.actor.startswith("machine:")):
        raise PermissionDeniedError("Paris description updates require an Admin CLI", details={"reason": "admin_cli_required"})
    return ctx


def _format_measurements(records: object, sku: str) -> str:
    lines: list[str] = []
    title = "Guía de tallas"
    for record in records if isinstance(records, (tuple, list)) else ():
        if sku not in getattr(record, "sku_refs", ()):
            continue
        kind = {"body": "medidas corporales", "garment": "medidas de la prenda", "flat": "medidas en plano"}.get(record.measurement_type)
        if kind is None:
            raise InvalidStateError("a size measurement type is unsupported", details={"reason": "measurement_type_unsupported"})
        size_label = record.size_label.strip()
        if not size_label.casefold().startswith("talla "):
            size_label = f"Talla {size_label}"
        for value in record.values:
            measured = value.minimum if value.minimum == value.maximum else f"{value.minimum}–{value.maximum}"
            lines.append(f"{size_label} — {kind.capitalize()}: {value.label_es}: {measured} {value.unit}")
    if not lines:
        raise InvalidStateError("the listing SKU has no current size measurements", details={"reason": "size_measurements_missing"})
    return "---\n" + title + "\n" + "\n".join(lines)


def _writable_document(current: Any, appended: str) -> tuple[dict[str, Any], str]:
    if not isinstance(current, dict) or not isinstance(current.get("id"), str) or not current["id"]:
        raise InvalidStateError("the Paris product snapshot is incomplete", details={"reason": "remote_product_invalid"})
    attrs = current.get("attributes")
    variants = current.get("variants")
    if not isinstance(attrs, list) or not attrs or not isinstance(variants, list) or not variants:
        raise InvalidStateError("the Paris product snapshot lacks full editable context", details={"reason": "remote_context_incomplete"})
    product_fields = ("name", "sellerSku")
    if any(not isinstance(current.get(field), str) or not current[field] for field in product_fields):
        raise InvalidStateError("the Paris product identity is incomplete", details={"reason": "remote_identity_incomplete"})
    family = current.get("family")
    category = current.get("category")
    family_id = family.get("id") if isinstance(family, dict) else None
    category_id = category.get("id") if isinstance(category, dict) else None
    if not isinstance(family_id, str) or not family_id or not isinstance(category_id, str) or not category_id:
        raise InvalidStateError("the Paris product family or category is unavailable", details={"reason": "remote_context_incomplete"})
    description_entries = [item for item in attrs if isinstance(item, dict) and item.get("id") == "5682e0f6-0c29-11ec-a00e-0242ac140002"]
    if len(description_entries) != 1 or not isinstance(description_entries[0].get("value"), str):
        raise InvalidStateError("the Paris description attribute is ambiguous", details={"reason": "description_attribute_invalid"})
    before = description_entries[0]["value"]
    after = f"{before}\n\n{appended}" if before else appended
    if _normalize_description_linebreaks(appended) in _normalize_description_linebreaks(before):
        raise InvalidStateError("the current Paris description already includes these measurements", details={"reason": "already_current"})
    if len(after) > _MAX_DESCRIPTION:
        raise InvalidArgumentError("the appended Paris description exceeds the supported length", details={"field": "description", "reason": "too_long"})
    mapped_attrs: list[dict[str, str]] = []
    for attr in attrs:
        if not isinstance(attr, dict) or not isinstance(attr.get("id"), str) or not isinstance(attr.get("value"), str):
            raise InvalidStateError("the Paris product attributes cannot be preserved", details={"reason": "remote_attribute_invalid"})
        value = attr.get("optionId") if isinstance(attr.get("optionId"), str) and attr["optionId"] else attr["value"]
        if attr["id"] == "5682e0f6-0c29-11ec-a00e-0242ac140002":
            if attr.get("optionId") not in (None, ""):
                raise InvalidStateError("the Paris description attribute is not free text", details={"reason": "description_attribute_invalid"})
            value = after
        mapped_attrs.append({"id": attr["id"], "value": value})
    patch_variants: list[dict[str, Any]] = []
    ids: set[str] = set()
    for variant in variants:
        if not isinstance(variant, dict) or not isinstance(variant.get("skuSeller"), str) or not variant["skuSeller"]:
            raise InvalidStateError("the Paris variants cannot be preserved", details={"reason": "remote_variant_invalid"})
        variant_id = variant.get("id")
        if isinstance(variant_id, str):
            ids.add(variant_id)
        variant_attrs = variant.get("attributes")
        medias = variant.get("medias")
        if not isinstance(variant_attrs, list) or not isinstance(medias, list):
            raise InvalidStateError("the Paris variant attributes or images are unavailable", details={"reason": "remote_variant_context_incomplete"})
        copied_attrs = []
        for attr in variant_attrs:
            if not isinstance(attr, dict) or not isinstance(attr.get("id"), str) or not isinstance(attr.get("value"), str):
                raise InvalidStateError("the Paris variant attributes cannot be preserved", details={"reason": "remote_variant_attribute_invalid"})
            value = attr.get("optionId") if isinstance(attr.get("optionId"), str) and attr["optionId"] else attr["value"]
            copied_attrs.append({"id": attr["id"], "value": value})
        copied_medias = []
        for media in medias:
            if (not isinstance(media, dict) or isinstance(media.get("position"), bool) or not isinstance(media.get("position"), int)
                    or not isinstance(media.get("src"), str) or not media["src"]):
                raise InvalidStateError("the Paris images cannot be preserved", details={"reason": "remote_media_invalid"})
            copied_medias.append({"position": media["position"], "src": media["src"]})
        # Status is absent from GET and is not sent; prices and stock are not PATCH fields.
        patch_variants.append({"skuSeller": variant["skuSeller"], "attributes": copied_attrs, "medias": copied_medias})
    if len(ids) != len(variants):
        raise InvalidStateError("the Paris variant identities cannot be verified", details={"reason": "remote_variant_identity_incomplete"})
    doc = {"product": {"name": current["name"], "sellerSku": current["sellerSku"], "familyId": family_id,
                        "attributes": mapped_attrs, "category": category_id}, "variants": patch_variants}
    return doc, before


class ParisDescriptionUpdateService:
    """Use the published-content plan store for one scoped, synchronous Paris update."""

    def __init__(self, *, accounts: Any, query: Any, gateway: Any, store: Any,
                 write_gate: Any, measurements: Any, clock=None):
        self._accounts, self._query, self._gateway, self._store = accounts, query, gateway, store
        self._gate, self._measurements = write_gate, measurements
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def preview(self, ctx: object, account_key: str, listing_key: str, *, reason: str) -> dict[str, Any]:
        context = _admin(ctx)
        self._validate_reason(reason)
        if not context.idempotency_key:
            raise InvalidArgumentError("idempotency key is required", details={"reason": "idempotency_key_required"})
        self._gate.require_write_allowed(context, "channel.write")
        account = self._account(context, account_key)
        listing = self._listing(context, account_key, listing_key)
        self._require_published_source(context, listing)
        if listing.channel.value != "paris" or listing.external_listing_id is None or len(listing.members) != 1:
            raise InvalidStateError("a mapped existing Paris listing with one SKU is required", details={"reason": "listing_not_supported"})
        member = listing.members[0]
        if member.internal_sku is None or member.packaging_kind != "uniform":
            raise InvalidStateError("only a single physical SKU listing is supported", details={"reason": "listing_sku_unsupported"})
        measurements = self._measurements.get(member.product_key, context)
        text = _format_measurements(measurements.records, member.internal_sku)
        snapshot = self._gateway.description_update_read(account, listing)
        doc, before = _writable_document(snapshot, text)
        after = doc["product"]["attributes"]
        proposed = next(item["value"] for item in after if item["id"] == "5682e0f6-0c29-11ec-a00e-0242ac140002")
        if proposed == before:
            raise InvalidStateError("the current Paris description already includes these measurements", details={"reason": "already_current"})
        fingerprint = _digest(snapshot)
        proposal_fingerprint = _digest({"remote_fingerprint": fingerprint, "revision_id": measurements.revision_id, "description": proposed})
        now = self._clock().astimezone(timezone.utc).isoformat()
        plan = {"schema": "paris-description-update-plan.v1",
                "plan_id": hashlib.sha256(f"paris-description\n{account_key}\n{listing_key}\n{context.idempotency_key}".encode()).hexdigest()[:32],
                "account_key": account_key, "status": "PREVIEW", "version": 1, "created_at": now,
                "expires_at": now,
                "reason": reason.strip(), "rows": [{"row_id": hashlib.sha256(f"{account_key}\n{listing_key}\n{proposal_fingerprint}".encode()).hexdigest()[:32],
                    "item_id": listing.external_listing_id, "listing_key": listing_key, "field": "description",
                    "content_identity": f"paris-description:{listing.external_listing_id}", "before": before, "after": proposed,
                    "fingerprint": fingerprint, "proposal_fingerprint": proposal_fingerprint,
                    "size_revision_id": measurements.revision_id, "product_key": member.product_key,
                    "internal_sku": member.internal_sku, "patch_document": doc,
                    "remote_snapshot": snapshot, "status": "READY",
                    "affected_item_ids": [listing.external_listing_id]}]}
        # Published-content previews expire after 15 minutes; keep its contract.
        from datetime import timedelta
        plan["expires_at"] = (self._clock().astimezone(timezone.utc) + timedelta(minutes=15)).isoformat()
        request_fp = _digest({"account_key": account_key, "listing_key": listing_key, "reason": reason.strip(), "proposal_fingerprint": proposal_fingerprint})
        saved = self._store.save_preview(context, plan, fingerprint=request_fp, write_gate=self._gate)
        return _public_plan(saved)

    def confirm(self, ctx: object, account_key: str, plan_id: str, *, expected_version: int) -> dict[str, Any]:
        context = _admin(ctx)
        if not context.idempotency_key:
            raise InvalidArgumentError("idempotency key is required", details={"reason": "idempotency_key_required"})
        if isinstance(expected_version, bool) or not isinstance(expected_version, int):
            raise InvalidArgumentError("expected version must be an integer", details={"reason": "version_invalid"})
        plan = self._plan(account_key, plan_id)
        self._account(context, account_key)
        with self._store.execution_guard(plan_id):
            fp = _digest({"account_key": account_key, "plan_id": plan_id, "expected_version": expected_version})
            self._gate.require_write_allowed(context, "channel.write")
            plan = self._store.confirm_plan(context, plan_id, expected_version=expected_version,
                fingerprint=fp, now=self._clock().astimezone(timezone.utc).isoformat(), write_gate=self._gate)
            if plan.pop("_confirm_replay", False):
                return _public_plan(plan)
            account = self._account(context, account_key)
            claim = self._store.claim_next(context, plan_id, write_gate=self._gate)
            if claim is None:
                return _public_plan(self._plan(account_key, plan_id))
            row = claim["row"]
            try:
                listing = self._listing(context, account_key, row["listing_key"])
                self._require_published_source(context, listing)
                if (listing.external_listing_id != row["item_id"] or len(listing.members) != 1
                        or listing.members[0].internal_sku != row["internal_sku"]
                        or listing.members[0].product_key != row["product_key"]):
                    self._finish(context, plan_id, row, "STALE", "本地 listing 身份或 SKU 映射已变化。", None, True)
                    return _public_plan(self._plan(account_key, plan_id))
                live = self._gateway.description_update_read(account, listing)
                live_fp = _digest(live)
                measurements = self._measurements.get(row["product_key"], context)
                text = _format_measurements(measurements.records, row["internal_sku"])
                fresh_doc, _ = _writable_document(live, text)
                fresh_after = next(item["value"] for item in fresh_doc["product"]["attributes"] if item["id"] == "5682e0f6-0c29-11ec-a00e-0242ac140002")
                fresh_proposal = _digest({"remote_fingerprint": live_fp, "revision_id": measurements.revision_id, "description": fresh_after})
                if live_fp != row["fingerprint"] or fresh_proposal != row["proposal_fingerprint"]:
                    self._finish(context, plan_id, row, "STALE", "渠道商品或商品尺码数据已变化，请重新预览。", {"fingerprint": live_fp}, True)
                    return _public_plan(self._plan(account_key, plan_id))
            except Exception as exc:
                self._finish(context, plan_id, row, "BLOCKED", _safe_error_code(exc) or "无法复核当前商品与尺码数据。", None, True)
                return _public_plan(self._plan(account_key, plan_id))
            try:
                self._gate.require_write_allowed(context, "channel.write")
                self._gateway.description_update_write(account, listing, row["patch_document"], row["fingerprint"])
            except Exception as exc:
                if _safe_error_reason(exc) == "description_snapshot_stale":
                    self._finish(context, plan_id, row, "STALE", "远端商品在执行前发生变化，请重新预览。", None, True)
                else:
                    diagnostic = _safe_channel_error(exc)
                    reason = _safe_error_code(exc) or "渠道写入结果未知，需只读对账；不会自动重发。"
                    self._finish(context, plan_id, row, "UNKNOWN", reason,
                                 {"error": diagnostic} if diagnostic is not None else None, False)
                return _public_plan(self._plan(account_key, plan_id))
            try:
                verified = self._gateway.description_update_verify(account, listing, row["after"], row["remote_snapshot"])
            except Exception:
                verified = None
            matches = isinstance(verified, dict) and verified.get("matches") is True
            self._finish(context, plan_id, row, "SUCCEEDED" if matches else "UNKNOWN",
                         None if matches else "写后回读未确认完整商品事实。", verified, matches)
            return _public_plan(self._plan(account_key, plan_id))

    def reconcile(self, ctx: object, account_key: str, plan_id: str) -> dict[str, Any]:
        context = _admin(ctx)
        plan = self._plan(account_key, plan_id)
        self._account(context, account_key)
        with self._store.execution_guard(plan_id):
            account = self._account(context, account_key)
            for row in plan["rows"]:
                if row["status"] not in {"SENDING", "UNKNOWN"}:
                    continue
                try:
                    listing = self._listing(context, account_key, row["listing_key"])
                    self._require_published_source(context, listing)
                    observed = self._gateway.description_update_verify(account, listing, row["after"], row["remote_snapshot"])
                    matches = isinstance(observed, dict) and observed.get("matches") is True
                except Exception:
                    observed, matches = None, False
                self._finish(context, plan_id, row, "SUCCEEDED" if matches else "UNKNOWN",
                             None if matches else "只读对账仍未确认描述更新。", observed, matches, reconcile=True)
            return _public_plan(self._plan(account_key, plan_id))

    def _finish(self, ctx, plan_id, row, status, reason, observed, release, reconcile=False):
        return self._store.finish_row(ctx, plan_id, row["row_id"], status=status, reason=reason,
            observed=observed, now=self._clock().astimezone(timezone.utc).isoformat(), release_lock=release,
            reconcile=reconcile, write_gate=self._gate)

    def _plan(self, account_key, plan_id):
        plan = self._store.get_plan(plan_id)
        if plan is None or plan.get("account_key") != account_key or plan.get("schema") != "paris-description-update-plan.v1":
            raise NotFoundError("Paris description plan was not found", details={"reason": "plan_not_found"})
        return plan

    def _account(self, ctx, key):
        account = self._accounts.get_account(ctx, key)
        if (account is None or getattr(getattr(account, "channel", None), "value", None) != "paris"
                or getattr(getattr(account, "status", None), "value", getattr(account, "status", None)) != "enabled"):
            raise NotFoundError("Paris channel account was not found", details={"reason": "account_not_found"})
        return account

    def _listing(self, ctx, account_key, listing_key):
        listing = self._query.get_listing(ctx, account_key, listing_key)
        if (listing is None or listing.channel.value != "paris"
                or listing.channel_account_key != account_key or listing.listing_key != listing_key):
            raise NotFoundError("Paris listing was not found", details={"reason": "listing_not_found"})
        return listing

    def _require_published_source(self, ctx, listing):
        """Prove the local mapping came from a completed Paris publish."""
        submissions = self._query.list_submissions_for_listing(
            ctx, listing.channel_account_key, listing.listing_key
        )
        sources = [item for item in submissions
                   if item.channel is Channel.PARIS
                   and item.operation is SubmissionOperation.PUBLISH
                   and item.plan_id == listing.created_from_plan_id]
        if len(sources) != 1:
            raise InvalidStateError("a unique successful Paris publish source is required",
                                    details={"reason": "source_publish_missing_or_ambiguous"})
        source = sources[0]
        if (source.status is not SubmissionStatus.SUCCEEDED or not source.attempts
                or source.attempts[-1].outcome.value != "succeeded"
                or source.resubmits_submission_id is not None):
            raise InvalidStateError("the Paris publish source is not successful",
                                    details={"reason": "source_publish_not_successful"})
        jobs = self._query.list_jobs_for_submission(ctx, source.submission_id)
        if not jobs or any(job.status.value != "succeeded" for job in jobs):
            raise InvalidStateError("the Paris publish source has unsettled jobs",
                                    details={"reason": "source_publish_jobs_unsettled"})

    @staticmethod
    def _validate_reason(reason):
        if not isinstance(reason, str) or not reason.strip() or len(reason.strip()) > 500:
            raise InvalidArgumentError("a confirmation reason is required", details={"reason": "reason_invalid"})


def _safe_error_code(exc: Exception) -> str | None:
    for item in (exc, getattr(exc, "channel_error", None), getattr(exc, "details", None)):
        if item is None:
            continue
        code = getattr(item, "code", None)
        if isinstance(code, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", code):
            return f"渠道/业务错误码：{code}"
        if isinstance(item, Mapping):
            reason = item.get("reason") or item.get("code")
            if isinstance(reason, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", reason):
                return f"渠道/业务错误码：{reason}"
    return None


def _safe_channel_error(exc: Exception) -> dict[str, Any] | None:
    error = getattr(exc, "channel_error", None)
    to_public = getattr(error, "to_public", None)
    if not callable(to_public):
        to_public = getattr(exc, "to_public", None)
    if not callable(to_public):
        return None
    try:
        value = to_public()
    except Exception:
        return None
    if isinstance(value, dict):
        # ChannelError.to_public is the adapter's safe, credential-free diagnostic DTO.
        return value
    return None


def _public_plan(plan: dict[str, Any]) -> dict[str, Any]:
    result = dict(plan)
    result["rows"] = [
        {key: value for key, value in row.items()
         if key not in {"remote_snapshot", "patch_document", "product_key", "internal_sku"}}
        for row in plan.get("rows", [])
    ]
    return result


def _safe_error_reason(exc: Exception) -> str | None:
    for item in (exc, getattr(exc, "channel_error", None), getattr(exc, "details", None)):
        if isinstance(item, Mapping):
            reason = item.get("reason") or item.get("code")
            if isinstance(reason, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", reason):
                return reason
        else:
            reason = getattr(item, "code", None)
            if isinstance(reason, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", reason):
                return reason
    return None


__all__ = ["ParisDescriptionUpdateService", "SCHEMA"]
