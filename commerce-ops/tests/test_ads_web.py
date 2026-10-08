from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient

from commerce_ops.application.contracts import PermissionDeniedError, Role
from commerce_ops.web import FixedUserAccessResolver, X_AUTHENTICATED_USER, create_app
from commerce_ops.web.api.ads import create_ads_router
from commerce_ops.web.pages.ads import create_ads_pages

SECRET = "ads-web-test-secret-0123456789abcdef"
USERS = {"alice": Role.ADMIN, "bob": Role.VIEWER}


class ReadService:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    def accounts(self, context: object) -> list[dict[str, str]]:
        self.calls.append(("accounts", (context,), {}))
        return [{"channel_account_key": "mercado-main", "display_name": "Mercado 主账号"}]

    def report(self, context: object, account_key: str, **query: Any) -> dict[str, Any]:
        self.calls.append(("report", (context, account_key), query))
        return {
            "channel_account_key": account_key,
            "date_from": query["date_from"],
            "date_to": query["date_to"],
            "campaign_id": query["campaign_id"],
            "status": "fresh",
            "campaigns": [],
            "groups": [],
            "items": [],
            "daily": [],
            "warnings": [],
        }

    def export_csv(self, context: object, account_key: str, **query: Any) -> str:
        self.calls.append(("export_csv", (context, account_key), query))
        return "status,date_from,date_to\nfresh,2026-10-01,2026-10-07\n"


def build_client(service: ReadService, *, user: str | None = "alice") -> TestClient:
    app = create_app(
        resolve_user_role=FixedUserAccessResolver(dict(USERS)),
        csrf_secret=SECRET,
        trusted_proxy_hosts={"testclient", "127.0.0.1"},
        allowed_hosts={"testserver"},
        ads_services=service,
    )
    headers = {X_AUTHENTICATED_USER: user} if user else None
    return TestClient(app, headers=headers)


def test_ads_read_routes_forward_context_and_current_filters() -> None:
    service = ReadService()
    with build_client(service) as client:
        accounts = client.get("/api/ads/accounts")
        report = client.get(
            "/api/ads/report",
            params={
                "account_key": "mercado-main",
                "date_from": "2026-10-01",
                "date_to": "2026-10-07",
                "campaign_id": "campaign-42",
            },
        )
        exported = client.get(
            "/api/ads/export",
            params={
                "account_key": "mercado-main",
                "date_from": "2026-10-01",
                "date_to": "2026-10-07",
                "campaign_id": "campaign-42",
                "kind": "items",
            },
        )

    assert accounts.status_code == 200
    assert accounts.json()["data"] == [
        {"channel_account_key": "mercado-main", "display_name": "Mercado 主账号"}
    ]
    assert report.status_code == 200
    assert report.json()["data"]["campaign_id"] == "campaign-42"
    assert exported.status_code == 200
    assert exported.headers["content-type"].startswith("text/csv")
    assert "attachment" in exported.headers["content-disposition"]
    assert exported.text.startswith("status,date_from,date_to")

    assert [call[0] for call in service.calls] == ["accounts", "report", "export_csv"]
    assert service.calls[1][2] == {
        "date_from": "2026-10-01",
        "date_to": "2026-10-07",
        "campaign_id": "campaign-42",
    }
    assert service.calls[2][2] == {
        "date_from": "2026-10-01",
        "date_to": "2026-10-07",
        "campaign_id": "campaign-42",
        "kind": "items",
    }
    assert all(call[1][0].actor == "alice" for call in service.calls)


def test_ads_export_defaults_to_campaigns_and_has_no_write_routes() -> None:
    service = ReadService()
    with build_client(service) as client:
        response = client.get(
            "/api/ads/export",
            params={
                "account_key": "mercado-main",
                "date_from": "2026-10-01",
                "date_to": "2026-10-07",
            },
        )
        post_response = client.post("/api/ads/report")

    assert response.status_code == 200
    assert service.calls[0][2]["kind"] == "campaigns"
    # The security middleware rejects unsafe methods before routing when no CSRF proof is sent.
    assert post_response.status_code in {403, 405}
    assert len(service.calls) == 1


def test_ads_page_is_read_only_shell_with_navigation_link() -> None:
    service = ReadService()
    with build_client(service) as client:
        page = client.get("/ads")

    assert page.status_code == 200
    assert "最近 14 个完整自然日" in page.text
    assert "完整 JSON" in page.text
    assert "活动健康指标" in page.text
    assert "曝光" in page.text
    assert 'data-detail-view="items"' in page.text
    assert 'data-view-panel="daily" hidden' in page.text
    assert "data-export-snapshot" in page.text
    assert "全部指标" in page.text
    assert page.text.count('scope="col"') == 29
    assert "ads-campaign-expanded-row" in page.text or 'data-detail-template' in page.text
    assert "创建活动" not in page.text
    assert "启停" not in page.text
    assert 'href="/ads"' in page.text
    assert service.calls == []


def test_ads_api_requires_authenticated_identity() -> None:
    with build_client(ReadService(), user=None) as client:
        response = client.get("/api/ads/accounts")

    assert response.status_code == 401


def test_ads_permission_denial_is_returned_without_service_details() -> None:
    class DeniedService(ReadService):
        def report(self, context: object, account_key: str, **query: Any) -> dict[str, Any]:
            raise PermissionDeniedError("not permitted", details={"reason": "account_grant_required"})

    with build_client(DeniedService(), user="bob") as client:
        response = client.get(
            "/api/ads/report",
            params={"account_key": "mercado-main", "date_from": "2026-10-01", "date_to": "2026-10-07"},
        )

    assert response.status_code == 403
    assert response.json()["error"]["details"]["reason"] == "account_grant_required"


def test_ads_export_rejects_unknown_kind_without_calling_service() -> None:
    service = ReadService()
    with build_client(service) as client:
        response = client.get(
            "/api/ads/export",
            params={
                "account_key": "mercado-main",
                "date_from": "2026-10-01",
                "date_to": "2026-10-07",
                "kind": "write-everything",
            },
        )

    assert response.status_code == 400
    assert service.calls == []
