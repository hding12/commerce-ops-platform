"""Authorized cross-account local Sales workbench queries."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from datetime import date
from typing import Any, Callable

from commerce_ops.application.contracts import ExecutionContext
from commerce_ops.application.contracts.dto import utc_now
from commerce_ops.application.channel.accounts import Channel, ChannelAccountStatus
from commerce_ops.application.contracts.errors import InvalidArgumentError, NotFoundError, PermissionDeniedError


class SalesWorkbenchService:
    def __init__(self, *, accounts: object, sales_service: object, repository: object,
                 clock: Callable[[], datetime] = utc_now) -> None:
        self._accounts, self._sales, self._repo, self._clock = accounts, sales_service, repository, clock

    def _accounts_for(self, context: ExecutionContext, channel: str | None = None,
                      account_key: str | None = None) -> list[dict[str, str]]:
        if context.actor.startswith("machine:") and channel == "paris":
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
            if context.actor.startswith("machine:") and normalized=="paris": continue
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
