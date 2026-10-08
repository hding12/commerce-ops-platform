"""受限 Mercado forbidden 删除：只用 fake transport，不调用真实渠道。"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

import pytest

from mercado_ops.adapters.v2 import ChannelError, ChannelFailureKind, MercadoChannelAdapter, UncertainTransportError
from mercado_ops.adapters.v2._clean import canonical_json_bytes
from mercado_ops.adapters.v2.transport import FakeHttpTransport, HttpExchange, HttpFailure, TransportFailure, TransportFailureReason

ACCOUNT_KEY = "synthetic-account"
ITEM_ID = "MLC123456789"
TARGETS = ((ACCOUNT_KEY, ITEM_ID),)


class FakeTokenProvider:
    def token_for(self, credential_ref: str) -> str:
        return "fake-token"


@dataclass(frozen=True)
class Account:
    channel: str = "mercado_libre"
    channel_account_key: str = ACCOUNT_KEY
    credential_ref: str = "synthetic-credential-ref"
    status: str = "enabled"


@dataclass(frozen=True)
class Listing:
    external_listing_id: str = ITEM_ID
    channel_account_key: str = ACCOUNT_KEY
    listing_mode: str = "single_listing"
    members: tuple[Any, ...] = ()


@dataclass(frozen=True)
class Payload:
    payload_bytes: bytes
    payload_schema_version: str = "mercado.forbidden-delete.v1"


class OrderedTransport:
    """按请求顺序返回 fake 应答或异常，便于模拟写后读回失败。"""

    def __init__(self, steps: list[Any]) -> None:
        self.steps = list(steps)
        self.calls: list[dict[str, Any]] = []

    def request(self, method: str, url: str, *, headers: Any, body_bytes: bytes | None, timeout_seconds: float | None = None) -> HttpExchange:
        self.calls.append({"method": method, "url": url, "headers": dict(headers), "body": body_bytes})
        step = self.steps.pop(0)
        if isinstance(step, BaseException):
            raise step
        status, response_headers, body = step
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        return HttpExchange(status=int(status), headers=response_headers, body_bytes=body or b"")


def deletion_payload(document: Any = None, schema: str = "mercado.forbidden-delete.v1") -> Payload:
    return Payload(canonical_json_bytes({"deleted": "true"} if document is None else document), schema)


def item(status: str = "under_review", sub_status: Any = None, item_id: str = ITEM_ID) -> dict[str, Any]:
    return {"id": item_id, "status": status, "sub_status": ["forbidden"] if sub_status is None else sub_status}


def adapter(transport: FakeHttpTransport, targets: tuple[tuple[str, str], ...] = TARGETS) -> MercadoChannelAdapter:
    return MercadoChannelAdapter(
        transport=transport,
        token_provider=FakeTokenProvider(),
        api_base_url="https://api.mercadolibre.test",
        forbidden_delete_targets=targets,
    )


def test_allowlist_requires_at_most_ten_exact_account_mlc_id_pairs() -> None:
    transport = FakeHttpTransport()
    with pytest.raises(ValueError):
        MercadoChannelAdapter(transport=transport, forbidden_delete_targets=tuple((ACCOUNT_KEY, f"MLC{i}") for i in range(11)))
    for invalid in (("*", ITEM_ID), (ACCOUNT_KEY, "*"), (ACCOUNT_KEY, "123"), ("", ITEM_ID)):
        with pytest.raises(ValueError):
            MercadoChannelAdapter(transport=transport, forbidden_delete_targets=(invalid,))


@pytest.mark.parametrize(
    ("account", "listing", "targets", "expected_code"),
    [
        (Account(), Listing(), (), "forbidden_delete_target_not_allowed"),
        (Account(channel_account_key="other-account"), Listing(), TARGETS, "listing_account_mismatch"),
        (Account(), Listing(channel_account_key="other-account"), TARGETS, "listing_account_mismatch"),
        (Account(), Listing(external_listing_id="MLC999999999"), TARGETS, "forbidden_delete_target_not_allowed"),
    ],
)
def test_empty_or_mismatched_allowlist_rejects_before_http(account: Account, listing: Listing, targets: tuple[tuple[str, str], ...], expected_code: str) -> None:
    transport = FakeHttpTransport()
    with pytest.raises(ChannelError) as exc:
        adapter(transport, targets).delete_forbidden_listing(account, listing, deletion_payload())
    assert exc.value.code == expected_code
    assert transport.calls == []


def test_exact_forbidden_listing_is_deleted_once_then_read_back() -> None:
    transport = FakeHttpTransport(responses=[(200, {}, item()), (200, {}, {"id": ITEM_ID, "status": "closed"}), (200, {}, item("closed", ["deleted"]))])
    result = adapter(transport).delete_forbidden_listing(Account(), Listing(), deletion_payload())
    assert result.to_public() == {"external_listing_id": ITEM_ID, "platform_status": "deleted"}
    assert [call["method"] for call in transport.calls] == ["GET", "PUT", "GET"]
    assert json.loads(transport.calls[1]["body"]) == {"deleted": "true"}


def test_already_deleted_is_success_without_put() -> None:
    transport = FakeHttpTransport(responses=[(200, {}, item("closed", ["deleted"]))])
    result = adapter(transport).delete_forbidden_listing(Account(), Listing(), deletion_payload())
    assert result.platform_status == "deleted"
    assert [call["method"] for call in transport.calls] == ["GET"]


@pytest.mark.parametrize(
    "snapshot",
    [
        item("active", ["forbidden"]),
        item("under_review", ["other"]),
        item("under_review", "forbidden"),
        item("deleted", []),
        {"id": ITEM_ID, "status": "deleted"},
    ],
)
def test_non_forbidden_state_is_rejected_without_put(snapshot: dict[str, Any]) -> None:
    transport = FakeHttpTransport(responses=[(200, {}, snapshot)])
    with pytest.raises(ChannelError) as exc:
        adapter(transport).delete_forbidden_listing(Account(), Listing(), deletion_payload())
    assert exc.value.code == "forbidden_delete_state_rejected"
    assert len(transport.calls) == 1 and transport.calls[0]["method"] == "GET"


def test_wrong_id_before_delete_is_rejected_without_put() -> None:
    transport = FakeHttpTransport(responses=[(200, {}, item(item_id="MLC987654321"))])
    with pytest.raises(ChannelError) as exc:
        adapter(transport).delete_forbidden_listing(Account(), Listing(), deletion_payload())
    assert exc.value.code == "listing_identity_mismatch"
    assert len(transport.calls) == 1


@pytest.mark.parametrize("readback", [item("active", []), item("deleted", []), item("closed", ["deleted"], item_id="MLC987654321")])
def test_unverified_readback_is_unknown_and_never_retried(readback: dict[str, Any]) -> None:
    transport = FakeHttpTransport(responses=[(200, {}, item()), (200, {}, {"id": ITEM_ID}), (200, {}, readback)])
    with pytest.raises(UncertainTransportError):
        adapter(transport).delete_forbidden_listing(Account(), Listing(), deletion_payload())
    assert [call["method"] for call in transport.calls] == ["GET", "PUT", "GET"]


def test_readback_http_failure_is_unknown_and_never_retried() -> None:
    transport = FakeHttpTransport(responses=[(200, {}, item()), (200, {}, {"id": ITEM_ID}), (200, {}, b"{")])
    with pytest.raises(UncertainTransportError):
        adapter(transport).delete_forbidden_listing(Account(), Listing(), deletion_payload())
    assert [call["method"] for call in transport.calls] == ["GET", "PUT", "GET"]


def test_put_timeout_is_unknown_with_no_retry() -> None:
    transport = OrderedTransport([
        (200, {}, item()),
        TransportFailure(TransportFailureReason.TIMEOUT, "timeout", method="PUT", endpoint="items/{id}"),
    ])
    with pytest.raises(UncertainTransportError):
        adapter(transport).delete_forbidden_listing(Account(), Listing(), deletion_payload())
    assert [call["method"] for call in transport.calls] == ["GET", "PUT"]


def test_read_listing_deletion_reports_status_and_does_not_treat_404_as_deleted() -> None:
    transport = FakeHttpTransport(responses=[(200, {}, item("active", []))])
    result = adapter(transport).read_listing_deletion(Account(), Listing())
    assert result.platform_status == "active"

    deleted = FakeHttpTransport(responses=[(200, {}, item("closed", ["deleted"]))])
    assert adapter(deleted).read_listing_deletion(Account(), Listing()).platform_status == "deleted"

    for missing_sub_status in (item("deleted", []), {"id": ITEM_ID, "status": "deleted"}):
        unverified = FakeHttpTransport(responses=[(200, {}, missing_sub_status)])
        with pytest.raises(ChannelError) as exc:
            adapter(unverified).read_listing_deletion(Account(), Listing())
        assert exc.value.code == "listing_deletion_unverified"

    missing = OrderedTransport([HttpFailure(404, b"", method="GET", endpoint="items/{id}")])
    with pytest.raises(ChannelError) as exc:
        adapter(missing).read_listing_deletion(Account(), Listing())
    assert exc.value.kind is ChannelFailureKind.LISTING
    assert exc.value.code == "not_found" or exc.value.code is None


@pytest.mark.parametrize(
    ("document", "schema"),
    [({"deleted": "false"}, "mercado.forbidden-delete.v1"), ({"deleted": "true", "foo": "bar"}, "mercado.forbidden-delete.v1"), ({"nested": {"deleted": "true"}}, "mercado.publish.v1"), ({"deleted": "true"}, "mercado.publish.v1")],
)
def test_delete_payload_must_match_exact_schema_and_document(document: dict[str, Any], schema: str) -> None:
    transport = FakeHttpTransport()
    with pytest.raises(ChannelError) as exc:
        adapter(transport).delete_forbidden_listing(Account(), Listing(), deletion_payload(document, schema))
    assert exc.value.code == "forbidden_delete_payload_invalid"
    assert transport.calls == []


@pytest.mark.parametrize(
    ("document", "schema", "expected_code"),
    [({"title": "Demo", "deleted": "true"}, "mercado.publish.v1", "deleted_field_forbidden"), ({"title": "Demo"}, "mercado.forbidden-delete.v1", "forbidden_delete_requires_dedicated_operation")],
)
def test_generic_update_cannot_carry_deletion_state(document: dict[str, Any], schema: str, expected_code: str) -> None:
    transport = FakeHttpTransport()
    with pytest.raises(ChannelError) as exc:
        adapter(transport).update(Account(), Listing(), deletion_payload(document, schema))
    assert exc.value.code == expected_code
    assert transport.calls == []
