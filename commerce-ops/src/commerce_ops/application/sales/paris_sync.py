"""Application boundary for bounded Paris sales reads and syncs.

The preview operation is intentionally read-only and emits only the reviewed
sub-order projection. Persistence wiring is supplied by the composition root.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime, timedelta, timezone
from typing import Any

from commerce_ops.application.contracts.errors import InvalidArgumentError, InvalidStateError, NotFoundError, PermissionDeniedError

_MAX_PREVIEW_ROWS = 50
_MAX_SYNC_PAGES = 3
_SYNC_PAGE_SIZE = 50
_MAX_LEGACY_ORDER_ENRICHMENTS = _MAX_SYNC_PAGES * _SYNC_PAGE_SIZE
_OVERLAP = timedelta(minutes=5)


class ParisSalesSync:
    """Authorized Paris sub-order reader facade."""

    def __init__(self, accounts: object, reader: object, *, authorize: Callable[[object, str], bool],
                 repository: object | None = None, write_gate: object | None = None,
                 clock: Callable[[], datetime] | None = None) -> None:
        if not callable(getattr(accounts, "get_account", None)) or not callable(getattr(reader, "fetch_suborders", None)):
            raise InvalidArgumentError("Paris sales dependencies are invalid", details={"reason": "dependency_invalid"})
        if not callable(authorize):
            raise InvalidArgumentError("Paris sales authorization is invalid", details={"reason": "dependency_invalid"})
        self._accounts, self._reader, self._authorize = accounts, reader, authorize
        if repository is not None and any(not callable(getattr(repository, name, None))
                                          for name in ("get_sync_state","save_sync_state","upsert_suborders")):
            raise InvalidArgumentError("Paris sales repository is invalid", details={"reason": "dependency_invalid"})
        self._repository, self._write_gate = repository, write_gate
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def preview_account(self, context: object, account_key: str, *, limit: int = 20) -> dict[str, Any]:
        """Perform one bounded, authorized GET without persisting its response."""
        if not isinstance(account_key, str) or not account_key or isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= _MAX_PREVIEW_ROWS:
            raise InvalidArgumentError("Paris sales preview arguments are invalid", details={"reason": "invalid_argument"})
        actor = getattr(context, "actor", None)
        if not isinstance(actor, str) or not actor:
            raise PermissionDeniedError("Paris sales read is not authorized")
        account = self._accounts.get_account(account_key)
        if account is None or getattr(getattr(account, "channel", None), "value", None) != "paris" or getattr(getattr(account, "status", None), "value", None) != "enabled":
            raise NotFoundError("Paris account was not found")
        if not self._authorize(context, account_key):
            raise PermissionDeniedError("Paris sales read is not authorized")
        result = self._reader.fetch_suborders(account, offset=0, limit=limit)
        # Reader has already removed all customer and address data. Keep a
        # deliberately narrow public contract at this second boundary too.
        return {"channel": "paris", "account_key": account_key,
                "items": list(result["items"]), "paging": dict(result["paging"]),
                "complete": result["complete"], "persisted": False}

    def preview_legacy_enrichment(self, context: object, account_key: str, *,
                                  origin_order_number: str, suborder_number: str) -> dict[str, Any]:
        """One authorized, read-only legacy GET for status/date schema verification."""
        enrich = getattr(self._reader,"enrich_suborder_legacy",None)
        if not callable(enrich):
            raise InvalidArgumentError("Paris legacy enrichment is unavailable",details={"reason":"dependency_invalid"})
        account = self._authorized_account(context,account_key)
        result = enrich(account,origin_order_number=origin_order_number,
                        suborder_number=suborder_number)
        # Return only the documented, non-personal status and date evidence.
        keys = ("origin_order_number","suborder_number","status_raw","status_name","status_label",
                "status_description","dispatch_date","effective_dispatch_date",
                "effective_manifest_date","status_source","status_category")
        return {key:result.get(key) for key in keys}

    def preview_legacy_status_sample(self, context: object, account_key: str, *, limit: int = 1) -> dict[str, Any]:
        """Bounded authorized verification of legacy status/date field shape."""
        sample = getattr(self._reader,"preview_legacy_status_sample",None)
        if not callable(sample) or isinstance(limit,bool) or not isinstance(limit,int) or not 1<=limit<=5:
            raise InvalidArgumentError("Paris status sample arguments are invalid",details={"reason":"invalid_argument"})
        account = self._authorized_account(context,account_key)
        result = sample(account,limit=limit)
        return {"items":list(result["items"]),"count":result["count"],
                "complete":result["complete"],"persisted":False}

    def sync_account(self, context: object, account_key: str, *, max_pages: int = _MAX_SYNC_PAGES, full_refresh: bool = False) -> dict[str, Any]:
        """Resume a full-history or incremental pass; page rows and cursor commit atomically."""
        if not isinstance(full_refresh, bool):
            raise InvalidArgumentError("full_refresh must be boolean")
        if self._repository is None or self._write_gate is None:
            raise InvalidArgumentError("Paris sales sync persistence is unavailable", details={"reason": "dependency_invalid"})
        if isinstance(max_pages, bool) or not isinstance(max_pages, int) or not 1 <= max_pages <= _MAX_SYNC_PAGES:
            raise InvalidArgumentError("Paris sales page budget is invalid", details={"reason": "invalid_argument"})
        account = self._authorized_account(context, account_key)
        require = getattr(self._write_gate, "require_write_allowed", None)
        if not callable(require):
            raise InvalidArgumentError("Paris sales write gate is invalid", details={"reason": "dependency_invalid"})
        require(context, "sales.sync")
        now = self._clock()
        if not isinstance(now, datetime) or now.tzinfo is None:
            raise InvalidArgumentError("Paris sales clock must be timezone-aware", details={"reason": "invalid_datetime"})
        now_text = now.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        state = self._repository.get_sync_state(account_key) or {}
        continuing = state.get("status") in {"running", "failed"} and state.get("window_end")
        if continuing:
            state = dict(state)
            offset = state.get("next_offset", 0)
        else:
            initial = not bool(state.get("last_success_at"))
            watermark = state.get("watermark")
            updated_since = None if full_refresh or initial or not watermark else _subtract_overlap(str(watermark))
            state = {**state, "status":"running", "initial_sync":initial, "next_offset":0,
                     "updated_since":updated_since, "window_start":None,"window_end":now_text,
                     "last_attempt_at":now_text,"watermark_candidate":None,
                     "window_total":None}
            offset = 0
            self._repository.save_sync_state(account_key,state,context=context,write_gate=self._write_gate)
        count: int | None = state.get("window_total")
        processed = 0
        pages = 0
        candidate = state.get("watermark_candidate")
        legacy_cache: dict[str, Mapping[str, Any]] = {}
        legacy_attempted: set[str] = set()
        legacy_attempts = 0
        try:
            while pages < max_pages:
                # Recheck grants and production gate on each remote page.
                account = self._authorized_account(context, account_key)
                require(context, "sales.sync")
                page = self._reader.fetch_suborders(account, offset=offset, limit=_SYNC_PAGE_SIZE,
                                                    updated_since=state.get("updated_since"),
                                                    updated_until=state.get("window_end"))
                paging = page.get("paging")
                rows = page.get("items")
                if not isinstance(paging, Mapping) or not isinstance(rows, list):
                    raise InvalidStateError("Paris sales reader returned an invalid page", details={"reason":"invalid_page"})
                page_count = paging.get("total")
                if isinstance(page_count,bool) or not isinstance(page_count,int) or page_count < 0:
                    raise InvalidStateError("Paris sales count is unavailable", details={"reason":"invalid_count"})
                if count is not None and page_count != count:
                    raise InvalidStateError("Paris sales count changed during pagination", details={"reason":"count_changed"})
                count = page_count
                raw_count = page.get("raw_count")
                if isinstance(raw_count,bool) or not isinstance(raw_count,int) or raw_count < len(rows) or raw_count > _SYNC_PAGE_SIZE:
                    raise InvalidStateError("Paris sales page row count is invalid",details={"reason":"invalid_page"})
                if raw_count == 0 and offset < count:
                    raise InvalidStateError("Paris sales returned an empty page before the reported end", details={"reason":"incomplete_page"})
                legacy_read = getattr(self._reader,"fetch_legacy_order_enrichment",None)
                if callable(legacy_read):
                    for row in rows:
                        origin = row.get("origin_order_number")
                        suborder = row.get("suborder_number")
                        if not isinstance(origin,str) or not isinstance(suborder,str):
                            continue
                        if origin not in legacy_attempted and legacy_attempts < _MAX_LEGACY_ORDER_ENRICHMENTS:
                            legacy_attempts += 1
                            legacy_attempted.add(origin)
                            try:
                                evidence = legacy_read(account,suborder_number=suborder)
                            except Exception as enrichment_error:
                                # Do not advance the page cursor or watermark
                                # until every row received a successful legacy
                                # enrichment attempt. The same page is retried.
                                raise InvalidStateError("Paris sales status enrichment failed",
                                    details={"reason":"legacy_enrichment_failed"}) from enrichment_error
                            if (isinstance(evidence,Mapping) and evidence.get("origin_order_number")==origin
                                    and isinstance(evidence.get("suborders"),Mapping)):
                                legacy_cache[origin]=evidence["suborders"]
                            else:
                                raise InvalidStateError("Paris sales status enrichment did not identify the parent order",
                                    details={"reason":"legacy_enrichment_mismatch"})
                        facts = legacy_cache.get(origin,{}).get(suborder)
                        if not isinstance(facts,Mapping) or facts.get("status_raw")!=row.get("status_raw"):
                            raise InvalidStateError("Paris sales status enrichment did not match the listed suborder",
                                details={"reason":"legacy_enrichment_mismatch"})
                        row.update(facts)
                for row in rows:
                    updated = row.get("updated_at")
                    if isinstance(updated,str) and (candidate is None or updated > candidate):
                        candidate = updated
                next_offset = offset + raw_count
                more = next_offset < count
                next_state = {**state, "status":"running" if more else "complete",
                    "next_offset":next_offset,"last_attempt_at":now_text,"last_error_code":None,
                    "watermark_candidate":candidate,"window_total":count,
                    "coverage_end": now_text if not more else state.get("coverage_end")}
                if not more:
                    next_state.update({"last_success_at":now_text,"watermark":candidate or state.get("watermark"),
                                       "watermark_candidate":None,"next_offset":0,
                                       "initial_sync":False,"updated_since":None})
                # A page and its cursor are a single gated transaction. Replaying
                # an uncommitted page is harmless because the relation key is stable.
                self._repository.upsert_suborders(account_key, rows, now, context=context,
                                                  write_gate=self._write_gate,sync_state=next_state)
                processed += raw_count
                pages += 1
                offset = next_offset
                state = next_state
                if not more:
                    return {"status":"complete","pages":pages,"fetched":processed,
                            "next_offset":0,"last_success_at":now_text,"count":count}
            return {"status":"running","pages":pages,"fetched":processed,
                    "next_offset":offset,"count":count}
        except Exception as exc:
            # Preserve the committed offset and watermark. Never convert a
            # partial/failed pass into complete coverage.
            restart_window = _error_reason(exc) == "count_changed"
            failed = {**state,"status":"failed","next_offset":0 if restart_window else offset,
                      "last_attempt_at":now_text,"last_error_code":_safe_error_code(exc),
                      "watermark_candidate":None if restart_window else candidate,
                      "window_total":None if restart_window else state.get("window_total"),
                      "window_end":None if restart_window else state.get("window_end")}
            self._repository.save_sync_state(account_key,failed,context=context,write_gate=self._write_gate)
            raise

    def _authorized_account(self, context: object, account_key: str) -> object:
        if not isinstance(account_key,str) or not account_key:
            raise InvalidArgumentError("Paris account key is invalid",details={"reason":"invalid_argument"})
        actor = getattr(context,"actor",None)
        if not isinstance(actor,str) or not actor or not self._authorize(context,account_key):
            raise PermissionDeniedError("Paris sales sync is not authorized")
        account = self._accounts.get_account(account_key)
        if (account is None or getattr(getattr(account,"channel",None),"value",None)!="paris"
                or getattr(getattr(account,"status",None),"value",None)!="enabled"):
            raise NotFoundError("Paris account was not found")
        return account


def _subtract_overlap(value: str) -> str:
    try:
        parsed = datetime.fromisoformat(value.replace("Z","+00:00"))
        if parsed.tzinfo is None:
            raise ValueError
        return (parsed - _OVERLAP).isoformat(timespec="seconds").replace("+00:00","Z")
    except (ValueError, TypeError):
        raise InvalidArgumentError("Paris sync watermark is invalid",details={"reason":"invalid_sync_state"}) from None


def _safe_error_code(error: Exception) -> str:
    code = getattr(error,"code",None)
    if isinstance(code,str) and code.replace("_","").isalnum() and len(code)<=80:
        return code
    reason = getattr(getattr(error,"details",None),"get",lambda *_:None)("reason")
    if isinstance(reason,str) and reason.replace("_","").isalnum() and len(reason)<=80:
        return reason
    return "sync_failed"


def _error_reason(error: Exception) -> str | None:
    details = getattr(error,"details",None)
    reason = details.get("reason") if isinstance(details,Mapping) else None
    return reason if isinstance(reason,str) else None

