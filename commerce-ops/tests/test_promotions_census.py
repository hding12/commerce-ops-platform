import json
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from commerce_ops.adapters.channel.credential_injection import MercadoStringTokenProvider
from commerce_ops.application.channel.accounts import Channel, ChannelAccount, ChannelAccountStatus
from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import PermissionDeniedError
from commerce_ops.application.promotions_census import PromotionsCensusService
from commerce_ops.cli.promotions_census import CommandContext, run
from commerce_ops.infrastructure.promotions_census import MercadoPromotionsCensus
from commerce_ops.infrastructure.credentials import MercadoToken
from mercado_ops.adapters.v2.transport import FakeHttpTransport, HttpFailure


ACCOUNT = ChannelAccount(Channel.MERCADO_LIBRE, "store-key", "Synthetic", "fake-ref",
                         ChannelAccountStatus.ENABLED)


class Accounts:
    def __init__(self, account=ACCOUNT):
        self.account = account

    def get_account(self, key):
        return self.account if key == self.account.channel_account_key else None


class Resolver:
    def __init__(self):
        self.refs = []

    def token_for(self, ref):
        self.refs.append(ref)
        return MercadoToken(access_token="synthetic-token", refresh_token="synthetic-refresh",
                            client_id="synthetic-client", client_secret="synthetic-secret")


class RoutingTransport:
    """URL-routed fake safe for the census adapter's bounded concurrency."""
    def __init__(self):
        self.calls = []
        self.search_count = 0

    def request(self, method, url, *, headers, body_bytes, timeout_seconds):
        self.calls.append({"method": method, "url": url, "headers": headers, "body": body_bytes})
        parsed = urlsplit(url)
        if parsed.path == "/users/me":
            payload = {"id": 98765, "site_id": "MLC", "email": "must-not-appear"}
        elif parsed.path == "/users/98765/items/search":
            self.search_count += 1
            if self.search_count == 1:
                payload = {"results": ["MLC1", "MLC2"], "scroll_id": "cursor-1"}
            elif self.search_count == 2:
                payload = {"results": ["MLC2", "MLC3"], "scroll_id": "cursor-1"}
            else:
                payload = {"results": None}
        elif parsed.path.startswith("/items/"):
            item_id = parsed.path.rsplit("/", 1)[-1]
            payload = {"id": item_id, "title": f"Item {item_id[-1]}", "category_id": "MLC100",
                       "status": "active", "sold_quantity": 4 if item_id == "MLC1" else 0,
                       "date_created": "2026-01-01", "seller_id": 98765, "site_id": "MLC",
                       "buyer": "must-not-appear", "access_token": "must-not-appear"}
        else:
            payload = {"results": [{"id": "promo-1", "type": "DEAL", "status": "candidate",
                                    "name": "Promo", "start_date": "2026-02-01", "finish_date": "2026-02-03",
                                    "min_discounted_price": 10, "max_discounted_price": 15,
                                    "suggested_discounted_price": 12,
                                    "benefits": [{"type": "percentage", "value": 5}],
                                    "buyer": "must-not-appear"}], "access_token": "must-not-appear"}
        return SimpleNamespace(status=200, body_bytes=json.dumps(payload).encode())


class SameCursorTransport:
    def __init__(self):
        self.calls = []
        self.search_count = 0
        self.page = 0

    def request(self, method, url, *, headers, body_bytes, timeout_seconds):
        self.calls.append({"method": method, "url": url, "headers": headers, "body": body_bytes})
        path = urlsplit(url).path
        if path == "/users/me":
            payload = {"id": 98765, "site_id": "MLC"}
        elif path.endswith("/items/search"):
            pages = [{"results": ["MLC1"], "scroll_id": "same-cursor"},
                     {"results": ["MLC2"], "scroll_id": "same-cursor"}, {"results": None}]
            payload = pages[self.page]
            self.page += 1
        elif path.startswith("/items/"):
            item_id = path.rsplit("/", 1)[-1]
            payload = {"id": item_id, "seller_id": 98765, "site_id": "MLC",
                       "sold_quantity": "unknown" if item_id == "MLC1" else 0}
        else:
            payload = []
        return SimpleNamespace(status=200, body_bytes=json.dumps(payload).encode())


def context(caps=(Capability.ADMIN,), source=Source.CLI):
    return ExecutionContext("synthetic-operator", source, frozenset(caps))


def make_service(transport, account=ACCOUNT):
    resolver = Resolver()
    gateway = MercadoPromotionsCensus(token_provider=MercadoStringTokenProvider(resolver), transport=transport)
    return PromotionsCensusService(accounts=Accounts(account), gateway=gateway), resolver


def test_census_paginates_deduplicates_and_emits_only_safe_get_records(capsys):
    transport = RoutingTransport()
    service, resolver = make_service(transport)

    class Auth:
        def require_system_operator(self):
            return None

    code = run(["--account-key", "store-key"], context=CommandContext(service, Auth(), lambda: "synthetic-operator"))
    output = capsys.readouterr()
    records = [json.loads(line) for line in output.out.splitlines()]
    assert code == 0 and output.err == ""
    assert records[0]["record_type"] == "scope" and records[0]["seller_id"] == "98765"
    assert records[0]["site_id"] == "MLC" and records[0]["item_count"] == 3 and records[0]["complete"] is True
    assert [row["id"] for row in records[1:-1]] == ["MLC1", "MLC2", "MLC3"]
    assert records[1]["activities"][0]["candidate_min_price"] == 10
    assert records[1]["activities"][0]["suggested_price"] == 12
    assert records[1]["sold_quantity"] == 4 and records[2]["sold_quantity"] == 0
    assert records[-1]["success_count"] == 3 and records[-1]["failure_count"] == 0
    assert records[-1]["enumeration_complete"] is True and records[-1]["complete"] is True
    assert "must-not-appear" not in output.out and "synthetic-token" not in output.out
    assert resolver.refs == ["fake-ref"]
    assert all(call["method"] == "GET" and call["body"] is None for call in transport.calls)
    assert urlsplit(transport.calls[1]["url"]).path == "/users/98765/items/search"
    assert parse_qs(urlsplit(transport.calls[2]["url"]).query) == {"search_type": ["scan"], "limit": ["100"], "scroll_id": ["cursor-1"]}


def test_failed_item_promotion_stays_unknown_and_does_not_print_upstream_body():
    class PromotionFailureTransport:
        def __init__(self): self.calls = []; self.search_count = 0
        def request(self, method, url, *, headers, body_bytes, timeout_seconds):
            self.calls.append({"method": method, "url": url, "body": body_bytes})
            path = urlsplit(url).path
            if path.startswith("/seller-promotions/"):
                raise HttpFailure(503, b'{"access_token":"do-not-print"}')
            if path == "/users/me": payload = {"id": 98765, "site_id": "MLC"}
            elif path.endswith("/items/search"):
                self.search_count += 1
                payload = {"results": ["MLC9"], "scroll_id": "cursor-1"} if self.search_count == 1 else {"results": None}
            else: payload = {"id": "MLC9", "seller_id": 98765, "site_id": "MLC", "sold_quantity": 0}
            return SimpleNamespace(status=200, body_bytes=json.dumps(payload).encode())
    transport = PromotionFailureTransport()
    service, _ = make_service(transport)
    records = []
    service.run(context(), "store-key", records.append)
    assert records[0]["complete"] is True
    assert records[1]["eligibility"] == "unknown"
    assert records[1]["error"] == "http_error"
    assert records[-1]["failure_count"] == 1 and records[-1]["success_count"] == 0
    assert "do-not-print" not in json.dumps(records)
    assert all(call["method"] == "GET" for call in transport.calls)


def test_empty_object_is_malformed_promotions_payload_not_known_zero():
    class EmptyObjectTransport:
        def __init__(self): self.search_count = 0
        def request(self, method, url, *, headers, body_bytes, timeout_seconds):
            path = urlsplit(url).path
            if path == "/users/me": payload = {"id": 98765, "site_id": "MLC"}
            elif path.endswith("/items/search"):
                self.search_count += 1
                payload = {"results": ["MLC5"], "scroll_id": "cursor-1"} if self.search_count == 1 else {"results": []}
            elif path.startswith("/items/"):
                payload = {"id": "MLC5", "seller_id": 98765, "site_id": "MLC", "sold_quantity": 0}
            else: payload = {}
            return SimpleNamespace(status=200, body_bytes=json.dumps(payload).encode())
    transport = EmptyObjectTransport()
    service, _ = make_service(transport)
    records = []
    service.run(context(), "store-key", records.append)
    assert records[0]["complete"] is True
    assert records[1]["eligibility"] == "unknown"
    assert records[1]["error"] == "invalid_promotions_response"
    assert records[-1]["enumeration_complete"] is True and records[-1]["complete"] is False


def test_repeated_cursor_or_no_id_progress_marks_census_incomplete():
    transport = FakeHttpTransport(responses=[
        (200, {}, {"id": 98765, "site_id": "MLC"}),
        (200, {}, {"results": ["MLC1"], "scroll_id": "cursor-1"}),
        (200, {}, {"results": ["MLC1"], "scroll_id": "cursor-2"}),
    ])
    service, _ = make_service(transport)
    records = []
    service.run(context(), "store-key", records.append)
    assert records[0]["complete"] is False
    assert records[0]["pagination_error"] == "no_item_progress"
    assert records[-1]["complete"] is False


def test_same_scroll_cursor_is_allowed_when_new_ids_are_returned_and_null_results_end_scan():
    transport = SameCursorTransport()
    service, _ = make_service(transport)
    records = []
    service.run(context(), "store-key", records.append)
    assert records[0]["item_count"] == 2 and records[0]["complete"] is True
    assert records[0]["started_at"].endswith("Z") and records[-1]["finished_at"].endswith("Z")
    assert records[1]["sales_state"] == "unknown" and records[1]["sold_quantity"] is None
    assert records[2]["sales_state"] == "zero" and records[2]["sold_quantity"] == 0
    assert records[-1]["enumeration_complete"] is True and records[-1]["complete"] is True


def test_non_admin_context_and_other_seller_item_are_rejected_or_unknown():
    transport = FakeHttpTransport()
    service, _ = make_service(transport)
    with pytest.raises(PermissionDeniedError):
        service.run(context((Capability.READ,)), "store-key", lambda _: None)
    with pytest.raises(PermissionDeniedError):
        service.run(context(source=Source.WEB), "store-key", lambda _: None)
    assert transport.calls == []

    transport = FakeHttpTransport(responses=[
        (200, {}, {"id": 98765, "site_id": "MLC"}),
        (200, {}, {"results": ["MLC44"]}),
        (200, {}, {"id": "MLC44", "seller_id": 42, "site_id": "MLC", "title": "foreign"}),
    ])
    service, _ = make_service(transport)
    records = []
    service.run(context(), "store-key", records.append)
    assert records[1]["eligibility"] == "unknown"
    assert records[1]["error"] == "item_identity_mismatch"
    assert "title" not in records[1]
    assert len(transport.calls) == 3


def test_price_discount_can_have_no_promotion_id():
    from commerce_ops.infrastructure.promotions_census import _activities
    rows, complete = _activities([{"type": "PRICE_DISCOUNT", "status": "candidate"}])
    assert complete and rows == [{"type": "PRICE_DISCOUNT", "status": "candidate"}]
