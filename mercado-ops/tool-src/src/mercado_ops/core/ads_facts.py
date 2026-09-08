"""Pure schema v2 fact mapping for Product Ads collection (no I/O).

Scope
-----
This module maps raw Product Ads API payload rows into objective, traceable
observations for the schema v2 fact collector:

* advertiser / campaign / ad_group / ad **state** observations (current
  configuration/status values returned by a request), and
* campaign / ad_group / ad **daily metric** observations (one observation per
  entity and ``metric_date``).

It performs only structural mapping and basic collection-integrity checks:

* API values are copied verbatim.  They are never re-scaled, recomputed,
  formatted or defaulted.
* Campaign share/benchmark fields (``impression_share``,
  ``top_impression_share``, ``lost_impression_share_by_budget``,
  ``lost_impression_share_by_ad_rank``, ``acos_benchmark``) keep their API
  raw value under a ``_api_raw`` suffix.  The mapper does not know whether
  the API returns ``0.42`` or ``42``, so it never converts them to a
  percentage or re-derives a ratio.
* Empty payloads produce no observations and no synthetic zero rows.  An
  empty API result is only meaningful as a request audit fact, which is out
  of scope for this mapper.
* Missing identity/date, duplicate observation identities, reserved-field
  conflicts and incomplete pagination produce *stable* collection-integrity
  errors (``error_type`` values are a stable contract).  The mapper never
  interprets them as business signals.

Explicitly out of scope: periodic aggregation, migration inference,
experiment/treatment grouping, baseline comparison, 3d/7d/14d/lifetime/
rolling windows and change-event analysis.  The mapper never emits
collector-computed fields with those semantics, and a raw row field whose
name matches a forbidden analytical token fails the row with a stable
``unexpected_analytical_field`` error instead of being passed through.
Forbidden analytical semantics are matched as contiguous underscore-separated
phrases plus a restricted numeric day-window rule: the standalone words
``baseline``/``lifetime``/``rolling``/``treatment``, the combined phrases
``change_event`` and ``transition_timeline``, and any ``<digits>d`` part
(3d/7d/14d/...) are rejected.  Standalone ``event``/``change``/``window``/
``transition``/``timeline`` (e.g. ``salesforce_event_id``,
``attribution_window``) are ordinary API-verbatim objective fields and pass
through.

I/O discipline
--------------
The module performs no filesystem, network, environment, clock or random
access.  Every time value and every piece of request metadata is supplied by
the caller through :class:`ObservationContext`; the mapper never reads the
machine.

Input contract
--------------
Each public ``map_*_observations(rows, context)`` function takes:

``rows``
    A sequence of raw API payload rows (JSON objects) for exactly one
    request.  Empty/``None`` rows mean "the request returned nothing" and map
    to an empty result.  Rows keep their original values; unknown and
    optional fields are never dropped (they are copied verbatim).
``context``
    One :class:`ObservationContext` describing that request.

Identity keys per observation kind (canonical name; the mapper also accepts
the raw API key ``id`` as an alias where the endpoint is documented to
identify entities with ``id``):

===============  =============================  =========================
kind             canonical identity key         date requirement
===============  =============================  =========================
advertiser       ``advertiser_id``              no (state)
campaign state   ``campaign_id``                no (state)
ad_group state   ``ad_group_id``                no (state)
ad state         ``item_id``                    no (state)
campaign daily   ``campaign_id`` (request ctx)  yes
ad_group daily   ``ad_group_id`` (row)          yes
ad daily         ``item_id`` (row)              yes
===============  =============================  =========================

The two ad-level kinds are keyed by ``item_id``: official Ad Group Ads
responses identify each promoted item with ``item_id`` and provide no
reliable ``ad_id``, so the mapper uses ``item_id`` as the sole authoritative
identity and never fabricates an ``ad_id``.  For the other kinds, when both
the canonical key and the alias are present with different values the row
fails with ``ambiguous_identity``.  When a required identity key is absent
the row fails with ``missing_identity``.

Daily metric rows are dated by the row's own ``date`` field when present
(the response ``date`` is the authoritative attribution), otherwise by
``context.metric_date`` (single-day requests).  When neither exists the row
fails with ``missing_metric_date``.

Observation-context metadata is written on every observation: ``site_id``,
``site_timezone``, ``observed_at_utc``, ``observed_at_site_timezone`` and
``request_id``.  Advertiser/campaign/ad_group provenance is added when the
request context or the row provides it (context first: e.g. historical Ad
Group metrics are attributed to the campaign that issued the metrics request,
never to current membership; an ad group may have migrated since, and that
difference is not treated as an error).  When a raw row field name collides
with observation-context metadata and the values differ, the row fails with
``reserved_field_conflict``.

Stable error types
------------------
``malformed_row``, ``missing_identity``, ``ambiguous_identity``,
``missing_metric_date``, ``duplicate_observation_identity``,
``unexpected_analytical_field``, ``reserved_field_conflict``,
``incomplete_pagination``.

Every error entry carries ``error_type``, ``kind``, ``request_id`` and a
stable human ``message``; identity-bearing errors also carry an ``identity``
map.  Mapped observations remain available even when errors are reported
(except for the row that caused the error).  When
``context.pagination_complete`` is false an ``incomplete_pagination`` error
is reported once for the whole request while the already-collected rows are
still mapped, leaving the decision whether to downgrade the overall status
to the orchestrator.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any, Mapping, Optional, Sequence, Tuple

# ---------------------------------------------------------------------------
# Public constants (contract)
# ---------------------------------------------------------------------------

# Campaign share/benchmark fields returned by the API.  They keep their raw
# API value and are emitted with an `_api_raw` suffix at any nesting depth.
CAMPAIGN_SHARE_BENCHMARK_API_RAW_FIELDS: frozenset = frozenset(
    (
        "impression_share",
        "top_impression_share",
        "lost_impression_share_by_budget",
        "lost_impression_share_by_ad_rank",
        "acos_benchmark",
    )
)

# Collector-analytical semantics the schema v2 contract forbids the collector
# from emitting.  A literal token is matched as a contiguous sequence of its
# underscore-separated parts, so combined phrases like ``change_event`` and
# ``transition_timeline`` are only rejected when their words appear adjacent.
#
# ``event``/``change``/``window``/``transition``/``timeline`` alone are *not*
# forbidden: the campaign objective surface legitimately carries API-verbatim
# fields such as ``salesforce_event_id`` and ``attribution_window``.  Numeric
# day-window tokens (``3d``/``5d``/``7d``/``14d``/``30d``/...) are not listed
# here; they are recognised by the restricted ``<digits>d`` part rule in
# ``_analytical_violation``.
FORBIDDEN_ANALYTICAL_TOKENS: frozenset = frozenset(
    (
        "baseline",
        "lifetime",
        "rolling",
        "treatment",
        "change_event",
        "transition_timeline",
    )
)

# Stable collection-integrity error types.
ERROR_MALFORMED_ROW = "malformed_row"
ERROR_MISSING_IDENTITY = "missing_identity"
ERROR_AMBIGUOUS_IDENTITY = "ambiguous_identity"
ERROR_MISSING_METRIC_DATE = "missing_metric_date"
ERROR_DUPLICATE_OBSERVATION = "duplicate_observation_identity"
ERROR_UNEXPECTED_ANALYTICAL_FIELD = "unexpected_analytical_field"
ERROR_RESERVED_FIELD_CONFLICT = "reserved_field_conflict"
ERROR_INCOMPLETE_PAGINATION = "incomplete_pagination"

# Observation kinds emitted by this mapper.
KIND_ADVERTISER_STATE = "advertiser_state_observation"
KIND_CAMPAIGN_STATE = "campaign_state_observation"
KIND_AD_GROUP_STATE = "ad_group_state_observation"
KIND_AD_STATE = "ad_state_observation"
KIND_CAMPAIGN_DAILY_METRIC = "campaign_daily_metric_observation"
KIND_AD_GROUP_DAILY_METRIC = "ad_group_daily_metric_observation"
KIND_AD_DAILY_METRIC = "ad_daily_metric_observation"

# Observation-context metadata keys written on every observation.
OBSERVATION_CONTEXT_KEYS: Tuple[str, ...] = (
    "site_id",
    "site_timezone",
    "observed_at_utc",
    "observed_at_site_timezone",
    "request_id",
)

_ROW_IDENTITY_ALIAS = "id"


@dataclass(frozen=True)
class ObservationContext:
    """Immutable per-request metadata attached to every observation.

    All time values are supplied by the caller (the orchestrator resolves the
    site timezone and renders both clock representations); the mapper never
    reads the clock.  ``metric_date`` is the fallback date used to attribute
    daily metric rows that carry no ``date`` of their own (single-day
    requests).  ``pagination_complete`` marks whether every page of the
    request was collected.
    """

    request_id: str
    observed_at_utc: str
    observed_at_site_timezone: str
    site_id: str
    site_timezone: str
    api_version: str = "2"
    product_id: str = "PADS"
    operation: str = ""
    advertiser_id: Any = None
    campaign_id: Any = None
    ad_group_id: Any = None
    metric_date: Optional[str] = None
    pagination_complete: bool = True

    def __post_init__(self) -> None:
        for key in ("request_id", "observed_at_utc", "observed_at_site_timezone", "site_id", "site_timezone"):
            value = getattr(self, key)
            if not isinstance(value, str) or not value:
                raise ValueError(f"ObservationContext.{key} must be a non-empty string, got {value!r}")
        if self.metric_date is not None and (not isinstance(self.metric_date, str) or not self.metric_date):
            raise ValueError(f"ObservationContext.metric_date must be None or a non-empty string, got {self.metric_date!r}")
        if not isinstance(self.pagination_complete, bool):
            raise ValueError("ObservationContext.pagination_complete must be a bool")


@dataclass(frozen=True)
class MappingResult:
    """Pure output of one mapping call: observations plus integrity errors."""

    observations: Tuple[dict[str, Any], ...] = ()
    errors: Tuple[dict[str, Any], ...] = ()


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _is_present(value: Any) -> bool:
    return value is not None and value != ""


def _scalar(value: Any) -> str:
    """JSON-safe short rendering of a value for error/canonical strings."""
    if isinstance(value, (dict, list, tuple)):
        return f"<{type(value).__name__}>"
    return str(value)


def _parts_contain(parts: Sequence[str], needle: Sequence[str]) -> bool:
    """True when ``needle`` appears as a contiguous run inside ``parts``.

    Enables combined analytical phrases (e.g. ``change_event`` must appear as
    the two adjacent parts ``change``, ``event``) while single-word tokens
    behave exactly as a simple membership test.
    """
    needle_len = len(needle)
    for i in range(len(parts) - needle_len + 1):
        if parts[i : i + needle_len] == needle:
            return True
    return False


def _is_day_window_part(part: str) -> bool:
    """Restricted ``<digits>d`` day-window token (3d/5d/7d/14d/30d/...)."""
    if len(part) < 2 or part[-1] != "d":
        return False
    return part[:-1].isascii() and part[:-1].isdigit()


def _analytical_violation(key: str) -> Optional[str]:
    """Return the forbidden analytical token present in ``key``, if any.

    A literal token is matched against the underscore-separated parts of
    ``key`` as a contiguous run, so combined phrases like ``change_event`` or
    ``transition_timeline`` only match when their words appear adjacent
    (rejecting ``change_event_count``) while a single ``event`` or ``window``
    (e.g. ``salesforce_event_id``, ``attribution_window``) passes through.  A
    numeric day-window part (``<digits>d``) is also a violation.
    """
    if not isinstance(key, str):
        return None
    parts = key.lower().split("_")
    for token in FORBIDDEN_ANALYTICAL_TOKENS:
        if _parts_contain(parts, token.lower().split("_")):
            return token
    for part in parts:
        if _is_day_window_part(part):
            return part
    return None


def _rename_share_field(key: str) -> str:
    """Suffix campaign share/benchmark keys with ``_api_raw`` (raw value kept)."""
    if key in CAMPAIGN_SHARE_BENCHMARK_API_RAW_FIELDS and not key.endswith("_api_raw"):
        return f"{key}_api_raw"
    return key


def _clean_value(value: Any) -> Any:
    """Copy a raw API value verbatim, renaming share/benchmark keys and
    rejecting forbidden analytical keys at any nesting depth."""
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                continue  # JSON keys are strings; ignore non-contract input
            violation = _analytical_violation(key)
            if violation is not None:
                raise _RowSkip(ERROR_UNEXPECTED_ANALYTICAL_FIELD, field=key, token=violation)
            out[_rename_share_field(key)] = _clean_value(item)
        return out
    if isinstance(value, list):
        return [_clean_value(item) for item in value]
    return copy.deepcopy(value)


class _RowSkip(Exception):
    """Internal per-row failure converted into a stable error entry."""

    def __init__(self, error_type: str, field: Optional[str] = None, token: Optional[str] = None, message: Optional[str] = None) -> None:
        super().__init__(error_type)
        self.error_type = error_type
        self.field = field
        self.token = token
        self.message = message


def _row_identity(row: Mapping[str, Any], candidates: Sequence[str]):
    """Resolve one identity value from ``row``.

    Returns ``(value, key_used)`` or ``(None, None)`` when no candidate is
    present.  Raises ``ambiguous_identity`` when several candidates carry
    different values.
    """
    found = []
    for key in candidates:
        value = row.get(key)
        if _is_present(value):
            found.append((key, value))
    if not found:
        return None, None
    values = {_scalar(value) for _, value in found}
    if len(values) > 1:
        raise _RowSkip(ERROR_AMBIGUOUS_IDENTITY, message=f"row contains conflicting values for identity keys {list(candidates)!r}")
    key, value = found[0]
    return value, key


def _identity_hint(row: Mapping[str, Any]) -> dict[str, str]:
    """Best-effort, JSON-safe identity hint for error entries."""
    hint = {}
    for key in ("advertiser_id", "campaign_id", "ad_group_id", "item_id", _ROW_IDENTITY_ALIAS):
        value = row.get(key)
        if _is_present(value):
            hint[key] = _scalar(value)
    return hint


def _error(error_type: str, kind: str, request_id: str, identity: Mapping[str, str], message: str) -> dict[str, Any]:
    return {
        "error_type": error_type,
        "kind": kind,
        "request_id": request_id,
        "identity": dict(identity),
        "message": message,
    }


def _map_rows(
    rows: Optional[Sequence[Any]],
    context: ObservationContext,
    *,
    kind: str,
    identity_key: str,
    identity_candidates: Sequence[str],
    allow_context_identity: bool,
    enrichment_keys: Sequence[str],
    with_date: bool,
) -> MappingResult:
    """Shared deterministic mapping engine for one observation kind."""
    observations: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    seen: set[str] = set()

    if not context.pagination_complete:
        errors.append(
            _error(
                ERROR_INCOMPLETE_PAGINATION,
                kind,
                context.request_id,
                {},
                "pagination not complete for this request; collected rows are still mapped, collection is incomplete",
            )
        )

    if not rows:
        return MappingResult(tuple(observations), tuple(errors))

    # Row keys whose meaning is fixed by the observation envelope for this
    # kind: they are never copied verbatim a second time.  The raw ``id``
    # alias is only dropped when the mapper accepts it as an identity
    # candidate (for those kinds any differing ``id`` already failed as
    # ambiguous_identity); otherwise ``id`` is an ordinary raw field.
    reserved_row_keys = {identity_key, "date", "metric_date"} | set(enrichment_keys)
    drop_id_alias = _ROW_IDENTITY_ALIAS in identity_candidates

    for row in rows:
        try:
            if not isinstance(row, dict):
                raise _RowSkip(ERROR_MALFORMED_ROW)
            # -- identity ---------------------------------------------------
            value, _ = _row_identity(row, identity_candidates)
            ctx_identity = _ctx(context, identity_key) if allow_context_identity else None
            if value is not None and allow_context_identity and _is_present(ctx_identity) and _scalar(value) != _scalar(ctx_identity):
                raise _RowSkip(
                    ERROR_MISSING_IDENTITY,
                    message=f"{kind} row {identity_key}={value!r} conflicts with the request {identity_key}={ctx_identity!r}",
                )
            if value is None and allow_context_identity and _is_present(ctx_identity):
                value = ctx_identity
            if value is None:
                raise _RowSkip(ERROR_MISSING_IDENTITY)
            # -- date --------------------------------------------------------
            metric_date: Optional[str] = None
            if with_date:
                row_date = row.get("date")
                metric_date = row_date if _is_present(row_date) else context.metric_date
                if not _is_present(metric_date):
                    raise _RowSkip(ERROR_MISSING_METRIC_DATE)
            # -- provenance enrichment (request context first, row fallback) -
            enrichment: dict[str, Any] = {}
            for key in enrichment_keys:
                ctx_v = _ctx(context, key)
                row_v = row.get(key)
                chosen = ctx_v if _is_present(ctx_v) else (row_v if _is_present(row_v) else None)
                if _is_present(chosen):
                    enrichment[key] = chosen
            # -- build the observation ---------------------------------------
            observation = {
                "site_id": context.site_id,
                "site_timezone": context.site_timezone,
                "observed_at_utc": context.observed_at_utc,
                "observed_at_site_timezone": context.observed_at_site_timezone,
                "request_id": context.request_id,
            }
            observation[identity_key] = value
            if with_date:
                observation["metric_date"] = metric_date
            for key, chosen in enrichment.items():
                if key != identity_key:
                    observation[key] = chosen
            for key, item in row.items():
                if not isinstance(key, str):
                    continue
                if key in reserved_row_keys or (key == _ROW_IDENTITY_ALIAS and drop_id_alias):
                    # identity/date/enrichment values already placed.  The
                    # raw ``id`` alias never appears twice when it is an
                    # identity candidate: it was either consumed as the
                    # identity or is guaranteed to carry the same value as
                    # the canonical identity key (a differing value already
                    # failed as ambiguous_identity).
                    continue
                if key in OBSERVATION_CONTEXT_KEYS:
                    ctx_v = _ctx(context, key)
                    if _is_present(item) and _scalar(item) != _scalar(ctx_v):
                        raise _RowSkip(ERROR_RESERVED_FIELD_CONFLICT, field=key)
                    continue
                violation = _analytical_violation(key)
                if violation is not None:
                    raise _RowSkip(ERROR_UNEXPECTED_ANALYTICAL_FIELD, field=key, token=violation)
                observation[_rename_share_field(key)] = _clean_value(item)
            # -- duplicate identity (within a single response) ---------------
            parts = [kind, _scalar(value)]
            if with_date:
                parts.append(_scalar(metric_date))
            canonical = "|".join(parts)
            if canonical in seen:
                raise _RowSkip(ERROR_DUPLICATE_OBSERVATION)
            seen.add(canonical)
            observations.append(observation)
        except _RowSkip as skip:
            hint = _identity_hint(row) if isinstance(row, dict) else {}
            errors.append(_error(skip.error_type, kind, context.request_id, hint, _skip_message(kind, identity_key, skip)))

    return MappingResult(tuple(observations), tuple(errors))


def _ctx(context: ObservationContext, key: str) -> Any:
    return getattr(context, key)


def _skip_message(kind: str, identity_key: str, skip: _RowSkip) -> str:
    if skip.message is not None:
        return skip.message
    error_type = skip.error_type
    if error_type == ERROR_MALFORMED_ROW:
        return "row is not a JSON object and cannot be mapped"
    if error_type == ERROR_MISSING_IDENTITY:
        return f"{kind} row is missing its {identity_key}"
    if error_type == ERROR_AMBIGUOUS_IDENTITY:
        return f"{kind} row contains conflicting values for its identity keys"
    if error_type == ERROR_MISSING_METRIC_DATE:
        return f"{kind} row has no date and the request context carries no metric_date"
    if error_type == ERROR_DUPLICATE_OBSERVATION:
        return f"duplicate {kind} identity within a single request response"
    if error_type == ERROR_UNEXPECTED_ANALYTICAL_FIELD:
        return f"row field {skip.field!r} matches forbidden collector-analytical token {skip.token!r}"
    if error_type == ERROR_RESERVED_FIELD_CONFLICT:
        return f"row field {skip.field!r} conflicts with observation-context metadata"
    return f"unmapped row rejected ({error_type})"


# ---------------------------------------------------------------------------
# Public mapping functions
# ---------------------------------------------------------------------------


def map_advertiser_state_observations(
    rows: Optional[Sequence[Mapping[str, Any]]],
    context: ObservationContext,
) -> MappingResult:
    """Map advertiser discovery rows to advertiser state observations.

    Each row is one advertiser object (``advertiser_id`` or alias ``id``).
    All remaining row fields (status, name, ...) are copied verbatim.
    """
    return _map_rows(
        rows,
        context,
        kind=KIND_ADVERTISER_STATE,
        identity_key="advertiser_id",
        identity_candidates=("advertiser_id", _ROW_IDENTITY_ALIAS),
        allow_context_identity=False,
        enrichment_keys=(),
        with_date=False,
    )


def map_campaign_state_observations(
    rows: Optional[Sequence[Mapping[str, Any]]],
    context: ObservationContext,
) -> MappingResult:
    """Map campaign search/list rows to campaign state observations.

    Each row is one campaign object (``campaign_id`` or alias ``id``).
    ``advertiser_id`` is attached when the request context or the row
    provides it.  All remaining row fields (status, name, budget, ...) are
    copied verbatim.
    """
    return _map_rows(
        rows,
        context,
        kind=KIND_CAMPAIGN_STATE,
        identity_key="campaign_id",
        identity_candidates=("campaign_id", _ROW_IDENTITY_ALIAS),
        allow_context_identity=False,
        enrichment_keys=("advertiser_id",),
        with_date=False,
    )


def map_ad_group_state_observations(
    rows: Optional[Sequence[Mapping[str, Any]]],
    context: ObservationContext,
) -> MappingResult:
    """Map ad group search/list rows to ad group state observations.

    Each row is one ad group object (``ad_group_id`` or alias ``id``).
    ``advertiser_id``/``campaign_id`` provenance is attached when the request
    context or the row provides it.  All remaining row fields (type, status,
    ...) are copied verbatim.
    """
    return _map_rows(
        rows,
        context,
        kind=KIND_AD_GROUP_STATE,
        identity_key="ad_group_id",
        identity_candidates=("ad_group_id", _ROW_IDENTITY_ALIAS),
        allow_context_identity=False,
        enrichment_keys=("advertiser_id", "campaign_id"),
        with_date=False,
    )


def map_ad_state_observations(
    rows: Optional[Sequence[Mapping[str, Any]]],
    context: ObservationContext,
) -> MappingResult:
    """Map ad group ads rows to ad state observations.

    Each row is one item returned by the Ad Group Ads endpoint, identified
    by its ``item_id`` (official identity; the mapper never fabricates an
    ``ad_id``).  A raw ``id`` field, when present, is preserved as an
    ordinary row field.  ``advertiser_id``/``campaign_id``/``ad_group_id``
    provenance is attached when the request context or the row provides it.
    All remaining row fields (status, ...) are copied verbatim.
    """
    return _map_rows(
        rows,
        context,
        kind=KIND_AD_STATE,
        identity_key="item_id",
        identity_candidates=("item_id",),
        allow_context_identity=False,
        enrichment_keys=("advertiser_id", "campaign_id", "ad_group_id"),
        with_date=False,
    )


def map_campaign_daily_metric_observations(
    rows: Optional[Sequence[Mapping[str, Any]]],
    context: ObservationContext,
) -> MappingResult:
    """Map Campaign DAILY aggregation rows to campaign daily metric
    observations.

    One row per campaign and day.  Campaign identity is the request campaign
    (``context.campaign_id`` first, row-level ``campaign_id``/``id``
    fallback).  When the row names a campaign that differs from the request
    campaign the row fails: a campaign-detail response attributed to another
    campaign cannot be trusted as a fact of the requested campaign.  The
    daily ``date`` is the row's ``date`` field when present, otherwise
    ``context.metric_date``.  All other row fields are metric values copied
    verbatim; campaign share/benchmark fields are suffixed ``_api_raw``.
    """
    return _map_rows(
        rows,
        context,
        kind=KIND_CAMPAIGN_DAILY_METRIC,
        identity_key="campaign_id",
        identity_candidates=("campaign_id", _ROW_IDENTITY_ALIAS),
        allow_context_identity=True,
        enrichment_keys=("advertiser_id",),
        with_date=True,
    )


def map_ad_group_daily_metric_observations(
    rows: Optional[Sequence[Mapping[str, Any]]],
    context: ObservationContext,
) -> MappingResult:
    """Map Campaign-ad-group daily metrics rows to ad group daily metric
    observations.

    One row per ad group and day.  ``ad_group_id`` (or alias ``id``) comes
    from the row.  Campaign attribution is the request campaign
    (``context.campaign_id``); when the context does not carry one the row's
    ``campaign_id`` is used.  A row-level campaign_id that differs from the
    request campaign is *not* an error: an ad group may have migrated to
    another campaign since the metrics date, and the schema v2 contract keeps
    the metrics attributed to the campaign that issued the request (the raw
    response stays available through the request audit).  The daily ``date``
    is the row's ``date`` field when present, otherwise
    ``context.metric_date``.  All other row fields are metric values copied
    verbatim.
    """
    return _map_rows(
        rows,
        context,
        kind=KIND_AD_GROUP_DAILY_METRIC,
        identity_key="ad_group_id",
        identity_candidates=("ad_group_id", _ROW_IDENTITY_ALIAS),
        allow_context_identity=False,
        enrichment_keys=("advertiser_id", "campaign_id"),
        with_date=True,
    )


def map_ad_daily_metric_observations(
    rows: Optional[Sequence[Mapping[str, Any]]],
    context: ObservationContext,
) -> MappingResult:
    """Map single-day ad-group ads metric rows to ad daily metric observations.

    One row per item and day.  ``item_id`` is the sole authoritative identity
    (official Ad Group Ads responses expose no reliable ``ad_id``; the mapper
    never fabricates one).  Provenance (``advertiser_id``/``campaign_id``/
    ``ad_group_id``) is attached from the request context first, then from
    the row.  The daily ``date`` is the row's ``date`` field when present,
    otherwise ``context.metric_date`` (single-day requests).  All other row
    fields are metric values copied verbatim.
    """
    return _map_rows(
        rows,
        context,
        kind=KIND_AD_DAILY_METRIC,
        identity_key="item_id",
        identity_candidates=("item_id",),
        allow_context_identity=False,
        enrichment_keys=("advertiser_id", "campaign_id", "ad_group_id"),
        with_date=True,
    )


__all__ = [
    "CAMPAIGN_SHARE_BENCHMARK_API_RAW_FIELDS",
    "FORBIDDEN_ANALYTICAL_TOKENS",
    "ERROR_MALFORMED_ROW",
    "ERROR_MISSING_IDENTITY",
    "ERROR_AMBIGUOUS_IDENTITY",
    "ERROR_MISSING_METRIC_DATE",
    "ERROR_DUPLICATE_OBSERVATION",
    "ERROR_UNEXPECTED_ANALYTICAL_FIELD",
    "ERROR_RESERVED_FIELD_CONFLICT",
    "ERROR_INCOMPLETE_PAGINATION",
    "KIND_ADVERTISER_STATE",
    "KIND_CAMPAIGN_STATE",
    "KIND_AD_GROUP_STATE",
    "KIND_AD_STATE",
    "KIND_CAMPAIGN_DAILY_METRIC",
    "KIND_AD_GROUP_DAILY_METRIC",
    "KIND_AD_DAILY_METRIC",
    "OBSERVATION_CONTEXT_KEYS",
    "ObservationContext",
    "MappingResult",
    "map_advertiser_state_observations",
    "map_campaign_state_observations",
    "map_ad_group_state_observations",
    "map_ad_state_observations",
    "map_campaign_daily_metric_observations",
    "map_ad_group_daily_metric_observations",
    "map_ad_daily_metric_observations",
]
