"""Ads 的不可变纯领域 DTO 与操作状态转换。"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

from commerce_ops.application.contracts.errors import (
    InvalidArgumentError,
    InvalidStateError,
)

_STRATEGIES = frozenset({"PROFITABILITY", "INCREASE", "VISIBILITY"})
_CURRENCY_RE = re.compile(r"[A-Z]{3}")
_NAME_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_GROUP_TYPES = frozenset({"ITEM", "FAMILY", "CATALOG"})
_ELIGIBILITIES = frozenset({"eligible", "ineligible", "unknown"})
_IDENTITY_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_IDENTITY_WHITESPACE_RE = re.compile(r"\s")


def _invalid(field: str, reason: str, message: str) -> InvalidArgumentError:
    return InvalidArgumentError(message, details={"field": field, "reason": reason})


def _clean_identity_token(value: object, *, field: str) -> str:
    if not isinstance(value, str):
        raise _invalid(field, "not_a_string", f"{field} must be a string")
    cleaned = value.strip()
    if not cleaned:
        raise _invalid(field, "empty", f"{field} must not be empty")
    if _IDENTITY_CONTROL_RE.search(cleaned):
        raise _invalid(field, "control_characters", f"{field} must not contain control characters")
    if _IDENTITY_WHITESPACE_RE.search(cleaned):
        raise _invalid(field, "whitespace", f"{field} must not contain whitespace")
    return cleaned


def _clean_optional_identity_token(value: object, *, field: str) -> str | None:
    return None if value is None else _clean_identity_token(value, field=field)


@dataclass(frozen=True, slots=True)
class AdsCampaignSettings:
    """首版 Campaign 用户配置；不预设远端预算上限或写入编码。"""

    name: str
    budget: Decimal
    roas_target: Decimal
    strategy: str
    currency_id: str

    def __post_init__(self) -> None:
        if not isinstance(self.name, str):
            raise _invalid("name", "not_a_string", "name must be a string")
        name = self.name.strip()
        if not name:
            raise _invalid("name", "empty", "name must not be empty")
        if len(name) > 200:
            raise _invalid("name", "too_long", "name must not exceed 200 characters")
        if _NAME_CONTROL_RE.search(name):
            raise _invalid("name", "control_characters", "name must not contain control characters")
        object.__setattr__(self, "name", name)

        if isinstance(self.budget, bool) or not isinstance(self.budget, Decimal):
            raise _invalid("budget", "not_a_decimal", "budget must be a Decimal")
        if not self.budget.is_finite() or self.budget <= 0:
            raise _invalid("budget", "not_positive_finite", "budget must be a positive finite Decimal")

        if isinstance(self.roas_target, bool) or not isinstance(self.roas_target, Decimal):
            raise _invalid("roas_target", "not_a_decimal", "roas_target must be a Decimal")
        if not self.roas_target.is_finite() or not Decimal("1") <= self.roas_target <= Decimal("35"):
            raise _invalid("roas_target", "out_of_range", "roas_target must be between 1 and 35")

        if not isinstance(self.strategy, str) or self.strategy not in _STRATEGIES:
            raise _invalid("strategy", "unsupported_strategy", "strategy is not supported")
        if not isinstance(self.currency_id, str) or _CURRENCY_RE.fullmatch(self.currency_id) is None:
            raise _invalid("currency_id", "invalid_currency", "currency_id must be three uppercase letters")

    def to_public(self) -> dict[str, str]:
        """确定性公开结构；Decimal 值均以普通十进制字符串表达。"""
        return {
            "name": self.name,
            "budget": format(self.budget, "f"),
            "roas_target": format(self.roas_target, "f"),
            "strategy": self.strategy,
            "currency_id": self.currency_id,
        }


@dataclass(frozen=True, slots=True)
class AdsSelection:
    """一个广告组及其当前真实渠道商品成员快照。"""

    ad_group_type: str
    external_id: str
    item_ids: tuple[str, ...]
    eligibility: str
    observed_fingerprint: str
    ad_group_id: str | None = None
    product_key: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.ad_group_type, str) or self.ad_group_type not in _GROUP_TYPES:
            raise _invalid("ad_group_type", "unsupported_type", "ad_group_type is not supported")
        object.__setattr__(self, "external_id", _clean_identity_token(self.external_id, field="external_id"))
        if isinstance(self.item_ids, (str, bytes)) or not isinstance(self.item_ids, tuple):
            raise _invalid("item_ids", "invalid_type", "item_ids must be a tuple")
        if not self.item_ids:
            raise _invalid("item_ids", "empty", "item_ids must not be empty")
        members = tuple(_clean_identity_token(item, field="item_ids") for item in self.item_ids)
        if len(set(members)) != len(members):
            raise _invalid("item_ids", "duplicate_item", "item_ids must be unique")
        object.__setattr__(self, "item_ids", members)
        if not isinstance(self.eligibility, str) or self.eligibility not in _ELIGIBILITIES:
            raise _invalid("eligibility", "invalid_eligibility", "eligibility is invalid")
        object.__setattr__(
            self,
            "observed_fingerprint",
            _clean_identity_token(self.observed_fingerprint, field="observed_fingerprint"),
        )
        object.__setattr__(self, "ad_group_id", _clean_optional_identity_token(self.ad_group_id, field="ad_group_id"))
        object.__setattr__(self, "product_key", _clean_optional_identity_token(self.product_key, field="product_key"))


def canonical_selection_fingerprint(selections: Sequence[AdsSelection]) -> str:
    """为可确认的选品集合生成 SHA-256 指纹。

    组按 (type, external_id) 排序，组内 item id 排序；组顺序及成员输入顺序不影响
    结果。重复组、跨组重复 item、空集合或非 eligible 项均拒绝，调用方不得把待核验
    或不可投放的候选冻结为确认请求。
    """
    if isinstance(selections, (str, bytes)) or not isinstance(selections, Sequence):
        raise _invalid("selections", "invalid_type", "selections must be a sequence")
    frozen = tuple(selections)
    if not frozen:
        raise _invalid("selections", "empty", "selections must not be empty")
    if any(not isinstance(selection, AdsSelection) for selection in frozen):
        raise _invalid("selections", "invalid_selection", "selections must contain AdsSelection values")

    groups: set[tuple[str, str]] = set()
    all_items: set[str] = set()
    canonical: list[dict[str, object]] = []
    for selection in frozen:
        group_key = (selection.ad_group_type, selection.external_id)
        if group_key in groups:
            raise _invalid("selections", "duplicate_group", "each ad group may appear only once")
        groups.add(group_key)
        if selection.eligibility != "eligible":
            raise _invalid("selections", "not_eligible", "only eligible item groups can be confirmed")
        overlap = all_items.intersection(selection.item_ids)
        if overlap:
            raise _invalid("selections", "duplicate_item", "an item may belong to only one selected group")
        all_items.update(selection.item_ids)
        canonical.append(
            {
                "ad_group_type": selection.ad_group_type,
                "external_id": selection.external_id,
                "item_ids": sorted(selection.item_ids),
            }
        )

    canonical.sort(key=lambda item: (str(item["ad_group_type"]), str(item["external_id"])))
    encoded = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class AdsOperationStatus(StrEnum):
    DRAFT = "DRAFT"
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    UNKNOWN = "UNKNOWN"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    PARTIAL = "PARTIAL"


_TRANSITIONS = {
    AdsOperationStatus.DRAFT: frozenset({AdsOperationStatus.QUEUED}),
    AdsOperationStatus.QUEUED: frozenset({AdsOperationStatus.RUNNING}),
    AdsOperationStatus.RUNNING: frozenset(
        {
            AdsOperationStatus.UNKNOWN,
            AdsOperationStatus.SUCCEEDED,
            AdsOperationStatus.FAILED,
            AdsOperationStatus.PARTIAL,
        }
    ),
    AdsOperationStatus.UNKNOWN: frozenset({AdsOperationStatus.SUCCEEDED}),
    AdsOperationStatus.SUCCEEDED: frozenset(),
    AdsOperationStatus.FAILED: frozenset(),
    AdsOperationStatus.PARTIAL: frozenset(),
}


def assert_transition(
    old: AdsOperationStatus,
    new: AdsOperationStatus,
    *,
    readback_confirmed: bool = False,
) -> None:
    """验证单步操作状态转换；不创建重试或远端补偿语义。"""
    if not isinstance(old, AdsOperationStatus) or not isinstance(new, AdsOperationStatus):
        raise InvalidArgumentError(
            "Ads operation statuses must be AdsOperationStatus members",
            details={"field": "status", "reason": "invalid_status"},
        )
    if not isinstance(readback_confirmed, bool):
        raise InvalidArgumentError(
            "readback_confirmed must be a bool",
            details={"field": "readback_confirmed", "reason": "invalid_type"},
        )
    if new not in _TRANSITIONS[old]:
        raise InvalidStateError(
            "Ads operation status transition is not allowed",
            details={"old": old.value, "new": new.value, "reason": "transition_not_allowed"},
        )
    if new is AdsOperationStatus.SUCCEEDED and not readback_confirmed:
        raise InvalidStateError(
            "Ads operation success requires confirmed readback",
            details={"old": old.value, "new": new.value, "reason": "readback_required"},
        )
