from __future__ import annotations

import json
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlsplit

import pytest

from commerce_ops.application.channel.accounts import Channel, ChannelAccount, ChannelAccountStatus
from commerce_ops.infrastructure.ads.snapshot_exporter import MercadoAdsSnapshotExporter, SnapshotExportError
from mercado_ops.adapters.v2.transport import HttpExchange, HttpFailure


class TokenProvider:
    def __init__(self, token: str = "synthetic-token"):
        self.token = token
        self.refs: list[str] = []

    def token_for(self, credential_ref: str) -> str:
        self.refs.append(credential_ref)
        return self.token


def synthetic_account(advertiser_id=None) -> ChannelAccount:
    profile = {"site_id": "MLC"}
    if advertiser_id is not None:
        profile["advertiser_id"] = advertiser_id
    return ChannelAccount(
        channel=Channel.MERCADO_LIBRE,
        channel_account_key="test-ads-account",
        display_name="Synthetic Ads Account",
        status=ChannelAccountStatus.ENABLED,
        credential_ref="credential-test-ref",
        config_profile=profile,
    )


class SnapshotTransport:
    def __init__(self):
        self.calls: list[tuple[str, str, dict[str, str], bytes | None]] = []

    def request(self, method, url, *, headers, body_bytes, timeout_seconds=None):
        self.calls.append((method, url, dict(headers), body_bytes))
        parsed = urlsplit(url)
        path, query = parsed.path, parse_qs(parsed.query)
        if path == "/advertising/advertisers":
            body = {"advertisers": [{"advertiser_id": 71, "site_id": "MLC", "advertiser_name": "Synthetic advertiser", "account_name": "Synthetic account", "private_unapproved_field": "discard"}]}
        elif path.endswith("/product_ads/campaigns/search"):
            body = {"results": [{"id": 10, "name": "Synthetic campaign", "status": "active", "campaign_id": 10, "advertiser_id": 71, "private_unapproved_field": "discard"}], "paging": {"offset": int(query["offset"][0]), "limit": int(query["limit"][0]), "total": 1}}
        elif path.endswith("/product_ads/ad_groups/search"):
            body = {"results": [{"id": 20, "campaign_id": 10, "advertiser_id": 71, "current_advertiser_id": 71, "original_advertiser_id": 72, "title": "Synthetic group", "status": "active"}], "paging": {"offset": int(query["offset"][0]), "limit": int(query["limit"][0]), "total": 1}}
        elif path.endswith("/product_ads/campaigns/10"):
            body = {"results": [{"date": "2026-09-01", "clicks": 2, "prints": 4, "impression_share": 0, "top_impression_share": 0.37, "lost_impression_share_by_budget": None, "lost_impression_share_by_ad_rank": 0.25, "acos_benchmark": 0.15, "unapproved_metric": "discard"}]}
        elif path.endswith("/campaigns/10/ad_groups/metrics"):
            assert query["date_from"][0] == query["date_to"][0] == "2026-09-01"
            body = [{"date": "2026-09-01", "results": [{"id": 20, "campaign_id": 10, "clicks": 5, "unknown_metric": 999}]}]
        elif path.endswith("/ad_groups/20/ads"):
            row = {"item_id": "MLC123", "campaign_id": 10, "ad_group_id": 20, "title": "Synthetic item", "status": "active", "price": 10, "permalink": "https://example.invalid/item", "private_field": "discard"}
            if "metrics" in query:
                assert query["date_from"][0] == query["date_to"][0] == "2026-09-01"
                row["clicks"] = 1
            body = {"results": [row], "paging": {"offset": int(query["offset"][0]), "limit": int(query["limit"][0]), "total": 1}}
        else:
            raise AssertionError(f"unexpected synthetic path: {path}")
        return HttpExchange(status=200, headers={"content-type": "application/json"}, body_bytes=json.dumps(body).encode())


def exporter(transport, *, max_calls=10_000):
    return MercadoAdsSnapshotExporter(
        TokenProvider(), transport, clock=lambda: datetime(2026, 9, 2, tzinfo=timezone.utc),
        max_calls=max_calls, max_seconds=60,
    )


def collect(exporter, *, check_access=lambda: None, cancelled=lambda: False):
    progress = []
    snapshot = exporter.collect(
        synthetic_account(), date_from="2026-09-01", date_to="2026-09-01",
        on_progress=progress.append, check_access=check_access, cancelled=cancelled,
    )
    return snapshot, progress


def test_snapshot_export_preserves_daily_attribution_raw_health_and_safe_audits():
    transport = SnapshotTransport()
    snapshot, progress = collect(exporter(transport))

    assert snapshot["schema_version"] == 2
    assert snapshot["status"] == "SUCCESS"
    assert snapshot["snapshot_metadata"]["channel_account_key"] == "test-ads-account"
    assert snapshot["snapshot_metadata"]["store_key"] == "test-ads-account"
    assert snapshot["snapshot_metadata"]["advertiser_id"] == 71
    assert snapshot["snapshot_metadata"]["raw_response_bodies_included"] is False
    assert snapshot["raw_responses"] == []
    assert snapshot["collector_errors"] == []
    assert snapshot["campaign_daily_metric_observations"][0]["metric_date"] == "2026-09-01"
    assert snapshot["ad_group_state_observations"][0]["original_advertiser_id"] == 72
    campaign = snapshot["campaign_daily_metric_observations"][0]
    assert campaign["impression_share_api_raw"] == 0
    assert campaign["top_impression_share_api_raw"] == 0.37
    assert campaign["lost_impression_share_by_budget_api_raw"] is None
    assert campaign["lost_impression_share_by_ad_rank_api_raw"] == 0.25
    assert campaign["acos_benchmark_api_raw"] == 0.15
    assert "impression_share" not in campaign
    assert "unapproved_metric" not in campaign
    assert "private_unapproved_field" not in snapshot["advertiser_state_observations"][0]
    assert snapshot["ad_daily_metric_observations"][0]["observed_at_utc"]
    assert snapshot["ad_daily_metric_observations"][0]["request_id"]
    assert all(audit["method"] == "GET" for audit in snapshot["api_request_audits"])
    assert all("path" not in audit and "query_params" not in audit for audit in snapshot["api_request_audits"])
    assert progress[-1]["type"] == "progress"
    assert progress[-1]["requests"] == len(transport.calls)
    assert all(method == "GET" and body is None for method, _, _, body in transport.calls)
    assert all(urlsplit(url).netloc == "api.mercadolibre.com" for _, url, _, _ in transport.calls)
    assert all("Authorization" in headers for _, _, headers, _ in transport.calls)


def test_access_revocation_terminates_before_another_request():
    transport = SnapshotTransport()
    checks = 0

    def check_access():
        nonlocal checks
        checks += 1
        if checks == 5:
            raise PermissionError("synthetic revoked")

    with pytest.raises(PermissionError, match="synthetic revoked"):
        collect(exporter(transport), check_access=check_access)
    assert len(transport.calls) == 2


def test_cancel_stops_before_network_call():
    transport = SnapshotTransport()
    with pytest.raises(SnapshotExportError) as exc:
        collect(exporter(transport), cancelled=lambda: True)
    assert exc.value.code == "cancelled"
    assert transport.calls == []


def test_call_budget_is_a_safe_error_and_never_returns_false_complete():
    transport = SnapshotTransport()
    with pytest.raises(SnapshotExportError) as exc:
        collect(exporter(transport, max_calls=2))
    assert exc.value.code == "call_budget_exceeded"
    assert len(transport.calls) == 2


def test_campaign_pagination_uses_each_page_before_export_can_complete():
    class TwoCampaignPages(SnapshotTransport):
        def request(self, method, url, *, headers, body_bytes, timeout_seconds=None):
            if urlsplit(url).path.endswith("/product_ads/campaigns/search"):
                self.calls.append((method, url, dict(headers), body_bytes))
                query = parse_qs(urlsplit(url).query)
                offset = int(query["offset"][0])
                campaign_id = 10 if offset == 0 else 11
                body = {"results": [{"id": campaign_id, "name": "Synthetic campaign", "status": "active"}], "paging": {"offset": offset, "limit": int(query["limit"][0]), "total": 2}}
                return HttpExchange(status=200, headers={}, body_bytes=json.dumps(body).encode())
            return super().request(method, url, headers=headers, body_bytes=body_bytes, timeout_seconds=timeout_seconds)

    transport = TwoCampaignPages()
    with pytest.raises(SnapshotExportError) as exc:
        collect(exporter(transport, max_calls=3))
    assert exc.value.code == "call_budget_exceeded"
    campaign_pages = [parse_qs(urlsplit(url).query)["offset"][0] for _, url, _, _ in transport.calls if urlsplit(url).path.endswith("/product_ads/campaigns/search")]
    assert campaign_pages == ["0", "1"]


def test_cross_advertiser_rows_are_rejected_before_being_exported():
    class WrongAdvertiserTransport(SnapshotTransport):
        def request(self, method, url, *, headers, body_bytes, timeout_seconds=None):
            if urlsplit(url).path.endswith("/product_ads/campaigns/search"):
                self.calls.append((method, url, dict(headers), body_bytes))
                body = {"results": [{"id": 10, "current_advertiser_id": 999, "original_advertiser_id": 71}], "paging": {"offset": 0, "limit": 100, "total": 1}}
                return HttpExchange(status=200, headers={}, body_bytes=json.dumps(body).encode())
            return super().request(method, url, headers=headers, body_bytes=body_bytes, timeout_seconds=timeout_seconds)

    with pytest.raises(SnapshotExportError) as exc:
        collect(exporter(WrongAdvertiserTransport()))
    assert exc.value.code == "advertiser_scope_mismatch"


def test_discovery_must_match_account_advertiser_binding():
    transport = SnapshotTransport()
    progress = []
    adapter = exporter(transport)
    with pytest.raises(SnapshotExportError) as exc:
        adapter.collect(
            synthetic_account(advertiser_id="72"), date_from="2026-09-01", date_to="2026-09-01",
            on_progress=progress.append, check_access=lambda: None, cancelled=lambda: False,
        )
    assert exc.value.code == "advertiser_scope_mismatch"
    assert len(transport.calls) == 1


def test_malicious_returned_campaign_id_is_rejected_before_it_becomes_a_request_path():
    class MaliciousCampaignTransport(SnapshotTransport):
        def request(self, method, url, *, headers, body_bytes, timeout_seconds=None):
            if urlsplit(url).path.endswith("/product_ads/campaigns/search"):
                self.calls.append((method, url, dict(headers), body_bytes))
                body = {"results": [{"id": "10?other=host", "name": "Synthetic", "advertiser_id": 71}], "paging": {"offset": 0, "limit": 100, "total": 1}}
                return HttpExchange(status=200, headers={}, body_bytes=json.dumps(body).encode())
            return super().request(method, url, headers=headers, body_bytes=body_bytes, timeout_seconds=timeout_seconds)

    transport = MaliciousCampaignTransport()
    with pytest.raises(SnapshotExportError) as exc:
        collect(exporter(transport))
    assert exc.value.code == "invalid_entity_id"
    assert len(transport.calls) == 2


def test_non_finite_json_number_is_rejected_without_exposing_payload():
    class NonFiniteTransport:
        def request(self, method, url, *, headers, body_bytes, timeout_seconds=None):
            return HttpExchange(
                status=200, headers={},
                body_bytes=b'{"advertisers":[{"advertiser_id":71,"site_id":"MLC"}],"value":NaN}',
            )

    with pytest.raises(SnapshotExportError) as exc:
        collect(exporter(NonFiniteTransport()))
    assert exc.value.code == "invalid_upstream_response"
    assert "NaN" not in str(exc.value)


def test_exponent_overflow_is_rejected_before_export_payload_is_returned():
    class OverflowTransport(SnapshotTransport):
        def request(self, method, url, *, headers, body_bytes, timeout_seconds=None):
            if urlsplit(url).path.endswith("/product_ads/campaigns/10"):
                self.calls.append((method, url, dict(headers), body_bytes))
                return HttpExchange(status=200, headers={}, body_bytes=b'{"results":[{"date":"2026-09-01","clicks":1e999}]}')
            return super().request(method, url, headers=headers, body_bytes=body_bytes, timeout_seconds=timeout_seconds)

    with pytest.raises(SnapshotExportError) as exc:
        collect(exporter(OverflowTransport()))
    assert exc.value.code == "non_finite_number"


def test_arbitrary_campaign_path_and_query_are_rejected_before_transport(monkeypatch):
    import commerce_ops.infrastructure.ads.snapshot_exporter as snapshot_module

    transport = SnapshotTransport()

    def malicious_collector(request, *, client, now):
        return client.campaign_detail(
            "MLC", "10/../../evil?other=host", date_from="2026-09-01", date_to="2026-09-01",
            metrics="clicks", aggregation_type="DAILY",
        )

    monkeypatch.setattr(snapshot_module, "build_ads_snapshot", malicious_collector)
    with pytest.raises(SnapshotExportError) as exc:
        collect(exporter(transport))
    assert exc.value.code == "unsupported_resource"
    assert transport.calls == []


def test_upstream_401_does_not_leak_body_token_or_workspace_details():
    class UnauthorizedTransport:
        def request(self, method, url, *, headers, body_bytes, timeout_seconds=None):
            raise HttpFailure(401, b"Bearer secret-do-not-leak /private/workspace/state")

    with pytest.raises(SnapshotExportError) as exc:
        collect(exporter(UnauthorizedTransport()))
    assert exc.value.code == "upstream_http_error"
    assert "secret" not in str(exc.value)
    assert "workspace" not in str(exc.value)


def test_legacy_workspace_is_only_an_ignored_sentinel_and_never_a_request_target(monkeypatch):
    import mercado_ops.meli.ads_api

    monkeypatch.setattr(
        mercado_ops.meli.ads_api,
        "meli_get_response",
        lambda *_args, **_kwargs: pytest.fail("legacy workspace client must not be called"),
    )
    transport = SnapshotTransport()
    collect(exporter(transport))
    assert all(url.startswith("https://api.mercadolibre.com/advertising/") for _, url, _, _ in transport.calls)
    assert all("__commerce_ops_no_workspace_io__" not in url for _, url, _, _ in transport.calls)


def test_attachment_state_fields_are_retained_without_raw_bodies():
    source={"snapshot_metadata":{},"status":"SUCCESS"}
    from commerce_ops.infrastructure.ads.snapshot_exporter import _ARRAY_KEYS
    source.update({key:[] for key in _ARRAY_KEYS})
    source["ad_group_state_observations"]=[{"ad_group_id":1,"permalink":"https://example.invalid/item","tags":["synthetic"]}]
    source["ad_state_observations"]=[{"item_id":"MLC123","metrics":{"clicks":0,"private_field":"discard"}}]
    projected=MercadoAdsSnapshotExporter._project_snapshot(source)
    assert projected["ad_group_state_observations"][0]["tags"]==["synthetic"]
    assert projected["ad_group_state_observations"][0]["permalink"]=="https://example.invalid/item"
    assert projected["ad_state_observations"][0]["metrics"]=={"clicks":0}


def test_zero_current_advertiser_only_allowed_for_explicitly_scoped_group_search():
    from commerce_ops.infrastructure.ads.snapshot_exporter import _AbortCollection
    path="/advertising/MLC/advertisers/71/product_ads/ad_groups/search"
    body={"results":[{"id":20,"advertiser_id":71,"current_advertiser_id":0}]}
    assert MercadoAdsSnapshotExporter._validate_response_scope(path,body,"71")=="71"
    for row in ({"id":20,"advertiser_id":99,"current_advertiser_id":0},
                {"id":20,"current_advertiser_id":0},
                {"id":20,"advertiser_id":71,"current_advertiser_id":99}):
        with pytest.raises(_AbortCollection):
            MercadoAdsSnapshotExporter._validate_response_scope(path,{"results":[row]},"71")
