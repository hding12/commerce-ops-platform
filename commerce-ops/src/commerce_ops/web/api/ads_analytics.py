"""广告持久化分析入口；刷新只排队，渠道只读采集在独立 Worker 执行。"""
from typing import Literal
from fastapi import Depends, Query
from fastapi.responses import Response, JSONResponse
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict, Field
from commerce_ops.application.contracts import ExecutionContext
from commerce_ops.application.ads.export_service import export_analytics
from ..deps import web_execution_context

class RefreshRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_key: str = Field(min_length=1, max_length=200)
    date_from: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    date_to: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")


def add_analytics_routes(router, services):
    analytics = getattr(services, "analytics", None)
    if analytics is None:
        return

    @router.get("/analytics")
    def report(account_key: str, date_from: str, date_to: str,
               scope_key: str = "store", version: int | None = Query(None, ge=1),
               view: Literal["groups", "items"] = "groups",
               context: ExecutionContext = Depends(web_execution_context)):
        return JSONResponse({"data": jsonable_encoder(analytics.report(context, account_key, date_from=date_from,
                date_to=date_to, scope_key=scope_key, version=version, view=view))}, headers={"Cache-Control": "private, no-store"})

    @router.post("/analytics/refresh", status_code=202)
    def refresh(body: RefreshRequest, context: ExecutionContext = Depends(web_execution_context)):
        return {"data": analytics.enqueue_refresh(context, body.account_key,
                date_from=body.date_from, date_to=body.date_to)}

    @router.get("/analytics/export")
    def export(account_key: str, date_from: str, date_to: str,
               scope_key: str = "store", version: int = Query(..., ge=1),
               view: Literal["groups", "items"] = "groups",
               kind: Literal["table", "daily"] = "table",
               format: Literal["csv", "json"] = "csv", search: str = Query("", max_length=200),
               sort: str = "spend", ascending: bool = False,
               status_filter: Literal["all", "active", "paused"] = "all",
               performance_filter: Literal["all", "spend_no_revenue", "roas_below"] = "all",
               roas_below: float = Query(1, gt=0, le=1_000_000),
               entity_key: list[str] | None = Query(None),
               context: ExecutionContext = Depends(web_execution_context)):
        report = analytics.report(context, account_key, date_from=date_from, date_to=date_to,
                                  scope_key=scope_key, version=version, view=view)
        if kind == "daily":
            report = {**report, "daily": [row for row in report.get("daily", []) if date_from <= row["date"] <= date_to]}
        content = export_analytics(report, kind=kind, format=format, search=search,
                                   sort=sort, ascending=ascending, status_filter=status_filter,
                                   performance_filter=performance_filter, roas_below=roas_below, entity_keys=entity_key)
        return Response(content, media_type="application/json" if format == "json" else "text/csv; charset=utf-8",
                        headers={"Cache-Control": "private, no-store", "Content-Disposition": f'attachment; filename="ads-{kind}-v{version}.{format}"'})
