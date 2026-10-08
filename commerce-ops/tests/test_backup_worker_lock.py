"""备份识别 Worker 正常进程锁，仍拒绝异常路径。"""
import pytest
from commerce_ops.application.backup.service import _check_source_db_directory
from commerce_ops.application.contracts.errors import CommerceOpsError


def _db(tmp_path):
    db = tmp_path / 'commerce-ops.sqlite3'
    db.write_bytes(b'synthetic')
    return db


def test_worker_regular_lock_is_allowed(tmp_path):
    db = _db(tmp_path)
    (tmp_path / 'worker-process.lock').write_bytes(b'')
    _check_source_db_directory(str(db))


@pytest.mark.parametrize('kind', ['symlink', 'directory'])
def test_worker_lock_rejects_non_regular_paths(tmp_path, kind):
    db = _db(tmp_path)
    lock = tmp_path / 'worker-process.lock'
    if kind == 'symlink':
        lock.symlink_to(db)
    else:
        lock.mkdir()
    with pytest.raises(CommerceOpsError):
        _check_source_db_directory(str(db))
