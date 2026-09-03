"""Data models for paris-ops."""

from dataclasses import dataclass, field
from typing import Any, Optional


@dataclass
class StoreStatus:
    """Summary of a store probe result."""

    store: str
    authenticated: bool = False
    seller_id: Optional[str] = None
    families_count: int = 0
    products_count: int = 0
    stock_count: int = 0
    orders_count: int = 0
    orders_simple_count: int = 0
    sub_orders_count: int = 0
    pim_products_count: int = 0
    errors: list[str] = field(default_factory=list)
    timestamp: str = ""
    capabilities: dict[str, bool] = field(default_factory=dict)
    verdict: str = ""
    notes: list[str] = field(default_factory=list)


@dataclass
class OpsStatus:
    """Summary of an ops probe result."""

    store: str
    orders_count: int = 0
    orders_simple_count: int = 0
    sub_orders_count: int = 0
    shipments_available: bool = False
    errors: list[str] = field(default_factory=list)
    timestamp: str = ""


@dataclass
class ReviewSummary:
    """Summary of rejection/pending review pull."""

    store: str
    total_products: int = 0
    rejected_products: int = 0
    pending_products: int = 0
    rejected_variants: int = 0
    pending_variants: int = 0
    rejection_codes: dict[str, int] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    timestamp: str = ""


@dataclass
class StockResult:
    """Result of a stock set operation."""

    store: str
    dry_run: bool = True
    skus_updated: list[dict[str, Any]] = field(default_factory=list)
    skus_errors: dict[str, list[str]] = field(default_factory=dict)
    success: bool = False
    errors: list[str] = field(default_factory=list)
    timestamp: str = ""
    attempts: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class MediaResult:
    """Result of a media operation."""

    store: str
    operation: str = ""
    dry_run: bool = True
    temp_urls: list[str] = field(default_factory=list)
    before_media_count: int = 0
    after_media_count: int = 0
    success: bool = False
    errors: list[str] = field(default_factory=list)
    timestamp: str = ""

    # Per-SKU serial patch fields
    mode: str = "single"  # "single", "serial", "bulk"
    target_skus: list[str] = field(default_factory=list)
    changed_media_skus: list[str] = field(default_factory=list)
    attempts: list[dict[str, Any]] = field(default_factory=list)
