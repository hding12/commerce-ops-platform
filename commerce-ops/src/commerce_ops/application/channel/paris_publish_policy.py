"""Pure policy for sequencing first Paris creates per frozen config identity."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping

from .attempts import AttemptKind, AttemptOutcome
from .accounts import Channel
from .submissions import Submission, SubmissionOperation, SubmissionStatus


PARIS_GROUP_CONFIGURATION_SCOPE = "paris_listing_group"


@dataclass(frozen=True, slots=True)
class ParisPublishGroupKey:
    """Stable key for settings shared by Paris product creates, excluding values."""

    fingerprint: str


@dataclass(frozen=True, slots=True)
class ParisPublishConclusion:
    """Latest durable SEND/RECONCILE conclusion observed for one config key."""

    key: ParisPublishGroupKey
    submission_id: str
    outcome: str
    finished_at: datetime
    created_at: datetime
    resubmits_submission_id: str | None


def paris_publish_group_key(
    submission: object,
) -> ParisPublishGroupKey | None:
    """Fingerprint only configuration identity represented by the frozen request.

    The Paris request does not carry the fetched official attribute schema. This
    signature therefore covers the schema version and the visible attribute IDs and
    value JSON types, but makes no claim to fingerprinting that remote schema.
    """
    if (not isinstance(submission, Submission)
            or submission.channel is not Channel.PARIS
            or submission.operation is not SubmissionOperation.PUBLISH):
        return None
    try:
        document = json.loads(submission.payload.payload_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(document, dict):
        return None
    product = document.get("product")
    variants = document.get("variants")
    prices = document.get("prices")
    if not isinstance(product, dict) or not isinstance(variants, list) or not variants:
        return None
    family_id = product.get("familyId")
    category_id = product.get("category")
    if not _token(family_id) or not _token(category_id):
        return None
    targets: set[tuple[str, str]] = set()
    if not isinstance(prices, list) or not prices:
        return None
    for price in prices:
        if not isinstance(price, dict):
            return None
        store_price, price_type = price.get("storePrice"), price.get("type")
        if not _token(store_price) or not _token(price_type):
            return None
        targets.add((store_price, price_type))
    if not targets:
        return None

    attribute_shape = _attribute_shape(product.get("attributes"), variants)
    if attribute_shape is None:
        return None
    identity = {
        "account": submission.channel_account_key,
        "schema": submission.payload.payload_schema_version,
        "family_id": family_id,
        "category_id": category_id,
        "targets": sorted(targets),
        "attribute_shape": attribute_shape,
    }
    encoded = json.dumps(identity, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return ParisPublishGroupKey(hashlib.sha256(encoded.encode("ascii")).hexdigest())


def paris_publish_conclusion(
    submission: object,
) -> ParisPublishConclusion | None:
    """Return the most recent outcome relevant to first-item sequencing."""
    if (not isinstance(submission, Submission)
            or submission.channel is not Channel.PARIS
            or submission.operation is not SubmissionOperation.PUBLISH):
        return None
    key = paris_publish_group_key(submission)
    if key is None:
        return None
    attempts = [
        attempt for attempt in submission.attempts
        if attempt.kind in (AttemptKind.SEND, AttemptKind.RECONCILE)
    ]
    if not attempts:
        return None
    latest = max(attempts, key=lambda attempt: (attempt.finished_at, attempt.sequence))
    if latest.kind is AttemptKind.SEND:
        if latest.outcome is AttemptOutcome.SUCCEEDED:
            outcome = "success"
        elif latest.outcome is AttemptOutcome.UNKNOWN:
            outcome = "unknown"
        elif _is_group_configuration_failure(latest.error):
            outcome = "configuration_failure"
        else:
            outcome = "local_failure"
    elif latest.outcome is AttemptOutcome.SUCCEEDED:
        outcome = "success"
    else:
        # A failed/unknown reconcile does not erase an earlier send outcome. If the
        # send was unknown, retaining UNKNOWN is the only safe default.
        send = next((attempt for attempt in reversed(attempts)
                     if attempt.kind is AttemptKind.SEND), None)
        if send is None:
            return None
        if send.outcome is AttemptOutcome.SUCCEEDED:
            outcome = "success"
        elif send.outcome is AttemptOutcome.UNKNOWN:
            outcome = "unknown"
        elif _is_group_configuration_failure(send.error):
            outcome = "configuration_failure"
        else:
            outcome = "local_failure"
        latest = send
    return ParisPublishConclusion(
        key=key,
        submission_id=submission.submission_id,
        outcome=outcome,
        finished_at=latest.finished_at,
        created_at=submission.created_at,
        resubmits_submission_id=submission.resubmits_submission_id,
    )


def paris_publish_schedule_reasons(
    submissions: object,
) -> dict[str, str]:
    """Project why queued same-config Paris submissions await the first item.

    This is a read-only UI explanation derived in one batched account-history read.
    It does not change Submission or Job state. A same-key configuration/UNKNOWN
    blocker only has a recovery outlet through an explicit resubmit relationship.
    """
    if not isinstance(submissions, (tuple, list)):
        return {}
    rows = [row for row in submissions if isinstance(row, Submission)]
    latest: dict[str, ParisPublishConclusion] = {}
    grouped: dict[str, list[Submission]] = {}
    active_first: set[str] = set()
    for submission in rows:
        key = paris_publish_group_key(submission)
        if key is None:
            continue
        group_key = key.fingerprint
        grouped.setdefault(group_key, []).append(submission)
        conclusion = paris_publish_conclusion(submission)
        if conclusion is not None:
            previous = latest.get(group_key)
            if previous is None or (
                conclusion.finished_at, conclusion.created_at, conclusion.submission_id
            ) > (previous.finished_at, previous.created_at, previous.submission_id):
                latest[group_key] = conclusion
        if submission.status in {
            SubmissionStatus.SENDING, SubmissionStatus.RECONCILING
        }:
            active_first.add(group_key)

    reasons: dict[str, str] = {}
    for group_key, group_rows in grouped.items():
        conclusion = latest.get(group_key)
        if conclusion is not None and conclusion.outcome == "success":
            continue
        queued = sorted(
            (row for row in group_rows if row.status is SubmissionStatus.QUEUED),
            key=lambda row: (row.created_at, row.submission_id),
        )
        if not queued:
            continue
        if group_key in active_first:
            wait_reason = "等待同组首项创建结果确认。"
            eligible: set[str] = set()
        elif conclusion is not None and conclusion.outcome == "configuration_failure":
            wait_reason = "同组共享配置校验失败；请修正配置并明确重试首项。"
            eligible = {
                row.submission_id for row in queued
                if row.resubmits_submission_id == conclusion.submission_id
            }
        elif conclusion is not None and conclusion.outcome == "unknown":
            wait_reason = "同组首项结果待核对；核对前暂停后续发布。"
            eligible = {
                row.submission_id for row in queued
                if row.resubmits_submission_id == conclusion.submission_id
            }
        else:
            wait_reason = "等待同组首项创建结果确认。"
            # A local item failure is SKU-local, so the next queued row becomes
            # the serial first item; without history, the oldest queued row does.
            eligible = {queued[0].submission_id}
        for row in queued:
            if row.submission_id not in eligible:
                reasons[row.submission_id] = wait_reason
    return reasons


def _is_group_configuration_failure(error: object) -> bool:
    details = getattr(error, "details", None)
    return (
        isinstance(details, Mapping)
        and details.get("configuration_scope") == PARIS_GROUP_CONFIGURATION_SCOPE
    )


def _attribute_shape(product_attributes: object, variants: list[object]) -> list[tuple[str, str, str]] | None:
    shape: set[tuple[str, str, str]] = set()
    if product_attributes is not None:
        if not isinstance(product_attributes, list):
            return None
        rows = [("product", product_attributes)]
    else:
        rows = []
    for variant in variants:
        if not isinstance(variant, dict):
            return None
        attrs = variant.get("attributes", [])
        if not isinstance(attrs, list):
            return None
        rows.append(("variant", attrs))
    for owner, attributes in rows:
        for attribute in attributes:
            if not isinstance(attribute, dict) or not _token(attribute.get("id")):
                return None
            if "value" not in attribute:
                return None
            shape.add((owner, attribute["id"], _json_type(attribute["value"])))
    return sorted(shape)


def _json_type(value: object) -> str:
    if value is None:
        return "null"
    if type(value) is bool:
        return "boolean"
    if isinstance(value, str):
        return "string"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return "invalid"


def _token(value: object) -> bool:
    return isinstance(value, str) and bool(value) and value == value.strip()


__all__ = [
    "PARIS_GROUP_CONFIGURATION_SCOPE",
    "ParisPublishConclusion",
    "ParisPublishGroupKey",
    "paris_publish_conclusion",
    "paris_publish_group_key",
    "paris_publish_schedule_reasons",
]
