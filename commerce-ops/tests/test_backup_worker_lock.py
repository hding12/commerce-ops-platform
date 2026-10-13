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


@pytest.mark.parametrize("lock_dir", ["promotions-locks", "direct-stock-locks", "published-content-locks"])
def test_promotions_lock_directory_allows_only_empty_digest_files(tmp_path, lock_dir):
    directory = tmp_path / 'db'
    directory.mkdir()
    db = _db(directory)
    locks = directory / lock_dir
    locks.mkdir()
    (locks / ('a' * 64)).touch()
    _check_source_db_directory(str(db))


@pytest.mark.parametrize('kind', ['directory_symlink', 'file_instead_of_directory', 'child_symlink', 'child_directory', 'unknown_name', 'nonempty', 'hardlink'])
@pytest.mark.parametrize("lock_dir", ["promotions-locks", "direct-stock-locks", "published-content-locks"])
def test_promotions_lock_directory_rejects_unexpected_content(tmp_path, kind, lock_dir):
    directory = tmp_path / 'db'
    directory.mkdir()
    db = _db(directory)
    locks = directory / lock_dir
    if kind == 'directory_symlink':
        target = tmp_path / 'synthetic-locks'
        target.mkdir()
        locks.symlink_to(target, target_is_directory=True)
    elif kind == 'file_instead_of_directory':
        locks.touch()
    else:
        locks.mkdir()
        lock = locks / ('a' * 64)
        if kind == 'child_symlink':
            lock.symlink_to(db)
        elif kind == 'child_directory':
            lock.mkdir()
        elif kind == 'unknown_name':
            (locks / 'unexpected').touch()
        elif kind == 'nonempty':
            lock.write_bytes(b'synthetic unexpected data')
        else:
            import os
            lock.touch()
            os.link(lock, locks / ('b' * 64))
    with pytest.raises(CommerceOpsError) as caught:
        _check_source_db_directory(str(db))
    assert caught.value.details['reason'] == 'unknown_source_content'
