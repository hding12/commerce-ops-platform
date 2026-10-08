"""广告模块纯 Application 合同。"""

from __future__ import annotations

from .contracts import (
    AdsCampaignSettings,
    AdsOperationStatus,
    AdsSelection,
    assert_transition,
    canonical_selection_fingerprint,
)
from .permissions import AdsAccountGrants, require_ads_access

__all__ = [
    "AdsAccountGrants",
    "AdsCampaignSettings",
    "AdsOperationStatus",
    "AdsSelection",
    "assert_transition",
    "canonical_selection_fingerprint",
    "require_ads_access",
]
