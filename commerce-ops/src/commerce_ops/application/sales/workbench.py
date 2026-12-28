"""Authorized cross-account local Sales workbench queries."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from datetime import date
from typing import Any, Callable

from commerce_ops.application.contracts import ExecutionContext
from commerce_ops.application.contracts.dto import utc_now
from commerce_ops.application.channel.accounts import Channel, ChannelAccountStatus
from commerce_ops.application.contracts.errors import InvalidArgumentError, InvalidStateError, NotFoundError, PermissionDeniedError


class SalesWorkbenchService:
    def __init__(self, *, accounts: object, sales_service: object, repository: object,
                 paris_label_reader: object | None = None, feedback=None, clock: Callable[[], datetime] = utc_now) -> None:
        self._accounts, self._sales, self._repo, self._clock = accounts, sales_service, repository, clock
        self.feedback = feedback
        self._paris_label_reader = paris_label_reader

    def paris_labels(self, context: ExecutionContext, account_key: str, suborder_numbers: list[str]) -> bytes:
        if context.source.value != "web" or context.actor.startswith("machine:"):
            raise PermissionDeniedError("Shipment labels are browser only")
        account = self._accounts.get_account(account_key)
        if account is None or account.status is not ChannelAccountStatus.ENABLED or account.channel is not Channel.PARIS:
            raise NotFoundError("Paris Sales account was not found")
        self._sales._require_identity(context, "labels", account_key)
        if not callable(getattr(self._paris_label_reader, "download_labels", None)):
            raise InvalidArgumentError("Paris labels are not configured")
        if (not isinstance(suborder_numbers, list) or not 1 <= len(suborder_numbers) <= 50
                or any(not isinstance(value, str) or not value for value in suborder_numbers)):
            raise InvalidArgumentError("Select between 1 and 50 sub-orders")
        if len(set(suborder_numbers)) != len(suborder_numbers):
            raise InvalidArgumentError("Sub-order numbers must be unique")
        if not self._repo.has_paris_suborders(account_key, suborder_numbers):
            raise NotFoundError("A selected sub-order is not linked to this account")
        self._sales._write_gate.require_write_allowed(context, "sales.labels.download")
        self._sales._require_identity(context, "labels", account_key)
        now = self._clock()
        try:
            archive = self._paris_label_reader.download_labels(account, suborder_numbers)
            current = self._accounts.get_account(account_key)
            if (current is None or current.status is not ChannelAccountStatus.ENABLED
                    or current.channel is not Channel.PARIS):
                raise NotFoundError("Paris Sales account was not found")
            self._sales._require_identity(context, "labels", account_key)
            event = self._sales._label_event(context, account_key, suborder_numbers, True, now)
            self._sales._store.record_label_event(context, account_key, suborder_numbers, True, now, event,
                                                   write_gate=self._sales._write_gate)
        except Exception as exc:
            try:
                event = self._sales._label_event(context, account_key, suborder_numbers, False, now)
                self._sales._store.record_label_event(context, account_key, suborder_numbers, False, now, event,
                                                       write_gate=self._sales._write_gate)
            except Exception:
                pass
            if isinstance(exc, (InvalidArgumentError, InvalidStateError, NotFoundError, PermissionDeniedError)):
                raise
            code = getattr(exc, "code", None)
            allowed = {"label_download_failed", "label_download_unknown", "invalid_label_response",
                       "invalid_suborder_numbers", "invalid_credentials"}
            raise InvalidStateError("Paris 面单下载未完成；若请求结果未知，请先核对平台状态再重试。",
                                    details={"reason": code if code in allowed else "label_download_failed"}) from None
        return archive

    def _accounts_for(self, context: ExecutionContext, channel: str | None = None,
                      account_key: str | None = None) -> list[dict[str, str]]:
        from ..system.product_access import sales_reader
        legacy_machine = context.actor.startswith("machine:") and not sales_reader(context)
        if legacy_machine and channel == "paris":
            raise PermissionDeniedError("Machine credentials cannot read Paris Sales")
        self._sales._require_identity(context,"read",None)
        result=[]
        for account in self._accounts.list_accounts():
            key=account.channel_account_key
            account_channel=getattr(account.channel,"value",account.channel)
            account_channel=str(account_channel).lower()
            if account_channel not in {Channel.MERCADO_LIBRE.value,Channel.PARIS.value}: continue
            if account.status is not ChannelAccountStatus.ENABLED: continue
            normalized=account_channel
            if legacy_machine and normalized=="paris": continue
            if channel and channel != normalized: continue
            if account_key and account_key != key: continue
            try: self._sales._require_identity(context,"read",key)
            except (PermissionDeniedError, NotFoundError): continue
            result.append({"channel_account_key":key,"channel":normalized,"display_name":account.display_name})
        return result

    def accounts(self, context: ExecutionContext) -> list[dict[str, Any]]:
        result=[]
        for a in self._accounts_for(context):
            result.append({**a,"coverage":self._coverage(a["channel_account_key"])})
        return result

    def paris_performance_skus(self, context, account_key, listing_keys):
        if not any(a["channel_account_key"] == account_key and a["channel"] == "paris"
                   for a in self._accounts_for(context)):
            raise PermissionDeniedError("Sales account access changed")
        return self._repo.paris_performance_skus(account_key, listing_keys)

    def catalog_refunds(self, context, key, ids):
        self._sales._require_account(context, key, "read")
        return self._repo.catalog_refunds(key, ids)

    def catalog_stock(self, context, listings):
        from ..channel.permissions import require_channel_read, require_channel_sync
        from .catalog_stock import project
        require_channel_read(context)
        require_channel_sync(context)
        allowed = {a["channel_account_key"] for a in self._accounts_for(context)
                   if a["channel"] == "mercado_libre"}
        members = [m for m in listings if m["account"] in allowed
                   and str(m["item"]).startswith("MLC")]
        if not members:
            return {}
        keys = {m["account"] for m in members}
        snapshots = self._repo.catalog_stock_snapshots(keys)
        return project(members, snapshots, self._clock(), self._repo.stock_readbacks(keys))

    def catalog_members(self, context, keys):
        allowed = {a["channel_account_key"] for a in self._accounts_for(context)}
        if not set(keys) <= allowed:
            raise PermissionDeniedError("Sales account access changed")
        return self._repo.catalog_members(keys, self._clock().astimezone(timezone.utc).isoformat(timespec="microseconds"))

    def aftersales_coverage(self, context, key):
        self._sales._require_account(context, key, "read")
        state = self._sales._store.get_aftersales_sync_state(key) or {}
        return {"last_error_code": state.get("last_error_code")}

    def performance_returns(self, context, key, order_ids):
        self._sales._require_account(context, key, "read")
        state = self._sales._store.get_aftersales_sync_state(key) or {}
        cases = self._repo.performance_returns(key, order_ids)
        # A page currently refreshing does not invalidate a recent completed pass.
        try:
            last = datetime.fromisoformat(state["last_success_at"].replace("Z", "+00:00"))
            covered = (not state.get("last_error_code")
                       and state.get("status") in {"complete", "running"}
                       and timedelta(0) <= self._clock() - last <= timedelta(hours=2))
        except (KeyError, TypeError, ValueError, AttributeError):
            covered = False
        # Search coverage is distinct from per-order detail gaps.
        return cases, covered

    def feedback_snapshots(self, context, key, resources):
        from ..system.product_access import sales_reader
        if sales_reader(context, key) and set(resources) <= {"returns", "return_links", "historical_return_lines_v1"}:
            if not self._accounts_for(context, account_key=key):
                raise PermissionDeniedError("Sales account access changed")
            return self.feedback.read(key, resources) if self.feedback else {}
        if context.source.value not in ("web","cli") or context.actor.startswith("machine:"):
            raise PermissionDeniedError("Interactive access required")
        if not self._accounts_for(context, account_key=key):
            raise PermissionDeniedError("Sales account access changed")
        return self.feedback.read(key,resources) if self.feedback else {}

    def performance_orders(self, context, selected, listings, start, end):
        # Read one local projection without per-order detail queries or remote calls.
        keys = {a["channel_account_key"] for a in selected}
        allowed = [a for a in self._accounts_for(context) if a["channel_account_key"] in keys]
        if len(allowed) != len(keys):
            raise PermissionDeniedError("Sales account access changed")
        return self._repo.performance_orders(allowed, listings, start, end)

    def _coverage(self, key: str) -> dict[str, Any]:
        account=next((a for a in self._accounts.list_accounts() if a.channel_account_key==key),None)
        is_paris=account is not None and account.channel is Channel.PARIS
        state=(self._repo.paris_sync_state(key) if is_paris and callable(getattr(self._repo,"paris_sync_state",None))
               else (None if is_paris else self._sales._store.get_sync_state(key)))
        status=state.get("status","pending") if state else "pending"
        last_success=state.get("last_success_at") if state else None
        fresh=False
        if isinstance(last_success,str):
            try:
                parsed=datetime.fromisoformat(last_success.replace("Z","+00:00"))
                if parsed.tzinfo is not None: fresh=self._clock().astimezone(timezone.utc)-parsed.astimezone(timezone.utc)<=timedelta(minutes=15)
            except ValueError: pass
        if status=="complete" and not fresh: status="stale"
        return {"status":status,
                "last_attempt_at":state.get("last_attempt_at") if state else None,
                "last_success_at":last_success,
                "last_error_code":state.get("last_error_code") if state else None,
                "coverage_start":state.get("coverage_start") if state else None,
                "coverage_end":state.get("coverage_end") if state else None}

    def query(self, context: ExecutionContext, *, view: str, channel: str | None = None,
              account_key: str | None = None, bucket: str | None = None,
              needs_attention: bool = False, page: int = 1, page_size: int = 50,
              date_from: str | None = None, date_to: str | None = None,
              statuses: list[str] | None = None, search: str | None = None,
              payment_status: str | None = None, logistic_type: str | None = None,
              date_field: str = "date_created",
              **filters: Any) -> dict[str, Any]:
        if bucket is None: bucket = "pending" if view == "shipments" else "all"
        if view not in {"shipments","orders","aftersales"}: raise InvalidArgumentError("Invalid workbench view")
        if page < 1 or page_size < 1 or page_size > 200: raise InvalidArgumentError("Invalid paging")
        if not isinstance(needs_attention,bool): raise InvalidArgumentError("needs_attention must be boolean")
        if channel not in {None,"mercado_libre","paris"}: raise InvalidArgumentError("Invalid channel")
        if bucket not in {None,"pending","all","awaiting_shipment","in_transit","due_soon","overdue","attention","completed","unknown"}:
            raise InvalidArgumentError("Invalid bucket")
        if account_key is not None and (not isinstance(account_key,str) or not account_key.strip()): raise InvalidArgumentError("Invalid account")
        if search is not None and (not isinstance(search,str) or len(search)>128): raise InvalidArgumentError("Invalid search")
        if statuses is not None and (not isinstance(statuses,list) or any(not isinstance(s,str) or len(s)>64 for s in statuses)):
            raise InvalidArgumentError("Invalid statuses")
        if date_field not in {"date_created","date_closed"}: raise InvalidArgumentError("Invalid date field")
        for field,value in (("date_from",date_from),("date_to",date_to)):
            if value is not None:
                try: date.fromisoformat(value)
                except (TypeError,ValueError) as exc: raise InvalidArgumentError("Invalid date filter",details={"field":field,"reason":"invalid_date"}) from exc
        if date_from and date_to and date_from>date_to: raise InvalidArgumentError("Invalid date range")
        selected=self._accounts_for(context,channel,account_key)
        rows=self._repo.query(selected,view=view,page=page,page_size=page_size,bucket=bucket,needs_attention=needs_attention,
                              date_from=date_from,date_to=date_to,statuses=statuses,search=search,
                              payment_status=payment_status,logistic_type=logistic_type,date_field=date_field,now=self._clock())
        if view=="orders":
            enriched=[]
            for item in rows.get("items",[]):
                if isinstance(item,dict) and item.get("channel")==Channel.MERCADO_LIBRE.value:
                    detail=self._sales.detail(context,item["account_key"],item["order_id"])
                    order=detail["order"]
                    order.update(channel=item["channel"],account_display_name=item["account_display_name"],row_key=item["row_key"])
                    enriched.append(order)
                else: enriched.append(item)
            rows={**rows,"items":enriched}
        elif view=="shipments":
            projector=getattr(self._sales,"_project_shipment_collection",None)
            if callable(projector):
                projected=[]
                for item in rows.get("items",[]):
                    if isinstance(item,dict) and item.get("channel")=="mercado_libre":
                        contents_check=getattr(self._sales,"_with_contents_check",None)
                        if callable(contents_check): item=contents_check(item,self._clock())
                        projected_item=projector({"items":[item]},item["account_key"])
                        projected.extend(projected_item.get("items",[]))
                    else: projected.append(item)
                rows={**rows,"items":projected}
        coverage=[{**a,"coverage":self._coverage(a["channel_account_key"])} for a in selected]
        # A refresh does not invalidate an existing local snapshot; coverage carries freshness.
        trustworthy={ch:all(bool(a["coverage"]["last_success_at"])
                            for a in coverage if a["channel"]==ch)
                     for ch in ("mercado_libre","paris")}
        raw_summary=(self._repo.summary(selected,now=self._clock()) if callable(getattr(self._repo,"summary",None)) else {})
        platform_counts={ch:(raw_summary.get("platform_counts",{}).get(ch) if trustworthy[ch] and any(a["channel"]==ch for a in selected) else None)
                         for ch in ("mercado_libre","paris")}
        all_trustworthy=all(trustworthy[ch] for ch in {a["channel"] for a in selected})
        deadline_trustworthy=all(trustworthy[ch] for ch in {a["channel"] for a in selected
                                                            if a["channel"] in {"mercado_libre","paris"}})
        summary={"pending_orders":raw_summary.get("pending_orders") if all_trustworthy else None,
                 "platform_counts":platform_counts,
                 "overdue_orders":raw_summary.get("overdue_orders") if deadline_trustworthy else None,
                 "due_soon_orders":raw_summary.get("due_soon_orders") if deadline_trustworthy else None,
                 "unknown_orders":raw_summary.get("unknown_orders") if all_trustworthy else None,
                 "deadline_scope":raw_summary.get("deadline_scope","none")}
        return {**rows,"page":page,"page_size":page_size,"coverage":coverage,"summary":summary}

    def order_detail(self, context: ExecutionContext, order_id: str, *, account_key: str) -> dict[str, Any]:
        account=self._accounts.get_account(account_key) if callable(getattr(self._accounts,"get_account",None)) else None
        if account is None or account.status is not ChannelAccountStatus.ENABLED: raise NotFoundError("Sales account was not found")
        if context.actor.startswith("machine:") and account.channel is Channel.PARIS: raise PermissionDeniedError("Machine credentials cannot read Paris Sales")
        self._sales._require_identity(context,"read",account_key)
        if account.channel is Channel.MERCADO_LIBRE:
            result=self._sales.detail(context,account_key,order_id)
        else:
            result=self._repo.order_detail(account_key,order_id)
        if result is None: raise NotFoundError("Sales order was not found",details={"reason":"order_not_found"})
        account=next((a for a in self._accounts_for(context,account_key=account_key)),None)
        if account is None: raise NotFoundError("Sales order was not found",details={"reason":"order_not_found"})
        result["order"].update(channel=account["channel"],account_key=account_key)
        return result
