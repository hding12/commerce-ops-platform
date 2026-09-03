from __future__ import annotations

import json
import sys

import click

from walmart_ops.core.bootstrap import bootstrap_state_dir
from walmart_ops.core.category_search import search_categories, get_category_by_id
from walmart_ops.core.doctor import doctor as run_doctor
from walmart_ops.core.feed_builder import build_feed_payload
from walmart_ops.core.feed_monitor import monitor_feed, watch_feed
from walmart_ops.core.feed_monitor_global_pilot import monitor_feed_global_pilot
from walmart_ops.core.feed_submit import submit_item_feed
from walmart_ops.core.feed_submit_global_pilot import submit_item_feed_global_pilot
from walmart_ops.runtime.feed_state_store import FeedStateStore
from walmart_ops.walmart.feeds import get_feed_error_summary
from walmart_ops.core.inventory_sync import sync_inventory
from walmart_ops.core.inventory_verify import verify_inventory_readback
from walmart_ops.core.order_ack import acknowledge as order_ack
from walmart_ops.core.order_pull import pull as order_pull
from walmart_ops.core.price_sync import sync_price
from walmart_ops.core.price_verify import verify_price_readback
from walmart_ops.core.publish_prepare import prepare_listing_draft
from walmart_ops.core.pricing_quote import compute_quote, PricingError
from walmart_ops.core.category_spec_candidates import build_category_spec_candidates
from walmart_ops.core.category_spec_confirm import confirm_candidate, ConfirmError
from walmart_ops.core.probe import probe_api_endpoint, probe_auth_token, discover_endpoints
from walmart_ops.core.spec_lookup import get_spec, resolve_spec
from walmart_ops.runtime.spec_registry import load_raw_spec, load_derived_spec, list_available_specs, SpecRegistryError
from walmart_ops.walmart.auth import get_token, token_health


@click.group()
@click.option("--workspace-dir", default=None, help="Override workspace root directory.")
@click.pass_context
def cli(ctx: click.Context, workspace_dir: str | None) -> None:
    """walmart-ops — Walmart Chile channel runtime."""
    ctx.ensure_object(dict)
    ctx.obj["workspace_dir"] = workspace_dir


# ── bootstrap ──────────────────────────────────────────────────────────

@cli.command()
@click.option("--store-key", required=True, help="Store key (e.g. walmart-chile-001).")
@click.pass_context
def bootstrap(ctx: click.Context, store_key: str) -> None:
    """Create workspace state directory tree for a store."""
    result = bootstrap_state_dir(store_key, ctx.obj["workspace_dir"])
    click.echo(json.dumps(result, ensure_ascii=False, indent=2))


# ── doctor ─────────────────────────────────────────────────────────────

@cli.command()
@click.option("--store-key", required=True, help="Store key (e.g. walmart-chile-001).")
@click.option("--environment", default=None, help="Environment: production | sandbox.")
@click.pass_context
def doctor(ctx: click.Context, store_key: str, environment: str | None) -> None:
    """Run full diagnostic for a store."""
    result = run_doctor(store_key, environment, ctx.obj["workspace_dir"])
    click.echo(json.dumps(result, ensure_ascii=False, indent=2))


# ── auth token ─────────────────────────────────────────────────────────

@cli.group()
def auth() -> None:
    """Authentication commands."""


@auth.command(name="token")
@click.option("--store-key", required=True, help="Store key (e.g. walmart-chile-001).")
@click.option("--environment", default=None, help="Environment: production | sandbox.")
@click.option("--force-refresh", is_flag=True, default=False, help="Force a fresh token fetch.")
@click.pass_context
def auth_token(ctx: click.Context, store_key: str, environment: str | None, force_refresh: bool) -> None:
    """Obtain or inspect the Walmart OAuth2 access token.

    By default uses a cached token if still valid.
    Use ``--force-refresh`` to always fetch a new one.
    """
    if not force_refresh:
        health = token_health(store_key, environment, ctx.obj["workspace_dir"])
        if health["status"] == "ok":
            click.echo(json.dumps(health, ensure_ascii=False, indent=2))
            return

    token = get_token(store_key, environment, ctx.obj["workspace_dir"], force_refresh=True)
    safe = dict(token)
    if "access_token" in safe:
        safe["access_token"] = safe["access_token"][:12] + "..."
    click.echo(json.dumps(safe, ensure_ascii=False, indent=2))


# ── category search ────────────────────────────────────────────────────

@cli.group()
def category() -> None:
    """Taxonomy / category commands."""


@category.command(name="search")
@click.option("--store-key", required=True, help="Store key (e.g. walmart-chile-001).")
@click.option("--environment", default=None, help="Environment: production | sandbox.")
@click.option("--query", required=True, help="Category name search string.")
@click.option("--force-refresh", is_flag=True, default=False, help="Re-fetch taxonomy from API.")
@click.pass_context
def category_search(ctx: click.Context, store_key: str, environment: str | None, query: str, force_refresh: bool) -> None:
    """Search Walmart Chile categories by name.

    Loads taxonomy from cache if available. Use ``--force-refresh`` to
    fetch fresh from the API.
    """
    try:
        results = search_categories(query, store_key, environment, ctx.obj["workspace_dir"], force_refresh)
    except Exception as exc:
        click.echo(f"ERROR: {exc}", err=True)
        raise SystemExit(2)

    click.echo(json.dumps(results, ensure_ascii=False, indent=2))
    click.echo(f"\n({len(results)} match(es))", err=True)


@category.command(name="candidates")
@click.option("--store-key", required=True, help="Store key (e.g. walmart-chile-001).")
@click.option("--product-key", required=True, help="Product key of the listing draft.")
@click.option("--environment", default=None, help="Environment: production | sandbox.")
@click.pass_context
def category_candidates(ctx: click.Context, store_key: str, product_key: str, environment: str | None) -> None:
    """Show category/spec candidates for a prepared listing draft.

    Reads the prepared draft and re-computes candidates from cached
    taxonomy.  Use ``category confirm`` to select a candidate.
    """
    try:
        from walmart_ops.runtime.listing_draft_store import ListingDraftStore
        store = ListingDraftStore(store_key, environment, ctx.obj["workspace_dir"])
        if not store.exists(product_key):
            click.echo(f"ERROR: No listing draft for {product_key}. Run `walmart-ops publish prepare` first.", err=True)
            raise SystemExit(2)

        draft = store.read(product_key)
        csc = build_category_spec_candidates(
            store_key=store_key,
            environment=environment,
            workspace_dir=ctx.obj["workspace_dir"],
            product_type=draft.get("product_type", ""),
            title=draft.get("projection", {}).get("title", ""),
            facts=draft.get("_raw_facts", {}),
            channel_hints=draft.get("channel_hints", {}),
        )

        # Also update the draft with re-computed candidates
        draft["category_spec_candidates"] = csc
        # Reset confirmation state — new candidates invalidate old confirmation.
        # Clear all fields that depend on a confirmed candidate so the draft
        # does not hold stale values from a previous confirmation.
        draft["submission_readiness"]["category_spec_ready"] = False
        draft["submission_readiness"]["blocking_reasons"] = []
        draft["category_path"] = ""
        draft["spec"] = {"product_type": None, "spec_version": None}
        store.write(product_key, draft)

        click.echo(json.dumps(csc, ensure_ascii=False, indent=2))
    except Exception as exc:
        click.echo(f"ERROR: {exc}", err=True)
        raise SystemExit(2)


@category.command(name="confirm")
@click.option("--store-key", required=True, help="Store key (e.g. walmart-chile-001).")
@click.option("--product-key", required=True, help="Product key of the listing draft.")
@click.option("--candidate-index", type=int, required=True, help="Index of the candidate to confirm (0-based).")
@click.option("--environment", default=None, help="Environment: production | sandbox.")
@click.pass_context
def category_confirm(ctx: click.Context, store_key: str, product_key: str, candidate_index: int, environment: str | None) -> None:
    """Confirm a category/spec candidate and update the listing draft.

    Writes the selected category_path, spec.product_type, and
    spec.spec_version to the draft, then marks it category_spec_ready.
    """
    try:
        result = confirm_candidate(
            store_key=store_key,
            product_key=product_key,
            candidate_index=candidate_index,
            environment=environment,
            workspace_dir=ctx.obj["workspace_dir"],
        )
        click.echo(json.dumps(result, ensure_ascii=False, indent=2))
    except ConfirmError as exc:
        click.echo(f"ERROR: {exc}", err=True)
        raise SystemExit(2)
    except Exception as exc:
        click.echo(f"ERROR: {exc}", err=True)
        raise SystemExit(2)


# ── spec get ───────────────────────────────────────────────────────────

@cli.group()
def spec() -> None:
    """Item spec commands."""


@spec.command(name="get")
@click.option("--store-key", required=False, default=None, help="Store key (required with --live-probe).")
@click.option("--environment", default=None, help="Environment: production | sandbox.")
@click.option("--feed-type", default="MP_ITEM_INTL", help="Feed type for registry lookup (default: MP_ITEM_INTL).")
@click.option("--product-type", default=None, help="Product type (required with --live-probe).")
@click.option("--spec-version", default=None, help="Spec version (required with --live-probe).")
@click.option("--force-refresh", is_flag=True, default=False, help="Re-fetch from API (live-probe only).")
@click.option("--live-probe", is_flag=True, default=False, help="Attempt live API fetch (experimental).")
@click.option("--fallback-generic", is_flag=True, default=False, help="Fall back to generic MP_ITEM_INTL schema in registry mode if feed-type not found.")
@click.option("--view", "view_mode", default="raw", help="Schema view: 'raw' (official, default) or 'derived' (internal normalized).")
@click.pass_context
def spec_get(ctx: click.Context, store_key: str | None, environment: str | None, feed_type: str, product_type: str | None, spec_version: str | None, force_refresh: bool, live_probe: bool, fallback_generic: bool, view_mode: str) -> None:
    """Fetch an item spec document.

    **Registry mode** (default, no network): reads from local ``resources/specs/``
    by ``--feed-type`` (default MP_ITEM_INTL).  ``--feed-type`` must be one of
    ``MP_ITEM_INTL``, ``MP_MAINTENANCE``, ``MP_ITEM_MATCH``.

    **Live-probe mode** (``--live-probe``): requires ``--product-type``,
    ``--spec-version``, and ``--store-key``.  Experimental.
    """
    try:
        if live_probe:
            if not product_type or not spec_version or not store_key:
                raise click.UsageError("--live-probe requires --product-type, --spec-version, and --store-key")
            result = get_spec(product_type, spec_version, store_key, environment, ctx.obj["workspace_dir"], force_refresh, live_probe, fallback_generic)
        elif view_mode == "derived":
            result = load_derived_spec(feed_type)
        else:
            result = load_raw_spec(feed_type)
    except (SpecRegistryError, FileNotFoundError, click.UsageError) as exc:
        click.echo(f"ERROR: {exc}", err=True)
        raise SystemExit(2)
    except Exception as exc:
        click.echo(f"ERROR: {exc}", err=True)
        raise SystemExit(2)

    click.echo(json.dumps(result, ensure_ascii=False, indent=2))


# ── publish prepare + build-feed ─────────────────────────────────────────

@cli.group()
def publish() -> None:
    """Publishing / listing draft commands."""


@publish.command(name="prepare")
@click.option("--store-key", required=True, help="Store key (e.g. walmart-chile-001).")
@click.option("--input", "input_path", required=True, help="Path to channel-input JSON file.")
@click.option("--environment", default=None, help="Environment: production | sandbox.")
@click.pass_context
def publish_prepare(ctx: click.Context, store_key: str, input_path: str, environment: str | None) -> None:
    """Prepare a Walmart listing draft from a channel-input file.

    Reads a ``channel-input.json`` exported by
    ``product-core export channel-input --channel walmart-cl``
    and produces a listing draft persisted to workspace state.
    """
    try:
        draft = prepare_listing_draft(input_path, store_key, environment, ctx.obj["workspace_dir"])
    except Exception as exc:
        click.echo(f"ERROR: {exc}", err=True)
        raise SystemExit(2)

    click.echo(json.dumps(draft, ensure_ascii=False, indent=2))


@publish.command(name="build-feed")
@click.option("--store-key", required=True, help="Store key.")
@click.option("--draft-key", required=True, help="Product key of the listing draft.")
@click.option("--environment", default=None, help="Environment: production | sandbox.")
@click.pass_context
def publish_build_feed(ctx: click.Context, store_key: str, draft_key: str, environment: str | None) -> None:
    """Build a Walmart item feed payload from a listing draft."""
    try:
        payload = build_feed_payload(draft_key, store_key, environment, ctx.obj["workspace_dir"])
    except Exception as exc:
        click.echo(f"ERROR: {exc}", err=True)
        raise SystemExit(2)

    click.echo(json.dumps(payload, ensure_ascii=False, indent=2))


@publish.command(name="submit-feed")
@click.option("--store-key", required=True, help="Store key.")
@click.option("--product-key", required=True, help="Product key of the listing draft to submit.")
@click.option("--environment", default=None, help="Environment: sandbox | production (required).")
@click.option("--confirm-live-write", is_flag=True, default=False, help="Acknowledge production write intent.")
@click.pass_context
def publish_submit_feed(ctx: click.Context, store_key: str, product_key: str, environment: str | None, confirm_live_write: bool) -> None:
    """Submit an item feed to Walmart Chile for a product key.

    Requires a listing draft (``publish prepare``) to exist.
    Persists feed state to workspace.
    """
    try:
        state = submit_item_feed(product_key, store_key, environment, ctx.obj["workspace_dir"], confirm_live_write=confirm_live_write)
    except Exception as exc:
        click.echo(f"ERROR: {exc}", err=True)
        raise SystemExit(2)

    click.echo(json.dumps(state, ensure_ascii=False, indent=2))


@publish.command(name="submit-feed-global-pilot")
@click.option("--store-key", required=True, help="Store key.")
@click.option("--product-key", required=True, help="Product key of the listing draft to submit.")
@click.option("--environment", default=None, help="Environment: production (required).")
@click.option("--confirm-live-write", is_flag=True, default=False, help="Acknowledge production write intent.")
@click.pass_context
def publish_submit_feed_global_pilot(
    ctx: click.Context,
    store_key: str,
    product_key: str,
    environment: str | None,
    confirm_live_write: bool,
) -> None:
    """Submit the isolated Walmart Global pilot feed for the shawl baseline product."""
    try:
        state = submit_item_feed_global_pilot(
            product_key,
            store_key,
            environment,
            ctx.obj["workspace_dir"],
            confirm_live_write=confirm_live_write,
        )
    except Exception as exc:
        click.echo(f"ERROR: {exc}", err=True)
        raise SystemExit(2)

    click.echo(json.dumps(state, ensure_ascii=False, indent=2))


@publish.command(name="monitor-feed")
@click.option("--store-key", required=True, help="Store key.")
@click.option("--product-key", required=True, help="Product key to monitor.")
@click.option("--environment", default=None, help="Environment: production | sandbox.")
@click.pass_context
def publish_monitor_feed(ctx: click.Context, store_key: str, product_key: str, environment: str | None) -> None:
    """Poll feed status for a product key and update persisted state.

    If the feed is PROCESSED, also queries the remote item status.
    """
    try:
        state = monitor_feed(product_key, store_key, environment, ctx.obj["workspace_dir"])
    except Exception as exc:
        click.echo(f"ERROR: {exc}", err=True)
        raise SystemExit(2)

    click.echo(json.dumps(state, ensure_ascii=False, indent=2))


@publish.command(name="monitor-feed-global-pilot")
@click.option("--store-key", required=True, help="Store key.")
@click.option("--product-key", required=True, help="Product key to monitor.")
@click.option("--environment", default=None, help="Environment: production.")
@click.pass_context
def publish_monitor_feed_global_pilot(
    ctx: click.Context, store_key: str, product_key: str, environment: str | None
) -> None:
    """Poll isolated Walmart Global pilot feed status and update pilot state."""
    try:
        state = monitor_feed_global_pilot(
            product_key, store_key, environment, ctx.obj["workspace_dir"]
        )
    except Exception as exc:
        click.echo(f"ERROR: {exc}", err=True)
        raise SystemExit(2)

    click.echo(json.dumps(state, ensure_ascii=False, indent=2))


# ── inventory update ──────────────────────────────────────────────────────

@cli.group()
def inventory() -> None:
    """Inventory commands."""


@inventory.command(name="update")
@click.option("--store-key", required=True, help="Store key.")
@click.option("--sku", required=True, help="SKU to update.")
@click.option("--quantity", type=int, required=True, help="New inventory quantity.")
@click.option("--environment", default=None, help="Environment: production | sandbox.")
@click.option("--confirm-live-write", is_flag=True, default=False, help="Acknowledge production write intent.")
@click.pass_context
def inventory_update(ctx: click.Context, store_key: str, sku: str, quantity: int, environment: str | None, confirm_live_write: bool) -> None:
    """Update inventory for a SKU.

    Performs pre-update readback, sends the update, then post-update
    readback.  Full evidence is persisted to workspace.
    """
    try:
        evidence = sync_inventory(sku, quantity, store_key, environment, ctx.obj["workspace_dir"], confirm_live_write=confirm_live_write)
    except Exception as exc:
        click.echo(f"ERROR: {exc}", err=True)
        raise SystemExit(2)

    click.echo(f"Status: {evidence['status']}")
    if evidence.get("environment"):
        click.echo(f"Evidence: state/<store_key>/inventory-sync/{evidence['environment']}/{sku}.json")
    else:
        click.echo(f"Evidence: state/<store_key>/inventory-sync/{sku}.json")


# ── price update ─────────────────────────────────────────────────────────

@cli.group()
def price() -> None:
    """Price commands."""


@price.command(name="update")
@click.option("--store-key", required=True, help="Store key.")
@click.option("--sku", required=True, help="SKU to update.")
@click.option("--amount", type=float, required=True, help="New price amount.")
@click.option("--currency", default="CLP", help="Currency code (default: CLP).")
@click.option("--environment", default=None, help="Environment: production | sandbox.")
@click.option("--confirm-live-write", is_flag=True, default=False, help="Acknowledge production write intent.")
@click.pass_context
def price_update(ctx: click.Context, store_key: str, sku: str, amount: float, currency: str, environment: str | None, confirm_live_write: bool) -> None:
    """Update price for a SKU.

    Performs pre-update readback, sends the update, then post-update
    readback.  Full evidence is persisted to workspace.
    """
    try:
        evidence = sync_price(sku, amount, store_key, currency, environment, ctx.obj["workspace_dir"], confirm_live_write=confirm_live_write)
    except Exception as exc:
        click.echo(f"ERROR: {exc}", err=True)
        raise SystemExit(2)

    click.echo(f"Status: {evidence['status']}")
    if evidence.get("environment"):
        click.echo(f"Evidence: state/<store_key>/price-sync/{evidence['environment']}/{sku}.json")
    else:
        click.echo(f"Evidence: state/<store_key>/price-sync/{sku}.json")


# ── pricing quote + set-target-net ─────────────────────────────────────

@cli.group()
def pricing() -> None:
    """Pricing quote and target-net commands."""


@pricing.command(name="quote")
@click.option("--store-key", required=True, help="Store key.")
@click.option("--target-net", type=float, required=True, help="Target net amount in CLP.")
@click.option("--product-type", default=None, help="Product type for pricing profile override.")
@click.pass_context
def pricing_quote(ctx: click.Context, store_key: str, target_net: float,
                   product_type: str | None) -> None:
    """Compute a pricing quote from target net to final consumer price.

    Uses the bundled Walmart CL pricing profile (with optional store or
    product-type override) to calculate commission, fees, fixed costs,
    and rounding.  No draft is modified.
    """
    try:
        result = compute_quote(
            target_net_clp=target_net,
            store_key=store_key,
            product_type=product_type,
            workspace_dir=ctx.obj["workspace_dir"],
        )
        click.echo(json.dumps(result, ensure_ascii=False, indent=2))
    except PricingError as exc:
        click.echo(f"ERROR: {exc}", err=True)
        raise SystemExit(2)
    except Exception as exc:
        click.echo(f"ERROR: {exc}", err=True)
        raise SystemExit(2)


@pricing.command(name="set-target-net")
@click.option("--store-key", required=True, help="Store key.")
@click.option("--product-key", required=True, help="Product key of the listing draft.")
@click.option("--target-net", type=float, required=True, help="Target net amount in CLP.")
@click.option("--product-type", default=None, help="Product type for pricing profile override.")
@click.option("--environment", default=None, help="Environment: production | sandbox.")
@click.pass_context
def pricing_set_target_net(ctx: click.Context, store_key: str, product_key: str,
                            target_net: float, product_type: str | None,
                            environment: str | None) -> None:
    """Set a target net amount and write the computed final price to the listing draft.

    Computes the final consumer price from target_net, then persists:
    - ``channel_hints.price_target_hint``
    - ``pricing_decision`` (full calculation detail)
    - ``submission_readiness.price_ready = True``

    The draft must already exist (run ``publish prepare`` first).
    """
    try:
        from walmart_ops.runtime.listing_draft_store import ListingDraftStore
        store = ListingDraftStore(store_key, environment, ctx.obj["workspace_dir"])
        if not store.exists(product_key):
            click.echo(
                f"ERROR: No listing draft for {product_key}. "
                f"Run `walmart-ops publish prepare` first.",
                err=True,
            )
            raise SystemExit(2)

        draft = store.read(product_key)

        # Compute pricing using draft's product_type if not overridden
        pt = product_type or draft.get("product_type", "")
        result = compute_quote(
            target_net_clp=target_net,
            store_key=store_key,
            product_type=pt or None,
            workspace_dir=ctx.obj["workspace_dir"],
        )

        # Write back to draft
        final_price = result["final_price_clp"]
        draft.setdefault("channel_hints", {})["price_target_hint"] = final_price
        draft["pricing_decision"] = result
        draft.setdefault("submission_readiness", {})["price_ready"] = True

        store.write(product_key, draft)

        click.echo(json.dumps(result, ensure_ascii=False, indent=2))
        click.echo(f"\n✓ price_target_hint set to {final_price} CLP for {product_key}", err=True)
    except PricingError as exc:
        click.echo(f"ERROR: {exc}", err=True)
        raise SystemExit(2)
    except Exception as exc:
        click.echo(f"ERROR: {exc}", err=True)
        raise SystemExit(2)


# ── publish watch-feed ─────────────────────────────────────────────────

@publish.command(name="watch-feed")
@click.option("--store-key", required=True, help="Store key.")
@click.option("--product-key", required=True, help="Product key (SKU).")
@click.option("--environment", default=None, help="Environment: production | sandbox.")
@click.option("--max-attempts", default=10, type=int, help="Max polling attempts (default: 10).")
@click.option("--interval-seconds", default=30, type=int, help="Seconds between polls (default: 30).")
@click.pass_context
def publish_watch_feed(ctx: click.Context, store_key: str, product_key: str, environment: str | None, max_attempts: int, interval_seconds: int) -> None:
    """Poll feed status in a loop until convergence or timeout.

    Each attempt tries direct feedId lookup, then fallback scan.
    Stops on RECEIVED / INPROGRESS / PROCESSED / ERROR / PUBLISHED.
    After ``--max-attempts``, sets ``submitted_unverified_timeout``.
    """
    result = watch_feed(product_key, store_key, environment, ctx.obj["workspace_dir"],
                         max_attempts, interval_seconds)
    click.echo(json.dumps(result, ensure_ascii=False, indent=2))
    if result.get("status") in ("submitted_unverified_timeout", "not_found", "submitted_unverified"):
        click.echo(f"⚠  Feed not converged after {max_attempts} attempts. Manual follow-up required.", err=True)


@publish.command(name="feed-errors")
@click.option("--store-key", required=True, help="Store key.")
@click.option("--environment", default=None, help="Environment: production | sandbox.")
@click.option("--product-key", default=None, help="Product key to read feed_id from state.")
@click.option("--feed-id", default=None, help="Feed ID to query directly.")
@click.pass_context
def publish_feed_errors(ctx: click.Context, store_key: str, environment: str | None,
                          product_key: str | None, feed_id: str | None) -> None:
    """Fetch error item details for a submitted feed.

    Provide either ``--product-key`` (reads feedId from feed state)
    or ``--feed-id`` (direct query), but not both.
    """
    if bool(product_key) == bool(feed_id):
        click.echo(
            "ERROR: Provide exactly one of --product-key or --feed-id.",
            err=True,
        )
        raise SystemExit(2)

    resolved_feed_id: str | None = None
    if product_key:
        store = FeedStateStore(store_key, environment, ctx.obj["workspace_dir"])
        if not store.exists(product_key):
            click.echo(
                f"ERROR: No feed state for {product_key}. "
                f"Run `walmart-ops publish submit-feed` first.",
                err=True,
            )
            raise SystemExit(2)
        state = store.read(product_key)
        resolved_feed_id = state.get("feed_id")
        if not resolved_feed_id:
            click.echo(
                f"ERROR: Feed state for {product_key} has no feed_id.",
                err=True,
            )
            raise SystemExit(2)
    else:
        resolved_feed_id = feed_id

    try:
        result = get_feed_error_summary(
            resolved_feed_id, store_key, environment, ctx.obj["workspace_dir"],
        )
    except Exception as exc:
        click.echo(f"ERROR: {exc}", err=True)
        raise SystemExit(2)

    click.echo(json.dumps(result, ensure_ascii=False, indent=2))

    # If queried via product-key, write result back to feed state
    if product_key and resolved_feed_id:
        state["feed_error_summary_response"] = result
        from datetime import datetime, timezone
        state["feed_error_summary_checked_at"] = (
            datetime.now(timezone.utc).isoformat(timespec="seconds")
        )
        # Clear stale error and determine status by content
        state.pop("feed_error_summary_error", None)
        from walmart_ops.core.feed_monitor import _has_meaningful_error_content
        if _has_meaningful_error_content(result):
            state["feed_error_summary_status"] = "ok"
        else:
            state["feed_error_summary_status"] = "empty"
        FeedStateStore(store_key, environment, ctx.obj["workspace_dir"]).write(
            product_key, state,
        )


# ── inventory verify ────────────────────────────────────────────────────

@inventory.command(name="verify")
@click.option("--store-key", required=True, help="Store key.")
@click.option("--sku", required=True, help="SKU to verify.")
@click.option("--environment", default=None, help="Environment: production | sandbox.")
@click.pass_context
def inventory_verify(ctx: click.Context, store_key: str, sku: str, environment: str | None) -> None:
    """Read-only probe of inventory readback endpoint.

    No write is performed.  Saves evidence to inventory-sync/<env>/<sku>-verify.json.
    """
    evidence = verify_inventory_readback(sku, store_key, environment, ctx.obj["workspace_dir"])
    click.echo(json.dumps(evidence, ensure_ascii=False, indent=2))
    if evidence.get("status") != "readback_reachable":
        click.echo(f"⚠  Readback not reachable. Evidence: {evidence.get('status')}", err=True)


# ── price verify ────────────────────────────────────────────────────────────

@price.command(name="verify")
@click.option("--store-key", required=True, help="Store key.")
@click.option("--sku", required=True, help="SKU to verify.")
@click.option("--environment", default=None, help="Environment: production | sandbox.")
@click.pass_context
def price_verify(ctx: click.Context, store_key: str, sku: str, environment: str | None) -> None:
    """Read-only probe of price readback endpoint.

    No write is performed.  Saves evidence to price-sync/<env>/<sku>-verify.json.
    """
    evidence = verify_price_readback(sku, store_key, environment, ctx.obj["workspace_dir"])
    click.echo(json.dumps(evidence, ensure_ascii=False, indent=2))
    if evidence.get("status") != "readback_reachable":
        click.echo(f"⚠  Readback not reachable. Evidence: {evidence.get('status')}", err=True)


# ── orders pull + acknowledge ──────────────────────────────────────────

@cli.group()
def orders() -> None:
    """Order management commands."""


@orders.command(name="pull")
@click.option("--store-key", required=True, help="Store key.")
@click.option("--environment", default=None, help="Environment: production | sandbox.")
@click.option("--limit", type=int, default=50, help="Max orders to fetch.")
@click.option("--status", default=None, help="Filter by order status (e.g. Created).")
@click.pass_context
def orders_pull(ctx: click.Context, store_key: str, environment: str | None, limit: int, status: str | None) -> None:
    """Pull new orders since the last cursor.

    Optionally filter by ``--status Created`` to find orders awaiting acknowledgement.
    Each pulled order is persisted to workspace state.
    The cursor is updated after a successful pull.
    """
    try:
        orders_list = order_pull(store_key, environment, ctx.obj["workspace_dir"], limit, status)
    except Exception as exc:
        click.echo(f"ERROR: {exc}", err=True)
        raise SystemExit(2)

    click.echo(f"Pulled {len(orders_list)} order(s)")
    for o in orders_list[:5]:  # show first 5
        click.echo(f"  {o.get('purchaseOrderId', '?')}: {o.get('status', '?')}")


@orders.command(name="acknowledge")
@click.option("--store-key", required=True, help="Store key.")
@click.option("--purchase-order-id", required=True, help="Purchase order ID to acknowledge.")
@click.option("--environment", default=None, help="Environment: production | sandbox.")
@click.option("--confirm-live-write", is_flag=True, default=False, help="Acknowledge production write intent.")
@click.pass_context
def orders_acknowledge(ctx: click.Context, store_key: str, purchase_order_id: str, environment: str | None, confirm_live_write: bool) -> None:
    """Acknowledge a ``Created`` order.

    Evidence is persisted to workspace state.
    """
    try:
        evidence = order_ack(purchase_order_id, store_key, environment, ctx.obj["workspace_dir"], confirm_live_write=confirm_live_write)
    except Exception as exc:
        click.echo(f"ERROR: {exc}", err=True)
        raise SystemExit(2)

    click.echo(f"Status: {evidence['status']}")
    if evidence.get("environment"):
        click.echo(f"Evidence: state/<store_key>/orders/{evidence['environment']}/acks/{purchase_order_id}.json")
    else:
        click.echo(f"Evidence: state/<store_key>/orders/acks/{purchase_order_id}.json")


# ── debug probe ─────────────────────────────────────────────────────────

@cli.group()
def debug() -> None:
    """Debug / probe commands (live endpoint diagnostics)."""


@debug.command(name="probe")
@click.option("--store-key", required=True, help="Store key.")
@click.option("--environment", default=None, help="Environment: production | sandbox.")
@click.option("--endpoint", default=None, help="Custom endpoint path to probe (e.g. /v3/items/taxonomy).")
@click.pass_context
def debug_probe(ctx: click.Context, store_key: str, environment: str | None, endpoint: str | None) -> None:
    """Probe Walmart API endpoints for live diagnostics.

    Tests token endpoint and (optionally) a custom endpoint.
    Outputs header key list, status code, and response preview.
    Secrets are NOT shown in output.
    """
    import json as _json

    results = []

    # Always probe auth token endpoint
    r = probe_auth_token(store_key, environment, ctx.obj["workspace_dir"])
    results.append(r.to_dict())

    # Probe custom endpoint if given
    if endpoint:
        r2 = probe_api_endpoint("probe", endpoint, store_key, environment, ctx.obj["workspace_dir"])
        results.append(r2.to_dict())
    else:
        # Default probes
        for label, path in [
            ("taxonomy", "/v3/items/taxonomy"),
        ]:
            r2 = probe_api_endpoint(label, path, store_key, environment, ctx.obj["workspace_dir"])
            results.append(r2.to_dict())

    click.echo(_json.dumps(results, ensure_ascii=False, indent=2))


@debug.command(name="discover-endpoints")
@click.option("--store-key", required=True, help="Store key.")
@click.option("--environment", default=None, help="Environment: production | sandbox.")
@click.pass_context
def debug_discover_endpoints(ctx: click.Context, store_key: str, environment: str | None) -> None:
    """Probe multiple known endpoint patterns to discover live paths.

    Tries taxonomy, spec, and feed candidates sequentially.
    Stops trying a category once one returns HTTP 200.
    """
    import json as _json
    results = discover_endpoints(store_key, environment, ctx.obj["workspace_dir"])
    click.echo(_json.dumps(results, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    cli()
