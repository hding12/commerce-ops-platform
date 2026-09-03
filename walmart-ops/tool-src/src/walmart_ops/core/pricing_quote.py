from __future__ import annotations

import math
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any

from walmart_ops.runtime.paths import (
    default_pricing_profile_path,
    product_type_pricing_profile_path,
)
from walmart_ops.runtime.store_state import read_json


class PricingError(Exception):
    """Raised when pricing calculation fails."""


@dataclass
class PricingProfile:
    """Walmart Chile pricing profile parameters (all in CLP unless noted)."""
    label: str = "walmart_cl_default"
    commission_rate: float = 0.15
    payment_fee_rate: float = 0.035
    ad_reserve_rate: float = 0.05
    return_reserve_rate: float = 0.02
    fixed_marketplace_fee_clp: float = 300
    shipping_subsidy_clp: float = 0
    packaging_cost_clp: float = 500
    ops_overhead_clp: float = 300
    rounding_increment_clp: float = 100


def load_pricing_profile(
    store_key: str,
    product_type: str | None = None,
    workspace_dir: str | None = None,
) -> PricingProfile:
    """Load a pricing profile with override resolution.

    Resolution order (first win):
    1. Product-type override (store-specific): ``workspace/config/pricing/walmart_cl/<store_key>.<product_type>.json``
    2. Product-type override (bundled): ``resources/pricing/walmart_cl/<product_type>.json``
    3. Store override: ``workspace/config/pricing/walmart_cl/<store_key>.json``
    4. Bundled default: ``resources/pricing/walmart_cl/default.json``
    """
    # Try product-type override first
    if product_type:
        pt_path = product_type_pricing_profile_path(product_type, store_key, workspace_dir)
        if pt_path:
            raw = read_json(pt_path)
            return PricingProfile(**{**asdict(PricingProfile()), **raw})

    # Fall back to default (store override or bundled)
    path = default_pricing_profile_path(store_key, workspace_dir)
    raw = read_json(path)
    return PricingProfile(**{**asdict(PricingProfile()), **raw})


def compute_net_to_final(
    target_net_clp: float,
    profile: PricingProfile,
) -> dict[str, Any]:
    """Compute the final consumer price from a target net amount.

    Formula:
        total_rate = commission_rate + payment_fee_rate + ad_reserve_rate + return_reserve_rate
        total_fixed = fixed_marketplace_fee_clp + shipping_subsidy_clp
                      + packaging_cost_clp + ops_overhead_clp
        raw_final = (target_net_clp + total_fixed) / (1 - total_rate)
        final_price = ceil(raw_final / rounding_increment_clp) * rounding_increment_clp

    Returns a dict with all intermediate values and the final price.
    """
    if target_net_clp <= 0:
        raise PricingError(
            f"target_net_clp must be positive (got {target_net_clp}). "
            "Negative or zero net income cannot produce a valid consumer price."
        )
    total_rate = (
        profile.commission_rate
        + profile.payment_fee_rate
        + profile.ad_reserve_rate
        + profile.return_reserve_rate
    )
    if total_rate >= 1.0:
        raise PricingError(
            f"Total rate {total_rate:.1%} >= 100% — pricing profile is invalid"
        )

    total_fixed = (
        profile.fixed_marketplace_fee_clp
        + profile.shipping_subsidy_clp
        + profile.packaging_cost_clp
        + profile.ops_overhead_clp
    )

    denominator = 1.0 - total_rate
    raw_final = (target_net_clp + total_fixed) / denominator

    increment = profile.rounding_increment_clp
    if increment <= 0:
        increment = 1
    final_price_clp = math.ceil(raw_final / increment) * int(increment)

    calculation = {
        "target_net_clp": target_net_clp,
        "total_rate_pct": round(total_rate * 100, 2),
        "total_rate_breakdown": {
            "commission_rate_pct": round(profile.commission_rate * 100, 2),
            "payment_fee_rate_pct": round(profile.payment_fee_rate * 100, 2),
            "ad_reserve_rate_pct": round(profile.ad_reserve_rate * 100, 2),
            "return_reserve_rate_pct": round(profile.return_reserve_rate * 100, 2),
        },
        "total_fixed_clp": round(total_fixed, 0),
        "total_fixed_breakdown": {
            "fixed_marketplace_fee_clp": profile.fixed_marketplace_fee_clp,
            "shipping_subsidy_clp": profile.shipping_subsidy_clp,
            "packaging_cost_clp": profile.packaging_cost_clp,
            "ops_overhead_clp": profile.ops_overhead_clp,
        },
        "raw_final_clp": round(raw_final, 2),
        "rounding_increment_clp": increment,
        "final_price_clp": int(final_price_clp),
    }

    # Revenue proof
    fees_from_price = final_price_clp * total_rate
    net_after_rate = final_price_clp - fees_from_price
    net_after_all = net_after_rate - total_fixed

    calculation["proof"] = {
        "fees_from_price_clp": round(fees_from_price, 0),
        "net_after_rate_clp": round(net_after_rate, 0),
        "net_after_all_clp": round(net_after_all, 0),
        "net_to_target_deviation_clp": round(net_after_all - target_net_clp, 0),
    }

    return calculation


def compute_quote(
    target_net_clp: float,
    store_key: str,
    product_type: str | None = None,
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Full pricing quote: load profile + compute + return as a result dict.

    This is the main entry point used by both ``pricing quote`` and
    ``pricing set-target-net``.
    """
    profile = load_pricing_profile(store_key, product_type, workspace_dir)
    calc = compute_net_to_final(target_net_clp, profile)

    return {
        "currency": "CLP",
        "source": "computed_from_target_net",
        "target_net_clp": target_net_clp,
        "profile": profile.label,
        "inputs": asdict(profile),
        "calculation": calc,
        "final_price_clp": calc["final_price_clp"],
    }
