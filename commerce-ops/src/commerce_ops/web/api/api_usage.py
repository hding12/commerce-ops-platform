"""网页管理员只读计量。"""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query

from .grant_admin import _private, browser_admin


def router_for(service):
    router = APIRouter(prefix="/api/v1/admin/api-usage")

    @router.get("")
    def report(
        ctx: Annotated[object, Depends(browser_admin)],
        analysis: bool = False,
        span: Literal["今天", "昨天", "近 7 天"] = "今天",
        shop: str = Query("", max_length=80),
        source: str = Query("", max_length=32),
        by: Literal["module", "action", "shop", "actor", "endpoint"] = "module",
        status: Literal[
            "全部任务", "需关注", "触发 429", "有重试", "缓存命中", "暂无公开榜单"
        ] = "全部任务",
        period: str = Query("", max_length=8),
        group: str = Query("", max_length=180),
        q: str = Query("", max_length=100),
        page: int = Query(1, ge=1, le=10000000),
    ):
        return _private(
            service.report(
                ctx,
                span=span,
                analysis=analysis,
                shop=shop,
                source=source,
                by=by,
                status=status,
                period=period,
                group=group,
                q=q,
                page=page,
            )
        )

    return router
