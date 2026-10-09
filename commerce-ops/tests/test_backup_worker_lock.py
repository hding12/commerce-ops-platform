"""备份识别 Worker 正常进程锁，仍拒绝异常路径。"""
import pytest
from commerce_ops.application.backup.service import _check_source_db_directory
from commerce_ops.application.contracts.errors import CommerceOpsError


def _db(tmp_path):
    db = tmp_path / 'commerce-ops.sqlite3'
    db.write_bytes(b'synthetic')
    return db


@pytest.mark.parametrize('lock_name', ['worker-process.lock', 'sales-sync.lock'])
def test_worker_regular_lock_is_allowed(tmp_path, lock_name):
    db = _db(tmp_path)
    (tmp_path / lock_name).write_bytes(b'')
    _check_source_db_directory(str(db))


@pytest.mark.parametrize('lock_name', ['worker-process.lock', 'sales-sync.lock'])
@pytest.mark.parametrize('kind', ['symlink', 'directory'])
def test_worker_lock_rejects_non_regular_paths(tmp_path, lock_name, kind):
    db = _db(tmp_path)
    lock = tmp_path / lock_name
    if kind == 'symlink':
        lock.symlink_to(db)
    else:
        lock.mkdir()
    with pytest.raises(CommerceOpsError):
        _check_source_db_directory(str(db))
