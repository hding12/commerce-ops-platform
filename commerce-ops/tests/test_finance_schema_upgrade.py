import importlib.util
from pathlib import Path
from types import SimpleNamespace
import pytest
from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import InvalidStateError, PermissionDeniedError
from commerce_ops.infrastructure.sqlite import SQLiteDatabase
from commerce_ops.infrastructure.sqlite import migrations

spec=importlib.util.spec_from_file_location('finance_upgrade',Path(__file__).resolve().parents[2]/'scripts/operations/finance_schema_upgrade.py')
mod=importlib.util.module_from_spec(spec);spec.loader.exec_module(mod)

def setup(tmp_path,monkeypatch):
    root=tmp_path.resolve();data=root/'data';data.mkdir();secrets=root/'secrets';secrets.mkdir()
    db=SQLiteDatabase(data/'test.sqlite');all_m=migrations.get_migrations()
    with monkeypatch.context() as m:
        m.setattr(migrations,'get_migrations',lambda:all_m[:56]);db.migrate()
    # Rehearse the historical finance release with its own frozen registry.
    monkeypatch.setattr(migrations, 'get_migrations', lambda: all_m[:57])
    a=mod.SQLiteUpgradeAdapter(SimpleNamespace(db_path=str(data/'test.sqlite'),real_data_root=str(data),real_secrets_root=str(secrets)))
    return a,mod.FinanceSchemaUpgrade(a),root/'backup'

def ctx(admin=True):return ExecutionContext('synthetic-admin',Source.CLI,frozenset({Capability.READ,Capability.ADMIN} if admin else {Capability.READ}))

def test_rehearsal_keeps_source_then_apply_is_exact(tmp_path,monkeypatch):
    a,s,out=setup(tmp_path,monkeypatch)
    before=mod.SQLiteUpgradeAdapter.inventory(a.db)
    report=s.run(ctx(),out)
    assert report['restore_verified'] and not report['applied'] and a.version()==56
    assert before==mod.SQLiteUpgradeAdapter.inventory(a.db)
    assert not (out/'restore-check.sqlite').exists()
    report=s.run(ctx(),out.with_name('final'),apply=True)
    assert report['applied'] and a.version()==57 and a.mode()=='maintenance_read_only'
    assert SQLiteDatabase(out/'database.sqlite').schema_version()==56
    with pytest.raises(InvalidStateError):s.run(ctx(),out.with_name('retry'),apply=True)

@pytest.mark.parametrize('reason',['unauthorized','writable','pending','exists','inside','space'])
def test_guards_no_upgrade(tmp_path,monkeypatch,reason):
    a,s,out=setup(tmp_path,monkeypatch)
    context=ctx(reason!='unauthorized')
    if reason=='writable':monkeypatch.setattr(a,'mode',lambda:'write_enabled')
    if reason=='pending':monkeypatch.setattr(a,'require_quiet',lambda:(_ for _ in ()).throw(InvalidStateError('pending')))
    if reason=='exists':out.mkdir()
    if reason=='inside':out=Path(a.paths.real_data_root)/'backup'
    if reason=='space':monkeypatch.setattr(mod.shutil,'disk_usage',lambda _:SimpleNamespace(free=0))
    with pytest.raises((InvalidStateError,PermissionDeniedError)):s.run(context,out,apply=True)
    assert a.version()==56


def test_rehearsal_failure_preserves_source_and_backup(tmp_path,monkeypatch):
    a,s,out=setup(tmp_path,monkeypatch)
    monkeypatch.setattr(a,'migrate_checked',lambda _:(_ for _ in ()).throw(InvalidStateError('synthetic failure')))
    with pytest.raises(InvalidStateError):s.run(ctx(),out,apply=True)
    assert a.version()==56 and (out/'database.sqlite').is_file()


def test_hero_upgrade_rehearses_57_then_applies_58(tmp_path, monkeypatch):
    with monkeypatch.context() as scoped:
        old, _, out = setup(tmp_path, scoped)
        old.db.migrate()
    registry = migrations.get_migrations()
    monkeypatch.setattr(migrations,'get_migrations',lambda:registry[:58])
    adapter = mod.HeroUsageUpgradeAdapter(old.paths)
    service = mod.FinanceSchemaUpgrade(adapter)
    assert adapter.version() == 57
    with pytest.raises(InvalidStateError):
        mod.FinanceSchemaUpgrade(old).run(ctx(), out)
    report = service.run(ctx(), out)
    assert report['restore_verified'] and adapter.version() == 57
    report = service.run(ctx(), out.with_name('final'), apply=True)
    assert report['applied'] and report['schema_to'] == 58 and adapter.version() == 58
    assert adapter.mode() == 'maintenance_read_only'
    assert SQLiteDatabase(out/'database.sqlite').schema_version() == 57


def test_streamed_restore_is_exclusive_and_hash_checked(tmp_path):
    src, dst = tmp_path / "source", tmp_path / "restore"
    src.write_bytes(b"a" * (1024 * 1024 + 3))
    assert mod.copy_with_digest(src, dst) == mod.sha256(src) == mod.sha256(dst)
    assert dst.stat().st_mode & 0o077 == 0
    with pytest.raises(FileExistsError):
        mod.copy_with_digest(src, dst)


def test_performance_upgrade_keeps_original_business_inventory(tmp_path, monkeypatch):
    registry = migrations.get_migrations()
    with monkeypatch.context() as scoped:
        old, _, out = setup(tmp_path, scoped)
        scoped.setattr(migrations,'get_migrations',lambda:registry[:58])
        old.db.migrate()
    monkeypatch.setattr(migrations,'get_migrations',lambda:registry[:59])
    adapter = mod.PerformanceUpgradeAdapter(old.paths)
    assert adapter.version()==58
    report = mod.FinanceSchemaUpgrade(adapter).run(ctx(), out, apply=True)
    assert report["restore_verified"] and adapter.version()==59
    assert SQLiteDatabase(out/'database.sqlite').schema_version()==58


def test_visit_schedule_upgrade(tmp_path, monkeypatch):
    registry = migrations.get_migrations()
    with monkeypatch.context() as scoped:
        old, _, out = setup(tmp_path, scoped)
        scoped.setattr(migrations,'get_migrations',lambda:registry[:59])
        old.db.migrate()
    monkeypatch.setattr(migrations, "get_migrations", lambda: registry[:60])
    adapter = mod.VisitScheduleUpgradeAdapter(old.paths)
    assert adapter.version()==59
    report = mod.FinanceSchemaUpgrade(adapter).run(ctx(), out, apply=True)
    assert report["restore_verified"] and adapter.version()==60
    assert SQLiteDatabase(out/'database.sqlite').schema_version()==59
