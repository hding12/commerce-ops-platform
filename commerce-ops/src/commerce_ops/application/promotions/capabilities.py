"""Canonical user-facing and write capabilities for Mercado Libre promotions."""

from __future__ import annotations

from copy import deepcopy
from typing import Any


_EMPTY_RULES = {
    "deal_price": False,
    "top_deal_price": False,
    "stock": False,
    "dates": False,
    "official_offer_only": False,
    "activity_rules_only": False,
}

PROMOTION_CAPABILITIES: dict[str, dict[str, Any]] = {
    "DEAL": {
        "type_label": "优惠活动",
        "actions_supported": ("join", "modify", "exit"),
        "input_rules": {**_EMPTY_RULES, "deal_price": True, "top_deal_price": True},
        "support_reason": None,
    },
    "SMART": {
        "type_label": "官方智能优惠",
        "actions_supported": ("join", "exit"),
        "input_rules": {**_EMPTY_RULES, "official_offer_only": True},
        "support_reason": None,
    },
    "PRICE_MATCHING": {
        "type_label": "价格匹配",
        "actions_supported": ("join", "exit"),
        "input_rules": {**_EMPTY_RULES, "official_offer_only": True},
        "support_reason": None,
    },
    "VOLUME": {
        "type_label": "阶梯促销",
        "actions_supported": ("join", "exit"),
        "input_rules": {**_EMPTY_RULES, "activity_rules_only": True},
        "support_reason": None,
    },
    "LIGHTNING": {
        "type_label": "限时闪购",
        "actions_supported": ("join", "exit"),
        "input_rules": {**_EMPTY_RULES, "deal_price": True, "stock": True},
        "support_reason": None,
    },
    "PRICE_DISCOUNT": {
        "type_label": "价格折扣",
        "actions_supported": ("join", "exit"),
        "input_rules": {**_EMPTY_RULES, "deal_price": True, "dates": True},
        "support_reason": None,
    },
    "PRICE_MATCHING_MELI_ALL": {
        "type_label": "Meli+ 自动价格匹配",
        "actions_supported": (),
        "input_rules": deepcopy(_EMPTY_RULES),
        "support_reason": "由平台自动参加，本轮不开放写入。",
    },
}

WRITABLE_PROMOTION_TYPES = frozenset(
    kind for kind, capability in PROMOTION_CAPABILITIES.items()
    if capability["actions_supported"]
)


def activity_capability(kind: object, actions: list[str] | None = None) -> dict[str, Any]:
    capability = PROMOTION_CAPABILITIES.get(kind) if isinstance(kind, str) else None
    if capability is None:
        return {
            "type_label": "未知类型",
            "write_supported": False,
            "actions_supported": [],
            "actions": [],
            "input_rules": deepcopy(_EMPTY_RULES),
            "support_reason": "未知活动类型，只读。",
        }
    return {
        "type_label": capability["type_label"],
        "write_supported": bool(capability["actions_supported"]),
        "actions_supported": list(capability["actions_supported"]),
        "actions": [action for action in (actions or []) if action in capability["actions_supported"]],
        "input_rules": deepcopy(capability["input_rules"]),
        "support_reason": capability["support_reason"],
    }
