"""Read-only Web API for Mercado Libre advertising reports."""

from __future__ import annotations

from typing import Literal, Protocol, runtime_checkable

from fastapi import APIRouter, Depends, Query
from fastapi.responses import Response

from commerce_ops.application.contracts import ExecutionContext

from ..deps import web_execution_context


@runtime_checkable
class AdsReadApiService(Protocol):
    def accounts(self, context: ExecutionContext) -> list[dict[str, object]]: ...

    def report(
        self,
        context: ExecutionContext,
        account_key: str,
        *,
        date_from: str,
        date_to: str,
        campaign_id: str | None = None,
    ) -> dict[str, object]: ...

    def export_csv(
        self,
        context: ExecutionContext,
        account_key: str,
        *,
        date_from: str,
        date_to: str,
        campaign_id: str | None = None,
        kind: str = "campaigns",
    ) -> str: ...


def create_ads_router(service: AdsReadApiService) -> APIRouter:
    """Create the fixed GET-only route set; all authority stays in the service."""
    if not isinstance(service, AdsReadApiService):
        raise TypeError("service must implement AdsReadApiService")

    router = APIRouter(prefix="/api/ads", tags=["ads-read"])

    @router.get("/accounts")
    def list_ads_accounts(
        context: ExecutionContext = Depends(web_execution_context),
    ) -> dict[str, object]:
        return {"data": service.accounts(context)}

    @router.get("/report")
    def get_ads_report(
        account_key: str = Query(...),
        date_from: str = Query(...),
        date_to: str = Query(...),
        campaign_id: str | None = Query(default=None),
        context: ExecutionContext = Depends(web_execution_context),
    ) -> dict[str, object]:
        report = service.report(
            context,
            account_key,
            date_from=date_from,
            date_to=date_to,
            campaign_id=campaign_id,
        )
        return {"data": report}

    @router.get("/export")
    def export_ads_report(
        account_key: str = Query(...),
        date_from: str = Query(...),
        date_to: str = Query(...),
        campaign_id: str | None = Query(default=None),
        kind: Literal["campaigns", "groups", "items", "daily"] = Query(default="campaigns"),
        context: ExecutionContext = Depends(web_execution_context),
    ) -> Response:
        csv_text = service.export_csv(
            context,
            account_key,
            date_from=date_from,
            date_to=date_to,
            campaign_id=campaign_id,
            kind=kind,
        )
        return Response(
            content=csv_text,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="ads-{kind}.csv"'},
        )

    from .ads_snapshot import add_snapshot_route
    add_snapshot_route(router, service)
    from .ads_analytics import add_analytics_routes
    add_analytics_routes(router, service)
    return router


__all__ = ["AdsReadApiService", "create_ads_router"]
