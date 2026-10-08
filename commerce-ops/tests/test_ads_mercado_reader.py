from __future__ import annotations

import json
from datetime import date
from urllib.parse import parse_qs, urlsplit

import pytest

from commerce_ops.adapters.channel.credential_injection import MercadoStringTokenProvider
from commerce_ops.application.contracts.errors import NotFoundError, PermissionDeniedError
from commerce_ops.application.channel.accounts import Channel, ChannelAccount
from commerce_ops.infrastructure.ads.mercado_reader import MercadoAdsReader, MercadoAdsReaderError
from mercado_ops.adapters.v2.transport import FakeHttpTransport


class Resolver:
    def __init__(self, token: str = "fake-token") -> None:
        self.token = token
        self.refs: list[str] = []

    def token_for(self, ref: str):
        self.refs.append(ref)
        from commerce_ops.infrastructure.credentials import MercadoToken

        return MercadoToken(access_token=self.token)


def account(*, config_profile=None, channel=Channel.MERCADO_LIBRE) -> ChannelAccount:
    from datetime import datetime, timezone

    return ChannelAccount(
        channel=channel,
        channel_account_key="mlc-shop-1",
        display_name="Synthetic MLC shop",
        credential_ref="synthetic-credential-ref",
        config_profile=config_profile or {"site_id": "MLC"},
        created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )


def response(body: object, status: int = 200):
    return (status, {"content-type": "application/json"}, json.dumps(body).encode())


def reader(responses: list[object], resolver: Resolver | None = None):
    resolver = resolver or Resolver()
    transport = FakeHttpTransport(responses=responses)
    return MercadoAdsReader(
        token_provider=MercadoStringTokenProvider(resolver),
        transport=transport,
        today_provider=lambda: date(2026, 10, 8),
    ), resolver, transport


def test_campaign_list_is_paged_and_returns_only_normalized_fields() -> None:
    campaign = {
        "id": 1,
        "name": "Synthetic campaign",
        "status": "paused",
        "budget": 0,
        "currency_id": "CLP",
        "roas_target": None,
        "strategy": "VISIBILITY",
        "metrics": {"clicks": 0, "cost": None, "roas": 0},
        "private_extra": "must not escape",
    }
    reader_, resolver, transport = reader(
        [
            response({"advertisers": [{"advertiser_id": 7, "site_id": "MLC"}]}),
            response({"paging": {"offset": 0, "total": 2, "limit": 1}, "results": [campaign]}),
            response({"paging": {"offset": 1, "total": 2, "limit": 1}, "results": [{"id": 2, "name": "second"}]}),
            response([]),
        ]
    )

    report = reader_.fetch(account(), date_from="2026-10-01", date_to="2026-10-08")

    assert report["advertiser_id"] == "7"
    assert [row["id"] for row in report["campaigns"]] == ["1", "2"]
    assert report["campaigns"][0]["budget"] == 0
    assert report["campaigns"][0]["roas_target"] is None
    assert report["campaigns"][0]["metrics"] == {"clicks": 0, "cost": None, "roas": 0}
    assert "private_extra" not in report["campaigns"][0]
    assert resolver.refs == ["synthetic-credential-ref"]
    assert all(call["method"] == "GET" for call in transport.calls)
    queries = [parse_qs(urlsplit(call["url"]).query) for call in transport.calls]
    assert [query.get("offset") for query in queries[1:3]] == [["0"], ["1"]]


@pytest.mark.parametrize("wrapped_daily", [False, True])
def test_campaign_detail_is_verified_then_groups_members_and_daily_are_returned(wrapped_daily: bool) -> None:
    daily_rows = [{"date": "2026-10-08", "clicks": 0, "cost": None, "roas": 0, "acos": None}]
    reader_, _, transport = reader(
        [
            response({"advertisers": [{"advertiser_id": 7, "site_id": "MLC"}]}),
            response({"paging": {"offset": 0, "total": 1, "limit": 50}, "results": [{"id": 11, "name": "Campaign"}]}),
            response({"id": 11, "name": "Campaign", "status": "active", "budget": 0, "currency_id": "CLP", "metrics": {"clicks": 0}}),
            response({"paging": {"offset": 0, "total": 1, "limit": 50}, "results": [{"id": 21, "campaign_id": 11, "advertiser_id": 7, "ad_group_type": "FAMILY", "ad_group_external_id": "family-1", "title": "Family", "status": "ACTIVE", "metrics": {"prints": 2}}]}),
            response({"paging": {"offset": 0, "total": 1, "limit": 50}, "results": [{"item_id": "MLC100", "campaign_id": 11, "ad_group_id": 21, "title": "Item", "status": "active", "price": 0, "currency_id": "CLP", "metrics": {"clicks": 0}}]}),
            response({"id": "MLC100", "secure_thumbnail": "https://http2.mlstatic.com/image-I.jpg", "thumbnail": "http://http2.mlstatic.com/image-I.jpg", "permalink": "https://articulo.mercadolibre.cl/MLC-100"}),
            response({"results": daily_rows} if wrapped_daily else daily_rows),
        ]
    )

    report = reader_.fetch(account(), date_from="2026-10-01", date_to="2026-10-08", campaign_id="11")

    assert report["campaign_id"] == "11"
    assert report["currency_id"] == "CLP"
    assert report["campaigns"] == [{"id": "11", "name": "Campaign", "status": "active", "budget": 0, "roas_target": None, "strategy": None, "currency_id": "CLP", "metrics": {"clicks": 0}}]
    assert report["groups"][0] == {"id": "21", "campaign_id": "11", "type": "FAMILY", "external_id": "family-1", "name": "Family", "status": "ACTIVE", "metrics": {"prints": 2}}
    assert report["items"][0]["id"] == "MLC100"
    assert report["items"][0]["price"] == 0
    assert report["items"][0]["thumbnail"] == "https://http2.mlstatic.com/image-I.jpg"
    assert report["daily"] == [{"date": "2026-10-08", "campaign_id": "11", "metrics": {"clicks": 0, "cost": None, "roas": 0, "acos": None}}]
    assert all(call["method"] == "GET" for call in transport.calls)
    assert urlsplit(transport.calls[2]["url"]).path.endswith("/campaigns/11")
    assert urlsplit(transport.calls[-1]["url"]).path.endswith("/campaigns/11")


def test_selected_campaign_must_be_in_current_account_before_detail_request() -> None:
    reader_, _, transport = reader(
        [
            response({"advertisers": [{"advertiser_id": 7, "site_id": "MLC"}]}),
            response({"paging": {"offset": 0, "total": 0, "limit": 50}, "results": []}),
        ]
    )

    with pytest.raises(NotFoundError) as exc:
        reader_.fetch(account(), date_from="2026-10-01", date_to="2026-10-08", campaign_id="other-shop-campaign")

    assert len(transport.calls) == 2
    assert "other-shop-campaign" not in str(exc.value)


def test_selected_campaign_waits_for_complete_campaign_pagination() -> None:
    reader_, _, transport = reader(
        [
            response({"advertisers": [{"advertiser_id": 7, "site_id": "MLC"}]}),
            response({"paging": {"offset": 0, "total": 2, "limit": 1}, "results": [{"id": 11}]}),
            response({"error": "details must never be queried after incomplete owner search"}, status=503),
        ]
    )

    with pytest.raises(MercadoAdsReaderError) as exc:
        reader_.fetch(account(), date_from="2026-10-01", date_to="2026-10-08", campaign_id="11")

    assert exc.value.code == "campaign_list_incomplete"
    assert len(transport.calls) == 3
    assert all("/campaigns/11?" not in call["url"] for call in transport.calls)


def test_refuses_other_site_and_ambiguous_advertisers_without_guessing() -> None:
    reader_, _, transport = reader([response({"advertisers": [{"advertiser_id": 8, "site_id": "MLA"}]})])

    with pytest.raises(MercadoAdsReaderError) as exc:
        reader_.fetch(account(), date_from="2026-10-01", date_to="2026-10-08")

    assert exc.value.code == "advertiser_not_found"
    assert len(transport.calls) == 1

    ambiguous, _, ambiguous_transport = reader(
        [response({"advertisers": [{"advertiser_id": 8, "site_id": "MLC"}, {"advertiser_id": 9, "site_id": "MLC"}]})]
    )
    with pytest.raises(MercadoAdsReaderError) as ambiguous_exc:
        ambiguous.fetch(account(), date_from="2026-10-01", date_to="2026-10-08")
    assert ambiguous_exc.value.code == "ambiguous_advertiser"
    assert len(ambiguous_transport.calls) == 1


def test_rejects_group_rows_from_another_advertiser_before_member_lookup() -> None:
    reader_, _, transport = reader(
        [
            response({"advertisers": [{"advertiser_id": 7, "site_id": "MLC"}]}),
            response({"paging": {"offset": 0, "total": 1, "limit": 50}, "results": [{"id": 11}]}),
            response({"id": 11, "advertiser_id": 7}),
            response({"paging": {"offset": 0, "total": 1, "limit": 50}, "results": [{"id": 21, "campaign_id": 11, "advertiser_id": 999}]}),
        ]
    )

    with pytest.raises(PermissionDeniedError):
        reader_.fetch(account(), date_from="2026-10-01", date_to="2026-10-08", campaign_id="11")

    assert len(transport.calls) == 4


def test_campaign_group_search_is_unfiltered_and_skips_other_or_unscoped_groups() -> None:
    reader_, _, transport = reader(
        [
            response({"advertisers": [{"advertiser_id": 7, "site_id": "MLC"}]}),
            response({"paging": {"offset": 0, "total": 1, "limit": 50}, "results": [{"id": 11}]}),
            response({"id": 11, "advertiser_id": 7}),
            response({"paging": {"offset": 0, "total": 3, "limit": 50}, "results": [
                {"id": 21, "campaign_id": 11, "advertiser_id": 7},
                {"id": 22, "campaign_id": 99, "advertiser_id": 7},
                {"id": 23, "advertiser_id": 7},
            ]}),
            response({"paging": {"offset": 0, "total": 0, "limit": 50}, "results": []}),
            response([]),
        ]
    )

    report = reader_.fetch(account(), date_from="2026-10-01", date_to="2026-10-08", campaign_id="11")

    assert [group["id"] for group in report["groups"]] == ["21"]
    assert "filters[campaigns]" not in parse_qs(urlsplit(transport.calls[3]["url"]).query)
    assert "广告组缺少所属活动信息" in " ".join(report["warnings"])


def test_strict_pagination_metadata_and_rows_never_claim_complete_empty_results() -> None:
    for body in ({"results": []}, {"results": [], "paging": {}},
                 {"results": [], "paging": {"offset": False, "limit": 50, "total": 0}},
                 {"results": [], "paging": {"offset": 0, "limit": 50, "total": True}}):
        reader_, _, _ = reader([
            response({"advertisers": [{"advertiser_id": 7, "site_id": "MLC"}]}),
            response(body),
        ])
        with pytest.raises(MercadoAdsReaderError):
            reader_.fetch(account(), date_from="2026-10-01", date_to="2026-10-08")


def test_campaign_not_found_and_account_mismatch_are_application_errors() -> None:
    missing, _, _ = reader([
        response({"advertisers": [{"advertiser_id": 7, "site_id": "MLC"}]}),
        response({"paging": {"offset": 0, "total": 0, "limit": 50}, "results": []}),
    ])
    with pytest.raises(NotFoundError):
        missing.fetch(account(), date_from="2026-10-01", date_to="2026-10-08", campaign_id="11")

    mismatch, _, _ = reader([
        response({"advertisers": [{"advertiser_id": 7, "site_id": "MLC"}]}),
        response({"paging": {"offset": 0, "total": 1, "limit": 50}, "results": [{"id": 11}]}),
        response({"id": 11, "advertiser_id": 99}),
    ])
    with pytest.raises(PermissionDeniedError):
        mismatch.fetch(account(), date_from="2026-10-01", date_to="2026-10-08", campaign_id="11")


def test_invalid_metrics_are_left_blank_and_warning_is_safe_chinese() -> None:
    reader_, _, _ = reader([
        response({"advertisers": [{"advertiser_id": 7, "site_id": "MLC"}]}),
        response({"paging": {"offset": 0, "total": 1, "limit": 50}, "results": [
            {"id": 11, "budget": "NaN", "metrics": {"clicks": "Infinity", "cost": "USD?"}},
        ]}),
    ])

    report = reader_.fetch(account(), date_from="2026-10-01", date_to="2026-10-08")

    assert report["campaigns"][0]["budget"] is None
    assert report["campaigns"][0]["metrics"] == {"clicks": None, "cost": None}
    assert report["warnings"] == ["部分数值格式无效，已留空。"]


def test_rejects_unbounded_dates_and_non_mercado_accounts_before_network() -> None:
    reader_, _, transport = reader([])

    with pytest.raises(MercadoAdsReaderError):
        reader_.fetch(account(), date_from="2026-07-01", date_to="2026-10-08")
    with pytest.raises(MercadoAdsReaderError):
        reader_.fetch(account(config_profile={"site_id": "MLA"}), date_from="2026-10-01", date_to="2026-10-08")
    with pytest.raises(MercadoAdsReaderError):
        reader_.fetch(account(channel=Channel.PARIS), date_from="2026-10-01", date_to="2026-10-08")

    assert transport.calls == []


def test_total_call_cap_returns_partial_warnings_instead_of_claiming_completeness() -> None:
    reader_, _, transport = reader(
        [
            response({"advertisers": [{"advertiser_id": 7, "site_id": "MLC"}]}),
            response({"paging": {"offset": 0, "total": 1, "limit": 50}, "results": [{"id": 11}]}),
            response({"id": 11, "advertiser_id": 7}),
            response({"paging": {"offset": 0, "total": 1, "limit": 50}, "results": [{"id": 21, "campaign_id": 11, "advertiser_id": 7}]}),
        ]
    )
    capped = MercadoAdsReader(
        token_provider=reader_._token_provider,
        transport=transport,
        max_calls=4,
        today_provider=lambda: date(2026, 10, 8),
    )

    report = capped.fetch(account(), date_from="2026-10-01", date_to="2026-10-08", campaign_id="11")

    assert report["groups"][0]["id"] == "21"
    assert report["items"] == []
    assert "读取达到单次请求数量限制，结果可能不完整。" in report["warnings"]
    assert len(transport.calls) == 4


def test_http_error_is_redacted_and_reader_never_retries_or_sends_non_get() -> None:
    secret = "test-token-that-must-not-leak"
    reader_, _, transport = reader(
        [response({"advertisers": []}, status=403)], Resolver(secret)
    )

    with pytest.raises(MercadoAdsReaderError) as exc:
        reader_.fetch(account(), date_from="2026-10-01", date_to="2026-10-08")

    assert exc.value.code == "upstream_http_error"
    assert secret not in str(exc.value)
    assert len(transport.calls) == 1
    assert transport.calls[0]["method"] == "GET"
