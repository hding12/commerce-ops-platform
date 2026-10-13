from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from commerce_ops.application.channel.accounts import Channel, ChannelAccountStatus
from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import ConflictError, IdempotencyConflictError, InvalidArgumentError, NotFoundError, PermissionDeniedError
from commerce_ops.application.costing import CostingService
from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository
from commerce_ops.infrastructure.costing.mercado_gateway import MercadoCostingGateway
from commerce_ops.infrastructure.sqlite.costing_repository import SQLiteCostingRepository
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
from commerce_ops.infrastructure.sqlite.migrations import get_migrations


class Gate:
    def __init__(self):
        self.operations = []

    def require_write_allowed_in_transaction(self, context, operation, connection):
        assert connection.in_transaction
        self.operations.append(operation)


class Accounts:
    def __init__(self, account):
        self.account = account

    def list_accounts(self):
        return [self.account]

    def get_account(self, key):
        return self.account if key == self.account.channel_account_key else None


class Grants:
    def can_access(self, actor, account_key):
        return actor == "reader" and account_key == "seller-ref"


class Resolver:
    def __init__(self, components=None):
        self.components = components or [{"internal_sku": "SKU-1", "units": 1, "purchase_cost": {"amount": 100, "currency": "CLP", "source_record_id": "cost-1"}}]
        self.current = True
        self.calls = 0

    def resolve(self, context, account, subject, inputs):
        self.calls += 1
        return {
            "inputs": {"price_clp": inputs.get("price_clp", 1000), "category_id": "MLC123", "listing_type_id": "gold_special",
                       "shipping": {"mode": "me2", "logistic_type": "drop_off", "condition": "new", "free_shipping": True},
                       "scenario": inputs.get("scenario", subject.get("scenario", "regular"))},
            "purchase_cost": None,
            "components": self.components,
            "source_fingerprint": "f" * 64,
            "source": {"kind": subject["kind"], "item_id": subject.get("item_id"), "variation_id": subject.get("variation_id")},
        }

    def validate_current(self, context, account, snapshot):
        return self.current


class Gateway:
    def __init__(self, listing=80, shipping=50):
        self.listing, self.shipping, self.calls = listing, shipping, 0

    def quote(self, account, inputs):
        self.calls += 1
        return {
            "listing": {"amount": self.listing, "currency": "CLP", "status": "known", "evidence": {"field": "sale_fee_amount"}},
            "shipping": {"amount": self.shipping, "currency": "CLP", "status": "known" if self.shipping is not None else "unknown", "evidence": {"field": "list_cost"}},
        }


def _fixture(tmp_path, monkeypatch):
    data = tmp_path / "data"
    secrets = tmp_path / "secrets"
    data.mkdir()
    secrets.mkdir()
    monkeypatch.setenv("COMMERCE_OPS_DATA_ROOT", str(data))
    monkeypatch.setenv("COMMERCE_OPS_SECRETS_ROOT", str(secrets))
    database = SQLiteDatabase(data / "costing.sqlite")
    assert database.migrate()[-1] == get_migrations()[-1].version
    connection = database.connect()
    try:
        connection.execute(
            "INSERT INTO channel_accounts(channel_account_key,channel,display_name,status,credential_ref,config_profile,created_at) "
            "VALUES('seller-ref','mercado_libre','Account','enabled','fake-ref','{}','2026-10-01T00:00:00.000000+00:00')"
        )
    finally:
        connection.close()
    now = datetime(2026, 10, 13, 12, tzinfo=timezone.utc)
    account = SimpleNamespace(channel=Channel.MERCADO_LIBRE, channel_account_key="seller-ref", display_name="Account",
                              credential_ref="fake-ref", status="enabled", config_profile={})
    repo = SQLiteCostingRepository(database, SQLiteAuditEventRepository(database))
    resolver = Resolver()
    gateway = Gateway()
    gate = Gate()
    service = CostingService(Accounts(account), Grants(), gateway, repo, gate, lambda: now, resolver)
    admin = ExecutionContext("admin", Source.CLI, frozenset({Capability.ADMIN}))
    reader = ExecutionContext("reader", Source.WEB, frozenset({Capability.READ}))
    return database, service, repo, resolver, gateway, gate, admin, reader, now


def test_costing_migration_registry_is_append_only_v44():
    registry = get_migrations()
    migration = next(row for row in registry if row.version == 44)
    assert migration.name == "create-costing-rules-and-estimate-history"
    assert registry.index(migration) == next(index for index, row in enumerate(registry) if row.version == 44)


def test_rules_require_admin_cas_idempotency_gate_and_atomic_audit(tmp_path, monkeypatch):
    db, service, repo, _, _, gate, admin, reader, _ = _fixture(tmp_path, monkeypatch)
    rules = [{"label": "Marketplace fee", "kind": "percent", "value": "10"}]
    with pytest.raises(PermissionDeniedError):
        service.save_rules(reader, "seller-ref", rules, 0, "reader-rule")
    machine = ExecutionContext("machine:costing", Source.WEB, frozenset({Capability.ADMIN}))
    with pytest.raises(PermissionDeniedError):
        service.save_rules(machine, "seller-ref", rules, 0, "machine-rule")
    created = service.save_rules(admin, "seller-ref", rules, 0, "rule-key")
    replay = service.save_rules(admin, "seller-ref", rules, 0, "rule-key")
    assert created["revision"] == 1 and replay["revision"] == created["revision"] and replay["replayed"] is True
    with pytest.raises(ConflictError):
        service.save_rules(admin, "seller-ref", [], 0, "stale-key")
    with pytest.raises(IdempotencyConflictError):
        service.save_rules(admin, "seller-ref", [], 1, "rule-key")
    assert repo.list_rules("seller-ref")["revision"] == 1
    assert gate.operations == ["costing.rules.manage"] * 4
    connection = db.connect()
    try:
        assert connection.execute("SELECT count(*) FROM audit_events WHERE action='costing.rules.update'").fetchone()[0] == 1
        assert connection.execute("SELECT count(*) FROM costing_rule_history").fetchone()[0] == 1
    finally:
        connection.close()


def test_calculation_separates_custom_fee_and_keeps_missing_total_unknown(tmp_path, monkeypatch):
    db, service, repo, resolver, gateway, gate, admin, reader, _ = _fixture(tmp_path, monkeypatch)
    resolver.components = [
        {"internal_sku": "SKU-A", "units": 2, "purchase_cost": {"amount": 100, "currency": "CLP", "source_record_id": "c1"}},
        {"internal_sku": "SKU-B", "units": 1, "purchase_cost": None},
    ]
    service.save_rules(admin, "seller-ref", [
        {"label": "Platform reserve", "kind": "percent", "value": "10"},
        {"label": "Packing", "kind": "fixed_clp", "value": 20},
    ], 0, "rule")
    gateway.shipping = None
    result = service.calculate(reader, "seller-ref", {"kind": "plan", "plan_id": "plan-1", "scenario": "regular"},
                              {"price_clp": 1000}, "calc-1")
    assert result["fees"]["listing"]["amount"] == 80
    assert result["fees"]["shipping"]["amount"] is None
    assert [fee["label"] for fee in result["custom_fees"]] == ["Platform reserve", "Packing"]
    assert [fee["amount_clp"] for fee in result["custom_fees"]] == [100, 20]
    assert result["cost"]["status"] == "missing"
    assert result["cost"]["known_subtotal_clp"] == 200
    assert result["totals"]["known_subtotal_clp"] == 400
    assert result["totals"]["total_clp"] is None
    assert result["totals"]["gross_profit_clp"] is None
    assert gate.operations == ["costing.rules.manage", "costing.estimate.create"]
    connection = db.connect()
    try:
        assert connection.execute("SELECT count(*) FROM audit_events WHERE action='costing.estimate.create'").fetchone()[0] == 1
    finally:
        connection.close()


def test_complete_multi_component_calculation_replay_and_listing_estimates(tmp_path, monkeypatch):
    db, service, repo, resolver, gateway, _, admin, reader, now = _fixture(tmp_path, monkeypatch)
    resolver.components = [
        {"internal_sku": "SKU-A", "units": 2, "purchase_cost": {"amount": 100, "currency": "CLP", "source_record_id": "c1"}},
        {"internal_sku": "SKU-B", "units": 1, "purchase_cost": {"amount": 200, "currency": "CLP", "source_record_id": "c2"}},
    ]
    subject = {"kind": "listing", "item_id": "MLC123", "variation_id": "777", "association_id": "ignored-hint"}
    first = service.calculate(reader, "seller-ref", subject, {"price_clp": 1000}, "calc-a")
    replay = service.calculate(reader, "seller-ref", subject, {"price_clp": 1000}, "calc-a")
    assert replay["replayed"] is True
    assert len(repo.history("seller-ref", first["subject_key"], "regular")) == 1
    assert first["cost"]["total_clp"] == 400
    assert first["totals"] == {"known_subtotal_clp": 530, "total_clp": 530, "gross_profit_clp": 470, "margin_percent": "47.00"}
    assert gateway.calls == 2  # request retries still query remote, while storage remains idempotent
    second_subject = {"kind": "listing", "item_id": "MLC123", "variation_id": "888"}
    second = service.calculate(reader, "seller-ref", second_subject, {"price_clp": 900, "scenario": "promotion"}, "calc-b")
    latest = service.latest(reader, "seller-ref", [{"kind": "listing", "item_id": "MLC123", "variation_id": "777"}])
    assert latest[0]["staleness"]["status"] == "fresh"
    resolver.current = False
    stale = service.listing_estimates(reader, "seller-ref", ["MLC123"])
    assert {row["subject"]["variation_id"] for row in stale} == {"777", "888"}
    promotion = next(row for row in stale if row["scenario"] == "promotion")
    assert promotion["staleness"]["reasons"] == ["source_changed"]
    assert promotion["staleness"]["remote_verification"] == "not_rechecked"
    assert service.listing_estimates(reader, "seller-ref", ["MLC124"]) == []


def test_listing_gateway_is_fixed_get_only_owner_checked_and_projected():
    class Tokens:
        def token_for(self, credential_ref):
            assert credential_ref == "test-ref"
            return "fake-token"

    class Transport:
        def __init__(self):
            self.calls = []

        def request(self, method, url, **kwargs):
            import json
            from types import SimpleNamespace
            self.calls.append((method, url, kwargs))
            if url.endswith("/users/me"):
                body = {"id": 123, "site_id": "MLC"}
            else:
                body = {"id": "MLC2", "seller_id": 123, "site_id": "MLC", "price": 1000, "currency_id": "CLP",
                        "category_id": "MLC1", "listing_type_id": "gold_special", "condition": "new",
                        "shipping": {"mode": "me2", "logistic_type": "drop_off", "free_shipping": True},
                        "variations": [{"id": 7, "price": 900, "seller_custom_field": "must not leak"}],
                        "description": "must not leak"}
            return SimpleNamespace(status=200, body_bytes=json.dumps(body).encode())

    account = SimpleNamespace(credential_ref="test-ref", channel_account_key="local-key", config_profile={"seller_id": "123", "site_id": "MLC"})
    transport = Transport()
    gateway = MercadoCostingGateway(Tokens(), transport)
    item = gateway.read_item(account, "MLC2")
    assert item == {"id": "MLC2", "seller_id": "123", "site_id": "MLC", "price": 1000, "currency_id": "CLP",
                    "category_id": "MLC1", "listing_type_id": "gold_special", "condition": "new",
                    "shipping": {"mode": "me2", "logistic_type": "drop_off", "free_shipping": True},
                    "variations": [{"id": "7", "price": 900}]}
    assert all(call[0] == "GET" and call[2]["body_bytes"] is None for call in transport.calls)
    assert all("api.mercadolibre.com/" in call[1] for call in transport.calls)


def test_gateway_unknown_shipping_and_no_float_rounding_or_discount_subtraction():
    shipping = MercadoCostingGateway._shipping_fee({"coverage": {"all_country": {"list_cost": "105", "currency_id": "CLP", "discount": 9}}})
    assert shipping["amount"] == "105"
    assert shipping["evidence"]["discount"] == "9"
    fee = MercadoCostingGateway._listing_fee({"listing_type_id": "gold", "sale_fee_amount": "10.5", "currency_id": "CLP",
                                              "sale_fee_details": {"percentage_fee": "8.5", "fixed_fee": 2,
                                                                    "unapproved_field": "must not leak"}}, "gold")
    assert fee["amount"] == "10.5"
    assert fee["evidence"]["sale_fee_details"] == {"percentage_fee": "8.5", "fixed_fee": "2"}
    assert MercadoCostingGateway._shipping_fee({"coverage": {"all_country": {"list_cost": None}}})["status"] == "unknown"
    assert MercadoCostingGateway._listing_fee([{"listing_type_id": "gold", "sale_fee_amount": 100}], "gold_special")["status"] == "unknown"


def test_gateway_quotes_fixed_official_gets_without_double_counting_fixed_fee_or_shipping_discount():
    class Tokens:
        def token_for(self, _ref):
            return "fake-token"

    class Transport:
        def __init__(self):
            self.calls = []

        def request(self, method, url, **kwargs):
            import json
            from types import SimpleNamespace
            self.calls.append((method, url, kwargs))
            if "/users/me" in url:
                value = {"id": 123, "site_id": "MLC"}
            elif "/sites/MLC/listing_prices" in url:
                value = [{"listing_type_id": "gold_special", "sale_fee_amount": 125,
                          "sale_fee_details": {"fixed_fee": 25}, "currency_id": "CLP"}]
            else:
                value = {"coverage": {"all_country": {"list_cost": 70, "discount": 10, "currency_id": "CLP"}}}
            return SimpleNamespace(status=200, body_bytes=json.dumps(value).encode())

    account = SimpleNamespace(credential_ref="fake-ref", channel_account_key="internal-key", config_profile={})
    transport = Transport()
    quote = MercadoCostingGateway(Tokens(), transport).quote(account, {
        "price_clp": 1000, "category_id": "MLC1", "listing_type_id": "gold_special",
        "shipping": {"mode": "me2", "logistic_type": "drop_off", "condition": "new",
                     "free_shipping": True, "item_id": "MLC234"},
    })
    assert quote["listing"]["amount"] == "125"  # sale_fee_amount already includes fixed fee
    assert quote["shipping"]["amount"] == "70"  # list_cost is already the applicable value
    assert len(transport.calls) == 3
    assert all(method == "GET" and args["body_bytes"] is None for method, _, args in transport.calls)
    assert "/sites/MLC/listing_prices?" in transport.calls[1][1]
    assert "/users/123/shipping_options/free?" in transport.calls[2][1]
    from urllib.parse import parse_qs, urlsplit
    fee_query = parse_qs(urlsplit(transport.calls[1][1]).query)
    assert fee_query == {"price": ["1000"], "category_id": ["MLC1"], "listing_type_id": ["gold_special"],
                         "currency_id": ["CLP"], "shipping_mode": ["me2"], "logistic_type": ["drop_off"]}


def test_gateway_accepts_direct_fee_dict_decimal_and_authoritative_shipping_context_independently():
    class Tokens:
        def token_for(self, _ref):
            return "fake-token"

    class Transport:
        def __init__(self, shipping_failure=False):
            self.calls = []
            self.shipping_failure = shipping_failure

        def request(self, method, url, **kwargs):
            import json
            from types import SimpleNamespace
            self.calls.append(url)
            if url.endswith("/users/me"):
                body = {"id": 123, "site_id": "MLC"}
            elif "/sites/MLC/listing_prices" in url:
                body = {"listing_type_id": "gold_special", "sale_fee_amount": "12.5", "currency_id": "CLP"}
            else:
                if self.shipping_failure:
                    return SimpleNamespace(status=503, body_bytes=b"{}")
                body = {"coverage": {"all_country": {"list_cost": "5.5", "currency_id": "CLP"}}}
            return SimpleNamespace(status=200, body_bytes=json.dumps(body).encode())

    account = SimpleNamespace(credential_ref="fake-ref", channel_account_key="internal-key", config_profile={})
    for fail in (False, True):
        transport = Transport(fail)
        result = MercadoCostingGateway(Tokens(), transport).quote(account, {
            "price_clp": 1000, "category_id": "MLC1", "listing_type_id": "gold_special",
            "item_id": "MLC8", "condition": "new",
            "shipping": {"mode": "me2", "logistic_type": "drop_off", "free_shipping": True},
        })
        assert result["listing"]["amount"] == "12.5"
        assert result["shipping"]["status"] == ("unknown" if fail else "known")
        assert "/users/123/shipping_options/free?" in transport.calls[-1] if not fail else True


def test_gateway_accepts_dimensions_and_does_not_quote_non_free_shipping():
    class Tokens:
        def token_for(self, _ref): return "fake-token"
    class Transport:
        def __init__(self): self.calls = []
        def request(self, method, url, **kwargs):
            import json
            from types import SimpleNamespace
            self.calls.append(url)
            value = ({"id": 123, "site_id": "MLC"} if url.endswith("/users/me") else
                     [{"listing_type_id": "gold_special", "sale_fee_amount": 10, "currency_id": "CLP"}] if "/listing_prices" in url else
                     {"coverage": {"all_country": {"list_cost": 4, "currency_id": "CLP"}}})
            return SimpleNamespace(status=200, body_bytes=json.dumps(value).encode())
    account = SimpleNamespace(credential_ref="fake-ref", config_profile={})
    transport = Transport()
    gateway = MercadoCostingGateway(Tokens(), transport)
    result = gateway.quote(account, {"price_clp": 1000, "category_id": "MLC1", "listing_type_id": "gold_special",
        "shipping": {"mode": "me2", "logistic_type": "drop_off", "condition": "new", "free_shipping": True,
                     "dimensions": "10x20x30,1000"}})
    assert result["shipping"]["status"] == "known"
    from urllib.parse import parse_qs, urlsplit
    assert parse_qs(urlsplit(transport.calls[-1]).query)["dimensions"] == ["10x20x30,1000"]
    result = gateway.quote(account, {"price_clp": 1000, "category_id": "MLC1", "listing_type_id": "gold_special",
        "shipping": {"mode": "me2", "logistic_type": "drop_off", "condition": "new", "free_shipping": True,
                     "dimensions": {"length": 10, "width": "20.5", "height": 30, "weight": "1.0001"}}})
    assert result["shipping"]["status"] == "known"
    assert parse_qs(urlsplit(transport.calls[-1]).query)["dimensions"] == ["10x20.5x30,1001"]
    prior_calls = len(transport.calls)
    for dimensions in (
        {"length": 10, "width": 20, "height": 30},
        {"length": 10, "width": 20, "height": 30, "weight": True},
        {"length": 10, "width": 20, "height": 30, "weight": float("inf")},
        {"length": 10, "width": 20, "height": 30, "weight": 0},
    ):
        invalid = gateway.quote(account, {"price_clp": 1000, "category_id": "MLC1", "listing_type_id": "gold_special",
            "shipping": {"mode": "me2", "logistic_type": "drop_off", "condition": "new", "free_shipping": True,
                         "dimensions": dimensions}})
        assert invalid["shipping"]["status"] == "unknown"
    assert len(transport.calls) == prior_calls + 8  # each invalid request only checks /users/me and listing fee
    result = gateway.quote(account, {"price_clp": 1000, "category_id": "MLC1", "listing_type_id": "gold_special",
        "shipping": {"mode": "me2", "logistic_type": "drop_off", "condition": "new", "free_shipping": False,
                     "dimensions": "10x20x30,1000"}})
    assert result["shipping"]["status"] == "unknown"


def test_rules_change_marks_saved_estimate_stale_and_subject_key_ignores_association_hint(tmp_path, monkeypatch):
    _, service, _, _, _, _, admin, reader, _ = _fixture(tmp_path, monkeypatch)
    subject = {"kind": "listing", "item_id": "MLC123", "variation_id": "1", "association_id": "first"}
    service.calculate(reader, "seller-ref", subject, {"price_clp": 1000}, "estimate")
    service.save_rules(admin, "seller-ref", [{"label": "Fee", "kind": "fixed_clp", "value": 1}], 0, "rules")
    rows = service.latest(reader, "seller-ref", [{"kind": "listing", "item_id": "MLC123", "variation_id": "1", "association_id": "different"}])
    assert len(rows) == 1
    assert rows[0]["staleness"]["status"] == "stale"
    assert rows[0]["staleness"]["reasons"] == ["rules_changed"]


def test_fractional_clp_and_costs_from_client_are_rejected(tmp_path, monkeypatch):
    _, service, _, _, _, _, _, reader, _ = _fixture(tmp_path, monkeypatch)
    with pytest.raises(InvalidArgumentError):
        service.calculate(reader, "seller-ref", {"kind": "plan", "plan_id": "plan-1"}, {"price_clp": "1000.5"}, "bad-price")
    with pytest.raises(InvalidArgumentError):
        service.calculate(reader, "seller-ref", {"kind": "plan", "plan_id": "plan-1"},
                          {"price_clp": 1000, "purchase_cost": 1}, "untrusted-cost")


def test_audit_failure_rolls_back_rule_cas_and_idempotency(tmp_path, monkeypatch):
    from commerce_ops.application.contracts.errors import ConflictError

    class BrokenAudit:
        def append_locked(self, connection, event):
            assert connection.in_transaction
            raise ConflictError("audit unavailable")

    data = tmp_path / "data"
    secrets = tmp_path / "secrets"
    data.mkdir()
    secrets.mkdir()
    monkeypatch.setenv("COMMERCE_OPS_DATA_ROOT", str(data))
    monkeypatch.setenv("COMMERCE_OPS_SECRETS_ROOT", str(secrets))
    database = SQLiteDatabase(data / "audit.sqlite")
    database.migrate()
    connection = database.connect()
    try:
        connection.execute(
            "INSERT INTO channel_accounts(channel_account_key,channel,display_name,status,credential_ref,config_profile,created_at) "
            "VALUES('seller-ref','mercado_libre','Account','enabled','fake-ref','{}','2026-10-01T00:00:00.000000+00:00')"
        )
    finally:
        connection.close()
    repository = SQLiteCostingRepository(database, BrokenAudit())
    account = SimpleNamespace(channel=Channel.MERCADO_LIBRE, channel_account_key="seller-ref", display_name="Account",
                              credential_ref="fake-ref", status="enabled", config_profile={})
    service = CostingService(Accounts(account), Grants(), Gateway(), repository, Gate(),
                             lambda: datetime(2026, 10, 13, 12, tzinfo=timezone.utc), Resolver())
    admin = ExecutionContext("admin", Source.CLI, frozenset({Capability.ADMIN}))
    with pytest.raises(ConflictError):
        service.save_rules(admin, "seller-ref", [{"label": "Fee", "kind": "fixed_clp", "value": 1}], 0, "audit-fail")
    assert repository.list_rules("seller-ref") is None
    connection = database.connect()
    try:
        assert connection.execute("SELECT count(*) FROM costing_rule_idempotency").fetchone()[0] == 0
    finally:
        connection.close()


def test_scenario_is_part_of_idempotency_and_source_change_before_save_conflicts(tmp_path, monkeypatch):
    _, service, _, resolver, gateway, _, _, reader, _ = _fixture(tmp_path, monkeypatch)
    subject = {"kind": "plan", "plan_id": "plan-1"}
    service.calculate(reader, "seller-ref", subject, {"price_clp": 1000}, "scenario-key")
    with pytest.raises(IdempotencyConflictError):
        service.calculate(reader, "seller-ref", subject, {"price_clp": 1000, "scenario": "promotion"}, "scenario-key")

    original_quote = gateway.quote
    def quote_then_change(account, inputs):
        result = original_quote(account, inputs)
        resolver.current = False
        return result
    gateway.quote = quote_then_change
    with pytest.raises(ConflictError):
        service.calculate(reader, "seller-ref", subject, {"price_clp": 1100}, "source-changed")


def test_listing_estimates_project_saved_plan_estimates_without_mutating_history(tmp_path, monkeypatch):
    _, service, repo, resolver, _, _, _, reader, _ = _fixture(tmp_path, monkeypatch)
    subject = {"kind": "plan", "plan_id": "plan-bundle", "sale_key": "bundle-1"}
    saved = service.calculate(reader, "seller-ref", subject, {"price_clp": 1000}, "plan-estimate")
    resolver.listing_subjects = lambda _ctx, _account, _ids: [
        {"item_id": "MLC123", "variation_id": "9", "subject": subject},
    ]
    rows = service.listing_estimates(reader, "seller-ref", ["MLC123"])
    regular = next(row for row in rows if row["scenario"] == "regular")
    assert regular["subject"] == {"kind": "listing", "item_id": "MLC123", "variation_id": "9"}
    assert regular["source_subject"] == subject
    assert regular["calculation_id"] == saved["calculation_id"]
    assert len(repo.history("seller-ref", saved["subject_key"], "regular")) == 1


def test_calculation_rejects_rule_revision_change_during_quote(tmp_path, monkeypatch):
    _, service, repo, _, gateway, _, admin, reader, _ = _fixture(tmp_path, monkeypatch)
    original_quote = gateway.quote
    changed = False
    def quote_then_change_rules(account, inputs):
        nonlocal changed
        result = original_quote(account, inputs)
        if not changed:
            changed = True
            service.save_rules(admin, "seller-ref", [{"label": "Changed", "kind": "fixed_clp", "value": 1}], 0, "during-quote")
        return result
    gateway.quote = quote_then_change_rules
    with pytest.raises(ConflictError):
        service.calculate(reader, "seller-ref", {"kind": "plan", "plan_id": "plan-1"},
                          {"price_clp": 1000}, "rule-changed")
    assert repo.history("seller-ref", CostingService._subject_key({"kind": "plan", "plan_id": "plan-1"}), "regular") == []


def test_calculation_rechecks_account_authorization_before_commit(tmp_path, monkeypatch):
    _, service, _, _, gateway, _, _, reader, _ = _fixture(tmp_path, monkeypatch)
    accounts = service._accounts
    original_quote = gateway.quote
    def quote_then_disable(account, inputs):
        result = original_quote(account, inputs)
        accounts.account.status = ChannelAccountStatus.DISABLED
        return result
    gateway.quote = quote_then_disable
    with pytest.raises(NotFoundError) as exc:
        service.calculate(reader, "seller-ref", {"kind": "plan", "plan_id": "plan-1"},
                          {"price_clp": 1000}, "account-disabled")
    assert getattr(exc.value, "details", {}).get("reason") == "account_not_found"



@pytest.mark.parametrize('components', [[], [{'internal_sku': 'SKU-1', 'units': 1, 'purchase_cost': None}]])
@pytest.mark.parametrize('quote_unavailable', [False, True])
def test_all_missing_purchase_cost_can_persist_unknown_snapshot(tmp_path, monkeypatch, components, quote_unavailable):
    from commerce_ops.application.costing.contracts import CostingGatewayError
    _, service, _, resolver, gateway, _, _, reader, _ = _fixture(tmp_path, monkeypatch)
    resolver.components = components
    if quote_unavailable:
        def unavailable(*args):
            raise CostingGatewayError('synthetic unavailable')
        gateway.quote = unavailable
    snapshot = service.calculate(reader, 'seller-ref', {'kind': 'listing', 'item_id': 'MLC123'}, {}, 'all-missing')
    assert snapshot['cost']['known_subtotal_clp'] == 0
    assert snapshot['cost']['total_clp'] is None
    assert snapshot['totals']['total_clp'] is None
    assert snapshot['totals']['gross_profit_clp'] is None
    if quote_unavailable:
        assert snapshot['totals']['known_subtotal_clp'] == 0
    assert service.latest(reader, 'seller-ref', [{'kind': 'listing', 'item_id': 'MLC123'}])[0]['calculation_id'] == snapshot['calculation_id']
