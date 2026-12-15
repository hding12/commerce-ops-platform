"""GET-only daily Product Ads collector for the local Mercado Libre site.

The collector intentionally follows the current MLC campaign and Ad Group API.
Item entities are discoverable, but the current official contract exposes only
date-range Ad Group ads metrics; it does not document daily item metrics. Such
item values therefore remain absent instead of being derived from a range.
"""

from __future__ import annotations

import json
import math
import re
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from time import monotonic
from typing import Any, Mapping
from urllib.parse import urlencode, urlsplit

from zoneinfo import ZoneInfo

from commerce_ops.infrastructure.ads.mercado_reader import MercadoAdsReaderError


_API_ROOT = "https://api.mercadolibre.com"
_SITE_ID = "MLC"
_TIME_ZONE = "America/Santiago"
_AD_PRODUCT = "PADS"
_PAGE_SIZE = 50
_MAX_PAGES = 100
_MAX_ROWS = 2_000
_MAX_CALLS = 2_048
_MAX_DAYS = 90
_MAX_THUMBNAILS = 200
_MAX_CACHED_THUMBNAILS = 2_000
_MAX_BYTES = 8 * 1024 * 1024
_MAX_SECONDS = 600.0
_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_ITEM = re.compile(r"^MLC[0-9]{1,24}$")
_CAMPAIGN_METRICS = (
    "clicks,prints,ctr,cost,organic_units_quantity,units_quantity,"
    "direct_amount,indirect_amount,total_amount,cvr,roas,sov,"
    "impression_share,top_impression_share"
)
_GROUP_METRICS = (
    "clicks,prints,ctr,cost,direct_amount,indirect_amount,total_amount,"
    "direct_units_quantity,indirect_units_quantity,units_quantity,"
    "direct_items_quantity,indirect_items_quantity,advertising_items_quantity,"
    "organic_units_quantity,organic_units_amount,organic_items_quantity,"
    "acos,sov,cvr,roas"
)


class MercadoAdsAnalyticsReader:
    """Collect bounded campaign, group and item entities with daily facts."""

    def __init__(
        self,
        *,
        token_provider: object,
        transport: object,
        max_calls: int = _MAX_CALLS,
        max_fetch_seconds: float = _MAX_SECONDS,
        today_provider: object | None = None,
    ) -> None:
        if not callable(getattr(token_provider, "token_for", None)):
            raise TypeError("token_provider must provide token_for(ref)")
        if not callable(getattr(transport, "request", None)):
            raise TypeError("transport must provide request(method, url, ...)")
        if isinstance(max_calls, bool) or not isinstance(max_calls, int) or not 2 <= max_calls <= _MAX_CALLS:
            raise ValueError("max_calls must be between 2 and 2048")
        if isinstance(max_fetch_seconds, bool) or not isinstance(max_fetch_seconds, (int, float)) or not 0 < max_fetch_seconds <= _MAX_SECONDS:
            raise ValueError("max_fetch_seconds must be greater than 0 and at most 600")
        if today_provider is not None and not callable(today_provider):
            raise TypeError("today_provider must be callable")
        self._token_provider = token_provider
        self._transport = transport
        self._max_calls = max_calls
        self._max_fetch_seconds = float(max_fetch_seconds)
        self._thumbnail_cache: dict[tuple[str, str], str | None] = {}
        self._today_provider = today_provider or (
            lambda: datetime.now(ZoneInfo("America/Santiago")).date()
        )

    def fetch_segment(
        self,
        account: object,
        *,
        date_from: str,
        date_to: str,
    ) -> dict[str, Any]:
        """Return the frozen normalized collection contract for one account."""
        self._validate_account(account)
        start, end = self._validate_window(date_from, date_to)
        try:
            token = self._token_provider.token_for(account.credential_ref)
        except Exception:
            raise MercadoAdsReaderError("credential_unavailable") from None
        if not isinstance(token, str) or not token or any(char.isspace() for char in token):
            raise MercadoAdsReaderError("credential_unavailable")

        run = {"token": token, "deadline": monotonic() + self._max_fetch_seconds, "calls": 0,
               "warnings": [], "thumbnails": 0,
               "thumbnail_cache_key": str(account.channel_account_key)}
        advertisers = self._get_json(run, "/advertising/advertisers", {"product_id": "PADS"}, api_version="1")
        rows = advertisers.get("advertisers") if isinstance(advertisers, dict) else None
        if not isinstance(rows, list):
            raise MercadoAdsReaderError("invalid_advertiser_response")
        matches = [row for row in rows if isinstance(row, dict) and row.get("site_id") == _SITE_ID
                   and _identity(row.get("advertiser_id", row.get("id"))) is not None]
        if len(matches) != 1:
            raise MercadoAdsReaderError("advertiser_not_found" if not matches else "ambiguous_advertiser")
        advertiser_id = _identity(matches[0].get("advertiser_id", matches[0].get("id")))
        assert advertiser_id is not None

        campaigns, campaigns_complete = self._pages(
            run,
            f"/advertising/{_SITE_ID}/advertisers/{advertiser_id}/product_ads/campaigns/search",
            {"date_from": start.isoformat(), "date_to": end.isoformat()},
        )
        entities: list[dict[str, Any]] = []
        daily: list[dict[str, Any]] = []
        daily_keys: set[tuple[str, str]] = set()
        campaign_map: dict[str, dict[str, Any]] = {}
        for row in campaigns:
            if run["calls"] >= self._max_calls or monotonic() >= run["deadline"]:
                campaigns_complete = False
                run["warnings"].append("campaign_daily_budget_reached")
                break
            campaign_id = _identity(row.get("id"))
            if campaign_id is None:
                run["warnings"].append("campaign_missing_id")
                campaigns_complete = False
                continue
            key = f"campaign:{campaign_id}"
            campaign_map[campaign_id] = row
            entities.append({
                "key": key, "level": "campaign", "id": campaign_id, "parent_key": None,
                "name": _text(row.get("name")), "status": _text(row.get("status")),
                "thumbnail": None, "currency_id": _text(row.get("currency_id")),
            })
            try:
                facts = self._get_json(
                    run, f"/advertising/{_SITE_ID}/product_ads/campaigns/{campaign_id}",
                    {"date_from": start.isoformat(), "date_to": end.isoformat(),
                     "metrics": _CAMPAIGN_METRICS, "aggregation_type": "DAILY"},
                )
            except MercadoAdsReaderError as exc:
                run["warnings"].append(f"campaign_daily_failed:{exc.code}")
                campaigns_complete = False
                continue
            if isinstance(facts, dict):
                facts = facts.get("results")
            if not isinstance(facts, list):
                run["warnings"].append("campaign_daily_invalid")
                campaigns_complete = False
                continue
            campaign_daily, daily_complete = self._daily_rows(
                facts, key, start, end, run["warnings"], shares=True
            )
            daily.extend(campaign_daily)
            daily_keys.update((row["entity_key"], row["date"]) for row in campaign_daily)
            campaigns_complete = campaigns_complete and daily_complete

        groups_complete = True
        groups, groups_complete = self._pages(
            run,
            f"/advertising/{_SITE_ID}/advertisers/{advertiser_id}/product_ads/ad_groups/search",
            {"date_from": start.isoformat(), "date_to": end.isoformat(), "metrics": _GROUP_METRICS},
        )
        grouped: dict[str, list[dict[str, Any]]] = {}
        unassigned_groups: list[dict[str, Any]] = []
        groups_by_id: dict[str, dict[str, Any]] = {}
        for row in groups:
            campaign_id = _identity(row.get("campaign_id"))
            group_id = _identity(row.get("id", row.get("ad_group_id")))
            if campaign_id is None or group_id is None:
                run["warnings"].append("group_identity_unusable")
                groups_complete = False
                continue
            if group_id in groups_by_id:
                run["warnings"].append("group_identity_duplicate")
                groups_complete = False
                continue
            groups_by_id[group_id] = row
            if campaign_id == "0":
                key = f"group:unassigned:{group_id}"
                parent = None
                unassigned_groups.append(row)
            else:
                key = f"group:{campaign_id}:{group_id}"
                parent = f"campaign:{campaign_id}"
                grouped.setdefault(campaign_id, []).append(row)
            entities.append({
                "key": key, "level": "group", "id": group_id, "parent_key": parent,
                "name": _text(row.get("title", row.get("name"))),
                "status": _text(row.get("status")), "thumbnail": None,
                "currency_id": _text(row.get("currency_id")),
            })

        # A group search row describes the current campaign assignment. Preserve
        # campaign shells from that relationship, while the dated metrics reads
        # below determine which campaign owned each group's fact on that date.
        for campaign_id in grouped:
            if campaign_id not in campaign_map:
                entities.append({
                    "key": f"campaign:{campaign_id}", "level": "campaign", "id": campaign_id,
                    "parent_key": None, "name": None, "status": None,
                    "thumbnail": None, "currency_id": None,
                })

        group_daily_candidates: dict[tuple[str, str], list[tuple[str, dict[str, Any]]]] = {}
        campaign_ids_to_query = sorted(set(campaign_map) | set(grouped))
        for campaign_id in campaign_ids_to_query:
            if run["calls"] >= self._max_calls or monotonic() >= run["deadline"]:
                groups_complete = False
                run["warnings"].append("group_daily_budget_reached")
                break
            # Query each day for every known campaign, including campaigns with
            # no current groups. Validate group IDs against the advertiser-wide
            # search result; the request campaign supplies the dated relationship.
            day = start
            while day <= end:
                try:
                    response = self._get_json(
                        run,
                        f"/advertising/{_SITE_ID}/product_ads/campaigns/{campaign_id}/ad_groups/metrics",
                        {"date_from": day.isoformat(), "date_to": day.isoformat(), "metrics": _GROUP_METRICS},
                    )
                except MercadoAdsReaderError as exc:
                    run["warnings"].append(f"group_daily_failed:{exc.code}")
                    groups_complete = False
                    if exc.code in {"call_limit_reached", "fetch_deadline_reached"}:
                        run["warnings"].append("group_daily_budget_reached")
                        break
                    day += timedelta(days=1)
                    continue
                if isinstance(response, dict):
                    result_rows = response.get("results")
                    response_date = response.get("date")
                elif isinstance(response, list):
                    daily_responses = [row for row in response if isinstance(row, dict)
                                       and row.get("date") == day.isoformat()]
                    response_date = day.isoformat() if len(daily_responses) == 1 else None
                    result_rows = daily_responses[0].get("results") if len(daily_responses) == 1 else None
                else:
                    response_date, result_rows = None, None
                if response_date not in (None, day.isoformat()) or not isinstance(result_rows, list):
                    run["warnings"].append("group_daily_invalid")
                    groups_complete = False
                    day += timedelta(days=1)
                    continue
                for fact in result_rows:
                    if not isinstance(fact, dict):
                        run["warnings"].append("malformed_group_daily_row")
                        groups_complete = False
                        continue
                    fact_campaign = _identity(fact.get("campaign_id"))
                    if fact_campaign is not None and fact_campaign != campaign_id:
                        run["warnings"].append("group_daily_campaign_mismatch")
                        groups_complete = False
                        continue
                    group_id = _identity(fact.get("ad_group_id", fact.get("id")))
                    if group_id is None or group_id not in groups_by_id:
                        run["warnings"].append("group_daily_identity_unmatched")
                        groups_complete = False
                        continue
                    group_daily_candidates.setdefault((group_id, day.isoformat()), []).append((campaign_id, fact))
                # Leave absent dates as gaps; never fabricate zero-valued facts.
                day += timedelta(days=1)

        accepted_group_days: set[tuple[str, str]] = set()
        accepted_campaigns_by_group: dict[str, set[str]] = {}
        ambiguous_group_ids: set[str] = set()
        split_group_ids: set[str] = set()
        group_metrics_by_campaign_day: dict[tuple[str, str, str], dict[str, Any]] = {}
        for (group_id, day_text), candidates in group_daily_candidates.items():
            campaign_candidates = [campaign_id for campaign_id, _ in candidates]
            if len(campaign_candidates) != len(set(campaign_candidates)):
                run["warnings"].append("group_daily_duplicate")
                groups_complete = False
                ambiguous_group_ids.add(group_id)
                continue
            group = groups_by_id[group_id]
            if len(candidates) > 1:
                total = group.get("metrics")
                if start != end or not isinstance(total, Mapping) or not _source_metric_sums_match(
                    total, [fact.get("metrics", fact) for _, fact in candidates]
                ):
                    run["warnings"].append("group_daily_split_total_mismatch")
                    groups_complete = False
                    ambiguous_group_ids.add(group_id)
                    continue
                split_group_ids.add(group_id)
            for campaign_id, fact in candidates:
                accepted_campaigns_by_group.setdefault(group_id, set()).add(campaign_id)
                key = f"group:{campaign_id}:{group_id}"
                if (key, day_text) in daily_keys:
                    run["warnings"].append("group_daily_duplicate")
                    groups_complete = False
                    continue
                if not any(entity.get("key") == key for entity in entities):
                    entities.append({
                        "key": key, "level": "group", "id": group_id,
                        "parent_key": f"campaign:{campaign_id}",
                        "name": _text(group.get("title", group.get("name"))),
                        "status": _text(group.get("status")), "thumbnail": None,
                        "currency_id": _text(group.get("currency_id")),
                    })
                if "metrics" in fact and not isinstance(fact.get("metrics"), dict):
                    run["warnings"].append("group_daily_metrics_invalid")
                    groups_complete = False
                metrics = fact.get("metrics") if isinstance(fact.get("metrics"), dict) else fact
                warning_count = len(run["warnings"])
                normalized = _metrics(metrics, shares=False, warnings=run["warnings"])
                daily.append({"entity_key": key, "date": day_text, "metrics": normalized})
                daily_keys.add((key, day_text))
                accepted_group_days.add((group_id, day_text))
                group_metrics_by_campaign_day[(group_id, campaign_id, day_text)] = normalized
                if len(run["warnings"]) > warning_count:
                    groups_complete = False

        # Item entity metadata is stored with each daily fact. Single-campaign
        # groups keep their historical stable key; verified same-day splits add
        # campaign identity so the item and its parent remain distinct.
        for group_id, campaign_ids in accepted_campaigns_by_group.items():
            for campaign_id, campaign_groups in grouped.items():
                campaign_groups[:] = [group for group in campaign_groups
                                      if _identity(group.get("id", group.get("ad_group_id"))) != group_id]
            unassigned_groups[:] = [group for group in unassigned_groups
                                    if _identity(group.get("id", group.get("ad_group_id"))) != group_id]
            if campaign_ids and group_id not in ambiguous_group_ids:
                if len(campaign_ids) > 1 and group_id not in split_group_ids:
                    ambiguous_group_ids.add(group_id)
                    continue
                for campaign_id in sorted(campaign_ids):
                    grouped.setdefault(campaign_id, []).append(groups_by_id[group_id])
            else:
                ambiguous_group_ids.add(group_id)

        if unassigned_groups:
            if start != end:
                run["warnings"].append("unassigned_group_range_not_daily")
                groups_complete = False
            else:
                for group in unassigned_groups:
                    group_id = _identity(group.get("id", group.get("ad_group_id")))
                    if group_id is None:
                        continue
                    if (group_id, start.isoformat()) in accepted_group_days:
                        continue
                    raw_metrics = group.get("metrics")
                    if not isinstance(raw_metrics, Mapping):
                        run["warnings"].append("unassigned_group_metrics_missing")
                        groups_complete = False
                        continue
                    warning_count = len(run["warnings"])
                    daily.append({"entity_key": f"group:unassigned:{group_id}",
                                  "date": start.isoformat(),
                                  "metrics": _metrics(raw_metrics, shares=False, warnings=run["warnings"])})
                    if len(run["warnings"]) > warning_count:
                        groups_complete = False

        items_complete = True
        item_count = 0
        seen_item_keys: set[str] = set()
        group_contexts: list[tuple[str | None, list[dict[str, Any]]]] = sorted(
            grouped.items(), key=lambda row: str(row[0]))
        group_contexts.extend((None, [group]) for group in unassigned_groups)
        if ambiguous_group_ids:
            items_complete = False
            run["warnings"].append("item_parent_history_ambiguous")
            for campaign_id, campaign_groups in group_contexts:
                campaign_groups[:] = [group for group in campaign_groups
                                      if _identity(group.get("id", group.get("ad_group_id"))) not in ambiguous_group_ids]
        for campaign_id, campaign_groups in group_contexts:
            for group in campaign_groups:
                if run["calls"] >= self._max_calls or monotonic() >= run["deadline"]:
                    items_complete = False
                    run["warnings"].append("item_daily_budget_reached")
                    break
                group_id = _identity(group.get("id", group.get("ad_group_id")))
                if group_id is None or item_count >= _MAX_ROWS:
                    items_complete = False
                    break
                group_key = (f"group:{campaign_id}:{group_id}" if campaign_id is not None
                             else f"group:unassigned:{group_id}")
                is_split_group = group_id in split_group_ids
                campaign_filter = ({"filters[campaign_id]": campaign_id}
                                   if is_split_group and campaign_id is not None else {})
                try:
                    members, complete = self._pages(
                        run,
                        f"/advertising/{_SITE_ID}/product_ads/ad_groups/{group_id}/ads",
                        {"date_from": start.isoformat(), "date_to": end.isoformat(),
                         "metrics": _GROUP_METRICS, **campaign_filter},
                    )
                except MercadoAdsReaderError as exc:
                    run["warnings"].append(f"item_list_failed:{exc.code}")
                    items_complete = False
                    continue
                items_complete = items_complete and complete
                member_ids: set[str] = set()
                for member in members:
                    member_group = _identity(member.get("ad_group_id"))
                    # A provided group identity must match. The requested group
                    # path binds rows that omit it; campaign_id is mutable.
                    if ((campaign_id is None and member_group != group_id)
                            or (member_group is not None and member_group != group_id)):
                        run["warnings"].append("item_group_identity_mismatch")
                        items_complete = False
                        continue
                    item_id = _identity(member.get("item_id"))
                    if item_id is None or not _ITEM.fullmatch(item_id):
                        run["warnings"].append("invalid_item_id")
                        items_complete = False
                        continue
                    member_ids.add(item_id)
                    key = (f"item:{campaign_id}:{group_id}:{item_id}" if is_split_group
                           else f"item:{group_id}:{item_id}")
                    if key in seen_item_keys:
                        run["warnings"].append("duplicate_item_entity")
                        items_complete = False
                        continue
                    seen_item_keys.add(key)
                    if _identity(member.get("family_id")):
                        run.setdefault("families", {})[item_id] = _identity(member["family_id"])
                    thumbnail = _image(member.get("thumbnail"))
                    if thumbnail is None:
                        thumbnail = self._thumbnail(run, item_id)
                    entities.append({
                        "key": key, "level": "item", "id": item_id,
                        "parent_key": group_key,
                        "name": _text(member.get("title")), "status": _text(member.get("status")),
                        "thumbnail": thumbnail, "currency_id": _text(member.get("currency_id")),
                    })
                    item_count += 1
                    if item_count >= _MAX_ROWS:
                        items_complete = False
                        run["warnings"].append("item_limit_reached")
                        break

                day = start
                while day <= end and item_count < _MAX_ROWS:
                    # The current documented Ad Group ads route accepts a date
                    # interval. A one-day interval preserves a daily fact without
                    # relying on a deprecated endpoint or an undocumented mode.
                    if day == start and start == end:
                        day_members, day_complete = members, complete
                    else:
                        try:
                            day_members, day_complete = self._pages(
                                run,
                                f"/advertising/{_SITE_ID}/product_ads/ad_groups/{group_id}/ads",
                                {"date_from": day.isoformat(), "date_to": day.isoformat(),
                                 "metrics": _GROUP_METRICS, **campaign_filter},
                            )
                        except MercadoAdsReaderError as exc:
                            run["warnings"].append(f"item_daily_failed:{exc.code}")
                            items_complete = False
                            if exc.code in {"call_limit_reached", "fetch_deadline_reached"}:
                                run["warnings"].append("item_daily_budget_reached")
                                break
                            day += timedelta(days=1)
                            continue
                    items_complete = items_complete and day_complete
                    for fact in day_members:
                        fact_group = _identity(fact.get("ad_group_id"))
                        if ((campaign_id is None and fact_group != group_id)
                                or (fact_group is not None and fact_group != group_id)):
                            run["warnings"].append("daily_item_group_mismatch")
                            items_complete = False
                            continue
                        item_id = _identity(fact.get("item_id"))
                        if item_id is None or not _ITEM.fullmatch(item_id):
                            run["warnings"].append("invalid_daily_item_id")
                            items_complete = False
                            continue
                        if item_id not in member_ids:
                            run["warnings"].append("daily_item_outside_group_membership")
                            items_complete = False
                            continue
                        item_key = (f"item:{campaign_id}:{group_id}:{item_id}" if is_split_group
                                    else f"item:{group_id}:{item_id}")
                        daily_key = (item_key, day.isoformat())
                        if daily_key in daily_keys:
                            run["warnings"].append("item_daily_duplicate")
                            items_complete = False
                            continue
                        if "metrics" in fact and not isinstance(fact.get("metrics"), dict):
                            run["warnings"].append("item_daily_metrics_invalid")
                            items_complete = False
                        fact_metrics = fact.get("metrics") if isinstance(fact.get("metrics"), dict) else fact
                        warning_count = len(run["warnings"])
                        normalized = _metrics(fact_metrics, shares=False, warnings=run["warnings"])
                        for field, source in (("direct","direct_items_quantity"), ("indirect","indirect_items_quantity"), ("organic","organic_items_quantity")):
                            if source in fact_metrics:
                                normalized[field] = _number(fact_metrics[source], integer=True)
                        family = _identity(fact.get("family_id")) or run.get("families", {}).get(_identity(fact.get("item_id") or fact.get("id")))
                        if family:
                            normalized["family_id"] = family
                        if is_split_group and group_metrics_by_campaign_day.get(
                            (group_id, str(campaign_id), day.isoformat())
                        ) is None:
                            run["warnings"].append("item_campaign_group_slice_missing")
                            items_complete = False
                            continue
                        daily.append({"entity_key": item_key, "date": day.isoformat(), "metrics": normalized})
                        daily_keys.add(daily_key)
                        if len(run["warnings"]) > warning_count:
                            items_complete = False
                    day += timedelta(days=1)
                if is_split_group:
                    for offset in range((end - start).days + 1):
                        day_text = (start + timedelta(days=offset)).isoformat()
                        expected = group_metrics_by_campaign_day.get((group_id, str(campaign_id), day_text))
                        if expected is None:
                            continue
                        prefix = f"item:{campaign_id}:{group_id}:"
                        actual = [row["metrics"] for row in daily
                                  if row["entity_key"].startswith(prefix) and row["date"] == day_text]
                        if not _normalized_metric_sums_match(expected, actual):
                            run["warnings"].append("item_campaign_metrics_mismatch")
                            items_complete = False

        # Conservatively gate replacement on the additive hierarchy agreeing
        # for each date. These equalities are local coverage checks, not claims
        # about a platform guarantee. Missing values remain unknown.
        daily_by_key = {(row["entity_key"], row["date"]): row["metrics"] for row in daily}
        entities_by_key = {row["key"]: row for row in entities}
        for (campaign_id, day_text), expected in [
            ((key.removeprefix("campaign:"), day_text), metrics)
            for (key, day_text), metrics in daily_by_key.items() if key.startswith("campaign:")
        ]:
            campaign_key = f"campaign:{campaign_id}"
            children = [entity["key"] for entity in entities
                        if entity.get("level") == "group" and entity.get("parent_key") == campaign_key]
            parts = [daily_by_key[(key, day_text)] for key in children
                     if (key, day_text) in daily_by_key]
            if not _normalized_metric_sums_match(expected, parts):
                run["warnings"].append("campaign_group_metrics_mismatch")
                campaigns_complete = False

        eligible = campaigns_complete and groups_complete and items_complete and start == end
        matched = set()
        for (group_key, day_text), expected in list(daily_by_key.items()):
            if not group_key.startswith("group:"):
                continue
            if group_key.startswith("group:unassigned:"):
                continue
            entity = entities_by_key.get(group_key)
            if entity is None:
                continue
            item_keys = [child["key"] for child in entities
                         if child.get("level") == "item" and child.get("parent_key") == group_key]
            parts = [daily_by_key[(key, day_text)] for key in item_keys
                     if (key, day_text) in daily_by_key]
            if not _normalized_metric_sums_match(expected, parts):
                run["warnings"].append("group_item_metrics_mismatch")
                groups_complete = False
            else:
                matched.update(k for k in item_keys if (k, day_text) in daily_by_key)

        # Never infer the missing group's contribution for an item spanning groups.
        items = [e for e in entities if e["level"] == "item"]
        excluded = {e["id"] for e in items if e["key"] not in matched}
        verified = [e["key"] for e in items if e["id"] not in excluded] if eligible and not groups_complete else []
        if not campaigns_complete:
            run["warnings"].append("campaign_coverage_incomplete")
        if not groups_complete:
            run["warnings"].append("group_coverage_incomplete")
        complete = campaigns_complete and groups_complete and items_complete
        currencies = {entity["currency_id"] for entity in entities
                      if entity["level"] == "campaign" and entity["currency_id"]}
        return {"metadata": {
                    "advertiser_id": advertiser_id,
                    "site_id": _SITE_ID,
                    "ad_product": _AD_PRODUCT,
                    "time_zone": _TIME_ZONE,
                    "currency_id": next(iter(currencies)) if len(currencies) == 1 else None,
                },
                **({"verified_item_keys": verified} if verified else {}),
                "entities": entities, "daily": daily, "complete": complete,
                "warnings": _warnings(run["warnings"])}

    def product_history(self, account, item, until, span):
        """Read one bound MLC item. No campaign discovery or advertising prerequisite."""
        self._validate_account(account)
        if not re.fullmatch(r"MLC[0-9]+", item) or not 1 <= span <= 90:
            raise MercadoAdsReaderError("invalid_item_window")
        try:
            token = self._token_provider.token_for(account.credential_ref)
        except Exception:
            raise MercadoAdsReaderError("credential_unavailable") from None
        if not isinstance(token, str) or not token or any(c.isspace() for c in token):
            raise MercadoAdsReaderError("credential_unavailable")
        run = dict(token=token, deadline=monotonic()+min(24,self._max_fetch_seconds), calls=0)
        info = self._get_json(run, f"/items/{item}")
        if not isinstance(info, dict) or info.get("id") != item or info.get("site_id") != "MLC":
            raise MercadoAdsReaderError("item_identity_invalid")
        result = dict(days=[], family=None, started=None, price=None, stock=None)
        try:
            stamp = datetime.fromisoformat(info.get("start_time") or info.get("date_created"))
            if stamp.tzinfo:
                result["started"] = stamp.astimezone(ZoneInfo("America/Santiago")).date().isoformat()
        except (TypeError,ValueError):
            pass
        if info.get("currency_id") == "CLP":
            result["price"] = _number(info.get("price"), integer=True)
        result["stock"] = _number(info.get("available_quantity"), integer=True)
        try:
            body = self._get_json(run, f"/items/{item}/visits/time_window",
                                  {"last":span,"unit":"day","ending":until.isoformat()})
            result["days"] = self._visit_days(body,item,until,span)
            if not result["days"]:
                result["invalid_window"] = True
            uid = _identity(info.get("user_product_id"))
            if uid and re.fullmatch(r"MLCU[0-9]+",uid):
                up = self._get_json(run, "/user-products/"+uid)
                if (isinstance(up,dict) and up.get("id")==uid and info.get("seller_id") is not None
                        and str(up.get("user_id"))==str(info["seller_id"])):
                    result["family"] = _identity(up.get("family_id"))
        except MercadoAdsReaderError as exc:
            result["http_status"] = exc.http_status
            result["throttle"] = getattr(exc,"http_status",None) in (401,403,429)
        return result

    @staticmethod
    def _visit_days(body, item, until, span):
        if not isinstance(body,dict) or body.get("item_id") != item or body.get("unit") != "day":
            return []
        try:
            start, end = (datetime.fromisoformat(body[k]) for k in ("date_from","date_to"))
            rows = body["results"]
            if (not isinstance(rows, list) or not 1 <= span <= 90 or len(rows) > span
                    or start.date() != until - timedelta(days=span) or end.date() != until
                    or not start.tzinfo or not end.tzinfo or start.time() != datetime.min.time()
                    or end.time() != datetime.min.time() or type(body["total_visits"]) is not int):
                return []
            if "last" in body and (type(body["last"]) is not int or body["last"] != span):
                return []
            points = sorted((datetime.fromisoformat(r["date"]), r["total"]) for r in rows)
            if any(not at.tzinfo or at.time() != datetime.min.time() or not start.date() <= at.date() < until
                   or type(n) is not int or n < 0 for at, n in points):
                return []
            counts = {at.date(): n for at, n in points}
            if len(counts) != len(points) or sum(counts.values()) != body["total_visits"]:
                return []
            # MLC labels calendar days at 00:00Z even for a -04:00 reporting window.
            # It omits zero days. Require a confirmed span and exact conservation
            # of all visits before filling holes, never shift a label to yesterday.
            if len(points) < span or points[0][0] != start:
                if ("last" not in body or start.utcoffset() != end.utcoffset()
                        or len({at.utcoffset() for at, _ in points}) > 1
                        or any(at.utcoffset() not in (timedelta(0), start.utcoffset()) for at, _ in points)):
                    return []
                edges = [start + timedelta(days=i) for i in range(span)]
                points = [(at, counts.get(at.date(), 0)) for at in edges]
            days = []
            for (at,n), (stop,_) in zip(points,points[1:]+[(end,0)]):
                if (not at.tzinfo or not stop.tzinfo or at.time()!=datetime.min.time()
                        or stop.time()!=datetime.min.time() or type(n) is not int or n<0
                        or stop.date()!=at.date()+timedelta(days=1)
                        or not 23*3600 <= (stop-at).total_seconds() <= 25*3600):
                    return []
                days.append((at.date().isoformat(),n,at.isoformat(),stop.isoformat()))
            return days
        except (TypeError,ValueError,KeyError,OverflowError):
            return []

    def _validate_account(self, account: object) -> None:
        if getattr(getattr(account, "channel", None), "value", getattr(account, "channel", None)) != "mercado_libre":
            raise MercadoAdsReaderError("unsupported_channel")
        status = getattr(getattr(account, "status", None), "value", getattr(account, "status", None))
        if status is not None and status != "enabled":
            raise MercadoAdsReaderError("account_disabled")
        profile = getattr(account, "config_profile", None) or {}
        if not isinstance(profile, Mapping) or profile.get("site_id", _SITE_ID) != _SITE_ID:
            raise MercadoAdsReaderError("unsupported_site")
        if not isinstance(getattr(account, "credential_ref", None), str) or not account.credential_ref:
            raise MercadoAdsReaderError("credential_unavailable")

    def _validate_window(self, start_text: str, end_text: str) -> tuple[date, date]:
        try:
            start, end = date.fromisoformat(start_text), date.fromisoformat(end_text)
        except (TypeError, ValueError):
            raise MercadoAdsReaderError("invalid_date_window") from None
        if start.isoformat() != start_text or end.isoformat() != end_text or end < start:
            raise MercadoAdsReaderError("invalid_date_window")
        today = self._today_provider()
        if not isinstance(today, date) or isinstance(today, datetime):
            raise TypeError("today_provider must return date")
        if end > today or start < today - timedelta(days=_MAX_DAYS - 1):
            raise MercadoAdsReaderError("date_window_out_of_range")
        if (end - start).days + 1 > _MAX_DAYS:
            raise MercadoAdsReaderError("date_window_too_wide")
        return start, end

    def _get_json(self, run: dict[str, Any], path: str, params: Mapping[str, Any] | None = None,
                  *, api_version: str = "2") -> Any:
        if not path.startswith("/advertising/") and not path.startswith("/items/") and not re.fullmatch(r"/user-products/MLCU[0-9]+",path):
            raise MercadoAdsReaderError("unsupported_resource")
        remaining = run["deadline"] - monotonic()
        if remaining <= 0:
            raise MercadoAdsReaderError("fetch_deadline_reached")
        if run["calls"] >= self._max_calls:
            raise MercadoAdsReaderError("call_limit_reached")
        run["calls"] += 1
        query = urlencode(list((params or {}).items()))
        url = f"{_API_ROOT}{path}" + (f"?{query}" if query else "")
        try:
            response = self._transport.request(
                "GET", url,
                headers={"Authorization": f"Bearer {run['token']}", "Api-Version": api_version,
                         "Accept": "application/json"},
                body_bytes=None,
                timeout_seconds=min(10, remaining),
            )
        except Exception as exc:
            status = getattr(exc, "status", None)
            raise MercadoAdsReaderError("upstream_http_error" if isinstance(status, int) else "upstream_unavailable",
                                        http_status=status if isinstance(status, int) else None) from None
        status, body = getattr(response, "status", None), getattr(response, "body_bytes", None)
        if not isinstance(status, int) or not 200 <= status < 300:
            raise MercadoAdsReaderError("upstream_http_error", http_status=status if isinstance(status, int) else None)
        if not isinstance(body, bytes) or len(body) > _MAX_BYTES:
            raise MercadoAdsReaderError("invalid_upstream_response")
        try:
            return json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise MercadoAdsReaderError("invalid_upstream_response") from None

    def _pages(self, run: dict[str, Any], path: str, params: Mapping[str, Any]) -> tuple[list[dict[str, Any]], bool]:
        collected: list[dict[str, Any]] = []
        offset = 0
        total: int | None = None
        for _ in range(_MAX_PAGES):
            if len(collected) >= _MAX_ROWS:
                run["warnings"].append("row_limit_reached")
                return collected, False
            try:
                body = self._get_json(run, path, {**params, "limit": _PAGE_SIZE, "offset": offset})
            except MercadoAdsReaderError as exc:
                run["warnings"].append(f"page_failed:{exc.code}")
                return collected, False
            paging = body.get("paging") if isinstance(body, dict) else None
            rows = body.get("results") if isinstance(body, dict) else None
            if not isinstance(paging, dict) or not isinstance(rows, list):
                run["warnings"].append("pagination_metadata_invalid")
                return collected, False
            po, pl, pt = paging.get("offset"), paging.get("limit"), paging.get("total")
            if any(type(v) is not int for v in (po, pl, pt)) or po != offset or not 0 < pl <= _PAGE_SIZE or pt < 0 or len(rows) > pl:
                run["warnings"].append("pagination_metadata_invalid")
                return collected, False
            if total is not None and total != pt:
                run["warnings"].append("pagination_total_changed")
                return collected, False
            total = pt
            for row in rows:
                if isinstance(row, dict):
                    if len(collected) >= _MAX_ROWS:
                        run["warnings"].append("row_limit_reached")
                        return collected, False
                    collected.append(row)
                else:
                    run["warnings"].append("malformed_paged_row")
            offset += len(rows)
            if offset == total:
                return collected, len(collected) == total
            if not rows or offset > total:
                run["warnings"].append("pagination_incomplete")
                return collected, False
        run["warnings"].append("page_limit_reached")
        return collected, False

    def _thumbnail(self, run: dict[str, Any], item_id: str) -> str | None:
        cache_key = (run["thumbnail_cache_key"], item_id)
        if cache_key in self._thumbnail_cache:
            return self._thumbnail_cache[cache_key]
        if run["thumbnails"] >= _MAX_THUMBNAILS:
            run["warnings"].append("thumbnail_limit_reached")
            return None
        if len(self._thumbnail_cache) >= _MAX_CACHED_THUMBNAILS:
            run["warnings"].append("thumbnail_cache_limit_reached")
            return None
        run["thumbnails"] += 1
        try:
            body = self._get_json(run, f"/items/{item_id}")
        except MercadoAdsReaderError:
            run["warnings"].append("thumbnail_unavailable")
            self._thumbnail_cache[cache_key] = None
            return None
        if not isinstance(body, dict) or _identity(body.get("id")) != item_id:
            run["warnings"].append("thumbnail_identity_invalid")
            self._thumbnail_cache[cache_key] = None
            return None
        if _identity(body.get("family_id")):
            run.setdefault("families", {})[item_id] = _identity(body["family_id"])
        thumbnail = _image(body.get("secure_thumbnail")) or _image(body.get("thumbnail"))
        self._thumbnail_cache[cache_key] = thumbnail
        return thumbnail

    @staticmethod
    def _daily_rows(rows: list[Any], key: str, start: date, end: date,
                    warnings: list[str], *, shares: bool) -> tuple[list[dict[str, Any]], bool]:
        daily: list[dict[str, Any]] = []
        seen: set[str] = set()
        complete = True
        for row in rows:
            if not isinstance(row, dict):
                warnings.append("malformed_daily_row")
                complete = False
                continue
            date_text = row.get("date")
            try:
                day = date.fromisoformat(date_text) if isinstance(date_text, str) else None
            except ValueError:
                day = None
            if day is None or day.isoformat() != date_text or not start <= day <= end:
                warnings.append("daily_date_invalid")
                complete = False
                continue
            if date_text in seen:
                warnings.append("daily_date_duplicate")
                complete = False
                continue
            seen.add(date_text)
            warning_count = len(warnings)
            daily.append({"entity_key": key, "date": date_text,
                          "metrics": _metrics(row, shares=shares, warnings=warnings)})
            if len(warnings) > warning_count:
                complete = False
        return daily, complete


def _metrics(raw: Mapping[str, Any], *, shares: bool, warnings: list[str]) -> dict[str, Any]:
    values = {
        "impressions": _number(raw.get("prints"), integer=True),
        "clicks": _number(raw.get("clicks"), integer=True),
        # Mercado Libre documents units_quantity and rates, but no explicit
        # conversion-count metric in these current endpoint contracts.
        "conversions": None,
        "units": _number(raw.get("units_quantity"), integer=True),
        "revenue": _number(raw.get("total_amount")),
        "spend": _number(raw.get("cost")),
        "ctr": _percent(raw.get("ctr")),
        # CVR is a source-provided rate and may exceed 100; CTR and impression
        # share remain bounded percentages and are handled by _percent.
        "cvr": _nonnegative(raw.get("cvr")),
        "roas": _number(raw.get("roas")),
        "share": _percent(raw.get("impression_share")) if shares else None,
        "topShare": _percent(raw.get("top_impression_share")) if shares else None,
    }
    if any(raw.get(field) is not None and values[name] is None for field, name in (
        ("prints", "impressions"), ("clicks", "clicks"), ("units_quantity", "units"),
        ("total_amount", "revenue"), ("cost", "spend"), ("ctr", "ctr"),
        ("cvr", "cvr"), ("roas", "roas"),
    )):
        warnings.append("invalid_metric_value")
    return values


_ADDITIVE_SOURCE_METRICS = (
    ("prints", "impressions"), ("clicks", "clicks"),
    ("units_quantity", "units"), ("total_amount", "revenue"),
    ("cost", "spend"),
)


def _decimal(value: Any) -> Decimal | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() else None


def _source_metric_sums_match(total: Mapping[str, Any], parts: list[Any]) -> bool:
    """Require every advertised additive total to match the campaign slices."""
    for source_name, _ in _ADDITIVE_SOURCE_METRICS:
        expected = _decimal(total.get(source_name))
        if expected is None:
            return False
        values = [_decimal(part.get(source_name)) if isinstance(part, Mapping) else None
                  for part in parts]
        if any(value is None for value in values):
            return False
        if sum((value for value in values if value is not None), Decimal(0)) != expected:
            return False
    return True


def _normalized_metric_sums_match(expected: Mapping[str, Any], parts: list[Mapping[str, Any]]) -> bool:
    """Compare item sums with a group slice without adding ratios or shares."""
    for _, metric in _ADDITIVE_SOURCE_METRICS:
        total = _decimal(expected.get(metric))
        if total is None:
            return False
        values = [_decimal(part.get(metric)) for part in parts]
        if any(value is None for value in values):
            return False
        if sum((value for value in values if value is not None), Decimal(0)) != total:
            return False
    return True


def _number(value: Any, *, integer: bool = False) -> int | float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    if integer and (value < 0 or int(value) != value):
        return None
    return int(value) if integer else float(value)


def _percent(value: Any) -> float | None:
    result = _number(value)
    return result if result is not None and 0 <= result <= 100 else None


def _nonnegative(value: Any) -> float | None:
    result = _number(value)
    return result if result is not None and result >= 0 else None


def _identity(value: Any) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    result = str(value)
    return result if _ID.fullmatch(result) else None


def _text(value: Any) -> str | None:
    return value.strip()[:500] if isinstance(value, str) and value.strip() else None


def _image(value: Any) -> str | None:
    if not isinstance(value, str) or len(value) > 2048:
        return None
    try:
        parts = urlsplit(value)
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError:
        return None
    if parts.scheme != "https" or parts.username or parts.password or port is not None:
        return None
    return value if host == "mlstatic.com" or host.endswith(".mlstatic.com") else None


def _warnings(values: list[str]) -> list[str]:
    # Keep diagnostics stable, unique, and independent of upstream text.
    return list(dict.fromkeys(values))[:100]
