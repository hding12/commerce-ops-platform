from dataclasses import replace
import pytest

from commerce_ops.application.contracts import (
    Source,
    Role,
    PermissionDeniedError,
    InvalidStateError,
    ConflictError,
)
from commerce_ops.application.finance.ad_review import review_ads
from commerce_ops.infrastructure.sqlite.finance_links import FinanceLinks
from commerce_ops.infrastructure.sqlite.finance_repository import (
    SQLiteFinanceRepository,
)
from test_finance_repository import make_db, Gate
from test_finance_service import context, make_service, NOW
from test_finance_reporting import snapshot


def setup(monkeypatch, tmp_path):
    db = make_db(tmp_path)
    ctx = replace(context(), source=Source.CLI)
    service = make_service()[0]
    repo = service._store = SQLiteFinanceRepository(db)
    service._profit_links = FinanceLinks(db)
    service._gate.require_write_allowed_in_transaction = (
        Gate().require_write_allowed_in_transaction
    )
    c = db.connect()
    try:
        with c:
            c.execute("""INSERT INTO ads_analytics_runs(run_id,channel_account_key,date_from,date_to,trigger_kind,triggered_by,status,generation,request_key,requested_at)
                       VALUES('r','shop-a','2026-09-01','2026-10-31','manual','admin','complete',1,'k','test')""")
            c.execute(
                "INSERT INTO ads_dataset_versions VALUES('shop-a',1,'r','ts','America/Santiago','CLP','{}','{}')"
            )
            c.execute(
                "INSERT INTO mutation_journal(mutation_id,operation,status,idempotency_key,payload_ref,created_at,updated_at,completed_at,needs_review_reason) VALUES('m','product.apply','completed','i',NULL,'ts','ts','ts',NULL)"
            )
            c.execute(
                "INSERT INTO product_revisions VALUES('r','example',1,NULL,?,?,'m','admin',NULL,NULL,'ts')",
                ("a" * 64, "a" * 64),
            )
    finally:
        c.close()
    months = ["2026-09", "2026-10"]
    opts = dict(context=ctx, now=NOW, write_gate=service._gate)
    job = repo.create_job(
        **opts,
        account_keys=["shop-a"],
        months=months,
        period="2026",
        idempotency_key="job",
    )
    opts["job_id"] = job["job_id"]
    repo.claim_job(**opts)
    for m in months:
        p = dict(
            snapshot(month=m, orders=[], costs=[], fees=[])["payload"],
            account_key="shop-a",
            month=m,
        )
        repo.save_month(**opts, account_key="shop-a", month=m, payload=p)
    repo.finish_job(**opts, status="succeeded", last_error_code=None)

    def daily(*args):
        for m in months:
            yield m + "-01", "item", "MLC100", 100
            yield m + "-01", "item", "MLC200", 50
            yield m + "-01", "campaign", "c", 150

    monkeypatch.setattr(
        "commerce_ops.application.finance.product_profit.daily_spend", daily
    )
    decisions = {m: {"MLC100": "example", "MLC200": None} for m in months}
    return service, ctx, decisions, db


def test_confirm_two_months_and_replay(tmp_path, monkeypatch):
    s, ctx, d, db = setup(monkeypatch, tmp_path)
    with pytest.raises(PermissionDeniedError):
        review_ads(s, context(), "shop-a", d)
    with pytest.raises(PermissionDeniedError):
        review_ads(s, replace(context(Role.EDITOR), source=Source.CLI), "shop-a", d)
    with pytest.raises(InvalidStateError):
        review_ads(s, ctx, "shop-a", {"2026-09": {"MLC100": "other"}})
    with pytest.raises(InvalidStateError):
        review_ads(s, ctx, "shop-a", {"2026-09": {"MLC404": None}})
    fp = review_ads(s, ctx, "shop-a", d)["fingerprint"]
    with pytest.raises(ConflictError):
        review_ads(s, ctx, "shop-a", d, confirm="0" * 64)
    s._gate.enabled = False
    with pytest.raises(InvalidStateError):
        review_ads(s, ctx, "shop-a", d, confirm=fp)
    s._gate.enabled = True
    assert not review_ads(s, ctx, "shop-a", d, confirm=fp)["replayed"]
    assert review_ads(s, ctx, "shop-a", d, confirm=fp)["replayed"]
    r = s.product_profit(ctx, period="2026-09", account_key="shop-a")
    m = r["months"][0]
    assert m["uncarded"] == [dict(item="MLC200", amount="50")]
    assert m["unmatched"] == "0" and m["natural"]["items"] == "150"
    assert r["products"][0]["product"] == "example" and r["products"][0]["ads"] == "100"
    assert r["products"][0]["spend"][0]["reviewed"]
    assert s._profit_links.read("shop-a", NOW) == ([], [])
    monkeypatch.setattr(
        "commerce_ops.application.finance.product_profit.daily_spend",
        lambda *args: [("2026-09-01", "item", "MLC100", 101)],
    )
    assert s.product_profit(ctx, period="2026-09")["months"][0]["unmatched"] == "101"


def test_rollback_two_months_when_last_snapshot_fails(tmp_path, monkeypatch):
    s, ctx, d, db = setup(monkeypatch, tmp_path)
    fp = review_ads(s, ctx, "shop-a", d)["fingerprint"]
    c = db.connect()
    try:
        c.execute(
            """CREATE TRIGGER fail_month BEFORE UPDATE ON finance_month_current WHEN OLD.month='2026-10' BEGIN SELECT RAISE(ABORT,'synthetic stop'); END"""
        )
    finally:
        c.close()
    import sqlite3

    with pytest.raises(sqlite3.IntegrityError):
        review_ads(s, ctx, "shop-a", d, confirm=fp)
    assert review_ads(s, ctx, "shop-a", d)["fingerprint"] == fp


def test_cli_rejects_duplicates_and_checks_operator(tmp_path, monkeypatch, capsys):
    import io, json
    from types import SimpleNamespace
    from commerce_ops.cli import finance_ad_review as cli

    s, ctx, d, db = setup(monkeypatch, tmp_path)
    called = []
    monkeypatch.setattr(
        cli,
        "build_default_context",
        lambda: SimpleNamespace(
            authorization=SimpleNamespace(
                require_system_operator=lambda: called.append(True)
            ),
            actor=lambda: ctx.actor,
        ),
    )
    monkeypatch.setattr(cli, "resolve_config", lambda: None)
    monkeypatch.setattr(cli, "open_runtime", lambda _: None)
    monkeypatch.setattr(cli, "build_finance_service", lambda _: s)
    args = ["--account-key", "shop-a"]
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO('{"k":null,"k":null}'))
    assert cli.main(args) == 1
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO(json.dumps(d)))
    assert cli.main(args) == 0
    fp = json.loads(capsys.readouterr().out)["fingerprint"]
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO(json.dumps(d)))
    assert cli.main(args + ["--confirm", fp]) == 0
    assert json.loads(capsys.readouterr().out)["replayed"] is False
    assert len(called) == 3
