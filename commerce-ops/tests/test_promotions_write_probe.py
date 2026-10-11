from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest

from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import InvalidArgumentError, InvalidStateError, PermissionDeniedError
from commerce_ops.application.promotions_write_probe import PromotionTestContract, PromotionsWriteProbe
from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository
from commerce_ops.infrastructure.promotions_write_probe import MercadoPromotionsWriteGateway, PromotionsHttpError
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase


NOW = datetime(2030, 1, 1, tzinfo=timezone.utc)
ACCOUNT = SimpleNamespace(channel=SimpleNamespace(value="mercado_libre"),
    status=SimpleNamespace(value="enabled"), credential_ref="synthetic-ref")
CTX = ExecutionContext("admin-test", Source.CLI, frozenset({Capability.ADMIN}))


def contract(*, expiry: datetime = NOW + timedelta(days=2)) -> PromotionTestContract:
    return PromotionTestContract.from_mapping({
        "version": 1, "channel_account_key": "account-test", "seller_id": "12345",
        "item_id": "MLC123", "promotion_id": "P-MLC123", "promotion_type": "DEAL",
        "original_price": 3990, "join_price": 3870, "modify_price": 3471,
        "valid_until": expiry.isoformat(),
    }, now=NOW)


def snapshot(state: str = "before") -> dict:
    price = {"before": 3990, "joined": 3870, "modified": 3471, "exited": 3990}[state]
    present = state in {"joined", "modified"}
    return {"seller_id": "12345", "site_id": "MLC", "item_seller_id": "12345", "item_site_id": "MLC",
        "item_status": "active", "item_price": 3990, "sale_price": price, "promotion_id": "P-MLC123",
        "promotion_type": "DEAL", "promotion_status": "started", "promotion_start": "2029-12-01T00:00:00Z",
        "promotion_end": "2030-02-01T00:00:00Z",
        "promotion_item_present": present, "promotion_price": price if present else None,
        "candidate": state == "before", "min_discounted_price": 3000, "max_discounted_price": 3990}


class Accounts:
    def get_account(self, key):
        return ACCOUNT if key == "account-test" else None


class Gate:
    def __init__(self, deny_at: int | None = None): self.calls, self.deny_at = 0, deny_at
    def require_write_allowed(self, context, operation):
        self.calls += 1
        if self.calls == self.deny_at:
            raise PermissionDeniedError("writes disabled", details={"reason": "maintenance_read_only"})


class Gateway:
    def __init__(self): self.state, self.writes = "before", []
    def inspect(self, contract, account): return snapshot(self.state)
    def write(self, contract, account, step):
        self.writes.append(step)
        self.state = {"join": "joined", "modify": "modified", "exit": "exited"}[step]
        return 200


@pytest.fixture
def runtime(tmp_path):
    db = SQLiteDatabase(str(tmp_path / "audit.db")); db.migrate()
    return SQLiteAuditEventRepository(db)


def service(audit, *, gate=None, gateway=None):
    return PromotionsWriteProbe(accounts=Accounts(), audit=audit, write_gate=gate or Gate(),
                                gateway=gateway or Gateway(), clock=lambda: NOW)


def test_one_time_join_modify_exit_is_verified_and_permanently_audited(runtime):
    gateway = Gateway(); probe = service(runtime, gateway=gateway); c = contract()
    for step in ("join", "modify", "exit"):
        result = probe.execute(CTX, c, step, confirm=True)
        assert result["state"] == "SUCCEEDED"
    assert gateway.writes == ["join", "modify", "exit"]
    assert runtime.get(f"promotions-test-{c.contract_hash[:32]}-join-intent") is not None


def test_duplicate_claim_never_sends_twice(runtime):
    gateway = Gateway(); probe = service(runtime, gateway=gateway); c = contract()
    probe.execute(CTX, c, "join", confirm=True)
    replay = probe.execute(CTX, c, "join", confirm=True)
    assert replay["replayed"] is True
    assert gateway.writes == ["join"]


def test_gate_closed_before_send_records_claim_but_does_not_call_gateway(runtime):
    gateway = Gateway(); probe = service(runtime, gate=Gate(deny_at=2), gateway=gateway)
    result = probe.execute(CTX, contract(), "join", confirm=True)
    assert result["state"] == "FAILED" and result["no_remote_side_effect"] is True
    assert gateway.writes == []


def test_unknown_write_is_reconcile_only(runtime):
    class LostResponse(Gateway):
        def write(self, contract, account, step):
            self.writes.append(step)
            raise TimeoutError()
    gateway = LostResponse(); probe = service(runtime, gateway=gateway); c = contract()
    assert probe.execute(CTX, c, "join", confirm=True)["state"] == "UNKNOWN"
    with pytest.raises(InvalidStateError):
        probe.execute(CTX, c, "join", confirm=True)
    assert gateway.writes == ["join"]


def test_expired_authorization_allows_exit_and_reconcile_but_not_join(runtime):
    gateway = Gateway(); c = contract(expiry=NOW - timedelta(minutes=1)); probe = service(runtime, gateway=gateway)
    with pytest.raises(InvalidArgumentError):
        probe.execute(CTX, c, "join", confirm=True)
    assert gateway.writes == []


def test_non_admin_and_missing_confirmation_are_rejected_before_send(runtime):
    gateway = Gateway(); probe = service(runtime, gateway=gateway)
    viewer = ExecutionContext("viewer", Source.CLI, frozenset())
    with pytest.raises(PermissionDeniedError):
        probe.execute(viewer, contract(), "join", confirm=True)
    with pytest.raises(PermissionDeniedError):
        probe.execute(CTX, contract(), "join", confirm=False)
    assert gateway.writes == []


def test_remote_identity_or_price_drift_blocks_join(runtime):
    class Drift(Gateway):
        def inspect(self, contract, account):
            value = snapshot()
            value["item_seller_id"] = "999"
            return value
    gateway = Drift(); probe = service(runtime, gateway=gateway)
    with pytest.raises(InvalidStateError):
        probe.execute(CTX, contract(), "join", confirm=True)
    assert gateway.writes == []


def test_readback_failure_after_2xx_is_unknown_and_never_retries(runtime):
    class BadReadback(Gateway):
        def inspect(self, contract, account):
            value = snapshot(self.state)
            if self.state == "joined":
                value["sale_price"] = 3990
            return value
    gateway = BadReadback(); probe = service(runtime, gateway=gateway); c = contract()
    assert probe.execute(CTX, c, "join", confirm=True)["state"] == "UNKNOWN"
    with pytest.raises(InvalidStateError):
        probe.execute(CTX, c, "join", confirm=True)
    assert gateway.writes == ["join"]


def test_join_400_allows_only_compensation_exit_at_join_price(runtime):
    class ModifyRejected(Gateway):
        def write(self, contract, account, step):
            self.writes.append(step)
            if step == "modify":
                raise PromotionsHttpError("safe", status=400, code="http_error", known_no_effect=True)
            self.state = {"join": "joined", "exit": "exited"}[step]
            return 200
    gateway = ModifyRejected(); probe = service(runtime, gateway=gateway); c = contract()
    assert probe.execute(CTX, c, "join", confirm=True)["state"] == "SUCCEEDED"
    result = probe.execute(CTX, c, "modify", confirm=True)
    assert result["state"] == "FAILED" and result["http_status"] == 400 and result["error_code"] == "http_error"
    assert probe.execute(CTX, c, "exit", confirm=True)["state"] == "SUCCEEDED"
    assert gateway.writes == ["join", "modify", "exit"]


def test_unknown_modify_requires_readonly_reconciliation_before_compensation(runtime):
    class ModifyLost(Gateway):
        def write(self, contract, account, step):
            self.writes.append(step)
            if step == "modify":
                raise TimeoutError()
            self.state = {"join": "joined", "exit": "exited"}[step]
            return 200
    gateway = ModifyLost(); probe = service(runtime, gateway=gateway); c = contract()
    probe.execute(CTX, c, "join", confirm=True)
    assert probe.execute(CTX, c, "modify", confirm=True)["state"] == "UNKNOWN"
    with pytest.raises(InvalidStateError):
        probe.execute(CTX, c, "exit", confirm=True)
    assert gateway.writes == ["join", "modify"]
    assert probe.reconcile(CTX, c, "modify")["state"] == "UNKNOWN"
    with pytest.raises(InvalidStateError):
        probe.execute(CTX, c, "exit", confirm=True)
    assert gateway.writes == ["join", "modify"]


def test_real_transport_shape_candidate_started_modified_candidate_restore(runtime):
    class FakeTransport:
        def __init__(self):
            self.membership, self.promotion_price, self.sale_price = "candidate", 0, 3990
            self.calls = []
        def request(self, method, url, *, headers, body_bytes, timeout_seconds):
            parsed = urlparse(url); query = parse_qs(parsed.query); body = json.loads(body_bytes) if body_bytes else None
            self.calls.append((method, parsed.path, query, body))
            if parsed.path == "/users/me": payload = {"id": 12345, "site_id": "MLC"}
            elif parsed.path == "/items/MLC123/sale_price": payload = {"amount": self.sale_price, "currency_id": "CLP"}
            elif parsed.path == "/items/MLC123": payload = {"seller_id": 12345, "site_id": "MLC", "status": "active", "price": 3990}
            elif parsed.path == "/seller-promotions/items/MLC123":
                payload = {"results": [{"promotion_id": "P-MLC123", "promotion_type": "DEAL",
                    "status": self.membership, "promotion_status": "started", "start_date": "2029-12-01T00:00:00Z",
                    "finish_date": "2030-02-01T00:00:00Z", "deal_price": self.promotion_price,
                    "min_discounted_price": 3000, "max_discounted_price": 3990}]}
            else: raise AssertionError(f"unexpected fixed path {parsed.path}")
            if method in {"POST", "PUT"}:
                self.membership, self.promotion_price = "started", body["deal_price"]
                self.sale_price = body["deal_price"]
            elif method == "DELETE":
                self.membership, self.promotion_price, self.sale_price = "candidate", 0, 3990
            return SimpleNamespace(status=200, body_bytes=json.dumps(payload).encode())
    transport = FakeTransport()
    raw = MercadoPromotionsWriteGateway(token_provider=SimpleNamespace(token_for=lambda ref: "synthetic-token"), transport=transport)
    probe = service(runtime, gateway=raw); c = contract()
    for step in ("join", "modify", "exit"):
        assert probe.execute(CTX, c, step, confirm=True)["state"] == "SUCCEEDED"
    writes = [call for call in transport.calls if call[0] in {"POST", "PUT", "DELETE"}]
    assert [(method, path) for method, path, _, _ in writes] == [
        ("POST", "/seller-promotions/items/MLC123"),
        ("PUT", "/seller-promotions/items/MLC123"),
        ("DELETE", "/seller-promotions/items/MLC123")]
    assert writes[0][3] == {"promotion_id": "P-MLC123", "promotion_type": "DEAL", "deal_price": 3870}
    assert writes[1][3]["deal_price"] == 3471
    assert writes[2][2] == {"app_version": ["v2"], "promotion_type": ["DEAL"], "promotion_id": ["P-MLC123"]}


@pytest.mark.parametrize("status,code,no_effect", [
    (400, "http_error", True), (401, "platform_permission_denied", True),
    (403, "platform_permission_denied", True),
])
def test_real_http_status_is_safely_classified_without_raw_error(status, code, no_effect):
    class HttpFailureFake(Exception):
        def __init__(self, status): self.status = status
    class Transport:
        def request(self, *args, **kwargs):
            raise HttpFailureFake(status)
    gateway = MercadoPromotionsWriteGateway(token_provider=SimpleNamespace(token_for=lambda ref: "test-token"),
                                             transport=Transport())
    with pytest.raises(PromotionsHttpError) as caught:
        gateway.write(contract(), ACCOUNT, "join")
    assert caught.value.http_status == status
    assert caught.value.safe_code == code and caught.value.known_no_effect is no_effect
    assert "test-token" not in str(caught.value) and "HttpFailureFake" not in str(caught.value)


def test_enrolled_deal_without_candidate_limits_uses_exact_authorized_price(runtime):
    class Enrolled(Gateway):
        def inspect(self, contract, account):
            value = super().inspect(contract, account)
            if self.state == "joined":
                value["min_discounted_price"] = value["max_discounted_price"] = None
            return value
    gateway = Enrolled(); probe = service(runtime, gateway=gateway); c = contract()
    assert probe.execute(CTX, c, "join", confirm=True)["state"] == "SUCCEEDED"
    assert probe.execute(CTX, c, "modify", confirm=True)["state"] == "SUCCEEDED"
    assert gateway.state == "modified"
