from datetime import datetime, timezone
from decimal import Decimal

import pytest
import csv
import io
import hashlib
import json

from commerce_ops.application.ads.read_service import AdsReadService
from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import InvalidArgumentError, InvalidStateError, PermissionDeniedError
from commerce_ops.application.channel.accounts import Channel, ChannelAccount, ChannelAccountStatus


def _account(key="ml-one", channel=Channel.MERCADO_LIBRE, credential_ref="credential-ref"):
    return ChannelAccount(channel, key, "Cuenta", credential_ref, ChannelAccountStatus.ENABLED)


class Accounts:
    def __init__(self, *accounts): self.values = accounts
    def list_accounts(self): return self.values
    def get_account(self, key): return next((a for a in self.values if a.channel_account_key == key), None)


class Grants:
    def __init__(self, allowed=()): self.allowed = set(allowed)
    def can_access(self, actor, key): return (actor, key) in self.allowed


class Gateway:
    def __init__(self, value=None, error=None): self.value, self.error, self.calls = value, error, 0
    def fetch(self, account, *, date_from, date_to, campaign_id=None):
        self.calls += 1
        if self.error: raise self.error
        return self.value


class Store(Grants):
    def __init__(self, allowed=()): super().__init__(allowed); self.snapshots = {}; self.saved = []
    def load_snapshot(self, account_key, query_key): return self.snapshots.get((account_key, query_key))
    def save_snapshot(self, account_key, query_key, snapshot):
        self.saved.append((account_key, query_key, snapshot)); self.snapshots[(account_key, query_key)] = snapshot


def _context(actor="viewer", source=Source.WEB, caps=(Capability.READ,)):
    return ExecutionContext(actor, source, frozenset(caps))


def _data(**kwargs):
    return {"site_id": "MLC", "currency_id": "CLP", "advertiser_id": "adv-1",
            "campaigns": [], "groups": [], "items": [], "daily": [], "warnings": [], **kwargs}


def _service(*, keys=(("viewer", "ml-one"),), response=None, error=None, accounts=None):
    return AdsReadService(accounts=accounts or Accounts(_account(), _account("ml-two"), _account("paris", Channel.PARIS)),
                          gateway=Gateway(response or _data(), error), store=Store(keys),
                          clock=lambda: datetime(2026, 10, 8, 12, tzinfo=timezone.utc))


def test_accounts_only_returns_granted_ml_and_never_credential_ref():
    values = _service().accounts(_context())
    assert values == [{"channel_account_key": "ml-one", "display_name": "Cuenta"}]
    assert "credential_ref" not in str(values)


def test_cross_account_and_machine_access_are_denied():
    service = _service()
    with pytest.raises(PermissionDeniedError):
        service.report(_context(), "ml-two", date_from="2026-10-01", date_to="2026-10-08")
    with pytest.raises(PermissionDeniedError):
        service.report(_context("machine:ads", caps=(Capability.READ,)), "ml-one", date_from="2026-10-01", date_to="2026-10-08")
    with pytest.raises(PermissionDeniedError):
        _service(accounts=Accounts()).accounts(_context("machine:ads", caps=(Capability.READ,)))


def test_partial_does_not_replace_complete_snapshot_and_stale_is_distinct():
    service = _service()
    query = dict(date_from="2026-10-01", date_to="2026-10-08")
    fresh = service.report(_context(), "ml-one", **query)
    assert fresh["status"] == "fresh"
    service._gateway.value = _data(warnings=["groups incomplete"])
    partial = service.report(_context(), "ml-one", **query)
    assert partial["status"] == "partial"
    assert len(service._store.saved) == 1
    service._gateway.error = RuntimeError("provider failed")
    stale = service.report(_context(), "ml-one", **query)
    assert stale["status"] == "stale"
    assert stale["campaigns"] == []


def test_failed_query_without_snapshot_returns_error_and_csv_rejects_formulas():
    service = _service(error=RuntimeError("provider failed"))
    query = dict(date_from="2026-10-01", date_to="2026-10-08")
    report = service.report(_context(), "ml-one", **query)
    assert report["status"] == "error"
    with pytest.raises(InvalidStateError):
        service.export_csv(_context(), "ml-one", **query)

    service = _service(response=_data(campaigns=[{"id": "1", "name": "=HYPERLINK(\"x\")", "status": "active",
        "budget": "100", "roas_target": "2", "strategy": "PROFITABILITY", "currency_id": "CLP",
        "metrics": {"prints": 0, "clicks": 0, "cost": Decimal("0"), "total_amount": None,
                    "units_quantity": 0, "roas": None, "acos": None, "ctr": None, "cpc": None},
        "health": {"impression_share": 0.12, "top_impression_share": 0.23,
                   "lost_impression_share_by_budget": 0.34, "lost_impression_share_by_ad_rank": 0.45,
                   "acos_benchmark": 56}}]))
    csv = service.export_csv(_context(), "ml-one", **query)
    assert "'=HYPERLINK" in csv
    assert "health.impression_share" in csv
    assert "0.12" in csv and "health.acos_benchmark" in csv


def test_csv_has_unique_prefixed_metadata_and_emits_row_for_empty_result():
    service = _service(response=_data(campaigns=[{"id": "1", "name": "Campaign", "status": "paused"}]))
    query = dict(date_from="2026-10-01", date_to="2026-10-08")
    rows = list(csv.DictReader(io.StringIO(service.export_csv(_context(), "ml-one", **query))))
    assert len(rows) == 1
    assert rows[0]["query_report_status"] == "fresh"
    assert rows[0]["status"] == "paused"
    assert rows[0]["query_currency_id"] == "CLP"
    empty = _service().export_csv(_context(), "ml-one", **query)
    empty_rows = list(csv.DictReader(io.StringIO(empty)))
    assert len(empty_rows) == 1 and empty_rows[0]["query_account_key"] == "ml-one"


def test_non_campaign_exports_require_selected_campaign():
    service = _service()
    with pytest.raises(InvalidArgumentError) as error:
        service.export_csv(_context(), "ml-one", date_from="2026-10-01", date_to="2026-10-08", kind="items")
    assert error.value.details["reason"] == "required_for_export_kind"
    assert service._gateway.calls == 0


def test_query_window_campaign_id_and_gateway_authorization_errors_fail_closed():
    service = _service()
    with pytest.raises(InvalidArgumentError):
        service.report(_context(), "ml-one", date_from="2026-07-10", date_to="2026-10-08")
    with pytest.raises(InvalidArgumentError):
        service.report(_context(), "ml-one", date_from="2026-10-01", date_to="2026-10-09")
    with pytest.raises(InvalidArgumentError):
        service.report(_context(), "ml-one", date_from="2026-10-01", date_to="2026-10-08", campaign_id="1\n")
    service.report(_context(), "ml-one", date_from="2026-10-01", date_to="2026-10-08")
    from commerce_ops.application.contracts.errors import PermissionDeniedError as Denied
    service._gateway.error = Denied("campaign does not belong to account")
    with pytest.raises(Denied):
        service.report(_context(), "ml-one", date_from="2026-10-01", date_to="2026-10-08")


def test_cache_failure_keeps_successful_fresh_report():
    service = _service()
    service._store.save_snapshot = lambda *args: (_ for _ in ()).throw(OSError("disk unavailable"))
    report = service.report(_context(), "ml-one", date_from="2026-10-01", date_to="2026-10-08")
    assert report["status"] == "fresh"
    assert report["campaigns"] == []
    assert any("快照未能更新" in warning for warning in report["warnings"])


def test_account_credential_rebinding_does_not_reuse_previous_snapshot():
    account = _account()
    accounts = Accounts(account)
    service = _service(accounts=accounts)
    query = dict(date_from="2026-10-01", date_to="2026-10-08")
    service.report(_context(), "ml-one", **query)
    accounts.values = (_account(credential_ref="other-seller-ref"),)
    service._gateway.error = RuntimeError("offline")
    report = service.report(_context(), "ml-one", **query)
    assert report["status"] == "error"


def test_legacy_snapshot_schema_is_not_reused_for_expanded_metrics_report():
    account = _account()
    service = _service(accounts=Accounts(account), error=RuntimeError("offline"))
    profile = json.dumps(dict(account.config_profile or {}), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    account_scope = hashlib.sha256(f"{account.credential_ref}\0{profile}".encode()).hexdigest()
    legacy_key = hashlib.sha256(json.dumps(
        [account_scope, "2026-10-01", "2026-10-08", None],
        ensure_ascii=False, separators=(",", ":"),
    ).encode()).hexdigest()
    service._store.snapshots[("ml-one", legacy_key)] = _data(campaigns=[{"id": "legacy"}])

    report = service.report(_context(), "ml-one", date_from="2026-10-01", date_to="2026-10-08")

    assert report["status"] == "error"
    assert report["campaigns"] == []


def test_grant_revoked_during_upstream_query_does_not_return_or_cache_data():
    service = _service()
    original = service._gateway.fetch
    def revoke_during_fetch(*args, **kwargs):
        service._store.allowed.clear()
        return original(*args, **kwargs)
    service._gateway.fetch = revoke_during_fetch
    with pytest.raises(PermissionDeniedError):
        service.report(_context(), "ml-one", date_from="2026-10-01", date_to="2026-10-08")
    assert not service._store.saved


def test_upstream_permission_error_has_actionable_safe_message():
    class Unavailable(Exception):
        code = "upstream_http_error"
        http_status = 403
    service = _service(error=Unavailable("secret response must not escape"))
    report = service.report(_context(), "ml-one", date_from="2026-10-01", date_to="2026-10-08")
    assert "Publicidad" in report["message"]
    assert "secret" not in report["message"]
