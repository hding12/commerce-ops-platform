"""限定 Admin 发布操作：财务 56→57 、主图投影 57→58 或商品表现 58→59、访问调度 59→60，一致数据库快照及隔离恢复；不迁移业务行。"""
from __future__ import annotations
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
from datetime import datetime, timezone
from urllib.parse import quote
from commerce_ops.application.contracts import Capability, ExecutionContext, Source, PermissionDeniedError
from commerce_ops.application.contracts.errors import InvalidStateError


def sha256(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''): h.update(chunk)
    return h.hexdigest()


def copy_with_digest(source, destination):
    digest = hashlib.sha256()
    with open(source, 'rb') as src, os.fdopen(
        os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb'
    ) as dst:
        for chunk in iter(lambda: src.read(1024 * 1024), b''):
            digest.update(chunk)
            dst.write(chunk)
        dst.flush()
        os.fsync(dst.fileno())
    return digest.hexdigest()


class FinanceSchemaUpgrade:
    """Admin Application 编排；adapter 管理存储，service 决定维护策略。"""
    def __init__(self, adapter): self.adapter = adapter

    def run(self, ctx, output, *, apply=False):
        if ctx.source != Source.CLI or Capability.ADMIN not in ctx.capabilities:
            raise PermissionDeniedError('Admin CLI required')
        a = self.adapter
        with a.lock:
            if a.version() != a.source_version:
                raise InvalidStateError(f'requires exact schema {a.source_version}; inspect prior result before retry')
            if apply and a.mode() != 'maintenance_read_only':
                raise InvalidStateError('maintenance mode required')
            a.require_quiet()
            report = a.backup_and_rehearse(output)
            if apply:
                if a.mode() != 'maintenance_read_only': raise InvalidStateError('maintenance mode changed')
                a.require_quiet()
                a.upgrade()
                a.audit(ctx, report['backup_sha256'])
                report['applied'] = True
            a.save_report(output, report)
            return report


class SQLiteUpgradeAdapter:
    source_version = 56
    migration_name = 'create-manual-finance-snapshots'
    audit_reason = '用户批准财务模块部署；仅新增财务表，原业务表保留'

    def __init__(self, paths):
        from commerce_ops.infrastructure.sqlite import SQLiteDatabase
        from commerce_ops.infrastructure.locking import GlobalWriteLock
        self.paths = paths
        self.db = SQLiteDatabase(paths.db_path)
        self.lock = GlobalWriteLock(Path(paths.db_path + '.lock'))

    def version(self): return self.db.schema_version()

    def mode(self):
        from commerce_ops.infrastructure.system import SQLiteSystemStateRepository
        return str(SQLiteSystemStateRepository(self.db).get().mode)

    def require_quiet(self):
        from commerce_ops.application.backup.service import _scan_quiescence
        if _scan_quiescence(self.paths.db_path) is not None:
            raise InvalidStateError('pending work prevents schema upgrade')

    @staticmethod
    def check(db):
        if [x.detail for x in db.integrity_check()] != ['ok'] or db.foreign_key_check():
            raise InvalidStateError('database integrity check failed')

    added_tables = {"finance_sync_jobs", "finance_month_snapshots", "finance_month_current"}

    @classmethod
    def inventory(cls, db):
        c = db.connect()
        try:
            tables = c.execute("SELECT name,sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' AND name!='schema_migrations' ORDER BY name").fetchall()
            return [(name, sql, c.execute('SELECT count(*) FROM "'+name.replace('"','""')+'"').fetchone()[0]) for name,sql in tables if name not in cls.added_tables]
        finally: c.close()

    @classmethod
    def migrate_checked(cls, db):
        from commerce_ops.infrastructure.sqlite.migrations import get_migrations
        registry = get_migrations()
        target = cls.source_version + 1
        if registry[-1].version != target or registry[-1].name != cls.migration_name:
            raise InvalidStateError(f'candidate schema is not reviewed migration {target}')
        before = cls.inventory(db)
        if db.migrate() != (target,): raise InvalidStateError('unexpected migration result')
        SQLiteUpgradeAdapter.check(db)
        if cls.inventory(db) != before:
            raise InvalidStateError('existing business tables changed')

    def backup_and_rehearse(self, output):
        from commerce_ops.infrastructure.sqlite import SQLiteDatabase
        out = Path(output)
        if not out.is_absolute() or out.exists() or out.is_symlink():
            raise InvalidStateError('backup destination must be a new absolute directory')
        parent = out.parent
        if parent.resolve() != parent or not parent.is_dir():
            raise InvalidStateError('backup parent must exist without symlink components')
        for root in (Path(self.paths.real_data_root), Path(self.paths.real_secrets_root)):
            if out == root or out.is_relative_to(root) or root.is_relative_to(out):
                raise InvalidStateError('backup must be outside managed roots')
        size = os.stat(self.paths.db_path, follow_symlinks=False).st_size
        if Path(self.paths.db_path).is_symlink() or shutil.disk_usage(parent).free < size * 2 + 512 * 1024**2:
            raise InvalidStateError('unsafe source or insufficient backup/restore capacity')
        out.mkdir(mode=0o700)
        backup, restored = out/'database.sqlite', out/'restore-check.sqlite'
        fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600); os.close(fd)
        source = sqlite3.connect('file:'+quote(self.paths.db_path, safe='/')+'?mode=ro', uri=True, autocommit=True)
        destination = sqlite3.connect(backup)
        try: source.backup(destination, pages=1024)
        finally: destination.close(); source.close()
        snapshot = SQLiteDatabase(backup)
        self.check(snapshot)
        if snapshot.schema_version() != self.source_version: raise InvalidStateError('backup schema mismatch')
        with open(backup, 'rb') as f: os.fsync(f.fileno())
        digest = copy_with_digest(backup, restored)
        if sha256(restored) != digest: raise InvalidStateError('isolated restore hash mismatch')
        self.migrate_checked(SQLiteDatabase(restored))
        restored.unlink()  # Only our verified temporary restore; immutable backup retained.
        return {'schema_from':self.source_version,'schema_to':self.source_version+1,'scope':'sqlite-only','backup_sha256':digest,
                'backup_bytes':backup.stat().st_size,'restore_verified':True,'migration_rehearsed':True,
                'existing_tables_preserved':True,'applied':False,'created_at':datetime.now(timezone.utc).isoformat()}

    def upgrade(self): self.migrate_checked(self.db)

    def audit(self, ctx, digest):
        from commerce_ops.application.audit import AuditEvent, AuditResult
        from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository
        SQLiteAuditEventRepository(self.db).append(AuditEvent.from_context(ctx,
            event_id=f'schema-{self.source_version+1}-'+digest,action='system.schema_upgrade',object_type='schema',object_id=str(self.source_version+1),
            result=AuditResult.SUCCESS,change_summary={'from':self.source_version,'to':self.source_version+1,'backup_sha256':digest,'scope':'sqlite-only'},
            reason=self.audit_reason))

    @staticmethod
    def save_report(output, report):
        with (Path(output)/'report.json').open('x') as f:
            json.dump(report,f,ensure_ascii=False,indent=2); f.flush(); os.fsync(f.fileno())
        os.chmod(Path(output)/'report.json',0o600)


class HeroUsageUpgradeAdapter(SQLiteUpgradeAdapter):
    source_version = 57
    migration_name = 'project-hero-usage'
    audit_reason = '主图使用关系投影回填，保留原始计划及审计'

    added_tables = {"hero_usage_plans"}


class PerformanceUpgradeAdapter(SQLiteUpgradeAdapter):
    source_version = 58
    migration_name = 'product-performance-history'
    audit_reason = '新增商品表现采集表，不改写历史订单和广告'
    added_tables = {"product_performance_cursor", "product_performance_days"}


class VisitScheduleUpgradeAdapter(SQLiteUpgradeAdapter):
    source_version = 59
    migration_name = 'product-visit-schedule'
    audit_reason = '新增访问补采调度表，保留既有采集记录'
    added_tables = {"product_visit_schedule"}


def main():
    from commerce_ops.config import RuntimeConfig
    from commerce_ops.infrastructure.paths import DataPaths
    from commerce_ops.infrastructure.caddy.lifecycle import SystemOperatorAuthorization
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',required=True); parser.add_argument('--apply',action='store_true')
    targets = parser.add_mutually_exclusive_group()
    targets.add_argument('--performance', action='store_true', help='仅执行 58→59 商品表现升级')
    targets.add_argument('--hero-usage', action='store_true', help='仅执行 57→58 主图投影升级')
    targets.add_argument('--visit-schedule', action='store_true', help='仅执行 59→60 访问调度升级')
    args = parser.parse_args()
    op = SystemOperatorAuthorization(); op.require_system_operator(); os.umask(0o077)
    ctx = ExecutionContext(op.principal_username(),Source.CLI,frozenset({Capability.READ,Capability.ADMIN}))
    adapter = PerformanceUpgradeAdapter if args.performance else (HeroUsageUpgradeAdapter if args.hero_usage else SQLiteUpgradeAdapter)
    if args.visit_schedule:
        adapter = VisitScheduleUpgradeAdapter
    result = FinanceSchemaUpgrade(adapter(DataPaths(RuntimeConfig.from_env()))).run(ctx,args.output,apply=args.apply)
    print(json.dumps(result,ensure_ascii=False))

if __name__ == '__main__': main()
